"""DEGEN Sniper — Full-port Polymarket bot with hourly alternation.

Full send strategy: 100% of wallet balance on every trade.
Two instances (Bot A / Bot B) alternate hours for 24/7 coverage.
    Bot A: even hours (0, 2, 4, ..., 22)
    Bot B: odd hours  (1, 3, 5, ..., 23)

Run:
    BOT_ID=A python orchestrator.py    # Even hours
    BOT_ID=B python orchestrator.py    # Odd hours
"""

import asyncio
import signal
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import config
import scanner
import sniper
from logger import log, log_error, get_daily_pnl, get_daily_tier_summary, settle_live_trade
from notify import (
    notify_bot_started, notify_trade_result, notify_error,
    notify_daily_summary, notify_circuit_breaker, notify_drawdown_stop,
    send_alert_async,
)
from position_sizer import (
    get_position_size, should_stop_trading, update_bankroll,
    initialize_bankroll, load_trade_history, SizeResult,
)
from redeemer import check_and_redeem, get_usdc_balance

# Graceful shutdown flag
_shutdown = asyncio.Event()


def _handle_signal(signum: int, _frame: Any) -> None:
    """Set shutdown flag on SIGINT/SIGTERM."""
    sig_name = signal.Signals(signum).name
    log.info(f"Received {sig_name} — shutting down gracefully...")
    _shutdown.set()


# ---------------------------------------------------------------------------
# Settlement
# ---------------------------------------------------------------------------

async def check_settlement(
    condition_id: str,
    side_picked: str,
    entry_price: float,
    shares: float,
    total_cost: float,
    end_time: str,
    asset: str = "",
    recent_losses: list[float] | None = None,
    circuit_breaker_ref: list[float] | None = None,
) -> None:
    """Wait for market settlement, verify on-chain, auto-redeem if won.

    Uses on-chain CTF checks (geoblock-proof) instead of Gamma API.
    Automatically redeems winning tokens back to USDC.e.
    """
    # Wait for settlement + buffer
    remaining = sniper._seconds_until(end_time)
    wait_secs = max(remaining + 15, 15)
    log.info(f"SETTLE | Waiting {wait_secs:.0f}s for settlement (condition={condition_id[:16]}...)")
    await asyncio.sleep(wait_secs)

    try:
        # Check resolution on-chain and auto-redeem if won
        tx_hash, amount_redeemed, result = await check_and_redeem(
            condition_id=condition_id,
            side_picked=side_picked,
            max_retries=5,
            retry_delay=15.0,
        )

        if result == "WIN":
            # PnL from shares math (deterministic) — NOT balance delta
            # Each winning share resolves to $1.00
            pnl = round(shares * 1.0 - total_cost, 4)
            settle_live_trade(condition_id=condition_id, result="WIN", pnl=pnl)
            balance = await asyncio.get_event_loop().run_in_executor(None, get_usdc_balance)
            log.info(
                f"SETTLE | WIN + REDEEMED | [{asset}] {side_picked} | "
                f"cost=${total_cost:.4f} shares={shares:.2f} | "
                f"pnl=${pnl:+.4f} | balance=${balance:.2f} | "
                f"tx={tx_hash[:16]}..."
            )
            await notify_trade_result("WIN", side_picked, pnl, balance, condition_id, asset=asset)
            # Update peak bankroll tracking
            update_bankroll(balance)

        elif result == "LOSS":
            pnl = round(-total_cost, 4)
            settle_live_trade(condition_id=condition_id, result="LOSS", pnl=pnl)
            balance = await asyncio.get_event_loop().run_in_executor(None, get_usdc_balance)
            log.info(
                f"SETTLE | LOSS | [{asset}] {side_picked} | "
                f"pnl=${pnl:+.4f} | balance=${balance:.2f} | "
                f"condition={condition_id[:16]}..."
            )
            await notify_trade_result("LOSS", side_picked, pnl, balance, condition_id, asset=asset)
            # Update peak bankroll tracking
            update_bankroll(balance)

            # Circuit breaker: track loss timestamps
            if recent_losses is not None:
                recent_losses.append(time.time())
                # Prune losses older than 1 hour
                cutoff = time.time() - 3600
                recent_losses[:] = [t for t in recent_losses if t > cutoff]
                if len(recent_losses) >= config.CONSECUTIVE_LOSS_BREAKER:
                    pause_until = time.time() + config.CIRCUIT_BREAKER_PAUSE_MIN * 60
                    if circuit_breaker_ref is not None:
                        circuit_breaker_ref[0] = pause_until
                    log.warning(
                        f"CIRCUIT_BREAKER | {len(recent_losses)} losses in 1hr, "
                        f"pausing {config.CIRCUIT_BREAKER_PAUSE_MIN}min"
                    )
                    await notify_circuit_breaker(
                        len(recent_losses), config.CIRCUIT_BREAKER_PAUSE_MIN
                    )

        else:
            log.warning(
                f"SETTLE | UNRESOLVED | {side_picked} | "
                f"condition={condition_id[:16]}... | "
                f"Run manually: python redeemer.py {condition_id}"
            )

    except Exception as e:
        log_error(f"SETTLE | Failed for {condition_id[:16]}...", e)


