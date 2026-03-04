"""Tests for logger.py — trade logging, tick logging, and daily summaries."""

import json
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import config
import logger


def test_log_trade_returns_entry():
    """log_trade should return the entry dict."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)

    with patch.object(config, 'TRADES_LOG', tmp_path):
        entry = logger.log_trade(
            market="BTC Test",
            action="DRY_RUN",
            side="Up",
            price=0.96,
            shares=1.04,
            total_cost=1.00,
            expected_profit=0.035,
            fill_status="DRY_RUN",
            tier="T1",
        )

    assert entry["market"] == "BTC Test"
    assert entry["action"] == "DRY_RUN"
    assert entry["side"] == "Up"
    assert entry["price"] == 0.96
    assert entry["tier"] == "T1"
    assert entry["fill_status"] == "DRY_RUN"
    assert "timestamp" in entry

    # Cleanup
    tmp_path.unlink(missing_ok=True)


def test_log_trade_appends_to_file():
    """log_trade should append JSON lines to trades.json."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)

    with patch.object(config, 'TRADES_LOG', tmp_path):
        logger.log_trade(
            market="M1", action="DRY_RUN", side="Up",
            price=0.96, shares=1.0, total_cost=1.0,
            expected_profit=0.04, fill_status="DRY_RUN", tier="T1",
        )
        logger.log_trade(
            market="M2", action="DRY_RUN", side="Down",
            price=0.97, shares=1.0, total_cost=1.0,
            expected_profit=0.03, fill_status="DRY_RUN", tier="T2",
        )

    lines = tmp_path.read_text().strip().split("\n")
    assert len(lines) == 2
    assert json.loads(lines[0])["market"] == "M1"
    assert json.loads(lines[1])["market"] == "M2"

    tmp_path.unlink(missing_ok=True)


def test_log_tick_returns_entry():
    """log_tick should return the entry dict."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)

    with patch.object(config, 'TICKS_LOG', tmp_path):
        entry = logger.log_tick(
            market="BTC Test",
            seconds_remaining=2.5,
            tier_evaluated="T1",
            winning_side="Up",
            winning_bid=0.95,
            best_ask=0.96,
            ask_size=10.0,
            spread=0.01,
            edge=0.04,
            skip_reason="",
            fired=False,
        )

    assert entry["market"] == "BTC Test"
    assert entry["seconds_remaining"] == 2.5
    assert entry["tier_evaluated"] == "T1"
    assert entry["winning_side"] == "Up"
    assert entry["winning_bid"] == 0.95
    assert entry["best_ask"] == 0.96
    assert entry["fired"] is False

    tmp_path.unlink(missing_ok=True)


def test_log_tick_appends_to_file():
    """log_tick should append JSON lines to ticks.json."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)

    with patch.object(config, 'TICKS_LOG', tmp_path):
        logger.log_tick(
            market="M1", seconds_remaining=2.5, tier_evaluated="T1",
            winning_side="Up", winning_bid=0.90, best_ask=0.96,
            ask_size=10.0, spread=0.06, edge=0.04,
            skip_reason="spread", fired=False,
        )
        logger.log_tick(
            market="M1", seconds_remaining=1.5, tier_evaluated="T2",
            winning_side="Up", winning_bid=0.92, best_ask=0.97,
            ask_size=8.0, spread=0.05, edge=0.03,
            skip_reason="", fired=True,
        )

    lines = tmp_path.read_text().strip().split("\n")
    assert len(lines) == 2
    assert json.loads(lines[0])["tier_evaluated"] == "T1"
    assert json.loads(lines[1])["fired"] is True

    tmp_path.unlink(missing_ok=True)


