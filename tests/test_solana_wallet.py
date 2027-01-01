import unittest
from oobe_agent.solana_wallet import SolanaWalletManager
from oobe_agent.risk_guardrails import (
    RiskGuardrailEngine,
    ReserveFloorViolation,
    SingleTradeLimitExceeded,
    DailyVolumeLimitExceeded,
    SlippageViolation,
    RiskViolation,
)

class TestSolanaWalletManager(unittest.TestCase):
    """
    Tests for Solana wallet transactions, simulations, and Jupiter swaps.
    """

    def setUp(self):
        self.guardrails = RiskGuardrailEngine(min_sol_reserve=1.0, max_single_trade_sol=10.0)
        self.wallet = SolanaWalletManager(
            public_key="9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
            guardrails=self.guardrails
        )
        # Seed test balances
        self.wallet._balances = {"SOL": 15.0, "USDC": 1000.0, "BONK": 1000000.0}

    def test_balance_retrieval(self):
        self.assertEqual(self.wallet.get_balance("SOL"), 15.0)
        self.assertEqual(self.wallet.get_balance("USDC"), 1000.0)
        self.assertEqual(self.wallet.get_balance("NON_EXISTENT"), 0.0)

    def test_simulation_passes_and_calculates_fees(self):
        sim = self.wallet.simulate_transaction(
            transaction_type="TRANSFER",
            amount_sol=2.0,
            destination="Destination111111111111111111111111111111111"
        )
        self.assertEqual(sim["simulation_status"], "SUCCESS")
        self.assertGreater(sim["compute_units_consumed"], 0)
        self.assertAlmostEqual(sim["post_simulation_balance_sol"], 15.0 - 2.0 - 0.000005, places=5)

    def test_execute_sol_transfer_updates_balances_and_records_volume(self):
        initial_sol = self.wallet.get_balance("SOL")
        transfer_amt = 3.0
        res = self.wallet.execute_sol_transfer(
            destination_address="ValidDestinationAddress11111111111111111111",
            amount_sol=transfer_amt
        )
        self.assertEqual(res["status"], "CONFIRMED")
        self.assertAlmostEqual(self.wallet.get_balance("SOL"), initial_sol - transfer_amt - 0.000005, places=5)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), transfer_amt)

    def test_execute_jupiter_swap_sol_to_usdc(self):
        initial_sol = self.wallet.get_balance("SOL")
        initial_usdc = self.wallet.get_balance("USDC")
        swap_sol = 2.0

        res = self.wallet.execute_jupiter_swap(
            input_token="SOL",
            output_token="USDC",
            input_amount=swap_sol,
            slippage_bps=20
        )
        self.assertEqual(res["status"], "CONFIRMED")
        self.assertLess(self.wallet.get_balance("SOL"), initial_sol - swap_sol)
        self.assertGreater(self.wallet.get_balance("USDC"), initial_usdc)
        self.assertIn("JUP4_", res["signature"])

    def test_reject_swap_with_insufficient_balance(self):
        with self.assertRaises(ValueError):
            self.wallet.execute_jupiter_swap(
                input_token="SOL",
                output_token="USDC",
                input_amount=999.0  # Far more than available
            )

    def test_live_rpc_offline_graceful_handling(self):
        # Point to invalid/offline RPC to verify graceful None return
        offline_wallet = SolanaWalletManager(
            public_key="9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
            rpc_endpoint="http://127.0.0.1:9999/unreachable"
        )
        bal = offline_wallet.fetch_live_sol_balance(timeout_sec=0.1)
        self.assertIsNone(bal)

        blockhash = offline_wallet.fetch_live_blockhash(timeout_sec=0.1)
        self.assertIsNone(blockhash)

        summary = offline_wallet.get_portfolio_summary(query_live_rpc=True)
        self.assertIsNone(summary.get("live_onchain_sol"))

    def test_usdc_swap_enforces_single_trade_limit_without_mutation(self):
        """Non-SOL swap exceeding max_single_trade_sol in SOL-equivalent must fail cleanly."""
        self.wallet._balances["USDC"] = 5000.0
        before = self.wallet._balances.copy()
        # 2000 USDC / 180 USD per SOL = 11.1111 SOL eq. > 10.0 SOL limit
        with self.assertRaises(SingleTradeLimitExceeded):
            self.wallet.execute_jupiter_swap("USDC", "SOL", 2000.0, slippage_bps=20)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_usdc_swap_accumulates_rolling_24h_volume(self):
        """Non-SOL swaps must record consistent SOL-equivalent volume and enforce daily cap."""
        self.guardrails.max_daily_volume_sol = 10.0
        self.wallet._balances["USDC"] = 5000.0
        # 900 USDC = 5.0 SOL eq. at 180 USD/SOL
        self.wallet.execute_jupiter_swap("USDC", "SOL", 900.0, slippage_bps=20)
        self.assertAlmostEqual(self.guardrails.get_rolling_24h_volume(), 5.0, places=6)

        # Second 900 USDC brings volume to 10.0 SOL eq. -> allowed
        self.wallet.execute_jupiter_swap("USDC", "SOL", 900.0, slippage_bps=20)
        self.assertAlmostEqual(self.guardrails.get_rolling_24h_volume(), 10.0, places=6)

        # Third swap must fail without mutating balances or volume
        before = self.wallet._balances.copy()
        with self.assertRaises(DailyVolumeLimitExceeded):
            self.wallet.execute_jupiter_swap("USDC", "SOL", 180.0, slippage_bps=20)
        self.assertEqual(self.wallet._balances, before)
        self.assertAlmostEqual(self.guardrails.get_rolling_24h_volume(), 10.0, places=6)

    def test_bonk_swap_uses_real_sol_equivalent_valuation(self):
        """BONK swaps must enforce true SOL-equivalent notional instead of hardcoded 0.1."""
        # 70,000,000 BONK * 0.00003 / 180 = 11.6667 SOL eq. > 10.0 SOL limit
        self.wallet._balances["BONK"] = 100_000_000.0
        before = self.wallet._balances.copy()
        with self.assertRaises(SingleTradeLimitExceeded):
            self.wallet.execute_jupiter_swap("BONK", "USDC", 70_000_000.0, slippage_bps=20)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_non_sol_swap_only_debits_fee_from_sol_reserve(self):
        """Non-SOL swap should succeed when SOL covers reserve + fee even if notional > SOL balance."""
        # min_sol_reserve = 1.0, SOL = 1.05, swap 900 USDC = 5.0 SOL eq. (<= 10.0 cap)
        self.wallet._balances = {"SOL": 1.05, "USDC": 1000.0, "BONK": 0.0}
        res = self.wallet.execute_jupiter_swap("USDC", "SOL", 900.0, slippage_bps=20)
        self.assertEqual(res["status"], "CONFIRMED")
        self.assertAlmostEqual(self.wallet.get_balance("USDC"), 100.0, places=6)
        self.assertGreater(self.wallet.get_balance("SOL"), 1.05)

    def test_non_sol_swap_rejects_when_sol_cannot_cover_fee_above_reserve(self):
        """Non-SOL swap must fail if SOL balance minus swap fee drops below reserve floor."""
        self.wallet._balances = {"SOL": 1.0, "USDC": 1000.0, "BONK": 0.0}
        before = self.wallet._balances.copy()
        with self.assertRaises(ReserveFloorViolation):
            self.wallet.execute_jupiter_swap("USDC", "SOL", 180.0, slippage_bps=20)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_reject_negative_zero_and_non_finite_swaps(self):
        """Negative, zero, NaN, and infinite swap amounts must fail without mutation."""
        before = self.wallet._balances.copy()
        for bad in (-100.0, 0.0, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(RiskViolation):
                self.wallet.execute_jupiter_swap("USDC", "SOL", bad)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_reject_negative_slippage_on_swap(self):
        """Negative slippage on swap must raise SlippageViolation without mutation."""
        before = self.wallet._balances.copy()
        with self.assertRaises(SlippageViolation):
            self.wallet.execute_jupiter_swap("SOL", "USDC", 1.0, slippage_bps=-10)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_reject_invalid_token_pairs(self):
        """Same-token and unsupported-token swaps must fail before mutating state."""
        before = self.wallet._balances.copy()
        for src, dst in [("SOL", "SOL"), ("SOL", "UNKNOWN"), ("UNKNOWN", "SOL")]:
            with self.assertRaises(ValueError):
                self.wallet.execute_jupiter_swap(src, dst, 1.0)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_sol_transfer_fee_boundary(self):
        """SOL transfer must enforce reserve floor including transfer fee."""
        self.wallet._balances["SOL"] = 3.0
        before = self.wallet._balances.copy()
        # 3.0 - 2.0 - 0.000005 < 1.0 reserve floor -> FAIL
        with self.assertRaises(ReserveFloorViolation):
            self.wallet.execute_sol_transfer("ValidDestinationAddress11111111111111111111", 2.0)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_swap_rejects_output_balance_overflow_without_mutation(self):
        """Non-finite resulting destination balance must fail cleanly without mutating state."""
        self.wallet._balances["USDC"] = float("inf")
        before = self.wallet._balances.copy()
        with self.assertRaises(RiskViolation):
            self.wallet.execute_jupiter_swap("SOL", "USDC", 1.0, slippage_bps=20)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

    def test_swap_rolls_back_balances_if_ledger_recording_fails(self):
        """If record_executed_trade raises, balances must remain unchanged."""
        before = self.wallet._balances.copy()

        def boom(_amount: float) -> None:
            raise RuntimeError("ledger write failed")

        self.guardrails.record_executed_trade = boom
        with self.assertRaises(RuntimeError):
            self.wallet.execute_jupiter_swap("USDC", "SOL", 180.0, slippage_bps=20)
        self.assertEqual(self.wallet._balances, before)

    def test_swap_rejects_boolean_input_amount(self):
        """Boolean input_amount must be rejected without mutation."""
        before = self.wallet._balances.copy()
        for bad in (True, False):
            with self.assertRaises(RiskViolation):
                self.wallet.execute_jupiter_swap("USDC", "SOL", bad)
        self.assertEqual(self.wallet._balances, before)
        self.assertEqual(self.guardrails.get_rolling_24h_volume(), 0.0)

if __name__ == "__main__":
    unittest.main()
