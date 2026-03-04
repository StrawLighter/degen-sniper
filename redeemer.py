"""Auto-redeem winning conditional tokens → USDC.e after market settlement.

Standalone module — import into orchestrator's check_settlement() flow.

These BTC Up/Down 5-min markets are standard binary (NOT neg-risk).
Redemption goes directly through the Conditional Tokens Framework (CTF).

Usage (standalone test):
    cd /Users/sirlightbourne/polymarket-sniper
    source venv/bin/activate
    python redeemer.py <condition_id>

Integration (in orchestrator.py):
    from redeemer import check_and_redeem
    # After confirming a WIN in check_settlement():
    tx_hash, amount = await check_and_redeem(condition_id, side_picked, token_ids)
"""

import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from web3 import Web3
from eth_account import Account

import config
from logger import log, log_error

# --- Contracts ---
CTF_ADDRESS = Web3.to_checksum_address("0x4D97DCd97eC945f40cF65F87097ACe5EA0476045")
USDC_E = Web3.to_checksum_address("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")

# --- RPC ---
RPC_URL = "https://polygon-bor-rpc.publicnode.com"

# --- Minimal ABIs ---
CTF_ABI = [
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "indexSets", "type": "uint256[]"},
        ],
        "name": "redeemPositions",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "account", "type": "address"},
            {"name": "id", "type": "uint256"},
        ],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "conditionId", "type": "bytes32"},
            {"name": "index", "type": "uint256"},
        ],
        "name": "payoutNumerators",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "conditionId", "type": "bytes32"}],
        "name": "payoutDenominator",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
]

