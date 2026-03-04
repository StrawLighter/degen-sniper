"""Tests for config.py — verify defaults and .env loading."""

import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))


def test_defaults():
    """Config should have sensible defaults even without .env."""
    import config

    assert config.DRY_RUN is True
    assert config.CHAIN_ID == 137
    assert config.CLOB_HOST == "https://clob.polymarket.com"
    assert config.POSITION_SIZE_USD == 1.0
    assert config.SCAN_INTERVAL_SEC == 60


def test_tier_params():
    """Tier timing and thresholds should have correct defaults."""
    import config

    # Tier timing
    assert config.TIER_1_START == 3.0
    assert config.TIER_1_END == 2.0
    assert config.TIER_2_START == 2.0
    assert config.TIER_2_END == 1.0
    assert config.TIER_3_START == 1.0
    assert config.TIER_3_END == 0.3

    # Tier thresholds
    assert config.TIER_1_MAX_ASK == 0.97
    assert config.TIER_1_MIN_WINNER == 0.85
    assert config.TIER_2_MAX_ASK == 0.98
    assert config.TIER_2_MIN_WINNER == 0.75
    assert config.TIER_3_MAX_ASK == 0.985
    assert config.TIER_3_MIN_WINNER == 0.65


def test_safety_gates():
    """Safety gate defaults should be correct."""
    import config

    assert config.MAX_SPREAD == 0.05
    assert config.MIN_EDGE == 0.01
    assert config.MIN_EDGE_TIER3 == 0.005
    assert config.FEE_ESTIMATE == 0.005


def test_stability_and_stale():
    """Winner stability and stale WS guard defaults."""
    import config

    assert config.WINNER_STABILITY_MS == 250
    assert config.STALE_WS_THRESHOLD_MS == 500


def test_market_assets():
    """Should track BTC by default."""
    import config

    assert "BTC" in config.MARKET_ASSETS


def test_log_dir_exists():
    """Log directory should be created on import."""
    import config

    assert config.LOG_DIR.exists()
    assert config.LOG_DIR.is_dir()


def test_ticks_log_path():
    """Ticks log path should be configured."""
    import config

    assert config.TICKS_LOG == config.LOG_DIR / "ticks.json"


def test_tcross_log_path():
    """Tcross log path should be configured."""
    import config

    assert config.TCROSS_LOG == config.LOG_DIR / "tcross.json"


def test_bool_parser():
    """_bool should handle various truthy/falsy values."""
    import config

    assert config._bool("true", False) is True
    assert config._bool("True", False) is True
    assert config._bool("1", False) is True
    assert config._bool("yes", False) is True
    assert config._bool("false", True) is False
    assert config._bool("0", True) is False
    assert config._bool(None, True) is True
    assert config._bool(None, False) is False


def test_endpoints():
    """Endpoint URLs should be valid."""
    import config

    assert config.CLOB_HOST.startswith("https://")
    assert config.WS_URL.startswith("wss://")
    assert config.GAMMA_API.startswith("https://")
