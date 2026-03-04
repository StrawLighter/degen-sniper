"""One-time wallet setup: derive CLOB API keys + approve USDC allowance.

Run for each degen wallet:
    python setup_wallet.py <PRIVATE_KEY>

Outputs the .env values you need, then approves USDC spending.
"""

import sys
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import BalanceAllowanceParams, AssetType


CLOB_HOST = "https://clob.polymarket.com"
CHAIN_ID = 137


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python setup_wallet.py <PRIVATE_KEY>")
        print("  PRIVATE_KEY = your wallet's hex private key (no 0x prefix)")
        sys.exit(1)

    pk = sys.argv[1].strip().replace("0x", "")

    print(f"\n{'='*50}")
    print("DEGEN Wallet Setup")
    print(f"{'='*50}\n")

    # 1. Initialize client with private key
    print("[1] Connecting to Polymarket CLOB...")
    client = ClobClient(
        host=CLOB_HOST,
        key=pk,
        chain_id=CHAIN_ID,
        signature_type=0,
    )

    # 2. Derive API credentials
    print("[2] Deriving API credentials...")
    creds = client.create_or_derive_api_creds()
    client.set_api_creds(creds)
    print("    ✓ API credentials derived!\n")

    # 3. Print .env values
    print(f"{'='*50}")
    print("  COPY THESE INTO YOUR .env FILE:")
    print(f"{'='*50}")
    print(f"PRIVATE_KEY={pk}")
    print(f"CLOB_API_KEY={creds.api_key}")
    print(f"CLOB_SECRET={creds.api_secret}")
    print(f"CLOB_PASSPHRASE={creds.api_passphrase}")
    print(f"{'='*50}\n")

    # 4. Approve USDC allowance
    print("[3] Approving unlimited USDC allowance...")
    try:
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        resp = client.update_balance_allowance(params)
        print(f"    ✓ Allowance approved: {resp}")
    except Exception as e:
        print(f"    ✗ Allowance failed: {e}")
        print("    You may need to run this again or check POL balance for gas.")

    print("\n✓ Wallet setup complete! Copy the .env values above.\n")


if __name__ == "__main__":
    main()
