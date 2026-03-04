"""Connection test — verify CLOB API credentials and connectivity."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import config
import scanner


def main() -> None:
    print("=" * 50)
    print("POLYMARKET CLOB CONNECTION TEST")
    print("=" * 50)

    # --- Check .env loaded ---
    print(f"\n[1] .env credentials loaded:")
    print(f"    PRIVATE_KEY:    {'Yes (' + config.PRIVATE_KEY[:6] + '...)' if config.PRIVATE_KEY else 'MISSING'}")
    print(f"    CLOB_API_KEY:   {'Yes (' + config.CLOB_API_KEY[:8] + '...)' if config.CLOB_API_KEY else 'MISSING'}")
    print(f"    CLOB_SECRET:    {'Yes' if config.CLOB_SECRET else 'MISSING'}")
    print(f"    CLOB_PASSPHRASE:{'Yes' if config.CLOB_PASSPHRASE else 'MISSING'}")

    if not config.PRIVATE_KEY:
        print("\n    FAIL: PRIVATE_KEY not set. Cannot proceed.")
        sys.exit(1)

    # --- Initialize client with pre-set creds ---
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import ApiCreds

    print(f"\n[2] Initializing ClobClient (chain={config.CHAIN_ID})...")
    client = ClobClient(
        config.CLOB_HOST,
        key=config.PRIVATE_KEY,
        chain_id=config.CHAIN_ID,
        signature_type=0,
    )

    if config.CLOB_API_KEY and config.CLOB_SECRET and config.CLOB_PASSPHRASE:
        client.set_api_creds(ApiCreds(
            api_key=config.CLOB_API_KEY,
            api_secret=config.CLOB_SECRET,
            api_passphrase=config.CLOB_PASSPHRASE,
        ))
        print("    Using pre-set API creds from .env")
    else:
        print("    Deriving API creds from private key...")
        client.set_api_creds(client.create_or_derive_api_creds())
        print("    Derived successfully")

    # --- Test 1: Basic connectivity ---
    print(f"\n[3] Testing basic connectivity (get_ok)...")
    try:
        ok = client.get_ok()
        print(f"    PASS: {ok}")
    except Exception as e:
        print(f"    FAIL: {e}")

    # --- Test 2: Authenticated ping ---
    print(f"\n[4] Testing authenticated ping (get_server_time)...")
    try:
        server_time = client.get_server_time()
        print(f"    PASS: Server time = {server_time}")
    except Exception as e:
        print(f"    FAIL: {e}")

    # --- Test 3: Fetch orderbook for live BTC 5m market ---
    print(f"\n[5] Fetching live BTC 5m market orderbook...")
    try:
        markets = asyncio.run(scanner.find_active_markets())
        if not markets:
            print("    WARN: No active BTC 5m markets right now (between windows)")
        else:
            m = markets[0]
            print(f"    Found: {m['question']} | {m['seconds_remaining']:.0f}s left")
            token_id = m["up_token_id"]
            try:
                book = client.get_order_book(token_id)
                bids = book.get("bids", []) if isinstance(book, dict) else []
                asks = book.get("asks", []) if isinstance(book, dict) else []
                print(f"    PASS: Orderbook fetched — {len(bids)} bids, {len(asks)} asks")
                if asks:
                    best_ask = min(float(a.get("price", 1)) for a in asks)
                    print(f"    Best ask (Up): ${best_ask:.4f}")
                if bids:
                    best_bid = max(float(b.get("price", 0)) for b in bids)
                    print(f"    Best bid (Up): ${best_bid:.4f}")
            except Exception as e:
                print(f"    FAIL (orderbook): {e}")
    except Exception as e:
        print(f"    FAIL (scanner): {e}")

    # --- Test 4: USDC balance ---
    print(f"\n[6] Checking USDC balance...")
    try:
        from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
        bal = client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        print(f"    PASS: {bal}")
    except Exception as e:
        print(f"    FAIL: {e}")

    print(f"\n{'=' * 50}")
    print("CONNECTION TEST COMPLETE")
    print(f"{'=' * 50}")


if __name__ == "__main__":
    main()
