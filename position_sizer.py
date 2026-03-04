"""Strategy C: Aggressive Compound with Anti-Martingale position sizing.

Three gears:
    Gear 1 — Base Position: Half-Kelly calculated from rolling win rate
    Gear 2 — Streak Multiplier: Increase size during winning streaks
    Gear 3 — Drawdown Brake: Cut size on drawdowns, halt at 50%

Pure-function module — reads from live_trades.csv and sizer_state.json.
No imports from sniper, orchestrator, or scanner.
"""

import csv
import json
import os
import tempfile
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from logger import log


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class TradeRecord:
    """Minimal trade record for position sizing calculations."""
    timestamp: str
    asset: str          # "BTC" or "ETH"
    side: str           # "Up" or "Down"
    entry_price: float
    total_cost: float
    result: str         # "WIN" or "LOSS"
    pnl: float


@dataclass
class SizerState:
    """Persistent state that survives restarts."""
    peak_bankroll: float = 0.0
    bankroll_history: list[float] | None = None
    last_updated: str = ""

    def __post_init__(self) -> None:
        if self.bankroll_history is None:
            self.bankroll_history = []


@dataclass
class SizeResult:
    """Output of the position sizer — all diagnostics for logging."""
    position_usd: float
    kelly_raw: float
    kelly_fraction_used: float
    win_rate: float
    payoff_ratio: float
    streak_count: int
    streak_multiplier: float
    drawdown_pct: float
    drawdown_gear: str    # "normal", "quarter_kelly", "minimum", "STOPPED"
    bankroll: float
    mode: str             # "fixed" (not enough samples) or "kelly"
    tier_floor: float = 0.0  # Strategy A bankroll-tier minimum


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

STATE_FILE: Path = config.LOG_DIR / "sizer_state.json"


