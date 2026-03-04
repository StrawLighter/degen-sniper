"""Find active crypto Up/Down markets on Polymarket.

These markets use predictable event slugs on the Gamma API:
    {asset}-updown-{duration}-{unix_timestamp}

Slug patterns (confirmed live):
    BTC: btc-updown-5m-{ts}  (every 300s)  +  btc-updown-15m-{ts} (every 900s)
    ETH: eth-updown-15m-{ts} (every 900s)
    SOL: sol-updown-15m-{ts} (every 900s)
    XRP: xrp-updown-15m-{ts} (every 900s)

Outcomes are "Up" / "Down" (not YES/NO).

Run standalone:
    python scanner.py
"""

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

import aiohttp

import config
from logger import log, log_error

# Slug templates — {asset}-updown-{duration}-{timestamp}
# 5m slugs use timestamps rounded to 300s, 15m use 900s
MARKET_SLUGS: list[dict[str, Any]] = [
    # Phase 1: BTC + ETH 5m markets
    {"asset": "BTC", "prefix": "btc-updown-5m", "interval": 300},
    {"asset": "ETH", "prefix": "eth-updown-5m", "interval": 300},
    # Future: 15m markets and other assets
    # {"asset": "BTC", "prefix": "btc-updown-15m", "interval": 900},
    # {"asset": "ETH", "prefix": "eth-updown-15m", "interval": 900},
    # {"asset": "SOL", "prefix": "sol-updown-15m", "interval": 900},
    # {"asset": "XRP", "prefix": "xrp-updown-15m", "interval": 900},
]


def _generate_slugs(now_ts: int) -> list[dict[str, Any]]:
    """Generate event slugs for upcoming market windows.

    For each asset/duration combo, generate slugs for the current
    and next few windows to catch markets approaching settlement.
    """
    slugs = []
    for template in MARKET_SLUGS:
        asset = template["asset"]
        if asset not in config.MARKET_ASSETS:
            continue

        prefix = template["prefix"]
        interval = template["interval"]

        # Round current time down to nearest interval boundary
        base_ts = (now_ts // interval) * interval

        # Check current window and a few upcoming ones
        for offset in range(-1, 4):
            ts = base_ts + (offset * interval)
            slug = f"{prefix}-{ts}"
            slugs.append({
                "slug": slug,
                "asset": asset,
                "prefix": prefix,
                "interval": interval,
                "window_ts": ts,
            })

    return slugs


def _parse_event_market(
    event_data: dict[str, Any], asset: str
) -> dict[str, Any] | None:
    """Parse a Gamma API event response into our market format."""
    markets = event_data.get("markets", [])
    if not markets:
        return None

    m = markets[0]
    question = m.get("question", "")
    condition_id = m.get("conditionId", "")
    end_date = m.get("endDate", "")
    active = m.get("active", False)
    closed = m.get("closed", True)

    # Skip closed or inactive markets
    if closed or not active:
        return None

    # Parse clobTokenIds
    clob_token_ids = m.get("clobTokenIds", "[]")
    if isinstance(clob_token_ids, str):
        try:
            clob_token_ids = json.loads(clob_token_ids)
        except json.JSONDecodeError:
            return None

    if not clob_token_ids or len(clob_token_ids) < 2:
        return None

    # Parse outcomes — should be ["Up", "Down"]
    outcomes = m.get("outcomes", [])
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except json.JSONDecodeError:
            outcomes = ["Up", "Down"]

    # Parse end time
    if not end_date:
        return None
    try:
        end_dt = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None

    now_utc = datetime.now(timezone.utc)
    seconds_remaining = (end_dt - now_utc).total_seconds()

    # Only return markets ending within 20 minutes and not already settled
    if seconds_remaining < 0 or seconds_remaining > 1200:
        return None

    # Parse current prices
    outcome_prices = m.get("outcomePrices", "[]")
    if isinstance(outcome_prices, str):
        try:
            outcome_prices = json.loads(outcome_prices)
        except json.JSONDecodeError:
            outcome_prices = []

    up_price = float(outcome_prices[0]) if len(outcome_prices) > 0 else 0.5
    down_price = float(outcome_prices[1]) if len(outcome_prices) > 1 else 0.5

    # Token mapping: first token = Up, second token = Down
    return {
        "asset": asset,
        "question": question,
        "condition_id": condition_id,
        "up_token_id": clob_token_ids[0],
        "down_token_id": clob_token_ids[1],
        "outcomes": outcomes,
        "up_price": up_price,
        "down_price": down_price,
        "end_time": end_dt.isoformat(),
        "seconds_remaining": round(seconds_remaining, 1),
    }


async def find_active_markets() -> list[dict[str, Any]]:
    """Query Gamma API for active Up/Down markets using slug-based lookup.

    Constructs predictable event slugs and queries the Gamma API
    events endpoint for each. Returns all open markets approaching
    settlement.
    """
    now_ts = int(time.time())
    slugs = _generate_slugs(now_ts)
    log.info(f"Scanning {len(slugs)} market slugs...")

    markets: list[dict[str, Any]] = []
    seen_conditions: set[str] = set()
    url = f"{config.GAMMA_API}/events"

    async with aiohttp.ClientSession() as session:
        for slug_info in slugs:
            slug = slug_info["slug"]
            asset = slug_info["asset"]

            try:
                params = {"slug": slug}
                async with session.get(
                    url,
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status != 200:
                        continue

                    data = await resp.json()
                    if not data:
                        continue

                    event = data[0] if isinstance(data, list) else data
                    parsed = _parse_event_market(event, asset)

                    if parsed and parsed["condition_id"] not in seen_conditions:
                        seen_conditions.add(parsed["condition_id"])
                        markets.append(parsed)
                        log.info(
                            f"  Found: {parsed['question']} | "
                            f"{parsed['seconds_remaining']:.0f}s left | "
                            f"Up={parsed['up_price']:.3f} Down={parsed['down_price']:.3f}"
                        )

            except asyncio.TimeoutError:
                continue
            except aiohttp.ClientError:
                continue
            except Exception as e:
                log_error(f"Error scanning slug {slug}", e)

    # Sort by seconds remaining (closest to settlement first)
    markets.sort(key=lambda m: m["seconds_remaining"])

    if not markets:
        log.info("No active Up/Down markets found")
    else:
        log.info(f"Found {len(markets)} active market(s)")

    return markets


async def _main() -> None:
    config.print_config()
    print()
    markets = await find_active_markets()
    print(f"\n=== Found {len(markets)} market(s) ===")
    for m in markets:
        print(json.dumps(m, indent=2))


if __name__ == "__main__":
    asyncio.run(_main())
