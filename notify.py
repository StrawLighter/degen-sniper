"""Telegram notification module for Polymarket sniper bot.

Sends concise alerts to your phone via Telegram Bot API.
Non-blocking — failures are logged but never crash the bot.

Setup:
    1. Create a bot via @BotFather on Telegram
    2. Set TELEGRAM_BOT_TOKEN in .env
    3. Message your bot, then run: python notify.py --get-chat-id
    4. Set TELEGRAM_CHAT_ID in .env

Usage (in other modules):
    from notify import send_alert, notify_trade_fired, notify_trade_result, ...
"""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests

import config
from logger import log

# Thread pool for non-blocking sends
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram")

# Rate limiting: max 1 message per second (Telegram limit is 30/sec but be conservative)
_last_send_time: float = 0.0
_MIN_INTERVAL: float = 0.5


def _is_configured() -> bool:
    """Check if Telegram is configured."""
    return bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)


def send_alert(message: str) -> bool:
    """Send a Telegram message (synchronous, thread-safe).

    Returns True if sent successfully, False otherwise.
    Never raises — errors are logged silently.
    """
    global _last_send_time

    if not _is_configured():
        return False

    # Rate limiting
    now = time.time()
    elapsed = now - _last_send_time
    if elapsed < _MIN_INTERVAL:
        time.sleep(_MIN_INTERVAL - elapsed)

    try:
        url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
        resp = requests.post(url, json={
            "chat_id": config.TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }, timeout=10)

        _last_send_time = time.time()

        if resp.status_code == 200:
            return True
        else:
            log.warning(f"TELEGRAM | Send failed: {resp.status_code} {resp.text[:100]}")
            return False

    except Exception as e:
        log.warning(f"TELEGRAM | Send error: {e}")
        return False


async def send_alert_async(message: str) -> bool:
    """Non-blocking async wrapper for send_alert."""
    if not _is_configured():
        return False
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_executor, send_alert, message)


# ---------------------------------------------------------------------------
# Pre-built notification helpers (concise, phone-friendly)
# ---------------------------------------------------------------------------

async def notify_bot_started(balance: float) -> None:
    """Send startup notification."""
    mode = "DRY RUN" if config.DRY_RUN else "LIVE"
    strategy = "Strategy C (Kelly)" if config.STRATEGY_MODE == "kelly" else "Fixed"
    await send_alert_async(
        f"\U0001f680 <b>Sniper ON</b> [{mode}]\n"
        f"Balance: ${balance:.2f}\n"
        f"Assets: {', '.join(config.MARKET_ASSETS)}\n"
        f"Strategy: {strategy}\n"
        f"Tiers: {', '.join(config.ENABLED_TIERS)}"
    )


async def notify_trade_fired(
    tier: str,
    side: str,
    entry_price: float,
    total_cost: float,
    market: str,
    fill_status: str,
    asset: str = "",
    position_size: float = 0.0,
) -> None:
    """Send trade fired notification."""
    # Extract time window from market name (e.g., "10:00AM-10:05AM ET")
    window = _extract_window(market)
    status_emoji = "\u2705" if fill_status == "FILLED" else "\u274c"
    asset_tag = f"[{asset}] " if asset else ""

    await send_alert_async(
        f"{status_emoji} <b>{asset_tag}FIRED {tier}</b> | {side} @ {entry_price:.2f}\n"
        f"Size: ${position_size:.2f} | Cost: ${total_cost:.2f} | {fill_status}\n"
        f"{window}"
    )


async def notify_trade_result(
    result: str,
    side: str,
    pnl: float,
    balance: float,
    market: str,
    asset: str = "",
) -> None:
    """Send settlement result notification."""
    emoji = "\U0001f4b0" if result == "WIN" else ("\U0001f6a8" if result == "LOSS" else "\u2753")
    window = _extract_window(market)
    asset_tag = f"[{asset}] " if asset else ""

    await send_alert_async(
        f"{emoji} <b>{asset_tag}{result}</b> | {side} | ${pnl:+.4f}\n"
        f"Balance: ${balance:.2f}\n"
        f"{window}"
    )


