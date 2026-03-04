"""Tests for scanner.py — slug-based market discovery logic."""

import sys
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta

sys.path.insert(0, str(Path(__file__).parent.parent))

import scanner


def test_generate_slugs_includes_btc_5m():
    """Should generate btc-updown-5m slugs."""
    now_ts = int(time.time())
    slugs = scanner._generate_slugs(now_ts)
    btc_5m = [s for s in slugs if s["prefix"] == "btc-updown-5m"]
    assert len(btc_5m) >= 3  # at least a few windows


def test_generate_slugs_btc_in_results():
    """BTC slugs should be present (it's in MARKET_ASSETS by default)."""
    now_ts = int(time.time())
    slugs = scanner._generate_slugs(now_ts)
    assets = set(s["asset"] for s in slugs)
    assert "BTC" in assets


def test_generate_slugs_templates_defined():
    """All slug templates should have required keys."""
    for template in scanner.MARKET_SLUGS:
        assert "asset" in template
        assert "prefix" in template
        assert "interval" in template
        assert template["interval"] in (300, 900)


def test_generate_slugs_timestamps_aligned():
    """5m slugs should use 300s intervals, 15m should use 900s."""
    now_ts = int(time.time())
    slugs = scanner._generate_slugs(now_ts)

    for s in slugs:
        ts = s["window_ts"]
        if "5m" in s["prefix"]:
            assert ts % 300 == 0, f"5m slug timestamp {ts} not aligned to 300s"
        elif "15m" in s["prefix"]:
            assert ts % 900 == 0, f"15m slug timestamp {ts} not aligned to 900s"


def test_generate_slugs_format():
    """Slug format should be {prefix}-{timestamp}."""
    now_ts = int(time.time())
    slugs = scanner._generate_slugs(now_ts)
    for s in slugs:
        assert s["slug"].startswith(s["prefix"])
        # Should end with a numeric timestamp
        suffix = s["slug"].split("-")[-1]
        assert suffix.isdigit()


def test_parse_event_market_valid():
    """Should parse a well-formed event market response."""
    end_time = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
    event = {
        "markets": [{
            "question": "Bitcoin Up or Down - Feb 13, 8:00AM-8:05AM ET",
            "conditionId": "0xabc123",
            "endDate": end_time,
            "active": True,
            "closed": False,
            "clobTokenIds": '["token_up_123", "token_down_456"]',
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["0.55", "0.45"]',
        }],
    }

    result = scanner._parse_event_market(event, "BTC")
    assert result is not None
    assert result["asset"] == "BTC"
    assert result["up_token_id"] == "token_up_123"
    assert result["down_token_id"] == "token_down_456"
    assert result["up_price"] == 0.55
    assert result["down_price"] == 0.45
    assert 0 < result["seconds_remaining"] <= 1200


def test_parse_event_market_closed():
    """Should return None for closed markets."""
    end_time = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
    event = {
        "markets": [{
            "question": "BTC Up or Down",
            "conditionId": "0xabc",
            "endDate": end_time,
            "active": True,
            "closed": True,
            "clobTokenIds": '["a", "b"]',
        }],
    }

    result = scanner._parse_event_market(event, "BTC")
    assert result is None


def test_parse_event_market_expired():
    """Should return None for already-settled markets."""
    end_time = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    event = {
        "markets": [{
            "question": "BTC Up or Down",
            "conditionId": "0xabc",
            "endDate": end_time,
            "active": True,
            "closed": False,
            "clobTokenIds": '["a", "b"]',
        }],
    }

    result = scanner._parse_event_market(event, "BTC")
    assert result is None


def test_parse_event_market_list_tokens():
    """Should handle clobTokenIds as a native list."""
    end_time = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
    event = {
        "markets": [{
            "question": "ETH Up or Down",
            "conditionId": "0xdef",
            "endDate": end_time,
            "active": True,
            "closed": False,
            "clobTokenIds": ["tok_up", "tok_down"],
        }],
    }

    result = scanner._parse_event_market(event, "ETH")
    assert result is not None
    assert result["up_token_id"] == "tok_up"
    assert result["down_token_id"] == "tok_down"


def test_parse_event_market_empty():
    """Should return None for empty events."""
    result = scanner._parse_event_market({"markets": []}, "BTC")
    assert result is None


def test_parse_event_market_no_end_date():
    """Should return None for market missing endDate."""
    event = {
        "markets": [{
            "question": "BTC Up or Down",
            "conditionId": "0xabc",
            "endDate": "",
            "active": True,
            "closed": False,
            "clobTokenIds": '["a", "b"]',
        }],
    }
    result = scanner._parse_event_market(event, "BTC")
    assert result is None