def test_log_tcross_returns_entry():
    """log_tcross should append and return a per-market tcross entry."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)

    with patch.object(config, 'TCROSS_LOG', tmp_path):
        entry = logger.log_tcross(
            market="BTC Test",
            condition_id="cond-123",
            status="settled",
            tcross_097_seconds_before_settle=2.3456,
            tcross_098_seconds_before_settle=None,
            tcross_099_seconds_before_settle=0.8111,
        )

    assert entry["market"] == "BTC Test"
    assert entry["condition_id"] == "cond-123"
    assert entry["status"] == "settled"
    assert entry["tcross_097_seconds_before_settle"] == 2.346
    assert entry["tcross_098_seconds_before_settle"] is None
    assert entry["tcross_099_seconds_before_settle"] == 0.811
    assert entry["raw_ws_messages"] is None
    assert entry["evaluated_ticks"] is None
    assert entry["logged_ticks"] is None
    assert entry["dedup_skipped_ticks"] is None

    lines = tmp_path.read_text().strip().split("\n")
    assert len(lines) == 1
    assert json.loads(lines[0])["status"] == "settled"

    tmp_path.unlink(missing_ok=True)


def test_log_tcross_with_dedup_metrics():
    """log_tcross should include optional dedup counters when provided."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)

    with patch.object(config, 'TCROSS_LOG', tmp_path):
        entry = logger.log_tcross(
            market="BTC Test",
            condition_id="cond-456",
            status="fired",
            tcross_097_seconds_before_settle=2.0,
            tcross_098_seconds_before_settle=1.5,
            tcross_099_seconds_before_settle=1.0,
            raw_ws_messages=120,
            evaluated_ticks=40,
            logged_ticks=25,
            dedup_skipped_ticks=15,
        )

    assert entry["raw_ws_messages"] == 120
    assert entry["evaluated_ticks"] == 40
    assert entry["logged_ticks"] == 25
    assert entry["dedup_skipped_ticks"] == 15

    tmp_path.unlink(missing_ok=True)


def test_get_daily_pnl_empty():
    """Should return zeros when no trade log exists."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)
    tmp_path.unlink()  # ensure it doesn't exist

    with patch.object(config, 'TRADES_LOG', tmp_path):
        pnl = logger.get_daily_pnl()

    assert pnl["trades"] == 0
    assert pnl["cost"] == 0.0
    assert pnl["profit"] == 0.0


def test_get_daily_tier_summary_empty():
    """Should return zeros when no tick log exists."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp_path = Path(f.name)
    tmp_path.unlink()

    with patch.object(config, 'TICKS_LOG', tmp_path):
        summary = logger.get_daily_tier_summary()

    assert summary["total_ticks"] == 0
    assert summary["total_fires"] == 0
    assert summary["markets_evaluated"] == 0
    assert summary["T1"]["ticks"] == 0
    assert summary["T2"]["ticks"] == 0
    assert summary["T3"]["ticks"] == 0


def test_get_daily_tier_summary_counts():
    """Should correctly count ticks, fires, and skips per tier."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as f:
        tmp_path = Path(f.name)
        now = datetime.now(timezone.utc).isoformat()
        entries = [
            {"timestamp": now, "market": "M1", "tier_evaluated": "T1", "fired": False, "skip_reason": "winner_low"},
            {"timestamp": now, "market": "M1", "tier_evaluated": "T1", "fired": False, "skip_reason": "winner_low"},
            {"timestamp": now, "market": "M1", "tier_evaluated": "T2", "fired": False, "skip_reason": "spread"},
            {"timestamp": now, "market": "M1", "tier_evaluated": "T3", "fired": True, "skip_reason": ""},
            {"timestamp": now, "market": "M2", "tier_evaluated": "T1", "fired": False, "skip_reason": "stale_ws_data"},
        ]
        for e in entries:
            f.write(json.dumps(e) + "\n")

    with patch.object(config, 'TICKS_LOG', tmp_path):
        summary = logger.get_daily_tier_summary()

    assert summary["total_ticks"] == 5
    assert summary["total_fires"] == 1
    assert summary["markets_evaluated"] == 2
    assert summary["T1"]["ticks"] == 3
    assert summary["T1"]["fires"] == 0
    assert summary["T1"]["skips"]["winner_low"] == 2
    assert summary["T1"]["skips"]["stale_ws_data"] == 1
    assert summary["T2"]["ticks"] == 1
    assert summary["T2"]["skips"]["spread"] == 1
    assert summary["T3"]["ticks"] == 1
    assert summary["T3"]["fires"] == 1

    tmp_path.unlink(missing_ok=True)
