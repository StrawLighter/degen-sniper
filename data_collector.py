"""48-hour data collection — CSV logger for every market window.

Connects to each BTC 5m market ~90s before settlement and captures:
    - TCROSS times: when winning ask first crosses 0.90, 0.95, 0.97, 0.99
    - Best-ask snapshots at T-60s, T-30s, T-10s, T-3s, T-1s
    - Winner (Up/Down) by best_bid
    - BTC price at start and end of monitoring (via Binance)
    - Volatility proxy (BTC % change → low/normal/high)

Output: logs/market_data.csv (appended, one row per market window)

Run:
    python data_collector.py
"""

import asyncio
import csv
import json
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import websockets

import config
import scanner
from logger import log, log_error

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
CSV_PATH: Path = config.LOG_DIR / "market_data.csv"

CSV_COLUMNS = [
    "timestamp",
    "market",
    "condition_id",
    "asset",
    "end_time",
    "winner",
    "tcross_090",
    "tcross_095",
    "tcross_097",
    "tcross_099",
    "ask_at_t60",
    "ask_at_t30",
    "ask_at_t10",
    "ask_at_t3",
    "ask_at_t1",
    "btc_price_start",
    "btc_price_end",
    "btc_change_pct",
    "volatility",
    "up_final_ask",
    "down_final_ask",
    "up_final_bid",
    "down_final_bid",
    "ws_messages",
    "monitoring_duration_s",
]

# TCROSS thresholds (expanded from sniper's 0.97/0.98/0.99)
TCROSS_THRESHOLDS = (0.90, 0.95, 0.97, 0.99)

