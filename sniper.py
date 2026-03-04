"""Core trading logic — WebSocket monitor + three-tier FOK order execution.

Connects to the Polymarket CLOB WebSocket, monitors real-time prices
for target markets, and fires Fill-or-Kill orders using a three-tier
evaluation system in the final seconds before settlement.

Markets use "Up" / "Down" outcomes (not YES/NO).
First token = Up, second token = Down.

Three-Tier System (Koda + MG Spec):
    Tier 1 (T-3.0 to T-2.0s): Conservative — winner>0.85, ask<=0.97
    Tier 2 (T-2.0 to T-1.0s): Standard    — winner>0.75, ask<=0.98
    Tier 3 (T-1.0 to T-0.3s): Aggressive  — winner>0.65, ask<=0.985
    Hard stop at T-0.3s — never fire in last 300ms.

ONE order per market window. First tier that passes fires; market is done.

Winner determined by best_bid (not last trade) — more stable, harder to fake.

Safety Gates (all must pass):
    - spread < MAX_SPREAD (0.05)
    - ask_size >= order_size (liquidity)
    - edge >= MIN_EDGE - FEE_ESTIMATE (or MIN_EDGE_TIER3 for T3)
    - winner_is_stable (250ms or 2 ticks)
    - data_is_fresh (WS update within 500ms)

THIS IS THE MONEY SCRIPT.
"""

import asyncio
import json
import math
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

import websockets

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import MarketOrderArgs, OrderType
from py_clob_client.order_builder.constants import BUY

import config
from logger import log, log_error, log_live_trade, log_tcross, log_trade, log_tick
from notify import notify_trade_fired, notify_error


