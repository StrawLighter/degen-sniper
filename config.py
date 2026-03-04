"""Central configuration — all tunable parameters loaded from .env."""

import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env from project root
load_dotenv(Path(__file__).parent / ".env")


def _bool(val: str | None, default: bool) -> bool:
    if val is None:
        return default
    return val.strip().lower() in ("true", "1", "yes")


def _float(val: str | None, default: float) -> float:
    if val is None:
        return default
    return float(val)


def _int(val: str | None, default: int) -> int:
    if val is None:
        return default
    return int(val)


# --- Wallet / Auth ---
# FUNDING ADDRESS (Phantom EOA): 0x4Eb50a9E48BaED6563C6d2aFb98DAf130e07ab87
# ⚠ NOT the Polymarket proxy (0xcf2d...) — send USDC on Polygon to the EOA above.
PRIVATE_KEY: str = os.getenv("PRIVATE_KEY", "")
CHAIN_ID: int = _int(os.getenv("POLYGON_CHAIN_ID"), 137)
CLOB_API_KEY: str = os.getenv("CLOB_API_KEY", "")
CLOB_SECRET: str = os.getenv("CLOB_SECRET", "")
CLOB_PASSPHRASE: str = os.getenv("CLOB_PASSPHRASE", "")

# --- Endpoints ---
CLOB_HOST: str = "https://clob.polymarket.com"
WS_URL: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
GAMMA_API: str = "https://gamma-api.polymarket.com"

# --- Core Trading ---
DRY_RUN: bool = _bool(os.getenv("DRY_RUN"), True)
POSITION_SIZE_USD: float = _float(os.getenv("POSITION_SIZE_USD"), 1.0)
SCAN_INTERVAL_SEC: int = _int(os.getenv("SCAN_INTERVAL_SEC"), 60)

# --- Tier Timing (seconds before settlement) ---
TIER_1_START: float = 3.0
TIER_1_END: float = 2.0
TIER_2_START: float = 2.0
TIER_2_END: float = 1.0
TIER_3_START: float = 1.0
TIER_3_END: float = 0.3   # Hard stop — don't fire in last 300ms

# --- Tier Thresholds ---
TIER_1_MAX_ASK: float = 0.97
TIER_1_MIN_WINNER: float = 0.91
TIER_2_MAX_ASK: float = 0.98
TIER_2_MIN_WINNER: float = 0.75
TIER_3_MAX_ASK: float = 0.985
TIER_3_MIN_WINNER: float = 0.65

# --- Safety Gates ---
MAX_SPREAD: float = 0.05
MIN_EDGE: float = 0.01
MIN_EDGE_TIER3: float = 0.005
FEE_ESTIMATE: float = 0.005   # 0.5 cents per share (conservative placeholder)

# --- Winner Stability ---
WINNER_STABILITY_MS: int = 250   # Winner must hold for 250ms or 2 ticks

# --- Stale Data Guard ---
STALE_WS_THRESHOLD_MS: int = 500  # Skip if no WS update in 500ms during trigger window

# --- Enabled Tiers (restrict which tiers can fire) ---
# Start with T1-only for first live session. Unlock T2/T3 after validation.
ENABLED_TIERS: list[str] = ["T1"]

# --- Market Assets ---
MARKET_ASSETS: list[str] = ["BTC", "ETH"]

# --- DEGEN: Full Port Strategy ---
STRATEGY_MODE: str = "full_port"                                       # Full send every trade
MIN_POSITION: float = _float(os.getenv("MIN_POSITION"), 1.0)          # $1 floor
MAX_POSITION: float = _float(os.getenv("MAX_POSITION"), 10000.0)      # High cap (full port)
MAX_RISK_PCT: float = 1.0                                              # 100% of wallet
RESERVE_USD: float = _float(os.getenv("RESERVE_USD"), 0.50)           # Keep $0.50 for gas

# --- Bot Identity & Schedule ---
BOT_ID: str = os.getenv("BOT_ID", "A")                                # "A" or "B"
# Bot A = even hours (0,2,4,...,22), Bot B = odd hours (1,3,5,...,23)
# Each bot is active 12 hours/day, alternating every hour
ACTIVE_HOURS: list[int] = (
    [h for h in range(24) if h % 2 == 0] if os.getenv("BOT_ID", "A") == "A"
    else [h for h in range(24) if h % 2 == 1]
)

# --- Keep these for compatibility (position_sizer imports them) ---
KELLY_FRACTION: float = 0.5
ROLLING_WINDOW: int = 20
MIN_SAMPLE: int = 20
BANKROLL_TIERS: list[tuple[float, float]] = []
DRAWDOWN_QUARTER: float = 1.0     # Disabled — no drawdown brake
DRAWDOWN_MINIMUM: float = 1.0     # Disabled
DRAWDOWN_STOP: float = 1.0        # Disabled — full degen mode

# --- Multi-Asset Safeguards ---
SAME_WINDOW_REDUCTION: float = 0.30     # 30% reduction when both fire same window
CONSECUTIVE_LOSS_BREAKER: int = 5       # 5 losses across ANY asset → pause
CIRCUIT_BREAKER_PAUSE_MIN: int = 30     # Pause duration in minutes

# --- Paths ---
LOG_DIR: Path = Path(__file__).parent / "logs"
TRADES_LOG: Path = LOG_DIR / "trades.json"
TICKS_LOG: Path = LOG_DIR / "ticks.json"
TCROSS_LOG: Path = LOG_DIR / "tcross.json"
LIVE_TRADES_CSV: Path = LOG_DIR / "live_trades.csv"
ERROR_LOG: Path = LOG_DIR / "errors.log"
SIZER_STATE: Path = LOG_DIR / "sizer_state.json"

# --- Telegram (Phase 2) ---
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "")

# Ensure logs directory exists
LOG_DIR.mkdir(exist_ok=True)


def print_config() -> None:
    """Print non-sensitive configuration for debugging."""
    print("=== DEGEN Sniper Config ===")
    print(f"  BOT_ID:             {BOT_ID}")
    print(f"  ACTIVE_HOURS:       {ACTIVE_HOURS}")
    print(f"  DRY_RUN:            {DRY_RUN}")
    print(f"  STRATEGY:           FULL PORT (100% wallet)")
    print(f"  RESERVE_USD:        ${RESERVE_USD}")
    print(f"  MARKET_ASSETS:      {MARKET_ASSETS}")
    print(f"  --- Tiers ---")
    print(f"  T1: {TIER_1_START}-{TIER_1_END}s | ask<={TIER_1_MAX_ASK} | winner>{TIER_1_MIN_WINNER}")
    print(f"  ENABLED_TIERS:      {ENABLED_TIERS}")
    print(f"  --- Gates ---")
    print(f"  MAX_SPREAD:         {MAX_SPREAD}")
    print(f"  MIN_EDGE:           {MIN_EDGE}")
    print(f"  CIRCUIT_BREAKER:    {CONSECUTIVE_LOSS_BREAKER} losses → {CIRCUIT_BREAKER_PAUSE_MIN}min pause")
    print(f"  --- Auth ---")
    print(f"  KEY_LOADED:         {'Yes' if PRIVATE_KEY else 'No'}")
    print(f"  API_CREDS_LOADED:   {'Yes' if CLOB_API_KEY else 'No'}")
    print("================================")


if __name__ == "__main__":
    print_config()