def load_sizer_state() -> SizerState:
    """Load persistent state from logs/sizer_state.json.

    If file doesn't exist or is corrupted, returns default state.
    """
    if not STATE_FILE.exists():
        return SizerState()
    try:
        data = json.loads(STATE_FILE.read_text())
        return SizerState(
            peak_bankroll=float(data.get("peak_bankroll", 0.0)),
            bankroll_history=[float(b) for b in data.get("bankroll_history", [])],
            last_updated=data.get("last_updated", ""),
        )
    except (json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
        log.warning(f"SIZER | Corrupted state file, resetting: {e}")
        return SizerState()


def save_sizer_state(state: SizerState) -> None:
    """Save sizer state atomically (write temp → rename)."""
    data = {
        "peak_bankroll": state.peak_bankroll,
        "bankroll_history": state.bankroll_history[-100:],  # Keep last 100
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }
    # Atomic write: temp file in same directory, then rename
    fd, tmp_path = tempfile.mkstemp(
        dir=str(STATE_FILE.parent), suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, str(STATE_FILE))
    except Exception:
        # Clean up temp file on failure
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Trade history
# ---------------------------------------------------------------------------

def _extract_asset_from_market(market_name: str) -> str:
    """Extract asset identifier from market question string.

    'Bitcoin Up or Down - ...'   -> 'BTC'
    'Ethereum Up or Down - ...'  -> 'ETH'
    Fallback: 'UNKNOWN'
    """
    lower = market_name.lower()
    if "bitcoin" in lower or "btc" in lower:
        return "BTC"
    if "ethereum" in lower or "eth" in lower:
        return "ETH"
    if "solana" in lower or "sol" in lower:
        return "SOL"
    return "UNKNOWN"


def load_trade_history(
    csv_path: Path | None = None,
    asset_filter: str | None = None,
) -> list[TradeRecord]:
    """Read settled trades from live_trades.csv.

    Only returns WIN/LOSS rows (skips PENDING).
    Extracts asset from the 'asset' column if present, else from market name.
    """
    path = csv_path or config.LIVE_TRADES_CSV
    if not path.exists():
        return []

    trades: list[TradeRecord] = []
    with open(path, "r") as f:
        reader = csv.DictReader(f)
        for row in reader:
            result = row.get("result", "").strip()
            if result not in ("WIN", "LOSS"):
                continue

            # Extract asset
            asset = row.get("asset", "").strip()
            if not asset:
                asset = _extract_asset_from_market(row.get("market", ""))

            if asset_filter and asset != asset_filter:
                continue

            # Parse PnL
            pnl_str = row.get("pnl", "0")
            try:
                pnl = float(pnl_str) if pnl_str else 0.0
            except ValueError:
                pnl = 0.0

            # Parse entry_price and total_cost
            try:
                entry_price = float(row.get("entry_price", 0))
            except ValueError:
                entry_price = 0.0
            try:
                total_cost = float(row.get("total_cost", 0))
            except ValueError:
                total_cost = 0.0

            trades.append(TradeRecord(
                timestamp=row.get("timestamp", ""),
                asset=asset,
                side=row.get("side", ""),
                entry_price=entry_price,
                total_cost=total_cost,
                result=result,
                pnl=pnl,
            ))

    return trades


# ---------------------------------------------------------------------------
# Bankroll tier floor (Strategy A hybrid)
# ---------------------------------------------------------------------------

def _bankroll_tier_floor(bankroll: float) -> float:
    """Get minimum position size from bankroll tier.

    Tiers are defined in config.BANKROLL_TIERS (descending order).
    Returns the floor for the highest matching tier, or MIN_POSITION.
    """
    for threshold, floor in config.BANKROLL_TIERS:
        if bankroll >= threshold:
            return floor
    return config.MIN_POSITION


# ---------------------------------------------------------------------------
# Kelly criterion
# ---------------------------------------------------------------------------

def _calculate_kelly(win_rate: float, payoff_ratio: float) -> float:
    """Raw Kelly criterion: f* = (p * b - q) / b

    Where p = win_rate, q = 1-p, b = payoff_ratio.
    Returns max(0.0, kelly) — never negative.

    At win_rate=1.0, kelly=1.0 (mathematically valid: bet 100%).
    Hard caps (MAX_RISK_PCT, MAX_POSITION) prevent over-exposure.
    """
    if payoff_ratio <= 0 or win_rate <= 0 or win_rate > 1.0:
        return 0.0

    q = 1.0 - win_rate
    kelly = (win_rate * payoff_ratio - q) / payoff_ratio
    return max(0.0, kelly)


# ---------------------------------------------------------------------------
# Streak counting
# ---------------------------------------------------------------------------

def _count_consecutive_wins(trades: list[TradeRecord]) -> int:
    """Count consecutive wins from the END of the trade list.

    Iterates backward. First LOSS breaks the streak.
    Returns 0 if last trade was a loss or list is empty.
    """
    streak = 0
    for trade in reversed(trades):
        if trade.result == "WIN":
            streak += 1
        else:
            break
    return streak


def _streak_multiplier(consecutive_wins: int) -> float:
    """Anti-Martingale streak multiplier.

    0-2 wins:  1.0x (no boost)
    3-4 wins:  1.5x
    5-7 wins:  2.0x
    8+ wins:   3.0x (capped)
    """
    if consecutive_wins >= 8:
        return 3.0
    if consecutive_wins >= 5:
        return 2.0
    if consecutive_wins >= 3:
        return 1.5
    return 1.0


# ---------------------------------------------------------------------------
# Drawdown brake
# ---------------------------------------------------------------------------

def _drawdown_brake(
    bankroll: float, peak_bankroll: float
) -> tuple[float, str]:
    """Calculate drawdown multiplier and gear name.

    Returns (multiplier, gear_name):
    - drawdown < 20%:  (1.0, "normal")
    - 20% <= dd < 35%: (0.5, "quarter_kelly")  — half of half-kelly = quarter
    - 35% <= dd < 50%: (0.0, "minimum") — forces MIN_POSITION
    - dd >= 50%:       (0.0, "STOPPED") — trading halted
    """
    if peak_bankroll <= 0:
        return 1.0, "normal"

    drawdown = (peak_bankroll - bankroll) / peak_bankroll
    drawdown = max(0.0, drawdown)  # No negative drawdown

    if drawdown >= config.DRAWDOWN_STOP:
        return 0.0, "STOPPED"
    if drawdown >= config.DRAWDOWN_MINIMUM:
        return 0.0, "minimum"
    if drawdown >= config.DRAWDOWN_QUARTER:
        return 0.5, "quarter_kelly"
    return 1.0, "normal"


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def get_position_size(
    bankroll: float,
    trade_history: list[TradeRecord] | None = None,
) -> SizeResult:
    """Compute position size for next trade using Strategy C.

    Algorithm:
    1. Load trade history if not provided
    2. Take last ROLLING_WINDOW trades
    3. If fewer than MIN_SAMPLE → return MIN_POSITION in "fixed" mode
    4. Calculate win_rate and payoff_ratio
    5. Half-Kelly base position
    6. Apply streak multiplier
    7. Apply drawdown brake
    8. Apply hard caps
    9. Return SizeResult with all diagnostics
    """
    # 1. Load history
    if trade_history is None:
        trade_history = load_trade_history()

    # 2. Rolling window
    recent = trade_history[-config.ROLLING_WINDOW:]

    # Default result for "not enough data"
    state = load_sizer_state()
    dd_pct = 0.0
    if state.peak_bankroll > 0:
        dd_pct = max(0.0, (state.peak_bankroll - bankroll) / state.peak_bankroll)

    # Compute tier floor upfront (used in fixed mode and kelly mode)
    tier_floor = _bankroll_tier_floor(bankroll)

    # 3. Not enough samples → fixed mode (use tier floor)
    if len(recent) < config.MIN_SAMPLE:
        fixed_pos = max(tier_floor, config.MIN_POSITION)
        fixed_pos = min(fixed_pos, bankroll * config.MAX_RISK_PCT)
        return SizeResult(
            position_usd=round(fixed_pos, 2),
            kelly_raw=0.0,
            kelly_fraction_used=config.KELLY_FRACTION,
            win_rate=0.0,
            payoff_ratio=0.0,
            streak_count=_count_consecutive_wins(trade_history),
            streak_multiplier=1.0,
            drawdown_pct=dd_pct,
            drawdown_gear="normal",
            bankroll=bankroll,
            mode="fixed",
            tier_floor=tier_floor,
        )

    # 4. Win rate and payoff ratio
    wins = [t for t in recent if t.result == "WIN"]
    losses = [t for t in recent if t.result == "LOSS"]
    win_rate = len(wins) / len(recent)

    # Payoff ratio = avg win / avg |loss|
    if wins:
        avg_win = sum(t.pnl for t in wins) / len(wins)
    else:
        avg_win = 0.0

    if losses:
        avg_loss = sum(abs(t.pnl) for t in losses) / len(losses)
    else:
        # No losses in window → conservative default
        avg_loss = 0.0

    if avg_loss > 0:
        payoff_ratio = avg_win / avg_loss
    else:
        # No losses → use conservative payoff ratio
        payoff_ratio = 2.0

    # 5. Kelly calculation
    kelly_raw = _calculate_kelly(win_rate, payoff_ratio)
    position = bankroll * kelly_raw * config.KELLY_FRACTION

    # 6. Streak multiplier
    streak_count = _count_consecutive_wins(trade_history)  # Full history, not just window
    streak_mult = _streak_multiplier(streak_count)
    position *= streak_mult

    # 7. Drawdown brake
    dd_mult, dd_gear = _drawdown_brake(bankroll, state.peak_bankroll)

    if dd_gear == "STOPPED":
        # Trading should halt — return MIN_POSITION with STOPPED flag
        return SizeResult(
            position_usd=config.MIN_POSITION,
            kelly_raw=kelly_raw,
            kelly_fraction_used=config.KELLY_FRACTION,
            win_rate=win_rate,
            payoff_ratio=payoff_ratio,
            streak_count=streak_count,
            streak_multiplier=streak_mult,
            drawdown_pct=dd_pct,
            drawdown_gear="STOPPED",
            bankroll=bankroll,
            mode="kelly",
            tier_floor=tier_floor,
        )
    elif dd_gear == "minimum":
        position = config.MIN_POSITION
    else:
        position *= dd_mult

    # 8. Hard caps — tier floor is the new minimum (Kelly can only go above)
    effective_floor = max(tier_floor, config.MIN_POSITION)
    position = max(position, effective_floor)                  # Tier floor
    position = min(position, bankroll * config.MAX_RISK_PCT)   # % of bankroll cap
    position = min(position, config.MAX_POSITION)              # Absolute cap
    position = round(position, 2)

    return SizeResult(
        position_usd=position,
        kelly_raw=kelly_raw,
        kelly_fraction_used=config.KELLY_FRACTION,
        win_rate=win_rate,
        payoff_ratio=payoff_ratio,
        streak_count=streak_count,
        streak_multiplier=streak_mult,
        drawdown_pct=dd_pct,
        drawdown_gear=dd_gear,
        bankroll=bankroll,
        mode="kelly",
        tier_floor=tier_floor,
    )


# ---------------------------------------------------------------------------
# Bankroll tracking
# ---------------------------------------------------------------------------

def update_bankroll(new_balance: float) -> None:
    """Update peak bankroll tracking after a trade settles.

    Called by orchestrator after each settlement.
    """
    state = load_sizer_state()

    if new_balance > state.peak_bankroll:
        state.peak_bankroll = new_balance

    if state.bankroll_history is None:
        state.bankroll_history = []
    state.bankroll_history.append(round(new_balance, 2))

    save_sizer_state(state)
    log.info(
        f"SIZER | Bankroll updated: ${new_balance:.2f} | "
        f"Peak: ${state.peak_bankroll:.2f} | "
        f"History: {len(state.bankroll_history)} snapshots"
    )


def should_stop_trading(bankroll: float) -> tuple[bool, str]:
    """Check if 50% drawdown halt is triggered.

    Returns (should_stop, reason_message).
    Called by orchestrator before dispatching any sniper task.
    """
    state = load_sizer_state()
    if state.peak_bankroll <= 0:
        return False, ""

    drawdown = (state.peak_bankroll - bankroll) / state.peak_bankroll
    if drawdown >= config.DRAWDOWN_STOP:
        return True, (
            f"Drawdown {drawdown:.1%} exceeds {config.DRAWDOWN_STOP:.0%} limit | "
            f"Bankroll: ${bankroll:.2f} | Peak: ${state.peak_bankroll:.2f}"
        )
    return False, ""


def initialize_bankroll(balance: float) -> None:
    """Initialize sizer state on first run or after reset.

    Sets peak_bankroll to current balance if not already set.
    """
    state = load_sizer_state()
    if state.peak_bankroll <= 0:
        state.peak_bankroll = balance
        state.bankroll_history = [round(balance, 2)]
        save_sizer_state(state)
        log.info(f"SIZER | Initialized peak bankroll: ${balance:.2f}")


# ---------------------------------------------------------------------------
# CLI for testing
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Position Sizer — Strategy C")
    parser.add_argument("--bankroll", type=float, default=0,
                        help="Override bankroll (default: read on-chain)")
    parser.add_argument("--show-history", action="store_true",
                        help="Show trade history summary")
    parser.add_argument("--show-state", action="store_true",
                        help="Show sizer state")
    args = parser.parse_args()

    if args.show_state:
        state = load_sizer_state()
        print(f"Peak Bankroll: ${state.peak_bankroll:.2f}")
        print(f"History: {len(state.bankroll_history or [])} snapshots")
        print(f"Last Updated: {state.last_updated}")

    trades = load_trade_history()
    print(f"\n=== Trade History ===")
    print(f"Total settled trades: {len(trades)}")
    wins = [t for t in trades if t.result == "WIN"]
    losses = [t for t in trades if t.result == "LOSS"]
    print(f"Wins: {len(wins)} | Losses: {len(losses)}")
    if trades:
        win_rate = len(wins) / len(trades) * 100
        print(f"Win Rate: {win_rate:.1f}%")
    streak = _count_consecutive_wins(trades)
    print(f"Current Win Streak: {streak}")

    if args.show_history:
        for t in trades:
            print(f"  {t.timestamp[:19]} | {t.asset} | {t.side} | "
                  f"{t.result} | pnl=${t.pnl:+.4f}")

    bankroll = args.bankroll
    if bankroll <= 0:
        try:
            from redeemer import get_usdc_balance
            bankroll = get_usdc_balance()
        except Exception:
            bankroll = 100.0
            print(f"(Using default bankroll: ${bankroll})")

    print(f"\n=== Position Sizing (bankroll=${bankroll:.2f}) ===")
    result = get_position_size(bankroll=bankroll, trade_history=trades)
    print(f"Mode: {result.mode}")
    print(f"Position: ${result.position_usd:.2f}")
    print(f"Kelly Raw: {result.kelly_raw:.4f}")
    print(f"Kelly Fraction: {result.kelly_fraction_used}")
    print(f"Win Rate: {result.win_rate:.2%}")
    print(f"Payoff Ratio: {result.payoff_ratio:.4f}")
    print(f"Streak: {result.streak_count} wins → {result.streak_multiplier:.1f}x")
    print(f"Drawdown: {result.drawdown_pct:.1%} → {result.drawdown_gear}")