# ---------------------------------------------------------------------------
# Tier definitions — loaded from config at evaluation time
# ---------------------------------------------------------------------------
TIERS = [
    {
        "name": "T1",
        "start": config.TIER_1_START,
        "end": config.TIER_1_END,
        "max_ask": config.TIER_1_MAX_ASK,
        "min_winner": config.TIER_1_MIN_WINNER,
        "min_edge": config.MIN_EDGE,
    },
    {
        "name": "T2",
        "start": config.TIER_2_START,
        "end": config.TIER_2_END,
        "max_ask": config.TIER_2_MAX_ASK,
        "min_winner": config.TIER_2_MIN_WINNER,
        "min_edge": config.MIN_EDGE,
    },
    {
        "name": "T3",
        "start": config.TIER_3_START,
        "end": config.TIER_3_END,
        "max_ask": config.TIER_3_MAX_ASK,
        "min_winner": config.TIER_3_MIN_WINNER,
        "min_edge": config.MIN_EDGE_TIER3,
    },
]


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def _get_client() -> ClobClient:
    """Initialize and return an authenticated ClobClient.

    Uses pre-set API creds from .env if available (faster).
    Falls back to deriving creds from private key.
    """
    client = ClobClient(
        config.CLOB_HOST,
        key=config.PRIVATE_KEY,
        chain_id=config.CHAIN_ID,
        signature_type=0,
    )
    if config.CLOB_API_KEY and config.CLOB_SECRET and config.CLOB_PASSPHRASE:
        from py_clob_client.clob_types import ApiCreds
        client.set_api_creds(ApiCreds(
            api_key=config.CLOB_API_KEY,
            api_secret=config.CLOB_SECRET,
            api_passphrase=config.CLOB_PASSPHRASE,
        ))
    else:
        client.set_api_creds(client.create_or_derive_api_creds())
    return client


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def _seconds_until(end_time_iso: str) -> float:
    """Calculate seconds remaining until end_time (UTC ISO string)."""
    end_dt = datetime.fromisoformat(end_time_iso.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    return (end_dt - now).total_seconds()


def _ms_now() -> int:
    """Current time in milliseconds (monotonic-ish via time.time)."""
    return int(time.time() * 1000)


def _net_edge(best_ask: float) -> float:
    """Net edge after fees for display/logging."""
    return 1.0 - best_ask - config.FEE_ESTIMATE


def _tick_signature(
    winning_side: str,
    winning_bid: float,
    winning_ask: float,
    winning_ask_size: float,
    remaining_bucket: int | None = None,
) -> tuple[str, float, float, float]:
    """Hashable tick signature for consecutive deduplication."""
    sig = (
        winning_side,
        round(winning_bid, 6),
        round(winning_ask, 6),
        round(winning_ask_size, 6),
    )
    if remaining_bucket is None:
        return sig
    return (*sig, remaining_bucket)


def _remaining_bucket(seconds_remaining: float, bucket_size: float = 0.05) -> int:
    """Bucket remaining time to avoid logging pure micro-time churn."""
    return int(seconds_remaining / bucket_size)


def _update_tcross(
    tcross: dict[float, float | None],
    winning_ask: float,
    seconds_remaining: float,
) -> None:
    """Record first time winning ask reaches each tcross threshold."""
    for threshold in (0.97, 0.98, 0.99):
        if tcross[threshold] is None and winning_ask >= threshold:
            tcross[threshold] = seconds_remaining


# ---------------------------------------------------------------------------
# Safety gate: winner stability
# ---------------------------------------------------------------------------

class WinnerTracker:
    """Track the winning side over time to ensure stability.

    Winner must hold for WINNER_STABILITY_MS or 2 consecutive ticks,
    whichever comes first. Uses best_bid to determine winner.
    """

    def __init__(self) -> None:
        # Deque of (timestamp_ms, winning_side) tuples
        self._history: deque[tuple[int, str]] = deque(maxlen=50)
        self._last_winner: str = ""
        self._winner_since_ms: int = 0

    def update(self, winning_side: str) -> None:
        """Record a new winner observation."""
        now_ms = _ms_now()
        if winning_side != self._last_winner:
            self._last_winner = winning_side
            self._winner_since_ms = now_ms
            self._history.clear()
        self._history.append((now_ms, winning_side))

    def is_stable(self) -> bool:
        """Return True if winner has been stable for required duration."""
        if not self._history:
            return False

        now_ms = _ms_now()
        held_ms = now_ms - self._winner_since_ms

        # Condition 1: held for WINNER_STABILITY_MS
        if held_ms >= config.WINNER_STABILITY_MS:
            return True

        # Condition 2: at least 2 consecutive ticks with same winner
        if len(self._history) >= 2:
            last_two = [self._history[-1][1], self._history[-2][1]]
            if last_two[0] == last_two[1]:
                return True

        return False

    @property
    def current_winner(self) -> str:
        return self._last_winner

    @property
    def held_ms(self) -> int:
        if not self._winner_since_ms:
            return 0
        return _ms_now() - self._winner_since_ms


# ---------------------------------------------------------------------------
# Price book — tracks bid, ask, ask_size per token
# ---------------------------------------------------------------------------

class PriceBook:
    """Track best_bid, best_ask, and ask_size for each token."""

    def __init__(self, up_token: str, down_token: str) -> None:
        self.up_token = up_token
        self.down_token = down_token
        self._data: dict[str, dict[str, float]] = {
            up_token: {"best_bid": 0.0, "best_ask": 1.0, "ask_size": 0.0},
            down_token: {"best_bid": 0.0, "best_ask": 1.0, "ask_size": 0.0},
        }
        self.last_ws_update_ms: int = 0

    def update_from_ws(self, msg: Any) -> None:
        """Extract price updates from a WebSocket message."""
        events = msg if isinstance(msg, list) else [msg]
        updated = False

        for event in events:
            if not isinstance(event, dict):
                continue

            asset_id = event.get("asset_id", "")
            if asset_id not in self._data:
                continue

            # Price change event — update best_ask
            if "price" in event:
                price = event.get("price")
                if isinstance(price, (int, float)) and 0 < price <= 1:
                    self._data[asset_id]["best_ask"] = price
                    updated = True

            # Book snapshot with asks array
            if "asks" in event:
                asks = event.get("asks", [])
                if asks:
                    try:
                        best = min(
                            (a for a in asks if a.get("price")),
                            key=lambda a: float(a["price"]),
                        )
                        price_val = float(best["price"])
                        size_val = float(best.get("size", 0))
                        if 0 < price_val <= 1:
                            self._data[asset_id]["best_ask"] = price_val
                            self._data[asset_id]["ask_size"] = size_val
                            updated = True
                    except (ValueError, TypeError, StopIteration):
                        pass

            # Book snapshot with bids array
            if "bids" in event:
                bids = event.get("bids", [])
                if bids:
                    try:
                        best = max(
                            (b for b in bids if b.get("price")),
                            key=lambda b: float(b["price"]),
                        )
                        price_val = float(best["price"])
                        if 0 < price_val <= 1:
                            self._data[asset_id]["best_bid"] = price_val
                            updated = True
                    except (ValueError, TypeError, StopIteration):
                        pass

            # Market data with nested book
            if "market" in event:
                mkt = event["market"]
                for token_id in (self.up_token, self.down_token):
                    if token_id not in str(mkt):
                        continue
                    if "asks" in mkt:
                        asks = mkt["asks"]
                        if asks:
                            try:
                                best = min(
                                    (a for a in asks if a.get("price")),
                                    key=lambda a: float(a["price"]),
                                )
                                pv = float(best["price"])
                                sv = float(best.get("size", 0))
                                if 0 < pv <= 1:
                                    self._data[token_id]["best_ask"] = pv
                                    self._data[token_id]["ask_size"] = sv
                                    updated = True
                            except (ValueError, TypeError, StopIteration):
                                pass
                    if "bids" in mkt:
                        bids = mkt["bids"]
                        if bids:
                            try:
                                best = max(
                                    (b for b in bids if b.get("price")),
                                    key=lambda b: float(b["price"]),
                                )
                                pv = float(best["price"])
                                if 0 < pv <= 1:
                                    self._data[token_id]["best_bid"] = pv
                                    updated = True
                            except (ValueError, TypeError, StopIteration):
                                pass

        if updated:
            self.last_ws_update_ms = _ms_now()

    def get(self, token_id: str) -> dict[str, float]:
        """Get price data for a token."""
        return self._data.get(token_id, {"best_bid": 0.0, "best_ask": 1.0, "ask_size": 0.0})

    def best_bid(self, token_id: str) -> float:
        return self._data.get(token_id, {}).get("best_bid", 0.0)

    def best_ask(self, token_id: str) -> float:
        return self._data.get(token_id, {}).get("best_ask", 1.0)

    def ask_size(self, token_id: str) -> float:
        return self._data.get(token_id, {}).get("ask_size", 0.0)


# ---------------------------------------------------------------------------
# Safety gates
# ---------------------------------------------------------------------------

def gates_pass(
    tier: dict[str, Any],
    winning_ask: float,
    winning_bid: float,
    ask_size: float,
    order_size_usd: float,
    winner_tracker: WinnerTracker,
    data_fresh: bool,
) -> tuple[bool, str]:
    """Evaluate all safety gates. Returns (pass, skip_reason)."""

    # Gate 1: Spread check
    if winning_bid > 0:
        spread = winning_ask - winning_bid
    else:
        spread = winning_ask  # No bid = assume max spread
    if spread > config.MAX_SPREAD:
        return False, f"spread={spread:.4f} > {config.MAX_SPREAD}"

    # Gate 2: Liquidity — ask_size must cover our order
    # Convert order USD to shares at current ask to compare
    if winning_ask > 0:
        shares_needed = order_size_usd / winning_ask
    else:
        shares_needed = order_size_usd
    if ask_size > 0 and ask_size < shares_needed:
        return False, f"ask_size={ask_size:.2f} < shares_needed={shares_needed:.2f}"

    # Gate 3: Edge check (after fees)
    edge = _net_edge(winning_ask)
    min_edge_required = tier["min_edge"]
    if edge < min_edge_required:
        return False, f"edge={edge:.4f} < min_edge={min_edge_required:.4f}"

    # Gate 4: Winner stability
    if not winner_tracker.is_stable():
        return False, f"winner_unstable (held {winner_tracker.held_ms}ms)"

    # Gate 5: Stale data guard
    if not data_fresh:
        return False, "stale_ws_data"

    return True, ""


# ---------------------------------------------------------------------------
# Tier evaluation
# ---------------------------------------------------------------------------

def evaluate_tier(
    remaining: float,
    winning_bid: float,
    winning_ask: float,
) -> dict[str, Any] | None:
    """Find the active tier for the current time window and check thresholds.

    Returns the tier dict if a tier's time window + price thresholds match,
    or None if no tier qualifies. Only considers tiers in ENABLED_TIERS.
    """
    for tier in TIERS:
        # Time window check: tier.start >= remaining > tier.end
        if tier["start"] >= remaining > tier["end"]:
            # Tier enabled check
            if tier["name"] not in config.ENABLED_TIERS:
                return None  # Tier disabled by config
            # Winner price check via best_bid
            if winning_bid < tier["min_winner"]:
                return None  # In the right window but winner isn't clear enough
            # Ask price check
            if winning_ask > tier["max_ask"]:
                return None  # Price is too high for this tier
            return tier

    return None


# ---------------------------------------------------------------------------
# Main sniper loop
# ---------------------------------------------------------------------------

async def monitor_and_snipe(
    market: dict[str, Any],
    position_size_usd: float | None = None,
) -> dict[str, Any] | None:
    """Monitor a single market via WebSocket and snipe when conditions are met.

    Three-tier evaluation system. ONE order per market window.
    First tier that triggers fires the order and marks market as done.

    Args:
        market: Dict with keys: asset, question, condition_id,
                up_token_id, down_token_id, end_time, seconds_remaining
        position_size_usd: Dynamic position size from sizer (None → config default)

    Returns:
        Trade log entry dict if a trade was attempted, None otherwise.
    """
    # Use provided position size or fall back to config default
    order_size = position_size_usd if position_size_usd is not None else config.POSITION_SIZE_USD

    asset = market["asset"]
    question = market["question"]
    up_token = market["up_token_id"]
    down_token = market["down_token_id"]
    end_time = market["end_time"]

    log.info(f"SNIPER | Monitoring {asset} | {question}")
    log.info(f"SNIPER | Up={up_token[:16]}... | Down={down_token[:16]}...")

    # Price tracking
    book = PriceBook(up_token, down_token)
    winner_tracker = WinnerTracker()

    # State: one shot per market
    fired = False
    last_tick_sig: tuple[str, float, float, float] | None = None
    tcross: dict[float, float | None] = {0.97: None, 0.98: None, 0.99: None}
    exit_status = "monitor_exit"
    raw_ws_messages = 0
    evaluated_ticks = 0
    logged_ticks = 0
    dedup_skipped_ticks = 0

    # Declining-ask filter: track peak ask per tier window
    # If ask in T2 < peak ask in T1, or ask in T3 < peak ask in T2 → skip
    tier_peak_asks: dict[str, float] = {"T1": 0.0, "T2": 0.0, "T3": 0.0}

    # Reconnection state
    backoff = 1.0
    max_backoff = 30.0

    try:
        while not fired:
            remaining = _seconds_until(end_time)
            if remaining < -5:
                log.info(f"SNIPER | Market already settled: {question}")
                exit_status = "already_settled"
                return None
            if remaining < 0:
                log.info(f"SNIPER | Market just settled, missed window: {question}")
                exit_status = "missed_window"
                return None

            try:
                async with websockets.connect(
                    config.WS_URL,
                    ping_interval=20,
                    ping_timeout=10,
                    close_timeout=5,
                ) as ws:
                    sub_msg = json.dumps({
                        "assets_ids": [up_token, down_token],
                        "type": "market",
                    })
                    await ws.send(sub_msg)
                    log.info(f"SNIPER | WebSocket connected, subscribed to {asset}")
                    backoff = 1.0

                    async for raw_msg in ws:
                        raw_ws_messages += 1
                        try:
                            msg = json.loads(raw_msg)
                        except json.JSONDecodeError:
                            continue

                        # Update price book
                        book.update_from_ws(msg)

                        # Check time
                        remaining = _seconds_until(end_time)

                        # Hard stop — market settled
                        if remaining <= 0:
                            log.info(f"SNIPER | Market settled: {question}")
                            exit_status = "settled"
                            return None

                        # Hard stop — past T-0.3s cutoff
                        if remaining < config.TIER_3_END:
                            log.info(f"SNIPER | Past hard stop ({config.TIER_3_END}s): {question}")
                            exit_status = "hard_stop"
                            return None

                        # Determine winner by best_bid
                        up_bid = book.best_bid(up_token)
                        down_bid = book.best_bid(down_token)
                        up_ask = book.best_ask(up_token)
                        down_ask = book.best_ask(down_token)

                        if up_bid >= down_bid:
                            winning_side = "Up"
                            winning_token = up_token
                            winning_bid = up_bid
                            winning_ask = up_ask
                            winning_ask_size = book.ask_size(up_token)
                        else:
                            winning_side = "Down"
                            winning_token = down_token
                            winning_bid = down_bid
                            winning_ask = down_ask
                            winning_ask_size = book.ask_size(down_token)

                        # Track tcross as soon as we have winner-side prices.
                        _update_tcross(tcross, winning_ask, remaining)

                        # Only evaluate when inside the trigger window (T-3.0s)
                        if remaining > config.TIER_1_START:
                            continue

                        # --- Inside trigger window (T-3.0 to T-0.3) ---
                        evaluated_ticks += 1

                        # Update winner tracker + tcross tracking before dedupe.
                        winner_tracker.update(winning_side)

                        # Skip duplicate consecutive ticks to reduce eval/log spam.
                        tick_sig = _tick_signature(
                            winning_side=winning_side,
                            winning_bid=winning_bid,
                            winning_ask=winning_ask,
                            winning_ask_size=winning_ask_size,
                            remaining_bucket=_remaining_bucket(remaining),
                        )
                        if tick_sig == last_tick_sig:
                            dedup_skipped_ticks += 1
                            continue
                        last_tick_sig = tick_sig

                        # Track peak ask per tier window for declining-ask filter
                        for t in TIERS:
                            if t["start"] >= remaining > t["end"]:
                                if winning_ask > tier_peak_asks[t["name"]]:
                                    tier_peak_asks[t["name"]] = winning_ask
                                break

                        # Evaluate which tier (if any) qualifies
                        tier = evaluate_tier(remaining, winning_bid, winning_ask)

                        # Check data freshness
                        ws_age_ms = _ms_now() - book.last_ws_update_ms
                        data_fresh = ws_age_ms < config.STALE_WS_THRESHOLD_MS

                        # Compute spread and edge for logging
                        spread = (winning_ask - winning_bid) if winning_bid > 0 else winning_ask
                        edge = _net_edge(winning_ask)

                        # Determine skip reason for tick log
                        skip_reason = ""
                        tier_name = tier["name"] if tier else "none"

                        if tier is None:
                            # Figure out why no tier matched
                            for t in TIERS:
                                if t["start"] >= remaining > t["end"]:
                                    if t["name"] not in config.ENABLED_TIERS:
                                        skip_reason = f"tier_disabled ({t['name']})"
                                    elif winning_bid < t["min_winner"]:
                                        skip_reason = f"winner_low ({winning_bid:.4f}<{t['min_winner']})"
                                    elif winning_ask > t["max_ask"]:
                                        skip_reason = f"ask_high ({winning_ask:.4f}>{t['max_ask']})"
                                    tier_name = t["name"]
                                    break
                            if not skip_reason:
                                skip_reason = "no_tier_match"

                        # If tier matched, run safety gates
                        gates_ok = False
                        if tier is not None:
                            # Gate 0a: Cross-tier declining-ask filter
                            # If current tier's ask < previous tier's peak ask → skip
                            prev_tier = {"T2": "T1", "T3": "T2"}.get(tier["name"])
                            if prev_tier and tier_peak_asks[prev_tier] > 0:
                                if winning_ask < tier_peak_asks[prev_tier]:
                                    skip_reason = (
                                        f"declining_ask ({tier['name']} ask={winning_ask:.4f} "
                                        f"< {prev_tier} peak={tier_peak_asks[prev_tier]:.4f})"
                                    )
                                    tier = None  # Block the fire

                        if tier is not None:
                            # Gate 0b: Within-tier declining-ask filter
                            # If ask dropped >2 cents from peak in this tier → market flipping
                            peak = tier_peak_asks.get(tier["name"], 0.0)
                            if peak > 0 and winning_ask < peak - 0.02:
                                skip_reason = (
                                    f"declining_ask_intra ({tier['name']} ask={winning_ask:.4f} "
                                    f"< peak={peak:.4f}, drop={peak - winning_ask:.4f})"
                                )
                                tier = None  # Block the fire

                        if tier is not None:
                            gates_ok, gate_reason = gates_pass(
                                tier=tier,
                                winning_ask=winning_ask,
                                winning_bid=winning_bid,
                                ask_size=winning_ask_size,
                                order_size_usd=order_size,
                                winner_tracker=winner_tracker,
                                data_fresh=data_fresh,
                            )
                            if not gates_ok:
                                skip_reason = gate_reason

                        # Log every unique tick inside the trigger window
                        log_tick(
                            market=question,
                            seconds_remaining=remaining,
                            tier_evaluated=tier_name,
                            winning_side=winning_side,
                            winning_bid=winning_bid,
                            best_ask=winning_ask,
                            ask_size=winning_ask_size,
                            spread=spread,
                            edge=edge,
                            skip_reason=skip_reason,
                            fired=False,
                        )
                        logged_ticks += 1

                        # If tier matched AND gates passed → FIRE
                        if tier is not None and gates_ok:
                            result = await _execute_order(
                                market=market,
                                tier=tier,
                                winning_side=winning_side,
                                winning_token=winning_token,
                                winning_ask=winning_ask,
                                winning_bid=winning_bid,
                                remaining=remaining,
                                spread=spread,
                                edge=edge,
                                tier_peak_asks=tier_peak_asks,
                                order_size_usd=order_size,
                            )
                            fired = True
                            exit_status = "fired"

                            # Log the firing tick
                            log_tick(
                                market=question,
                                seconds_remaining=remaining,
                                tier_evaluated=tier["name"],
                                winning_side=winning_side,
                                winning_bid=winning_bid,
                                best_ask=winning_ask,
                                ask_size=winning_ask_size,
                                spread=spread,
                                edge=edge,
                                skip_reason="",
                                fired=True,
                            )
                            logged_ticks += 1

                            return result

            except websockets.exceptions.ConnectionClosed:
                log.warning(f"SNIPER | WebSocket disconnected for {asset}")
            except asyncio.TimeoutError:
                log.warning(f"SNIPER | WebSocket timeout for {asset}")
            except Exception as e:
                log_error(f"SNIPER | WebSocket error for {asset}", e)

            if fired:
                break

            # Exponential backoff reconnection
            remaining = _seconds_until(end_time)
            if remaining < 2:
                log.warning(f"SNIPER | Not enough time to reconnect for {asset}")
                exit_status = "reconnect_abort"
                return None

            wait_time = min(backoff, remaining - 1, max_backoff)
            if wait_time > 0:
                log.info(f"SNIPER | Reconnecting in {wait_time:.1f}s...")
                await asyncio.sleep(wait_time)
            backoff = min(backoff * 2, max_backoff)

        return None
    finally:
        log_tcross(
            market=question,
            condition_id=market.get("condition_id", ""),
            status=exit_status,
            tcross_097_seconds_before_settle=tcross[0.97],
            tcross_098_seconds_before_settle=tcross[0.98],
            tcross_099_seconds_before_settle=tcross[0.99],
            raw_ws_messages=raw_ws_messages,
            evaluated_ticks=evaluated_ticks,
            logged_ticks=logged_ticks,
            dedup_skipped_ticks=dedup_skipped_ticks,
        )


# ---------------------------------------------------------------------------
# Order execution
# ---------------------------------------------------------------------------

async def _execute_order(
    market: dict[str, Any],
    tier: dict[str, Any],
    winning_side: str,
    winning_token: str,
    winning_ask: float,
    winning_bid: float,
    remaining: float,
    spread: float,
    edge: float,
    tier_peak_asks: dict[str, float] | None = None,
    order_size_usd: float | None = None,
) -> dict[str, Any]:
    """Execute a FOK order (or log a dry run)."""
    question = market["question"]
    asset = market["asset"]

    effective_size = order_size_usd if order_size_usd is not None else config.POSITION_SIZE_USD
    shares = math.floor((effective_size / winning_ask) * 100) / 100
    total_cost = round(shares * winning_ask, 4)
    expected_profit = round(shares * (1.0 - winning_ask) - config.FEE_ESTIMATE, 4)

    # Compute ask trend from tier peak asks
    ask_trend = "flat"
    if tier_peak_asks:
        peak = tier_peak_asks.get(tier["name"], 0.0)
        if peak > 0:
            if winning_ask >= peak:
                ask_trend = "rising"
            elif winning_ask < peak - 0.005:
                ask_trend = "declining"

    log.info(
        f"SNIPER | FIRE {tier['name']} [{asset}] | {'DRY_RUN' if config.DRY_RUN else 'LIVE'} | "
        f"BUY {winning_side} @ ask={winning_ask:.4f} bid={winning_bid:.4f} | "
        f"T-{remaining:.2f}s | spread={spread:.4f} | edge={edge:.4f} | "
        f"size=${effective_size:.2f} | shares={shares:.2f} | cost=${total_cost:.2f} | "
        f"expected_profit=${expected_profit:.4f}"
    )

    if config.DRY_RUN:
        ts = datetime.now(timezone.utc).isoformat()
        log.info(f"SNIPER | DRY_RUN — WOULD BUY {winning_side} at {winning_ask:.4f} [{ts}]")
        return log_trade(
            market=question, action="DRY_RUN", side=winning_side,
            price=winning_ask, shares=shares, total_cost=total_cost,
            expected_profit=expected_profit, fill_status="DRY_RUN",
            tier=tier["name"],
        )

    # --- LIVE ORDER EXECUTION ---
    try:
        client = _get_client()

        order_args = MarketOrderArgs(
            token_id=winning_token,
            amount=effective_size,
            side=BUY,
            order_type=OrderType.FOK,
        )
        signed_order = client.create_market_order(order_args)
        resp = client.post_order(signed_order, OrderType.FOK)

        log.info(f"SNIPER | ORDER RESPONSE: {resp}")

        fill_status = "FILLED" if resp else "REJECTED"
        error = None
        if isinstance(resp, dict):
            fill_status = resp.get("status", "UNKNOWN").upper()
            if fill_status not in ("FILLED", "MATCHED"):
                error = resp.get("errorMsg", str(resp))
                fill_status = "REJECTED"
            else:
                fill_status = "FILLED"

        # Log to live_trades.csv for filled orders
        if fill_status == "FILLED":
            log_live_trade(
                market=question,
                condition_id=market.get("condition_id", ""),
                tier=tier["name"],
                side=winning_side,
                entry_price=winning_ask,
                shares=shares,
                total_cost=total_cost,
                ask_trend=ask_trend,
                fill_status=fill_status,
                asset=asset,
                position_size=effective_size,
            )

        # Telegram notification for trade fired
        asyncio.create_task(notify_trade_fired(
            tier=tier["name"],
            side=winning_side,
            entry_price=winning_ask,
            total_cost=total_cost,
            market=question,
            fill_status=fill_status,
            asset=asset,
            position_size=effective_size,
        ))

        return log_trade(
            market=question, action="BUY", side=winning_side,
            price=winning_ask, shares=shares, total_cost=total_cost,
            expected_profit=expected_profit, fill_status=fill_status,
            error=error, tier=tier["name"],
        )

    except Exception as e:
        log_error(f"SNIPER | Order execution failed for {asset}", e)
        # Notify on critical errors (geoblock, allowance)
        err_str = str(e)
        if "restricted" in err_str or "allowance" in err_str:
            asyncio.create_task(notify_error(f"Trade failed: {err_str}"))
        return log_trade(
            market=question, action="BUY", side=winning_side,
            price=winning_ask, shares=shares, total_cost=total_cost,
            expected_profit=expected_profit, fill_status="ERROR",
            error=err_str, tier=tier["name"],
        )


if __name__ == "__main__":
    import scanner

    async def _test():
        config.print_config()
        markets = await scanner.find_active_markets()
        if not markets:
            print("No active markets found.")
            return
        m = markets[0]
        print(f"\nMonitoring: {m['question']}")
        result = await monitor_and_snipe(m)
        if result:
            print(f"\nResult: {json.dumps(result, indent=2)}")

    asyncio.run(_test())
