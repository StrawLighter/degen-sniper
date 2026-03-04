"""Telegram alert integration (Phase 2).

Sends trade notifications and daily P&L summaries to a Telegram chat.
Gracefully no-ops if TELEGRAM_BOT_TOKEN is not configured.

Usage:
    from monitor import send_alert, send_pnl_summary
    await send_alert("BUY YES @ 0.97 — BTC Up or Down")
    await send_pnl_summary()
"""

import aiohttp

import config
from logger import log, get_daily_pnl


def _is_configured() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)


async def send_alert(message: str) -> bool:
    """Send a message to the configured Telegram chat."""
    if not _is_configured():
        return False

    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": config.TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "Markdown",
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    return True
                log.warning(f"Telegram API returned {resp.status}")
                return False
    except Exception as e:
        log.warning(f"Telegram alert failed: {e}")
        return False


async def send_trade_alert(
    action: str,
    asset: str,
    side: str,
    price: float,
    expected_profit: float,
) -> bool:
    """Send a formatted trade alert."""
    emoji = {"BUY": "🟢", "DRY_RUN": "🔵", "SKIP": "⚪"}.get(action, "⚫")
    msg = (
        f"{emoji} *{action}* | {asset}\n"
        f"Side: {side} @ ${price:.4f}\n"
        f"Expected profit: ${expected_profit:.4f}"
    )
    return await send_alert(msg)


async def send_pnl_summary() -> bool:
    """Send daily P&L summary."""
    pnl = get_daily_pnl()
    msg = (
        f"📊 *Daily P&L Summary*\n"
        f"Date: {pnl['date']}\n"
        f"Trades: {pnl['trades']}\n"
        f"Total cost: ${pnl['cost']:.2f}\n"
        f"Total profit: ${pnl['profit']:.4f}\n"
        f"Net: ${pnl['net']:.4f}"
    )
    return await send_alert(msg)


if __name__ == "__main__":
    import asyncio

    async def _test():
        if _is_configured():
            await send_alert("🤖 Polymarket Sniper Bot — test alert")
            print("Alert sent!")
        else:
            print("Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env)")

    asyncio.run(_test())
