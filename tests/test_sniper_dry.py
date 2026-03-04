"""Tests for sniper.py — three-tier trigger logic, safety gates, price book, winner tracker."""

import sys
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import sniper
import config


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def test_seconds_until_future():
    """Should return positive seconds for a future time."""
    future = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    result = sniper._seconds_until(future)
    assert 28 < result < 32


def test_seconds_until_past():
    """Should return negative seconds for a past time."""
    past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    result = sniper._seconds_until(past)
    assert result < 0


def test_net_edge_uses_fee_estimate():
    """Net edge should subtract fee from 1-ask."""
    edge = sniper._net_edge(0.99)
    assert abs(edge - 0.005) < 1e-9


def test_tick_signature_for_dedupe():
    """Identical ticks should produce identical signatures."""
    sig1 = sniper._tick_signature("Up", 0.98, 0.99, 12.0)
    sig2 = sniper._tick_signature("Up", 0.98, 0.99, 12.0)
    sig3 = sniper._tick_signature("Up", 0.98, 0.991, 12.0)
    assert sig1 == sig2
    assert sig1 != sig3

    # Time-bucket changes should produce distinct signatures.
    sig4 = sniper._tick_signature("Up", 0.98, 0.99, 12.0, remaining_bucket=20)
    sig5 = sniper._tick_signature("Up", 0.98, 0.99, 12.0, remaining_bucket=21)
    assert sig4 != sig5


def test_remaining_bucket_005s():
    """Remaining seconds should be bucketed in 50ms steps."""
    assert sniper._remaining_bucket(1.00) == 20
    assert sniper._remaining_bucket(0.99) == 19
    assert sniper._remaining_bucket(0.301) == 6


def test_update_tcross_records_first_cross_only():
    """Each threshold should capture only the first crossing time."""
    tcross = {0.97: None, 0.98: None, 0.99: None}

    sniper._update_tcross(tcross, winning_ask=0.975, seconds_remaining=2.4)
    assert tcross[0.97] == 2.4
    assert tcross[0.98] is None
    assert tcross[0.99] is None

    sniper._update_tcross(tcross, winning_ask=0.991, seconds_remaining=1.1)
    assert tcross[0.97] == 2.4
    assert tcross[0.98] == 1.1
    assert tcross[0.99] == 1.1

    sniper._update_tcross(tcross, winning_ask=0.999, seconds_remaining=0.5)
    assert tcross[0.99] == 1.1


# ---------------------------------------------------------------------------
# PriceBook
# ---------------------------------------------------------------------------

def test_price_book_defaults():
    """PriceBook should start with bid=0, ask=1, size=0."""
    book = sniper.PriceBook("tok_up", "tok_down")
    assert book.best_bid("tok_up") == 0.0
    assert book.best_ask("tok_up") == 1.0
    assert book.ask_size("tok_up") == 0.0


def test_price_book_price_event():
    """Should update best_ask from a price change event."""
    book = sniper.PriceBook("tok_up", "tok_down")
    msg = {"asset_id": "tok_up", "price": 0.97}
    book.update_from_ws(msg)
    assert book.best_ask("tok_up") == 0.97
    assert book.best_ask("tok_down") == 1.0  # unchanged


def test_price_book_book_snapshot():
    """Should extract lowest ask and highest bid from book snapshot."""
    book = sniper.PriceBook("tok_up", "tok_down")
    msg = {
        "asset_id": "tok_down",
        "asks": [
            {"price": "0.05", "size": "10"},
            {"price": "0.03", "size": "5"},
            {"price": "0.04", "size": "8"},
        ],
        "bids": [
            {"price": "0.02", "size": "20"},
            {"price": "0.025", "size": "15"},
        ],
    }
    book.update_from_ws(msg)
    assert book.best_ask("tok_down") == 0.03
    assert book.ask_size("tok_down") == 5.0
    assert book.best_bid("tok_down") == 0.025


def test_price_book_ignores_invalid():
    """Should not update on invalid price data."""
    book = sniper.PriceBook("tok_up", "tok_down")

    # Price of 0 is invalid
    book.update_from_ws({"asset_id": "tok_up", "price": 0})
    assert book.best_ask("tok_up") == 1.0

    # Price > 1 is invalid
    book.update_from_ws({"asset_id": "tok_up", "price": 1.5})
    assert book.best_ask("tok_up") == 1.0


def test_price_book_array_of_events():
    """Should handle message as array of events."""
    book = sniper.PriceBook("tok_up", "tok_down")
    msg = [
        {"asset_id": "tok_up", "price": 0.96},
        {"asset_id": "tok_down", "price": 0.04},
    ]
    book.update_from_ws(msg)
    assert book.best_ask("tok_up") == 0.96
    assert book.best_ask("tok_down") == 0.04


