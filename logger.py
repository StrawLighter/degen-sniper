"""Append-only JSON trade log, tick log, and error logging.

Trade log: logs/trades.json     — one JSON line per trade/skip
Tick log:  logs/ticks.json      — one JSON line per evaluation tick (T-3 to T-0)
Tcross log: logs/tcross.json    — one JSON line per market with first cross times
Live trades: logs/live_trades.csv — CSV of actual live trades with real money
Error log: logs/errors.log      — standard error logging

Also provides daily P&L and daily tier summary aggregation.
"""

import csv
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config

# --- File-based error logger ---
_error_logger = logging.getLogger("polysniper.errors")
_error_logger.setLevel(logging.ERROR)
_file_handler = logging.FileHandler(config.ERROR_LOG)
_file_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
)
_error_logger.addHandler(_file_handler)

# --- Console logger ---
log = logging.getLogger("polysniper")
log.setLevel(logging.INFO)
_console = logging.StreamHandler()
_console.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
)
log.addHandler(_console)


def log_trade(
    market: str,
    action: str,
    side: str,
    price: float,
    shares: float,
    total_cost: float,
    expected_profit: float,
    fill_status: str,
    error: str | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    """Append a trade entry to logs/trades.json and return the entry."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "market": market,
        "action": action,
        "side": side,
        "price": price,
        "shares": shares,
        "total_cost": total_cost,
        "expected_profit": expected_profit,
        "fill_status": fill_status,
        "tier": tier,
        "error": error,
    }

    trades_path: Path = config.TRADES_LOG
    with open(trades_path, "a") as f:
        f.write(json.dumps(entry) + "\n")

    log.info(
        f"TRADE | {action} | {tier or '?'} | {side} @ {price:.4f} | "
        f"shares={shares:.2f} | cost=${total_cost:.2f} | "
        f"profit=${expected_profit:.4f} | {fill_status}"
    )
    return entry


def log_tick(
    market: str,
    seconds_remaining: float,
    tier_evaluated: str,
    winning_side: str,
    winning_bid: float,
    best_ask: float,
    ask_size: float,
    spread: float,
    edge: float,
    skip_reason: str,
    fired: bool,
) -> dict[str, Any]:
    """Append a tick-level evaluation entry to logs/ticks.json.

    Called for EVERY evaluation during the T-3 to T-0 trigger window.
    This is the primary data source for post-session analysis.
    """
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "market": market,
        "seconds_remaining": round(seconds_remaining, 3),
        "tier_evaluated": tier_evaluated,
        "winning_side": winning_side,
        "winning_bid": round(winning_bid, 5),
        "best_ask": round(best_ask, 5),
        "ask_size": round(ask_size, 4),
        "spread": round(spread, 5),
        "edge": round(edge, 5),
        "skip_reason": skip_reason,
        "fired": fired,
    }

    ticks_path: Path = config.TICKS_LOG
    with open(ticks_path, "a") as f:
        f.write(json.dumps(entry) + "\n")

    # Console log for visibility (condensed)
    status = "FIRE" if fired else ("SKIP" if skip_reason else "EVAL")
    reason_str = f" | {skip_reason}" if skip_reason else ""
    log.info(
        f"TICK | {tier_evaluated} | T-{seconds_remaining:.2f}s | "
        f"{winning_side} bid={winning_bid:.4f} ask={best_ask:.4f} "
        f"spread={spread:.4f} edge={edge:.4f} | {status}{reason_str}"
    )
    return entry


def log_error(msg: str, exc: Exception | None = None) -> None:
    """Log an error to both console and errors.log file."""
    full_msg = f"{msg}: {exc}" if exc else msg
    _error_logger.error(full_msg)
    log.error(full_msg)


def log_tcross(
    market: str,
    condition_id: str,
    status: str,
    tcross_097_seconds_before_settle: float | None,
    tcross_098_seconds_before_settle: float | None,
    tcross_099_seconds_before_settle: float | None,
    raw_ws_messages: int | None = None,
    evaluated_ticks: int | None = None,
    logged_ticks: int | None = None,
    dedup_skipped_ticks: int | None = None,
) -> dict[str, Any]:
    """Append per-market tcross instrumentation to logs/tcross.json."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "market": market,
        "condition_id": condition_id,
        "status": status,
        "tcross_097_seconds_before_settle": (
            round(tcross_097_seconds_before_settle, 3)
            if tcross_097_seconds_before_settle is not None
            else None
        ),
        "tcross_098_seconds_before_settle": (
            round(tcross_098_seconds_before_settle, 3)
            if tcross_098_seconds_before_settle is not None
            else None
        ),
        "tcross_099_seconds_before_settle": (
            round(tcross_099_seconds_before_settle, 3)
            if tcross_099_seconds_before_settle is not None
            else None
        ),
        "raw_ws_messages": raw_ws_messages,
        "evaluated_ticks": evaluated_ticks,
        "logged_ticks": logged_ticks,
        "dedup_skipped_ticks": dedup_skipped_ticks,
    }

    tcross_path: Path = config.TCROSS_LOG
    with open(tcross_path, "a") as f:
        f.write(json.dumps(entry) + "\n")

    log.info(
        "TCROSS | "
        f"{status} | 0.97={entry['tcross_097_seconds_before_settle']}s "
        f"0.98={entry['tcross_098_seconds_before_settle']}s "
        f"0.99={entry['tcross_099_seconds_before_settle']}s | {market}"
    )
    return entry


