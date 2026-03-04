"""Redeem winning conditional tokens from resolved Polymarket standard binary markets.

These BTC Up/Down 5-min markets are NOT neg-risk. Redeem directly via the
Conditional Tokens Framework (CTF) contract.

Flow:
    1. For each resolved market, call CTF.redeemPositions(collateral, parentId, conditionId, indexSets)
    2. Winning ERC1155 tokens are burned → USDC.e is sent to wallet

Usage:
    cd /Users/sirlightbourne/polymarket-sniper
    source venv/bin/activate
    python redeem.py
"""

import sys
import time

from web3 import Web3
from eth_account import Account

import config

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


def main():
    # --- Setup ---
    if not config.PRIVATE_KEY:
        print("ERROR: No PRIVATE_KEY in .env")
        sys.exit(1)

    w3 = Web3(Web3.HTTPProvider(RPC_URL))
    if not w3.is_connected():
        print(f"ERROR: Cannot connect to {RPC_URL}")
        sys.exit(1)

    account = Account.from_key(config.PRIVATE_KEY)
    wallet = account.address
    print(f"Wallet: {wallet}")
    print(f"Chain ID: {w3.eth.chain_id}")

    ctf = w3.eth.contract(address=CTF_ADDRESS, abi=CTF_ABI)

    # --- Check USDC.e balance before ---
    usdc_bal_before = _usdc_balance(w3, wallet)
    print(f"\nUSDC.e balance BEFORE: ${usdc_bal_before:.6f}")

    # --- Our 3 winning trades — all on the Down side ---
    trades = [
        {
            "label": "Trade 1: 9:50 AM Down @ $0.95",
            "condition_id": "0x1c45b4e3a3191b28f9ae003697d194ba3d65429ad9353d431f0bfd01f5c91220",
            "down_token_id": 113746643708723827291946210435414710178119152256297650495287562363073026277267,
            "up_token_id": 48410031919961894899507123578312374597882401821654499971354117271454416092301,
        },
        {
            "label": "Trade 2: 11:10 AM Down @ $0.93",
            "condition_id": "0x41d6cee8ef86b044c26509dc7d35e68b2a3bafba57e4b788130faf3aefc6677d",
            "down_token_id": 79955857385139525943973345270486844437128633687263435527876521121931534624020,
            "up_token_id": 5266269172930079658919782611795970909941767623896070676985760167540871658008,
        },
        {
            "label": "Trade 3: 1:15 PM Down @ $0.97",
            "condition_id": "0x12903026e436a270fa362687a2125f1ab945842553a07df016e41de15aeeffc1",
            "down_token_id": 26607970020344009488042800946655689163256880903432228270498775187235845070512,
            "up_token_id": 38522500099679021559225181891480525329352010412665598338521177772171180399677,
        },
    ]

    total_redeemed = 0

    for trade in trades:
        label = trade["label"]
        cid_bytes = bytes.fromhex(trade["condition_id"][2:])

        # Verify condition is resolved
        denom = ctf.functions.payoutDenominator(cid_bytes).call()
        if denom == 0:
            print(f"\n--- {label} ---")
            print(f"  ✗ NOT RESOLVED YET. Skipping.")
            continue

        num_up = ctf.functions.payoutNumerators(cid_bytes, 0).call()
        num_down = ctf.functions.payoutNumerators(cid_bytes, 1).call()

        # Check token balances
        down_bal = ctf.functions.balanceOf(wallet, trade["down_token_id"]).call()
        up_bal = ctf.functions.balanceOf(wallet, trade["up_token_id"]).call()

        print(f"\n--- {label} ---")
        print(f"  Condition: {trade['condition_id'][:18]}...")
        print(f"  Resolution: Up={num_up}/{denom}, Down={num_down}/{denom}")
        print(f"  Up balance:   {up_bal} ({up_bal / 1e6:.6f} shares)")
        print(f"  Down balance: {down_bal} ({down_bal / 1e6:.6f} shares)")

        if down_bal == 0 and up_bal == 0:
            print("  → Already redeemed or no balance. Skipping.")
            continue

        payout = down_bal / 1e6  # Winning Down tokens pay 1:1

        print(f"  → Redeeming via CTF.redeemPositions → ~${payout:.6f} USDC.e")

        # CTF.redeemPositions(collateral, parentCollectionId, conditionId, indexSets)
        # indexSets: [1, 2] for binary markets
        #   1 = bitmask for outcome 0 (Up)
        #   2 = bitmask for outcome 1 (Down)
        # The CTF automatically handles which outcomes you hold and pays accordingly
        try:
            parent_collection_id = b'\x00' * 32  # bytes32(0)
            index_sets = [1, 2]  # Both outcome slots for binary

            tx = ctf.functions.redeemPositions(
                USDC_E,
                parent_collection_id,
                cid_bytes,
                index_sets,
            ).build_transaction({
                "from": wallet,
                "nonce": w3.eth.get_transaction_count(wallet),
                "gas": 300_000,
                "maxFeePerGas": w3.eth.gas_price * 2,
                "maxPriorityFeePerGas": w3.to_wei(30, "gwei"),
                "chainId": 137,
            })
            signed = account.sign_transaction(tx)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            print(f"  Tx: {tx_hash.hex()}")
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

            if receipt["status"] == 1:
                print(f"  ✓ Redeemed! Gas used: {receipt['gasUsed']}")
                total_redeemed += payout
            else:
                print(f"  ✗ REVERTED! Check tx on Polygonscan.")
        except Exception as e:
            print(f"  ✗ Error: {e}")

    # --- Final balance ---
    time.sleep(2)
    usdc_bal_after = _usdc_balance(w3, wallet)
    print(f"\n{'='*50}")
    print(f"USDC.e balance BEFORE: ${usdc_bal_before:.6f}")
    print(f"USDC.e balance AFTER:  ${usdc_bal_after:.6f}")
    print(f"Net change:            ${usdc_bal_after - usdc_bal_before:+.6f}")
    print(f"Total redeemed:        ~${total_redeemed:.6f}")
    print(f"{'='*50}")


def _usdc_balance(w3: Web3, wallet: str) -> float:
    """Read USDC.e balance via raw call."""
    usdc_abi = [
        {
            "inputs": [{"name": "account", "type": "address"}],
            "name": "balanceOf",
            "outputs": [{"name": "", "type": "uint256"}],
            "stateMutability": "view",
            "type": "function",
        }
    ]
    usdc = w3.eth.contract(address=USDC_E, abi=usdc_abi)
    raw = usdc.functions.balanceOf(Web3.to_checksum_address(wallet)).call()
    return raw / 1e6


if __name__ == "__main__":
    main()