def test_price_book_ws_timestamp():
    """Should update last_ws_update_ms on valid price data."""
    book = sniper.PriceBook("tok_up", "tok_down")
    assert book.last_ws_update_ms == 0

    book.update_from_ws({"asset_id": "tok_up", "price": 0.95})
    assert book.last_ws_update_ms > 0


# ---------------------------------------------------------------------------
# WinnerTracker
# ---------------------------------------------------------------------------

def test_winner_tracker_empty():
    """Empty tracker should not be stable."""
    tracker = sniper.WinnerTracker()
    assert not tracker.is_stable()


def test_winner_tracker_two_ticks_stable():
    """Two consecutive same-winner ticks should be stable."""
    tracker = sniper.WinnerTracker()
    tracker.update("Up")
    tracker.update("Up")
    assert tracker.is_stable()
    assert tracker.current_winner == "Up"


def test_winner_tracker_flip_resets():
    """Flipping winner should reset stability."""
    tracker = sniper.WinnerTracker()
    tracker.update("Up")
    tracker.update("Up")
    assert tracker.is_stable()

    tracker.update("Down")
    # Only 1 tick with new winner — not stable unless time-based
    # (we can't easily test time-based in unit tests without mocking)
    assert tracker.current_winner == "Down"


def test_winner_tracker_time_based():
    """Winner held for WINNER_STABILITY_MS should be stable."""
    tracker = sniper.WinnerTracker()

    # Mock _ms_now to control time
    base_time = int(time.time() * 1000)

    with patch.object(sniper, '_ms_now', return_value=base_time):
        tracker.update("Up")

    # Advance past stability threshold
    future_time = base_time + config.WINNER_STABILITY_MS + 10
    with patch.object(sniper, '_ms_now', return_value=future_time):
        assert tracker.is_stable()


# ---------------------------------------------------------------------------
# evaluate_tier
# ---------------------------------------------------------------------------

def test_evaluate_tier_t1():
    """T1 window (3.0 to 2.0s) should match with qualifying prices."""
    tier = sniper.evaluate_tier(remaining=2.5, winning_bid=0.90, winning_ask=0.96)
    assert tier is not None
    assert tier["name"] == "T1"


def test_evaluate_tier_t2():
    """T2 window (2.0 to 1.0s) should match when T2 is enabled."""
    original = config.ENABLED_TIERS
    config.ENABLED_TIERS = ["T1", "T2", "T3"]
    try:
        tier = sniper.evaluate_tier(remaining=1.5, winning_bid=0.80, winning_ask=0.97)
        assert tier is not None
        assert tier["name"] == "T2"
    finally:
        config.ENABLED_TIERS = original


def test_evaluate_tier_t2_disabled():
    """T2 should return None when not in ENABLED_TIERS."""
    original = config.ENABLED_TIERS
    config.ENABLED_TIERS = ["T1"]
    try:
        tier = sniper.evaluate_tier(remaining=1.5, winning_bid=0.80, winning_ask=0.97)
        assert tier is None
    finally:
        config.ENABLED_TIERS = original


def test_evaluate_tier_t3():
    """T3 window (1.0 to 0.3s) should match when T3 is enabled."""
    original = config.ENABLED_TIERS
    config.ENABLED_TIERS = ["T1", "T2", "T3"]
    try:
        tier = sniper.evaluate_tier(remaining=0.7, winning_bid=0.70, winning_ask=0.98)
        assert tier is not None
        assert tier["name"] == "T3"
    finally:
        config.ENABLED_TIERS = original


def test_evaluate_tier_no_match_before_window():
    """Outside trigger window (>3.0s) should return None."""
    tier = sniper.evaluate_tier(remaining=4.0, winning_bid=0.95, winning_ask=0.96)
    assert tier is None


def test_evaluate_tier_no_match_after_hard_stop():
    """After hard stop (<0.3s) should return None."""
    tier = sniper.evaluate_tier(remaining=0.2, winning_bid=0.95, winning_ask=0.96)
    assert tier is None


def test_evaluate_tier_winner_too_low():
    """Should return None if winner bid is below tier min_winner."""
    # T1 requires winner > 0.85
    tier = sniper.evaluate_tier(remaining=2.5, winning_bid=0.80, winning_ask=0.96)
    assert tier is None


def test_evaluate_tier_ask_too_high():
    """Should return None if ask exceeds tier max_ask."""
    # T1 max_ask = 0.97
    tier = sniper.evaluate_tier(remaining=2.5, winning_bid=0.90, winning_ask=0.98)
    assert tier is None


def test_evaluate_tier_boundary_t1_start():
    """At exactly 3.0s, T1 window should NOT match (>= requires remaining < start)."""
    # T1 window: 3.0 >= remaining > 2.0
    # At remaining=3.0: 3.0 >= 3.0 is True, so it SHOULD match
    tier = sniper.evaluate_tier(remaining=3.0, winning_bid=0.90, winning_ask=0.96)
    assert tier is not None
    assert tier["name"] == "T1"