# ---------------------------------------------------------------------------
# Live trade CSV — real money performance record
# ---------------------------------------------------------------------------

LIVE_TRADES_COLUMNS = [
    "timestamp",
    "market",
    "asset",
    "condition_id",
    "tier",
    "side",
    "entry_price",
    "shares",
    "total_cost",
    "position_size",
    "ask_trend",
    "fill_status",
    "result",
    "pnl",
    "running_balance",
]


def _ensure_live_csv_header() -> None:
    """Write CSV header if file doesn't exist, is empty, or has old format.

    If the existing CSV has the old header (missing 'asset' column),
    rename it to live_trades_v1.csv and start fresh.
    """
    csv_path: Path = config.LIVE_TRADES_CSV
    if csv_path.exists() and csv_path.stat().st_size > 0:
        # Check if header has the new columns
        with open(csv_path, "r") as f:
            header_line = f.readline().strip()
        if "asset" not in header_line:
            # Old format — migrate by renaming
            backup = csv_path.parent / "live_trades_v1.csv"
            log.info(f"LOGGER | Migrating old CSV to {backup.name} (adding asset column)")
            csv_path.rename(backup)
        else:
            return  # Header is current
    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(LIVE_TRADES_COLUMNS)


def _get_running_balance() -> float:
    """Read the last running_balance from live_trades.csv."""
    csv_path: Path = config.LIVE_TRADES_CSV
    if not csv_path.exists():
        return 0.0
    last_balance = 0.0
    with open(csv_path, "r") as f:
        reader = csv.DictReader(f)
        for row in reader:
            bal = row.get("running_balance", "")
            if bal:
                try:
                    last_balance = float(bal)
                except ValueError:
                    pass
    return last_balance


def log_live_trade(
    market: str,
    condition_id: str,
    tier: str,
    side: str,
    entry_price: float,
    shares: float,
    total_cost: float,
    ask_trend: str,
    fill_status: str,
    asset: str = "",
    position_size: float = 0.0,
) -> dict[str, Any]:
    """Log a live trade to logs/live_trades.csv.

    Called at fire time. Result and PnL are set to PENDING —
    call settle_live_trade() after settlement to fill them in.
    """
    _ensure_live_csv_header()

    running_balance = _get_running_balance()

    row = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "market": market,
        "asset": asset,
        "condition_id": condition_id,
        "tier": tier,
        "side": side,
        "entry_price": round(entry_price, 5),
        "shares": round(shares, 4),
        "total_cost": round(total_cost, 4),
        "position_size": round(position_size, 2),
        "ask_trend": ask_trend,
        "fill_status": fill_status,
        "result": "PENDING",
        "pnl": "",
        "running_balance": round(running_balance, 4),
    }

    csv_path: Path = config.LIVE_TRADES_CSV
    with open(csv_path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LIVE_TRADES_COLUMNS)
        writer.writerow(row)

    log.info(
        f"LIVE_TRADE | [{asset}] {tier} | {side} @ {entry_price:.4f} | "
        f"size=${position_size:.2f} | shares={shares:.2f} | cost=${total_cost:.2f} | "
        f"{fill_status} | {ask_trend} | {market}"
    )
    return row


