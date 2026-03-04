"""Tests for redeemer.py — on-chain resolution checks and redemption logic."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

# We test the logic, not actual on-chain calls
import redeemer


class TestIsResolvedOnchain:
    """Test on-chain resolution detection."""

    @patch("redeemer._get_web3")
    def test_unresolved_condition(self, mock_web3):
        """payoutDenominator=0 means unresolved."""
        w3 = MagicMock()
        ctf = MagicMock()
        w3.eth.contract.return_value = ctf
        ctf.functions.payoutDenominator.return_value.call.return_value = 0
        mock_web3.return_value = (w3, MagicMock())

        resolved, winner = redeemer.is_resolved_onchain("0xabc123")
        assert resolved is False
        assert winner == ""

    @patch("redeemer._get_web3")
    def test_down_wins(self, mock_web3):
        """Down wins when payoutNumerators[1] > [0]."""
        w3 = MagicMock()
        ctf = MagicMock()
        w3.eth.contract.return_value = ctf
        ctf.functions.payoutDenominator.return_value.call.return_value = 1

        def payout_numerators(cid, idx):
            mock = MagicMock()
            mock.call.return_value = 0 if idx == 0 else 1  # Up=0, Down=1
            return mock

        ctf.functions.payoutNumerators = MagicMock(side_effect=payout_numerators)
        mock_web3.return_value = (w3, MagicMock())

        resolved, winner = redeemer.is_resolved_onchain("0xabc123")
        assert resolved is True
        assert winner == "Down"

    @patch("redeemer._get_web3")
    def test_up_wins(self, mock_web3):
        """Up wins when payoutNumerators[0] > [1]."""
        w3 = MagicMock()
        ctf = MagicMock()
        w3.eth.contract.return_value = ctf
        ctf.functions.payoutDenominator.return_value.call.return_value = 1

        def payout_numerators(cid, idx):
            mock = MagicMock()
            mock.call.return_value = 1 if idx == 0 else 0  # Up=1, Down=0
            return mock

        ctf.functions.payoutNumerators = MagicMock(side_effect=payout_numerators)
        mock_web3.return_value = (w3, MagicMock())

        resolved, winner = redeemer.is_resolved_onchain("0xabc123")
        assert resolved is True
        assert winner == "Up"


class TestCheckAndRedeem:
    """Test the async check_and_redeem flow."""

    def test_win_triggers_redemption(self):
        """WIN should call redeem_position and return results."""
        with patch("redeemer.is_resolved_onchain", return_value=(True, "Down")), \
             patch("redeemer.redeem_position", return_value=("0xdeadbeef", 1.052)) as mock_redeem:
            result = asyncio.get_event_loop().run_until_complete(
                redeemer.check_and_redeem("0xabc", "Down", max_retries=1)
            )
            assert result == ("0xdeadbeef", 1.052, "WIN")
            mock_redeem.assert_called_once_with("0xabc")

    def test_loss_skips_redemption(self):
        """LOSS should not call redeem_position."""
        with patch("redeemer.is_resolved_onchain", return_value=(True, "Up")), \
             patch("redeemer.redeem_position") as mock_redeem:
            result = asyncio.get_event_loop().run_until_complete(
                redeemer.check_and_redeem("0xabc", "Down", max_retries=1)
            )
            assert result == ("", 0.0, "LOSS")
            mock_redeem.assert_not_called()

    def test_unresolved_retries(self):
        """Should retry when condition isn't resolved yet."""
        call_count = 0

        def mock_resolved(cid):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                return (False, "")
            return (True, "Down")

        with patch("redeemer.is_resolved_onchain", side_effect=mock_resolved), \
             patch("redeemer.redeem_position", return_value=("0xbeef", 1.0)):
            result = asyncio.get_event_loop().run_until_complete(
                redeemer.check_and_redeem(
                    "0xabc", "Down", max_retries=5, retry_delay=0.01
                )
            )
            assert result[2] == "WIN"
            assert call_count == 3  # Resolved on 3rd try

    def test_unresolved_gives_up(self):
        """Should return UNRESOLVED after max_retries."""
        with patch("redeemer.is_resolved_onchain", return_value=(False, "")):
            result = asyncio.get_event_loop().run_until_complete(
                redeemer.check_and_redeem(
                    "0xabc", "Down", max_retries=2, retry_delay=0.01
                )
            )
            assert result == ("", 0.0, "UNRESOLVED")


class TestRedeemPosition:
    """Test the on-chain redemption call."""

    @patch("redeemer._get_web3")
    @patch("redeemer.get_usdc_balance")
    def test_successful_redemption(self, mock_balance, mock_web3):
        """Successful redeem returns tx hash and amount."""
        mock_balance.side_effect = [2.0, 3.05]  # before, after

        w3 = MagicMock()
        account = MagicMock()
        account.address = "0x4Eb50a9E48BaED6563C6d2aFb98DAf130e07ab87"

        # Mock transaction flow
        w3.eth.get_transaction_count.return_value = 5
        w3.eth.gas_price = 30_000_000_000
        w3.to_wei.return_value = 30_000_000_000
        w3.eth.contract.return_value.functions.redeemPositions.return_value \
            .build_transaction.return_value = {"mock": "tx"}
        account.sign_transaction.return_value.raw_transaction = b"\x00"
        w3.eth.send_raw_transaction.return_value = bytes.fromhex("ab" * 32)
        w3.eth.wait_for_transaction_receipt.return_value = {
            "status": 1,
            "gasUsed": 102000,
        }

        mock_web3.return_value = (w3, account)

        tx_hash, amount = redeemer.redeem_position("0x1c45b4e3" + "00" * 28)
        assert amount == 1.05  # 3.05 - 2.0
        assert len(tx_hash) > 0

    @patch("redeemer._get_web3")
    @patch("redeemer.get_usdc_balance")
    def test_reverted_redemption(self, mock_balance, mock_web3):
        """Reverted tx returns tx hash but 0 amount."""
        mock_balance.side_effect = [2.0]

        w3 = MagicMock()
        account = MagicMock()
        account.address = "0x4Eb50a9E48BaED6563C6d2aFb98DAf130e07ab87"

        w3.eth.get_transaction_count.return_value = 5
        w3.eth.gas_price = 30_000_000_000
        w3.to_wei.return_value = 30_000_000_000
        w3.eth.contract.return_value.functions.redeemPositions.return_value \
            .build_transaction.return_value = {"mock": "tx"}
        account.sign_transaction.return_value.raw_transaction = b"\x00"
        w3.eth.send_raw_transaction.return_value = bytes.fromhex("cd" * 32)
        w3.eth.wait_for_transaction_receipt.return_value = {
            "status": 0,  # REVERTED
            "gasUsed": 50000,
        }

        mock_web3.return_value = (w3, account)

        tx_hash, amount = redeemer.redeem_position("0x1c45b4e3" + "00" * 28)
        assert amount == 0.0
        assert len(tx_hash) > 0