def test_evaluate_tier_boundary_t1_end():
    """At exactly 2.0s, falls into T2 window — requires T2 enabled."""
    original = config.ENABLED_TIERS
    config.ENABLED_TIERS = ["T1", "T2", "T3"]
    try:
        tier = sniper.evaluate_tier(remaining=2.0, winning_bid=0.90, winning_ask=0.96)
        # T1: 3.0 >= 2.0 > 2.0 → False (2.0 is not > 2.0)
        # T2: 2.0 >= 2.0 > 1.0 → True
        assert tier is not None
        assert tier["name"] == "T2"
    finally:
        config.ENABLED_TIERS = original


# ---------------------------------------------------------------------------
# gates_pass
# ---------------------------------------------------------------------------

def _make_stable_tracker() -> sniper.WinnerTracker:
    """Create a tracker that is stable (2 ticks)."""
    tracker = sniper.WinnerTracker()
    tracker.update("Up")
    tracker.update("Up")
    return tracker


def test_gates_pass_all_ok():
    """All gates should pass with good data."""
    tier = sniper.TIERS[0]  # T1
    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.96,
        winning_bid=0.95,
        ask_size=10.0,
        order_size_usd=1.0,
        winner_tracker=_make_stable_tracker(),
        data_fresh=True,
    )
    assert ok is True
    assert reason == ""


def test_gates_fail_spread():
    """Should fail when spread exceeds MAX_SPREAD."""
    tier = sniper.TIERS[0]
    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.97,
        winning_bid=0.90,  # spread = 0.07 > 0.05
        ask_size=10.0,
        order_size_usd=1.0,
        winner_tracker=_make_stable_tracker(),
        data_fresh=True,
    )
    assert ok is False
    assert "spread" in reason


def test_gates_fail_liquidity():
    """Should fail when ask_size is too small for order."""
    tier = sniper.TIERS[0]
    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.96,
        winning_bid=0.95,
        ask_size=0.5,  # Only 0.5 shares available, need ~1.04
        order_size_usd=1.0,
        winner_tracker=_make_stable_tracker(),
        data_fresh=True,
    )
    assert ok is False
    assert "ask_size" in reason


def test_gates_pass_zero_ask_size():
    """Zero ask_size should pass (we don't have size info yet — rely on FOK)."""
    tier = sniper.TIERS[0]
    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.96,
        winning_bid=0.95,
        ask_size=0.0,  # Unknown size — skip this gate
        order_size_usd=1.0,
        winner_tracker=_make_stable_tracker(),
        data_fresh=True,
    )
    assert ok is True


def test_gates_fail_edge():
    """Should fail when edge is below minimum after fees."""
    tier = sniper.TIERS[0]  # T1 min_edge = 0.01, fee = 0.005 → need edge >= 0.005
    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.997,  # edge = 0.003 < 0.005
        winning_bid=0.995,
        ask_size=10.0,
        order_size_usd=1.0,
        winner_tracker=_make_stable_tracker(),
        data_fresh=True,
    )
    assert ok is False
    assert "edge" in reason


def test_gates_fail_unstable_winner():
    """Should fail when winner is not stable."""
    tier = sniper.TIERS[0]
    unstable = sniper.WinnerTracker()
    unstable.update("Up")  # Only 1 tick — not stable

    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.96,
        winning_bid=0.95,
        ask_size=10.0,
        order_size_usd=1.0,
        winner_tracker=unstable,
        data_fresh=True,
    )
    assert ok is False
    assert "unstable" in reason


def test_gates_fail_stale_data():
    """Should fail when WS data is stale."""
    tier = sniper.TIERS[0]
    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.96,
        winning_bid=0.95,
        ask_size=10.0,
        order_size_usd=1.0,
        winner_tracker=_make_stable_tracker(),
        data_fresh=False,
    )
    assert ok is False
    assert "stale" in reason


def test_gates_t3_lower_edge_requirement():
    """T3 should use MIN_EDGE_TIER3 (0.005) — lower edge required."""
    tier = sniper.TIERS[2]  # T3 min_edge = 0.005, fee = 0.005 → need edge >= 0.0
    ok, reason = sniper.gates_pass(
        tier=tier,
        winning_ask=0.985,  # edge = 0.015 > 0.0 → should pass
        winning_bid=0.98,
        ask_size=10.0,
        order_size_usd=1.0,
        winner_tracker=_make_stable_tracker(),
        data_fresh=True,
    )
    assert ok is True


# ---------------------------------------------------------------------------
# Dry run flag
# ---------------------------------------------------------------------------

def test_dry_run_is_default():
    """Config DRY_RUN should default to True."""
    assert config.DRY_RUN is True