async def notify_error(error_msg: str) -> None:
    """Send error/alert notification."""
    # Truncate long errors for phone readability
    if len(error_msg) > 200:
        error_msg = error_msg[:197] + "..."

    await send_alert_async(
        f"\U0001f6a8 <b>ALERT</b>\n{error_msg}"
    )


async def notify_circuit_breaker(losses: int, pause_minutes: int) -> None:
    """Send circuit breaker alert."""
    await send_alert_async(
        f"\U0001f6a8 <b>CIRCUIT BREAKER</b>\n"
        f"{losses} losses in 1hr across all assets\n"
        f"Trading paused for {pause_minutes} minutes"
    )


async def notify_drawdown_stop(
    drawdown_pct: float, bankroll: float, peak: float
) -> None:
    """Send drawdown halt alert."""
    await send_alert_async(
        f"\U0001f6d1 <b>DRAWDOWN STOP</b>\n"
        f"Drawdown: {drawdown_pct:.1%}\n"
        f"Bankroll: ${bankroll:.2f} | Peak: ${peak:.2f}\n"
        f"Trading HALTED \u2014 manual restart required"
    )


async def notify_daily_summary(
    trades: int,
    wins: int,
    losses: int,
    net_pnl: float,
    balance: float,
    tier_summary: dict[str, Any] | None = None,
    per_asset: dict[str, dict] | None = None,
) -> None:
    """Send daily summary notification."""
    lines = [
        f"\U0001f4ca <b>Daily Summary</b>",
        f"Trades: {trades} | W:{wins} L:{losses}",
        f"Net P&L: ${net_pnl:+.4f}",
        f"Balance: ${balance:.2f}",
    ]

    if per_asset:
        for asset_name, data in per_asset.items():
            a_trades = data.get("trades", 0)
            a_pnl = data.get("pnl", 0)
            lines.append(f"  {asset_name}: {a_trades} trades, ${a_pnl:+.2f}")

    if tier_summary:
        t1 = tier_summary.get("T1", {})
        t2 = tier_summary.get("T2", {})
        t3 = tier_summary.get("T3", {})
        lines.append(
            f"Fires: T1={t1.get('fires', 0)} T2={t2.get('fires', 0)} T3={t3.get('fires', 0)}"
        )

    await send_alert_async("\n".join(lines))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _extract_window(market: str) -> str:
    """Extract time window from market name for concise display.

    'Bitcoin Up or Down - February 27, 10:00PM-10:05PM ET'
    -> '10:00PM-10:05PM ET'
    """
    parts = market.split(", ")
    if len(parts) >= 2:
        return parts[-1].strip()
    return market


def get_chat_id() -> str | None:
    """Get the chat_id from the most recent message to the bot.

    Run this after messaging your bot to find your chat_id.
    """
    if not config.TELEGRAM_BOT_TOKEN:
        print("Error: TELEGRAM_BOT_TOKEN not set in .env")
        return None

    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/getUpdates"
    try:
        resp = requests.get(url, timeout=10)
        data = resp.json()

        if not data.get("ok"):
            print(f"Error: {data}")
            return None

        results = data.get("result", [])
        if not results:
            print("No messages found. Please message your bot first, then run this again.")
            return None

        # Get the most recent message
        latest = results[-1]
        msg = latest.get("message", {})
        chat = msg.get("chat", {})
        chat_id = str(chat.get("id", ""))
        first_name = chat.get("first_name", "")
        username = chat.get("username", "")

        print(f"Found chat_id: {chat_id}")
        print(f"  Name: {first_name}")
        print(f"  Username: @{username}")
        print(f"\nAdd this to your .env:")
        print(f"  TELEGRAM_CHAT_ID={chat_id}")

        return chat_id

    except Exception as e:
        print(f"Error fetching updates: {e}")
        return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--get-chat-id":
        get_chat_id()
    elif len(sys.argv) > 1 and sys.argv[1] == "--test":
        if _is_configured():
            ok = send_alert("\U0001f3af <b>Test</b> | Sniper notifications working!")
            print(f"Sent: {ok}")
        else:
            print("Not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
    else:
        print("Usage:")
        print("  python notify.py --get-chat-id    Find your chat_id after messaging the bot")
        print("  python notify.py --test           Send a test notification")