USDC_ABI = [
    {
        "inputs": [{"name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
]

# Thread pool for running sync web3 calls from async context
_executor = ThreadPoolExecutor(max_workers=2)


# ---------------------------------------------------------------------------
# Core web3 setup (lazy-init, reusable)
# ---------------------------------------------------------------------------

_w3: Web3 | None = None
_account: Any = None


def _get_web3() -> tuple[Web3, Any]:
    """Lazy-init web3 connection and account."""
    global _w3, _account
    if _w3 is None or not _w3.is_connected():
        _w3 = Web3(Web3.HTTPProvider(RPC_URL))
        if not _w3.is_connected():
            raise ConnectionError(f"Cannot connect to RPC: {RPC_URL}")
    if _account is None:
        if not config.PRIVATE_KEY:
            raise ValueError("No PRIVATE_KEY in .env")
        _account = Account.from_key(config.PRIVATE_KEY)
    return _w3, _account


# ---------------------------------------------------------------------------
# On-chain checks (geoblock-proof — uses RPC, not Polymarket APIs)
# ---------------------------------------------------------------------------

def is_resolved_onchain(condition_id: str) -> tuple[bool, str]:
    """Check if a condition is resolved on-chain via CTF.

    Returns (is_resolved, winning_side).
    winning_side is "Up" (index 0) or "Down" (index 1) or "" if unresolved.
    """
    w3, _ = _get_web3()
    ctf = w3.eth.contract(address=CTF_ADDRESS, abi=CTF_ABI)
    cid_bytes = bytes.fromhex(condition_id.replace("0x", ""))

    denom = ctf.functions.payoutDenominator(cid_bytes).call()
    if denom == 0:
        return False, ""

    num_up = ctf.functions.payoutNumerators(cid_bytes, 0).call()
    num_down = ctf.functions.payoutNumerators(cid_bytes, 1).call()

    if num_down > num_up:
        return True, "Down"
    elif num_up > num_down:
        return True, "Up"
    else:
        # Edge case: equal payouts (shouldn't happen for binary Up/Down)
        return True, "Up"


def get_token_balance(token_id: int) -> int:
    """Get ERC1155 balance of a specific token for our wallet."""
    w3, account = _get_web3()
    ctf = w3.eth.contract(address=CTF_ADDRESS, abi=CTF_ABI)
    return ctf.functions.balanceOf(account.address, token_id).call()


def get_usdc_balance() -> float:
    """Get USDC.e balance for our wallet (human-readable)."""
    w3, account = _get_web3()
    usdc = w3.eth.contract(address=USDC_E, abi=USDC_ABI)
    raw = usdc.functions.balanceOf(account.address).call()
    return raw / 1e6


# ---------------------------------------------------------------------------
# Redemption
# ---------------------------------------------------------------------------

def redeem_position(condition_id: str) -> tuple[str, float]:
    """Redeem winning tokens for a resolved condition.

    Calls CTF.redeemPositions(USDC.e, bytes32(0), conditionId, [1, 2]).
    The CTF burns any tokens we hold for this condition and pays out
    USDC.e for the winning side.

    Args:
        condition_id: The market's condition_id (hex string with 0x prefix)

    Returns:
        (tx_hash, amount_redeemed) — tx_hash is hex string, amount is USDC.e
        Returns ("", 0.0) if nothing to redeem or on error.
    """
    w3, account = _get_web3()
    ctf = w3.eth.contract(address=CTF_ADDRESS, abi=CTF_ABI)
    wallet = account.address

    cid_bytes = bytes.fromhex(condition_id.replace("0x", ""))
    parent_collection_id = b'\x00' * 32  # bytes32(0) for top-level
    index_sets = [1, 2]  # Both outcomes for binary market

    # Check USDC.e balance before to calculate actual payout
    usdc_before = get_usdc_balance()

    try:
        tx = ctf.functions.redeemPositions(
            USDC_E,
            parent_collection_id,
            cid_bytes,
            index_sets,
        ).build_transaction({
            "from": wallet,
            "nonce": w3.eth.get_transaction_count(wallet),
            "gas": 200_000,
            "maxFeePerGas": w3.eth.gas_price * 2,
            "maxPriorityFeePerGas": w3.to_wei(30, "gwei"),
            "chainId": 137,
        })
        signed = account.sign_transaction(tx)
        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
        tx_hex = tx_hash.hex()

        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

        if receipt["status"] == 1:
            usdc_after = get_usdc_balance()
            amount = round(usdc_after - usdc_before, 6)
            log.info(
                f"REDEEM | ✓ condition={condition_id[:16]}... | "
                f"tx={tx_hex[:16]}... | +${amount:.6f} USDC.e | "
                f"gas={receipt['gasUsed']}"
            )
            return tx_hex, amount
        else:
            log_error(
                f"REDEEM | ✗ REVERTED condition={condition_id[:16]}... | "
                f"tx={tx_hex}"
            )
            return tx_hex, 0.0

    except Exception as e:
        log_error(f"REDEEM | Failed for {condition_id[:16]}...", e)
        return "", 0.0


# ---------------------------------------------------------------------------
# Async wrapper (for use in orchestrator's async check_settlement)
# ---------------------------------------------------------------------------

async def check_and_redeem(
    condition_id: str,
    side_picked: str,
    max_retries: int = 3,
    retry_delay: float = 10.0,
) -> tuple[str, float, str]:
    """Check resolution on-chain and redeem if we won.

    Geoblock-proof: uses RPC reads (not Gamma/CLOB API) to check resolution.
    Retries if condition isn't resolved yet (oracle delay).

    Args:
        condition_id: Market condition_id (hex with 0x)
        side_picked: "Up" or "Down" — the side we bought
        max_retries: Number of times to retry if not yet resolved
        retry_delay: Seconds between retries

    Returns:
        (tx_hash, amount_redeemed, result) where result is "WIN", "LOSS", or "UNRESOLVED"
    """
    loop = asyncio.get_event_loop()

    for attempt in range(max_retries):
        try:
            resolved, winning_side = await loop.run_in_executor(
                _executor, is_resolved_onchain, condition_id
            )
        except Exception as e:
            log_error(f"REDEEM | Resolution check failed (attempt {attempt+1})", e)
            if attempt < max_retries - 1:
                await asyncio.sleep(retry_delay)
            continue

        if not resolved:
            log.info(
                f"REDEEM | Not resolved yet (attempt {attempt+1}/{max_retries}) | "
                f"condition={condition_id[:16]}..."
            )
            if attempt < max_retries - 1:
                await asyncio.sleep(retry_delay)
            continue

        # Resolved — check if we won
        won = winning_side == side_picked

        if won:
            log.info(
                f"REDEEM | WIN confirmed on-chain | {side_picked} won | "
                f"condition={condition_id[:16]}..."
            )
            tx_hash, amount = await loop.run_in_executor(
                _executor, redeem_position, condition_id
            )
            return tx_hash, amount, "WIN"
        else:
            log.info(
                f"REDEEM | LOSS confirmed on-chain | picked={side_picked} "
                f"winner={winning_side} | condition={condition_id[:16]}..."
            )
            return "", 0.0, "LOSS"

    log.warning(f"REDEEM | Unresolved after {max_retries} attempts | {condition_id[:16]}...")
    return "", 0.0, "UNRESOLVED"


# ---------------------------------------------------------------------------
# Standalone CLI — test redemption for a specific condition
# ---------------------------------------------------------------------------

def _cli_redeem(condition_id: str) -> None:
    """CLI entry point: check and redeem a single condition."""
    w3, account = _get_web3()
    wallet = account.address

    print(f"Wallet:  {wallet}")
    print(f"RPC:     {RPC_URL}")
    print(f"Balance: ${get_usdc_balance():.6f} USDC.e")

    resolved, winning_side = is_resolved_onchain(condition_id)
    print(f"\nCondition: {condition_id}")
    print(f"Resolved:  {resolved}")
    print(f"Winner:    {winning_side or 'N/A'}")

    if not resolved:
        print("→ Not resolved yet. Cannot redeem.")
        return

    print(f"\n→ Redeeming...")
    tx_hash, amount = redeem_position(condition_id)

    if tx_hash and amount > 0:
        print(f"✓ Redeemed ${amount:.6f} USDC.e | tx: {tx_hash}")
        print(f"  New balance: ${get_usdc_balance():.6f}")
    elif tx_hash:
        print(f"✗ Tx sent but reverted: {tx_hash}")
    else:
        print("✗ Redemption failed")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python redeemer.py <condition_id>")
        print("       python redeemer.py --check-all  (check today's pending trades)")
        sys.exit(1)

    arg = sys.argv[1]

    if arg == "--check-all":
        # Check all PENDING trades from live_trades.csv
        import csv
        csv_path = config.LIVE_TRADES_CSV
        if not csv_path.exists():
            print("No live_trades.csv found.")
            sys.exit(0)

        with open(csv_path) as f:
            reader = csv.DictReader(f)
            pending = [r for r in reader if r.get("result") == "PENDING"]

        if not pending:
            print("No PENDING trades.")
            sys.exit(0)

        print(f"Found {len(pending)} PENDING trade(s):\n")
        for row in pending:
            cid = row.get("condition_id", "")
            side = row.get("side", "?")
            print(f"  {row.get('market', '?')} | {side} | condition={cid[:18]}...")
            _cli_redeem(cid)
            print()
    else:
        _cli_redeem(arg)