def settle_live_trade(
    condition_id: str,
    result: str,
    pnl: float,
) -> None:
    """Update a PENDING live trade with its settlement result.

    Reads the CSV, finds the matching PENDING row by condition_id,
    updates result/pnl/running_balance, rewrites the file.
    """
    csv_path: Path = config.LIVE_TRADES_CSV
    if not csv_path.exists():
        return

    rows: list[dict[str, str]] = []
    with open(csv_path, "r") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    updated = False
    running_balance = 0.0

    for row in rows:
        bal = row.get("running_balance", "0")
        try:
            running_balance = float(bal) if bal else 0.0
        except ValueError:
            pass

        if (row.get("condition_id") == condition_id
                and row.get("result") == "PENDING"
                and not updated):
            row["result"] = result
            row["pnl"] = str(round(pnl, 4))
            running_balance += pnl
            row["running_balance"] = str(round(running_balance, 4))
            updated = True
            log.info(
                f"SETTLE | {result} | pnl=${pnl:+.4f} | "
                f"balance=${running_balance:.4f} | {row.get('market', '?')}"
            )
        elif updated:
            # Recalculate running balance for subsequent rows
            try:
                row_pnl = float(row.get("pnl", "0") or "0")
            except ValueError:
                row_pnl = 0.0
            running_balance += row_pnl
            row["running_balance"] = str(round(running_balance, 4))

    if updated:
        with open(csv_path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=LIVE_TRADES_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)


def get_daily_pnl() -> dict[str, float]:
    """Calculate today's P&L from the trade log."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    total_cost = 0.0
    total_profit = 0.0
    trade_count = 0

    trades_path: Path = config.TRADES_LOG
    if not trades_path.exists():
        return {"date": today, "cost": 0.0, "profit": 0.0, "net": 0.0, "trades": 0}

    with open(trades_path, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not entry.get("timestamp", "").startswith(today):
                continue
            if entry.get("fill_status") in ("FILLED", "DRY_RUN"):
                total_cost += entry.get("total_cost", 0.0)
                total_profit += entry.get("expected_profit", 0.0)
                trade_count += 1

    return {
        "date": today,
        "cost": round(total_cost, 4),
        "profit": round(total_profit, 4),
        "net": round(total_profit, 4),
        "trades": trade_count,
    }


def get_daily_tier_summary() -> dict[str, Any]:
    """Aggregate today's tick data into a per-tier summary.

    Returns a dict with per-tier stats:
        {
            "date": "2026-02-13",
            "T1": {"ticks": N, "fires": N, "skips": {"reason": count, ...}},
            "T2": {"ticks": N, "fires": N, "skips": {"reason": count, ...}},
            "T3": {"ticks": N, "fires": N, "skips": {"reason": count, ...}},
            "total_ticks": N,
            "total_fires": N,
            "markets_evaluated": N,
        }
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    tiers: dict[str, dict[str, Any]] = {
        "T1": {"ticks": 0, "fires": 0, "skips": {}},
        "T2": {"ticks": 0, "fires": 0, "skips": {}},
        "T3": {"ticks": 0, "fires": 0, "skips": {}},
    }
    total_ticks = 0
    total_fires = 0
    markets_seen: set[str] = set()

    ticks_path: Path = config.TICKS_LOG
    if not ticks_path.exists():
        return {
            "date": today,
            **tiers,
            "total_ticks": 0,
            "total_fires": 0,
            "markets_evaluated": 0,
        }

    with open(ticks_path, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not entry.get("timestamp", "").startswith(today):
                continue

            total_ticks += 1
            tier_name = entry.get("tier_evaluated", "none")
            market = entry.get("market", "")
            if market:
                markets_seen.add(market)

            if tier_name in tiers:
                tiers[tier_name]["ticks"] += 1
                if entry.get("fired"):
                    tiers[tier_name]["fires"] += 1
                    total_fires += 1
                elif entry.get("skip_reason"):
                    reason = entry["skip_reason"]
                    # Normalize long reasons to short keys
                    reason_key = reason.split(" (")[0] if " (" in reason else reason
                    tiers[tier_name]["skips"][reason_key] = (
                        tiers[tier_name]["skips"].get(reason_key, 0) + 1
                    )

    return {
        "date": today,
        **tiers,
        "total_ticks": total_ticks,
        "total_fires": total_fires,
        "markets_evaluated": len(markets_seen),
    }


if __name__ == "__main__":
    # Test: write a sample dry-run entry
    log_trade(
        market="BTC Up or Down 10:00-10:05 ET (TEST)",
        action="DRY_RUN",
        side="Up",
        price=0.97,
        shares=1.03,
        total_cost=1.00,
        expected_profit=0.03,
        fill_status="DRY_RUN",
        tier="T1",
    )
    log_tick(
        market="BTC Up or Down 10:00-10:05 ET (TEST)",
        seconds_remaining=2.5,
        tier_evaluated="T1",
        winning_side="Up",
        winning_bid=0.96,
        best_ask=0.97,
        ask_size=10.0,
        spread=0.01,
        edge=0.03,
        skip_reason="",
        fired=False,
    )
    print(f"Daily P&L: {get_daily_pnl()}")
    print(f"Tier Summary: {json.dumps(get_daily_tier_summary(), indent=2)}")