# ---------------------------------------------------------------------------
# Sniper task wrapper
# ---------------------------------------------------------------------------

async def run_sniper_task(
    market: dict[str, Any],
    position_size_usd: float | None = None,
) -> dict[str, Any] | None:
    """Wrapper that runs a sniper with timeout protection."""
    remaining = market.get("seconds_remaining", 0)
    # Give the sniper enough time to work plus a small buffer
    timeout = max(remaining + 5, 10)

    try:
        return await asyncio.wait_for(
            sniper.monitor_and_snipe(market, position_size_usd=position_size_usd),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        log.warning(f"Sniper task timed out for {market.get('question', '?')}")
        return None
    except Exception as e:
        log_error(f"Sniper task failed for {market.get('question', '?')}", e)
        return None


# ---------------------------------------------------------------------------
# Position sizing + safeguards
# ---------------------------------------------------------------------------

def _compute_position_for_market(
    market: dict[str, Any],
    balance: float,
    correlation_reduction: float = 0.0,
) -> tuple[float | None, SizeResult | None]:
    """Full-port: bet (balance - reserve) on every trade.

    Returns (position_usd, None) or (None, None) if balance too low.
    """
    asset = market["asset"]
    position = round(balance - config.RESERVE_USD, 2)

    if position < config.MIN_POSITION:
        log.warning(f"SIZER | [{asset}] balance ${balance:.2f} too low for full port")
        return None, None

    position = min(position, config.MAX_POSITION)
    log.info(
        f"SIZER | [{asset}] FULL PORT | balance=${balance:.2f} "
        f"reserve=${config.RESERVE_USD:.2f} → ${position:.2f}"
    )
    return position, None


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

async def main() -> None:
    """Main orchestrator loop."""
    config.print_config()
    log.info(
        f"DEGEN Sniper Bot [{config.BOT_ID}] starting... "
        f"Active hours: {config.ACTIVE_HOURS}"
    )

    if config.DRY_RUN:
        log.info("*** DRY RUN MODE — no real trades will execute ***")
    else:
        log.warning("*** LIVE MODE — real trades WILL execute ***")

    # Initialize position sizer state
    try:
        balance = await asyncio.get_event_loop().run_in_executor(None, get_usdc_balance)
        initialize_bankroll(balance)
        await notify_bot_started(balance)
    except Exception:
        balance = 0.0
        pass  # Don't let notification failure block startup

    # Track which markets we've already sniped this cycle
    sniped_conditions: set[str] = set()
    last_pnl_hour = -1

    # Multi-asset safeguards state
    recent_losses: list[float] = []
    # Mutable container so settlement tasks can update it
    circuit_breaker_until: list[float] = [0.0]

    while not _shutdown.is_set():
        try:
            # --- Hour schedule check ---
            current_hour = datetime.now(timezone.utc).hour
            if current_hour not in config.ACTIVE_HOURS:
                log.info(
                    f"SCHEDULE | Bot [{config.BOT_ID}] sleeping — "
                    f"hour {current_hour} is off-duty"
                )
                await asyncio.sleep(config.SCAN_INTERVAL_SEC)
                continue

            # --- Circuit breaker check ---
            if time.time() < circuit_breaker_until[0]:
                remaining_pause = circuit_breaker_until[0] - time.time()
                log.info(f"CIRCUIT_BREAKER | Paused, {remaining_pause:.0f}s remaining")
                await asyncio.sleep(min(remaining_pause, config.SCAN_INTERVAL_SEC))
                continue

            # --- Scan for markets ---
            markets = await scanner.find_active_markets()

            # Filter: only snipe markets within 2 minutes of settlement
            # and that we haven't already attempted
            actionable = [
                m for m in markets
                if m["seconds_remaining"] < 120
                and m["condition_id"] not in sniped_conditions
            ]

            if actionable:
                log.info(f"Found {len(actionable)} actionable market(s)")

                # --- Fetch balance once for all position sizing ---
                try:
                    balance = await asyncio.get_event_loop().run_in_executor(
                        None, get_usdc_balance
                    )
                except Exception:
                    balance = config.POSITION_SIZE_USD * 3  # Fallback

                # --- Full port: pick the BEST market (highest dominant ask) ---
                # Only fire ONE trade since we're betting the whole wallet
                best_market = max(actionable, key=lambda m: m.get("dominant_ask", 0))
                position, _ = _compute_position_for_market(best_market, balance)

                dispatch_plan: list[tuple[dict, float]] = []
                if position is not None:
                    dispatch_plan.append((best_market, position))
                    # Mark all others as sniped so we don't re-evaluate
                    for m in actionable:
                        sniped_conditions.add(m["condition_id"])

                # --- Dispatch sniper tasks ---
                tasks: list[asyncio.Task] = []
                task_markets: list[dict] = []

                for m, position in dispatch_plan:
                    task = asyncio.create_task(
                        run_sniper_task(m, position_size_usd=position)
                    )
                    tasks.append(task)
                    task_markets.append(m)
                    sniped_conditions.add(m["condition_id"])

                # Wait for all sniper tasks to complete
                if tasks:
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    for i, result in enumerate(results):
                        if isinstance(result, Exception):
                            log_error("Sniper task exception", result)
                        elif isinstance(result, dict):
                            action = result.get("action", "?")
                            side = result.get("side", "?")
                            price = result.get("price", 0)
                            asset = task_markets[i].get("asset", "?") if i < len(task_markets) else "?"
                            log.info(f"Snipe result: [{asset}] {action} {side} @ {price:.4f}")

                            # Spawn settlement check for live fills
                            if (not config.DRY_RUN
                                    and result.get("fill_status") == "FILLED"
                                    and i < len(task_markets)):
                                m = task_markets[i]
                                asyncio.create_task(check_settlement(
                                    condition_id=m.get("condition_id", ""),
                                    side_picked=side,
                                    entry_price=price,
                                    shares=result.get("shares", 0),
                                    total_cost=result.get("total_cost", 0),
                                    end_time=m.get("end_time", ""),
                                    asset=m.get("asset", ""),
                                    recent_losses=recent_losses,
                                    circuit_breaker_ref=circuit_breaker_until,
                                ))

            # --- Hourly P&L + tier summary ---
            now = datetime.now(timezone.utc)
            if now.hour != last_pnl_hour:
                pnl = get_daily_pnl()
                log.info(
                    f"Daily P&L | trades={pnl['trades']} | "
                    f"cost=${pnl['cost']:.2f} | profit=${pnl['profit']:.4f}"
                )
                tier_summary = get_daily_tier_summary()
                log.info(
                    f"Tier Summary | ticks={tier_summary['total_ticks']} | "
                    f"fires={tier_summary['total_fires']} | "
                    f"markets={tier_summary['markets_evaluated']} | "
                    f"T1={tier_summary['T1']['fires']}/{tier_summary['T1']['ticks']} "
                    f"T2={tier_summary['T2']['fires']}/{tier_summary['T2']['ticks']} "
                    f"T3={tier_summary['T3']['fires']}/{tier_summary['T3']['ticks']}"
                )
                # Send daily summary via Telegram (once per day at midnight UTC)
                if now.hour == 0:
                    try:
                        balance = await asyncio.get_event_loop().run_in_executor(
                            None, get_usdc_balance
                        )
                        # Calculate actual wins/losses from trade history
                        trades_today = load_trade_history()
                        today_str = now.strftime("%Y-%m-%d")
                        todays = [t for t in trades_today if t.timestamp.startswith(today_str)]
                        wins = sum(1 for t in todays if t.result == "WIN")
                        losses = sum(1 for t in todays if t.result == "LOSS")
                        net = sum(t.pnl for t in todays)

                        # Per-asset breakdown
                        per_asset: dict[str, dict] = {}
                        for t in todays:
                            if t.asset not in per_asset:
                                per_asset[t.asset] = {"trades": 0, "pnl": 0.0}
                            per_asset[t.asset]["trades"] += 1
                            per_asset[t.asset]["pnl"] += t.pnl

                        await notify_daily_summary(
                            trades=len(todays),
                            wins=wins,
                            losses=losses,
                            net_pnl=net,
                            balance=balance,
                            tier_summary=tier_summary,
                            per_asset=per_asset if per_asset else None,
                        )
                    except Exception:
                        pass
                last_pnl_hour = now.hour

            # --- Clean stale entries from sniped set ---
            # Reset every 15 minutes to allow re-scanning new windows
            if now.minute % 15 == 0 and now.second < config.SCAN_INTERVAL_SEC:
                sniped_conditions.clear()

            # --- Wait before next scan ---
            try:
                await asyncio.wait_for(
                    _shutdown.wait(),
                    timeout=config.SCAN_INTERVAL_SEC,
                )
                # If we get here, shutdown was requested
                break
            except asyncio.TimeoutError:
                # Normal — scan interval elapsed, continue loop
                pass

        except Exception as e:
            log_error("Orchestrator loop error", e)
            await notify_error(f"Orchestrator loop: {e}")
            # Brief pause before retrying
            await asyncio.sleep(5)

    log.info("Shutdown complete. Final P&L:")
    pnl = get_daily_pnl()
    log.info(
        f"  Date: {pnl['date']} | Trades: {pnl['trades']} | "
        f"Cost: ${pnl['cost']:.2f} | Profit: ${pnl['profit']:.4f}"
    )


if __name__ == "__main__":
    # Register signal handlers
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Interrupted — exiting.")
        sys.exit(0)
