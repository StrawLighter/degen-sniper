"""Updated check_settlement() with auto-redemption — MERGE INTO orchestrator.py LATER.

Replaces the current check_settlement() in orchestrator.py.
Changes from v1:
    1. Uses on-chain CTF checks instead of Gamma API (geoblock-proof)
    2. Auto-redeems winning tokens → USDC.e after confirming WIN
    3. Logs redemption tx hash and amount to live_trades.csv

To merge:
    1. Add `from redeemer import check_and_redeem` to orchestrator.py imports
    2. Replace the check_settlement() function with this version
    3. Done — no other changes needed
"""

import asyncio

import config
import sniper
from logger import log, log_error, settle_live_trade
from redeemer import check_and_redeem, get_usdc_balance


async def check_settlement(
    condition_id: str,
    side_picked: str,
    entry_price: float,
    shares: float,
    total_cost: float,
    end_time: str,
) -> None:
    """Wait for market settlement, verify result on-chain, auto-redeem if won.

    Flow:
        1. Wait for settlement + buffer
        2. Check resolution on-chain via CTF (geoblock-proof)
        3. If WIN → auto-redeem tokens → USDC.e
        4. Update live_trades.csv with result, PnL, and redemption info
    """
    # Wait for settlement + buffer
    remaining = sniper._seconds_until(end_time)
    wait_secs = max(remaining + 15, 15)
    log.info(
        f"SETTLE | Waiting {wait_secs:.0f}s for settlement "
        f"(condition={condition_id[:16]}...)"
    )
    await asyncio.sleep(wait_secs)

    try:
        # Check resolution on-chain and auto-redeem if won
        tx_hash, amount_redeemed, result = await check_and_redeem(
            condition_id=condition_id,
            side_picked=side_picked,
            max_retries=5,      # Retry up to 5 times (oracle can be slow)
            retry_delay=15.0,   # 15s between retries
        )

        if result == "WIN":
            pnl = round(amount_redeemed - total_cost, 4)
            settle_live_trade(condition_id=condition_id, result="WIN", pnl=pnl)
            balance = get_usdc_balance()
            log.info(
                f"SETTLE | WIN + REDEEMED | {side_picked} | "
                f"cost=${total_cost:.4f} → redeemed=${amount_redeemed:.4f} | "
                f"pnl=${pnl:+.4f} | balance=${balance:.2f} | "
                f"tx={tx_hash[:16]}..."
            )

        elif result == "LOSS":
            pnl = round(-total_cost, 4)
            settle_live_trade(condition_id=condition_id, result="LOSS", pnl=pnl)
            log.info(
                f"SETTLE | LOSS | {side_picked} | "
                f"pnl=${pnl:+.4f} | condition={condition_id[:16]}..."
            )

        else:
            # UNRESOLVED after all retries
            log.warning(
                f"SETTLE | UNRESOLVED | {side_picked} | "
                f"condition={condition_id[:16]}... | "
                f"Will need manual redemption via: "
                f"python redeemer.py {condition_id}"
            )

    except Exception as e:
        log_error(f"SETTLE | Failed for {condition_id[:16]}...", e)
