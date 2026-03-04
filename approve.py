"""One-time USDC allowance approval on Polygon.

Run once before any trading:
    python approve.py
"""

import sys
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
import config


def main() -> None:
    if not config.PRIVATE_KEY:
        print("ERROR: PRIVATE_KEY not set in .env")
        sys.exit(1)

    print(f"Initializing ClobClient on chain {config.CHAIN_ID}...")
    print(f"Host: {config.CLOB_HOST}")

    try:
        client = ClobClient(
            host=config.CLOB_HOST,
            key=config.PRIVATE_KEY,
            chain_id=config.CHAIN_ID,
            signature_type=0,
        )

        # Derive and set API credentials
        client.set_api_creds(client.create_or_derive_api_creds())
        print("API credentials derived successfully.")

        # Update balance allowance for USDC (collateral)
        print("Setting USDC allowance for Polymarket CTF Exchange...")
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        resp = client.update_balance_allowance(params)
        print(f"Allowance approved successfully: {resp}")
    except Exception as e:
        print(f"ERROR: Allowance approval failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
