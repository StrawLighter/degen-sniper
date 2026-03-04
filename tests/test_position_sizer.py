"""Tests for position_sizer.py — Strategy C position sizing."""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).parent.parent))

from position_sizer import (
    TradeRecord,
    SizerState,
    _calculate_kelly,
    _count_consecutive_wins,
    _streak_multiplier,
    _drawdown_brake,
    _bankroll_tier_floor,
    get_position_size,
    load_trade_history,
    load_sizer_state,
    save_sizer_state,
    should_stop_trading,
    update_bankroll,
    _extract_asset_from_market,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_trade(result: str = "WIN", pnl: float = 1.0, asset: str = "BTC") -> TradeRecord:
    """Create a test trade record."""
    return TradeRecord(
        timestamp="2026-03-01T12:00:00+00:00",
        asset=asset,
        side="Up",
        entry_price=0.95,
        total_cost=30.0,
        result=result,
        pnl=pnl,
    )


def _make_history(
    wins: int = 20, losses: int = 0,
    win_pnl: float = 1.0, loss_pnl: float = -30.0,
) -> list[TradeRecord]:
    """Create a trade history with specified win/loss counts."""
    trades = []
    # Interleave losses then wins so streak is at the end
    for _ in range(losses):
        trades.append(_make_trade("LOSS", loss_pnl))
    for _ in range(wins):
        trades.append(_make_trade("WIN", win_pnl))
    return trades


# ---------------------------------------------------------------------------
# Kelly calculation
# ---------------------------------------------------------------------------

class TestKelly:
    def test_positive_edge(self):
        """Win rate 60%, payoff 1.0 → kelly = 0.20"""
        assert abs(_calculate_kelly(0.60, 1.0) - 0.20) < 1e-9

    def test_high_edge(self):
        """Win rate 88%, payoff 1.0 → kelly = 0.76"""
        assert abs(_calculate_kelly(0.88, 1.0) - 0.76) < 1e-9

    def test_no_edge(self):
        """Win rate 50%, payoff 1.0 → kelly = 0.0"""
        assert _calculate_kelly(0.50, 1.0) == 0.0

    def test_negative_edge(self):
        """Win rate 40%, payoff 1.0 → kelly clamped to 0.0"""
        assert _calculate_kelly(0.40, 1.0) == 0.0

    def test_zero_payoff_ratio(self):
        """Payoff ratio 0 → kelly = 0.0 (no division by zero)"""
        assert _calculate_kelly(0.80, 0.0) == 0.0

    def test_zero_win_rate(self):
        """Win rate 0 → kelly = 0.0"""
        assert _calculate_kelly(0.0, 1.0) == 0.0

    def test_perfect_win_rate(self):
        """Win rate 1.0 → kelly = 1.0 (mathematically valid, caps limit exposure)"""
        assert _calculate_kelly(1.0, 1.0) == 1.0
        assert _calculate_kelly(1.0, 2.0) == 1.0  # Any positive payoff → 1.0

    def test_high_payoff(self):
        """Win rate 50%, payoff 3.0 → kelly = (0.5*3 - 0.5)/3 = 0.333..."""
        expected = (0.5 * 3 - 0.5) / 3
        assert abs(_calculate_kelly(0.50, 3.0) - expected) < 1e-9


# ---------------------------------------------------------------------------
# Streak counting
# ---------------------------------------------------------------------------

class TestStreakCounting:
    def test_empty_list(self):
        assert _count_consecutive_wins([]) == 0

    def test_all_wins(self):
        trades = [_make_trade("WIN") for _ in range(5)]
        assert _count_consecutive_wins(trades) == 5

    def test_loss_resets(self):
        """W W L W W → streak = 2"""
        trades = [
            _make_trade("WIN"), _make_trade("WIN"),
            _make_trade("LOSS"),
            _make_trade("WIN"), _make_trade("WIN"),
        ]
        assert _count_consecutive_wins(trades) == 2

    def test_ends_with_loss(self):
        """W W W L → streak = 0"""
        trades = [
            _make_trade("WIN"), _make_trade("WIN"), _make_trade("WIN"),
            _make_trade("LOSS"),
        ]
        assert _count_consecutive_wins(trades) == 0

    def test_single_win(self):
        assert _count_consecutive_wins([_make_trade("WIN")]) == 1

    def test_single_loss(self):
        assert _count_consecutive_wins([_make_trade("LOSS")]) == 0


# ---------------------------------------------------------------------------
# Streak multiplier
# ---------------------------------------------------------------------------

class TestStreakMultiplier:
    def test_0_wins(self):
        assert _streak_multiplier(0) == 1.0

    def test_1_win(self):
        assert _streak_multiplier(1) == 1.0

    def test_2_wins(self):
        assert _streak_multiplier(2) == 1.0

    def test_3_wins(self):
        assert _streak_multiplier(3) == 1.5

    def test_4_wins(self):
        assert _streak_multiplier(4) == 1.5

    def test_5_wins(self):
        assert _streak_multiplier(5) == 2.0

    def test_7_wins(self):
        assert _streak_multiplier(7) == 2.0

    def test_8_wins(self):
        assert _streak_multiplier(8) == 3.0

    def test_12_wins_capped(self):
        assert _streak_multiplier(12) == 3.0


# ---------------------------------------------------------------------------
# Drawdown brake
# ---------------------------------------------------------------------------

class TestDrawdownBrake:
    def test_normal(self):
        """10% drawdown → normal"""
        mult, gear = _drawdown_brake(90.0, 100.0)
        assert mult == 1.0
        assert gear == "normal"

    def test_quarter_kelly(self):
        """25% drawdown → quarter_kelly"""
        mult, gear = _drawdown_brake(75.0, 100.0)
        assert mult == 0.5
        assert gear == "quarter_kelly"

    def test_minimum(self):
        """40% drawdown → minimum"""
        mult, gear = _drawdown_brake(60.0, 100.0)
        assert mult == 0.0
        assert gear == "minimum"

    def test_stopped(self):
        """55% drawdown → STOPPED"""
        mult, gear = _drawdown_brake(45.0, 100.0)
        assert mult == 0.0
        assert gear == "STOPPED"

    def test_zero_peak(self):
        """Peak = 0 → normal (no crash)"""
        mult, gear = _drawdown_brake(100.0, 0.0)
        assert mult == 1.0
        assert gear == "normal"

    def test_no_drawdown(self):
        """At peak → normal"""
        mult, gear = _drawdown_brake(100.0, 100.0)
        assert mult == 1.0
        assert gear == "normal"

    def test_above_peak(self):
        """Above peak → normal (no negative drawdown)"""
        mult, gear = _drawdown_brake(110.0, 100.0)
        assert mult == 1.0
        assert gear == "normal"


# ---------------------------------------------------------------------------
# Bankroll tier floor
# ---------------------------------------------------------------------------

class TestBankrollTierFloor:
    def test_below_all_tiers(self):
        """Below $50 → MIN_POSITION."""
        assert _bankroll_tier_floor(30.0) == 5.0

    def test_50_tier(self):
        assert _bankroll_tier_floor(50.0) == 5.0

    def test_100_tier(self):
        assert _bankroll_tier_floor(100.0) == 10.0

    def test_112_tier(self):
        """$112 falls in the $100-250 range → $10."""
        assert _bankroll_tier_floor(112.0) == 10.0

    def test_250_tier(self):
        assert _bankroll_tier_floor(250.0) == 25.0

    def test_500_tier(self):
        assert _bankroll_tier_floor(500.0) == 50.0

    def test_1000_tier(self):
        assert _bankroll_tier_floor(1000.0) == 100.0

    def test_above_max_tier(self):
        """$5000 → $100 (same as $1000+)."""
        assert _bankroll_tier_floor(5000.0) == 100.0

    def test_zero_bankroll(self):
        """$0 → MIN_POSITION."""
        assert _bankroll_tier_floor(0.0) == 5.0


# ---------------------------------------------------------------------------
# Full position sizing
# ---------------------------------------------------------------------------

class TestGetPositionSize:
    def test_not_enough_samples(self):
        """Fewer than MIN_SAMPLE trades → tier floor in fixed mode."""
        trades = _make_history(wins=5, losses=0)
        result = get_position_size(bankroll=100.0, trade_history=trades)
        assert result.mode == "fixed"
        assert result.position_usd == 10.0  # Tier floor at $100+ bankroll
        assert result.tier_floor == 10.0

    def test_not_enough_samples_small_bankroll(self):
        """Small bankroll below $100 → MIN_POSITION in fixed mode."""
        trades = _make_history(wins=5, losses=0)
        result = get_position_size(bankroll=75.0, trade_history=trades)
        assert result.mode == "fixed"
        assert result.position_usd == 5.0  # Below $100 tier → $5 floor

    def test_kelly_basic(self):
        """Standard Kelly with known win rate."""
        # 20 wins, 2 losses → win_rate = 20/22 = 0.909
        trades = _make_history(wins=20, losses=2, win_pnl=1.0, loss_pnl=-30.0)
        result = get_position_size(bankroll=100.0, trade_history=trades)
        assert result.mode == "kelly"
        assert result.win_rate > 0.5
        assert result.position_usd >= 5.0  # At least MIN_POSITION

    def test_floor(self):
        """Position floor applies when bankroll is large enough."""
        # Low win rate with decent bankroll → floor should kick in
        trades = _make_history(wins=11, losses=9, win_pnl=0.5, loss_pnl=-30.0)
        result = get_position_size(bankroll=200.0, trade_history=trades)
        assert result.position_usd >= 5.0  # MIN_POSITION floor

    def test_risk_cap_overrides_floor_for_tiny_bankroll(self):
        """When bankroll is tiny and drawdown is severe, STOPPED kicks in."""
        trades = _make_history(wins=11, losses=9, win_pnl=0.5, loss_pnl=-30.0)
        result = get_position_size(bankroll=10.0, trade_history=trades)
        # $10 bankroll with peak ~$112 = massive drawdown → STOPPED gear
        # Returns MIN_POSITION in STOPPED mode
        assert result.position_usd == 5.0  # MIN_POSITION in STOPPED mode
        assert result.drawdown_gear == "STOPPED"

    def test_risk_pct_cap(self):
        """Position above MAX_RISK_PCT * bankroll gets capped."""
        # High win rate + high bankroll → should hit 10% cap
        trades = _make_history(wins=45, losses=0, win_pnl=5.0)
        result = get_position_size(bankroll=100.0, trade_history=trades)
        # 10% of $100 = $10
        assert result.position_usd <= 100.0 * 0.10

    def test_streak_increases_position(self):
        """Win streak multiplier should increase position vs no streak."""
        # No streak (ends with loss)
        trades_no_streak = _make_history(wins=20, losses=0, win_pnl=1.0)
        trades_no_streak.append(_make_trade("LOSS", -30.0))
        # Ensure MIN_SAMPLE met
        trades_no_streak.extend([_make_trade("WIN", 1.0) for _ in range(2)])

        # 8-win streak at end
        trades_streak = _make_history(wins=20, losses=2, win_pnl=1.0, loss_pnl=-30.0)
        # Add 8 more wins
        trades_streak.extend([_make_trade("WIN", 1.0) for _ in range(8)])

        r1 = get_position_size(bankroll=500.0, trade_history=trades_no_streak)
        r2 = get_position_size(bankroll=500.0, trade_history=trades_streak)

        assert r2.streak_multiplier > r1.streak_multiplier

    def test_all_losses_returns_tier_floor(self):
        """All losses → kelly = 0 → tier floor."""
        trades = [_make_trade("LOSS", -30.0) for _ in range(25)]
        result = get_position_size(bankroll=100.0, trade_history=trades)
        assert result.position_usd == 10.0  # $100+ tier floor
        assert result.kelly_raw == 0.0
        assert result.tier_floor == 10.0

    def test_all_losses_small_bankroll(self):
        """All losses, small bankroll → MIN_POSITION."""
        trades = [_make_trade("LOSS", -30.0) for _ in range(25)]
        result = get_position_size(bankroll=40.0, trade_history=trades)
        assert result.position_usd <= 5.0  # Below $50 tier
        assert result.kelly_raw == 0.0


# ---------------------------------------------------------------------------
# Asset extraction
# ---------------------------------------------------------------------------

class TestAssetExtraction:
    def test_bitcoin(self):
        assert _extract_asset_from_market("Bitcoin Up or Down - Feb 27, 10AM ET") == "BTC"

    def test_ethereum(self):
        assert _extract_asset_from_market("Ethereum Up or Down - Feb 27, 10AM ET") == "ETH"

    def test_unknown(self):
        assert _extract_asset_from_market("Some Random Market") == "UNKNOWN"

    def test_case_insensitive(self):
        assert _extract_asset_from_market("BITCOIN up or down") == "BTC"


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

class TestStatePersistence:
    def test_save_and_load(self, tmp_path):
        """State should round-trip through JSON."""
        state_file = tmp_path / "test_state.json"
        with patch("position_sizer.STATE_FILE", state_file):
            state = SizerState(peak_bankroll=150.0, bankroll_history=[100.0, 120.0, 150.0])
            save_sizer_state(state)

            loaded = load_sizer_state()
            assert loaded.peak_bankroll == 150.0
            assert len(loaded.bankroll_history) == 3
            assert loaded.bankroll_history[-1] == 150.0

    def test_load_missing_file(self, tmp_path):
        """Missing file → default state."""
        state_file = tmp_path / "nonexistent.json"
        with patch("position_sizer.STATE_FILE", state_file):
            state = load_sizer_state()
            assert state.peak_bankroll == 0.0
            assert state.bankroll_history == []

    def test_load_corrupted_file(self, tmp_path):
        """Corrupted JSON → default state."""
        state_file = tmp_path / "bad_state.json"
        state_file.write_text("not json at all {{{")
        with patch("position_sizer.STATE_FILE", state_file):
            state = load_sizer_state()
            assert state.peak_bankroll == 0.0


# ---------------------------------------------------------------------------
# should_stop_trading
# ---------------------------------------------------------------------------

class TestShouldStopTrading:
    def test_below_threshold(self, tmp_path):
        """Below 50% drawdown → should not stop."""
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({
            "peak_bankroll": 100.0,
            "bankroll_history": [100.0],
            "last_updated": "",
        }))
        with patch("position_sizer.STATE_FILE", state_file):
            stop, reason = should_stop_trading(60.0)  # 40% dd
            assert stop is False

    def test_above_threshold(self, tmp_path):
        """Above 50% drawdown → should stop."""
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({
            "peak_bankroll": 100.0,
            "bankroll_history": [100.0],
            "last_updated": "",
        }))
        with patch("position_sizer.STATE_FILE", state_file):
            stop, reason = should_stop_trading(45.0)  # 55% dd
            assert stop is True
            assert "55" in reason or "Drawdown" in reason

    def test_no_peak(self, tmp_path):
        """No peak bankroll → should not stop."""
        state_file = tmp_path / "state.json"
        with patch("position_sizer.STATE_FILE", state_file):
            stop, reason = should_stop_trading(50.0)
            assert stop is False


# ---------------------------------------------------------------------------
# update_bankroll
# ---------------------------------------------------------------------------

class TestUpdateBankroll:
    def test_updates_peak(self, tmp_path):
        """New balance above peak should update peak."""
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({
            "peak_bankroll": 100.0,
            "bankroll_history": [100.0],
            "last_updated": "",
        }))
        with patch("position_sizer.STATE_FILE", state_file):
            update_bankroll(120.0)
            state = load_sizer_state()
            assert state.peak_bankroll == 120.0
            assert 120.0 in state.bankroll_history

    def test_no_peak_update_on_loss(self, tmp_path):
        """Balance below peak should not update peak."""
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({
            "peak_bankroll": 100.0,
            "bankroll_history": [100.0],
            "last_updated": "",
        }))
        with patch("position_sizer.STATE_FILE", state_file):
            update_bankroll(80.0)
            state = load_sizer_state()
            assert state.peak_bankroll == 100.0  # Unchanged
            assert 80.0 in state.bankroll_history