# Ask snapshot checkpoints (seconds before settlement)
ASK_CHECKPOINTS = (60.0, 30.0, 10.0, 3.0, 1.0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _seconds_until(end_time_iso: str) -> float:
    end_dt = datetime.fromisoformat(end_time_iso.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    return (end_dt - now).total_seconds()


async def _fetch_btc_price() -> float | None:
    """Fetch current BTC/USDT price from Binance (no auth required)."""
    url = "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return float(data["price"])
    except Exception:
        pass
    return None


def _volatility_label(pct_change: float | None) -> str:
    if pct_change is None:
        return "unknown"
    abs_change = abs(pct_change)
    if abs_change < 0.05:
        return "low"
    if abs_change < 0.20:
        return "normal"
    return "high"


def _ensure_csv_header() -> None:
    """Write CSV header if file doesn't exist or is empty."""
    if CSV_PATH.exists() and CSV_PATH.stat().st_size > 0:
        return
    with open(CSV_PATH, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)


def _append_csv_row(row: dict[str, Any]) -> None:
    """Append a single row to the CSV."""
    with open(CSV_PATH, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writerow(row)


# ---------------------------------------------------------------------------
# Lightweight price book for data collection
# ---------------------------------------------------------------------------

class CollectorPriceBook:
    """Minimal price tracker — just bid/ask per token."""

    def __init__(self, up_token: str, down_token: str) -> None:
        self.up_token = up_token
        self.down_token = down_token
        self._data: dict[str, dict[str, float]] = {
            up_token: {"bid": 0.0, "ask": 1.0},
            down_token: {"bid": 0.0, "ask": 1.0},
        }

    def update(self, msg: Any) -> None:
        events = msg if isinstance(msg, list) else [msg]
        for event in events:
            if not isinstance(event, dict):
                continue
            asset_id = event.get("asset_id", "")
            if asset_id not in self._data:
                continue

            if "price" in event:
                p = event["price"]
                if isinstance(p, (int, float)) and 0 < p <= 1:
                    self._data[asset_id]["ask"] = p

            if "asks" in event:
                asks = event.get("asks", [])
                if asks:
                    try:
                        best = min(
                            (a for a in asks if a.get("price")),
                            key=lambda a: float(a["price"]),
                        )
                        pv = float(best["price"])
                        if 0 < pv <= 1:
                            self._data[asset_id]["ask"] = pv
                    except (ValueError, TypeError, StopIteration):
                        pass

            if "bids" in event:
                bids = event.get("bids", [])
                if bids:
                    try:
                        best = max(
                            (b for b in bids if b.get("price")),
                            key=lambda b: float(b["price"]),
                        )
                        pv = float(best["price"])
                        if 0 < pv <= 1:
                            self._data[asset_id]["bid"] = pv
                    except (ValueError, TypeError, StopIteration):
                        pass

    def bid(self, token: str) -> float:
        return self._data.get(token, {}).get("bid", 0.0)

    def ask(self, token: str) -> float:
        return self._data.get(token, {}).get("ask", 1.0)


# ---------------------------------------------------------------------------
# Core: monitor a single market window and collect data
# ---------------------------------------------------------------------------

async def collect_market_data(market: dict[str, Any]) -> dict[str, Any] | None:
    """Monitor one market window via WebSocket, collect all data points.

    Returns a dict ready for CSV row, or None on failure.
    """
    question = market["question"]
    up_token = market["up_token_id"]
    down_token = market["down_token_id"]
    end_time = market["end_time"]
    condition_id = market.get("condition_id", "")
    asset = market.get("asset", "BTC")

    log.info(f"COLLECT | Starting data collection: {question}")

    book = CollectorPriceBook(up_token, down_token)

    # State tracking
    tcross: dict[float, float | None] = {t: None for t in TCROSS_THRESHOLDS}
    ask_snapshots: dict[float, float | None] = {t: None for t in ASK_CHECKPOINTS}
    last_checkpoint_hit: float = 999.0  # Track which checkpoints we've passed
    ws_messages = 0
    start_time = time.time()

    # BTC price at start
    btc_start = await _fetch_btc_price()
    if btc_start:
        log.info(f"COLLECT | BTC price at start: ${btc_start:,.2f}")

    backoff = 1.0

    try:
        while True:
            remaining = _seconds_until(end_time)
            if remaining < -5:
                log.info(f"COLLECT | Market already settled: {question}")
                return None
            if remaining < 0:
                break  # settled — finalize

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
                    log.info(f"COLLECT | WebSocket connected for {question}")
                    backoff = 1.0

                    async for raw_msg in ws:
                        ws_messages += 1
                        try:
                            msg = json.loads(raw_msg)
                        except json.JSONDecodeError:
                            continue

                        book.update(msg)
                        remaining = _seconds_until(end_time)

                        if remaining <= 0:
                            break

                        # Determine winner by best_bid
                        up_bid = book.bid(up_token)
                        down_bid = book.bid(down_token)
                        if up_bid >= down_bid:
                            winning_ask = book.ask(up_token)
                        else:
                            winning_ask = book.ask(down_token)

                        # --- TCROSS tracking ---
                        for threshold in TCROSS_THRESHOLDS:
                            if tcross[threshold] is None and winning_ask >= threshold:
                                tcross[threshold] = round(remaining, 3)
                                log.info(
                                    f"COLLECT | TCROSS {threshold:.2f} hit at "
                                    f"T-{remaining:.1f}s | ask={winning_ask:.4f}"
                                )

                        # --- Ask snapshots at checkpoints ---
                        for checkpoint in ASK_CHECKPOINTS:
                            if (ask_snapshots[checkpoint] is None
                                    and remaining <= checkpoint
                                    and last_checkpoint_hit > checkpoint):
                                ask_snapshots[checkpoint] = round(winning_ask, 5)
                                last_checkpoint_hit = checkpoint
                                log.info(
                                    f"COLLECT | Snapshot T-{checkpoint:.0f}s: "
                                    f"ask={winning_ask:.4f}"
                                )

                    # If remaining <= 0, we broke out of the inner loop
                    if remaining <= 0:
                        break

            except websockets.exceptions.ConnectionClosed:
                log.warning(f"COLLECT | WS disconnected for {question}")
            except asyncio.TimeoutError:
                log.warning(f"COLLECT | WS timeout for {question}")
            except Exception as e:
                log_error(f"COLLECT | WS error for {question}", e)

            remaining = _seconds_until(end_time)
            if remaining < 1:
                break

            wait_time = min(backoff, remaining - 0.5, 30.0)
            if wait_time > 0:
                log.info(f"COLLECT | Reconnecting in {wait_time:.1f}s...")
                await asyncio.sleep(wait_time)
            backoff = min(backoff * 2, 30.0)

    except Exception as e:
        log_error(f"COLLECT | Fatal error for {question}", e)
        return None

    # --- Finalize ---
    duration = time.time() - start_time

    # Final winner
    up_bid = book.bid(up_token)
    down_bid = book.bid(down_token)
    winner = "Up" if up_bid >= down_bid else "Down"

    # BTC price at end
    btc_end = await _fetch_btc_price()
    btc_change = None
    if btc_start and btc_end:
        btc_change = round((btc_end - btc_start) / btc_start * 100, 4)

    row = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "market": question,
        "condition_id": condition_id,
        "asset": asset,
        "end_time": end_time,
        "winner": winner,
        "tcross_090": tcross[0.90],
        "tcross_095": tcross[0.95],
        "tcross_097": tcross[0.97],
        "tcross_099": tcross[0.99],
        "ask_at_t60": ask_snapshots[60.0],
        "ask_at_t30": ask_snapshots[30.0],
        "ask_at_t10": ask_snapshots[10.0],
        "ask_at_t3": ask_snapshots[3.0],
        "ask_at_t1": ask_snapshots[1.0],
        "btc_price_start": round(btc_start, 2) if btc_start else None,
        "btc_price_end": round(btc_end, 2) if btc_end else None,
        "btc_change_pct": btc_change,
        "volatility": _volatility_label(btc_change),
        "up_final_ask": round(book.ask(up_token), 5),
        "down_final_ask": round(book.ask(down_token), 5),
        "up_final_bid": round(book.bid(up_token), 5),
        "down_final_bid": round(book.bid(down_token), 5),
        "ws_messages": ws_messages,
        "monitoring_duration_s": round(duration, 1),
    }

    log.info(
        f"COLLECT | DONE | {question} | winner={winner} | "
        f"tcross_099={tcross[0.99]}s | ask@T-3={ask_snapshots[3.0]} | "
        f"BTC Δ={btc_change}% ({_volatility_label(btc_change)}) | "
        f"{ws_messages} msgs in {duration:.0f}s"
    )

    return row


# ---------------------------------------------------------------------------
# Main loop — runs until stopped
# ---------------------------------------------------------------------------

_shutdown = asyncio.Event()


def _handle_signal(signum: int, _frame: Any) -> None:
    sig_name = signal.Signals(signum).name
    log.info(f"Received {sig_name} — stopping data collector...")
    _shutdown.set()


async def main() -> None:
    """Continuous data collection loop."""
    log.info("=" * 60)
    log.info("POLYMARKET DATA COLLECTOR — 48hr Background Logger")
    log.info("=" * 60)
    log.info(f"CSV output: {CSV_PATH}")
    log.info(f"TCROSS thresholds: {TCROSS_THRESHOLDS}")
    log.info(f"Ask checkpoints: {ASK_CHECKPOINTS}")
    log.info("")

    _ensure_csv_header()

    collected_conditions: set[str] = set()
    windows_collected = 0
    start_time = time.time()

    while not _shutdown.is_set():
        try:
            markets = await scanner.find_active_markets()

            # Collect data for markets with 60-100s remaining
            # that we haven't already collected
            targets = [
                m for m in markets
                if m["seconds_remaining"] < 100
                and m["seconds_remaining"] > 5
                and m["condition_id"] not in collected_conditions
            ]

            if targets:
                log.info(f"COLLECT | {len(targets)} market(s) to collect")

                tasks = [
                    asyncio.create_task(collect_market_data(m))
                    for m in targets
                ]

                for m in targets:
                    collected_conditions.add(m["condition_id"])

                results = await asyncio.gather(*tasks, return_exceptions=True)

                for result in results:
                    if isinstance(result, Exception):
                        log_error("COLLECT | Task exception", result)
                    elif isinstance(result, dict):
                        _append_csv_row(result)
                        windows_collected += 1
                        elapsed_hrs = (time.time() - start_time) / 3600
                        log.info(
                            f"COLLECT | Total: {windows_collected} windows "
                            f"collected in {elapsed_hrs:.1f}hrs"
                        )

            # Reset collected set every 10 minutes to allow new windows
            now = datetime.now(timezone.utc)
            if now.minute % 10 == 0 and now.second < config.SCAN_INTERVAL_SEC:
                collected_conditions.clear()

            # Wait before next scan
            try:
                await asyncio.wait_for(
                    _shutdown.wait(),
                    timeout=config.SCAN_INTERVAL_SEC,
                )
                break
            except asyncio.TimeoutError:
                pass

        except Exception as e:
            log_error("COLLECT | Loop error", e)
            await asyncio.sleep(5)

    elapsed_hrs = (time.time() - start_time) / 3600
    log.info(f"Data collector stopped. Collected {windows_collected} windows in {elapsed_hrs:.1f}hrs")
    log.info(f"CSV: {CSV_PATH}")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Interrupted — exiting.")
        sys.exit(0)
