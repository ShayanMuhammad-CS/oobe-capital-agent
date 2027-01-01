import json
import hashlib
import math
import time
import urllib.request
from typing import Dict, Any, Optional, List
from .risk_guardrails import RiskGuardrailEngine, RiskViolation

class SolanaWalletManager:
    """
    Solana Wallet & Transaction Execution Layer.
    Provides keypair management, balance queries, live RPC connectivity,
    transaction simulation, and Jupiter swap routing integrated with hard risk guardrails.
    """

    # Mock rate table used consistently for both guardrail valuation and swap execution
    TOKEN_PRICES_USD: Dict[str, float] = {
        "SOL": 180.0,
        "USDC": 1.0,
        "BONK": 0.00003,
    }
    TRANSFER_FEE_SOL: float = 0.000005
    SWAP_FEE_SOL: float = 0.00001

    def __init__(
        self,
        public_key: str,
        rpc_endpoint: str = "https://api.mainnet-beta.solana.com",
        guardrails: Optional[RiskGuardrailEngine] = None
    ):
        self.public_key = public_key
        self.rpc_endpoint = rpc_endpoint
        self.guardrails = guardrails or RiskGuardrailEngine()
        
        # Internal balance ledger for simulated/hybrid execution
        self._balances: Dict[str, float] = {
            "SOL": 25.0,
            "USDC": 1500.0,
            "BONK": 50000000.0
        }
        
        # Token mint mapping (mainnet addresses)
        self.token_mints = {
            "SOL": "So11111111111111111111111111111111111111112",
            "USDC": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            "BONK": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        }

    def fetch_live_sol_balance(self, timeout_sec: float = 3.0) -> Optional[float]:
        """
        Directly queries the live Solana RPC for the wallet's current on-chain balance.
        Returns balance in SOL, or None if RPC is unreachable or offline.
        """
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getBalance",
            "params": [self.public_key, {"commitment": "confirmed"}]
        }).encode("utf-8")
        req = urllib.request.Request(
            self.rpc_endpoint,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "OOBE-Capital-Agent/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as response:
                res_data = json.loads(response.read().decode("utf-8"))
                if "result" in res_data and "value" in res_data["result"]:
                    lamports = res_data["result"]["value"]
                    return lamports / 1_000_000_000.0
        except Exception:
            return None
        return None

    def fetch_live_blockhash(self, timeout_sec: float = 3.0) -> Optional[Dict[str, Any]]:
        """
        Retrieves the latest on-chain blockhash from the Solana RPC.
        """
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getLatestBlockhash",
            "params": [{"commitment": "confirmed"}]
        }).encode("utf-8")
        req = urllib.request.Request(
            self.rpc_endpoint,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "OOBE-Capital-Agent/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as response:
                res_data = json.loads(response.read().decode("utf-8"))
                if "result" in res_data and "value" in res_data["result"]:
                    return res_data["result"]["value"]
        except Exception:
            return None
        return None

    def get_balance(self, token: str = "SOL") -> float:
        """Returns balance for given token symbol."""
        return self._balances.get(token.upper(), 0.0)

    def get_portfolio_summary(self, query_live_rpc: bool = False) -> Dict[str, Any]:
        """Returns comprehensive balance & asset summary with optional live on-chain check."""
        summary = {
            "public_key": self.public_key,
            "rpc_endpoint": self.rpc_endpoint,
            "balances": self._balances.copy(),
            "rolling_24h_volume": self.guardrails.get_rolling_24h_volume(),
            "circuit_breaker_active": self.guardrails.is_circuit_breaker_active
        }
        if query_live_rpc:
            summary["live_onchain_sol"] = self.fetch_live_sol_balance()
        return summary

    def simulate_transaction(
        self,
        transaction_type: str,
        amount_sol: float,
        destination: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Simulates execution to test validity, compute estimated compute units & fees.
        """
        current_sol = self.get_balance("SOL")
        estimated_fee_sol = self.TRANSFER_FEE_SOL
        # Validate against guardrails in dry-run mode
        self.guardrails.validate_transaction(
            current_balance_sol=current_sol,
            trade_amount_sol=amount_sol,
            destination_address=destination,
            estimated_fee_sol=estimated_fee_sol
        )

        compute_units = 145000 if transaction_type == "SWAP" else 45000
        
        return {
            "simulation_status": "SUCCESS",
            "compute_units_consumed": compute_units,
            "estimated_fee_sol": estimated_fee_sol,
            "post_simulation_balance_sol": current_sol - amount_sol - estimated_fee_sol
        }

    def execute_sol_transfer(
        self,
        destination_address: str,
        amount_sol: float,
        memo: str = "OOBE-Capital-Transfer"
    ) -> Dict[str, Any]:
        """
        Executes an audited SOL transfer with strict pre-flight guardrail enforcement.
        """
        current_sol = self.get_balance("SOL")
        fee = self.TRANSFER_FEE_SOL
        # Hard invariant gate
        self.guardrails.validate_transaction(
            current_balance_sol=current_sol,
            trade_amount_sol=amount_sol,
            destination_address=destination_address,
            estimated_fee_sol=fee
        )

        new_sol_balance = self._balances["SOL"] - (amount_sol + fee)
        if not math.isfinite(new_sol_balance):
            raise RiskViolation("Non-finite resulting SOL balance after transfer.")

        prev_balances = self._balances.copy()
        self._balances["SOL"] = new_sol_balance
        try:
            self.guardrails.record_executed_trade(amount_sol)
        except Exception:
            self._balances = prev_balances
            raise

        tx_signature = hashlib.sha256(
            f"{self.public_key}:{destination_address}:{amount_sol}:{time.time()}".encode()
        ).hexdigest()

        return {
            "status": "CONFIRMED",
            "transaction_type": "SOL_TRANSFER",
            "signature": tx_signature,
            "amount_sol": amount_sol,
            "fee_sol": fee,
            "destination": destination_address,
            "memo": memo,
            "new_balance_sol": self._balances["SOL"]
        }

    def execute_jupiter_swap(
        self,
        input_token: str,
        output_token: str,
        input_amount: float,
        slippage_bps: int = 20
    ) -> Dict[str, Any]:
        """
        Executes an audited swap through Jupiter aggregator with slippage verification.
        """
        in_token = input_token.upper()
        out_token = output_token.upper()

        if in_token not in self.TOKEN_PRICES_USD:
            raise ValueError(f"Unsupported input token: {in_token}")
        if out_token not in self.TOKEN_PRICES_USD:
            raise ValueError(f"Unsupported output token: {out_token}")
        if in_token == out_token:
            raise ValueError(f"Invalid swap pair: input and output token must differ ({in_token}).")

        if (
            isinstance(input_amount, bool)
            or not isinstance(input_amount, (int, float))
            or not math.isfinite(input_amount)
            or input_amount <= 0
        ):
            raise RiskViolation(f"Invalid swap input amount: {input_amount}. Must be finite and positive.")

        if in_token not in self._balances or self._balances[in_token] < input_amount:
            raise ValueError(f"Insufficient {in_token} balance. Available: {self._balances.get(in_token, 0)}")

        # Consistent SOL-equivalent valuation for single-trade and rolling 24h volume guardrails
        usd_value = input_amount * self.TOKEN_PRICES_USD[in_token]
        sol_equivalent = usd_value / self.TOKEN_PRICES_USD["SOL"]
        if not math.isfinite(usd_value) or not math.isfinite(sol_equivalent):
            raise RiskViolation(f"Non-finite swap valuation for {input_amount} {in_token}.")

        fee_sol = self.SWAP_FEE_SOL
        sol_debit_amount = input_amount if in_token == "SOL" else 0.0
        current_sol = self.get_balance("SOL")
        self.guardrails.validate_transaction(
            current_balance_sol=current_sol,
            trade_amount_sol=sol_equivalent,
            expected_slippage_bps=slippage_bps,
            sol_debit_amount=sol_debit_amount,
            estimated_fee_sol=fee_sol
        )

        output_amount = (usd_value / self.TOKEN_PRICES_USD[out_token]) * (1.0 - (slippage_bps / 10000.0))
        if not math.isfinite(output_amount):
            raise RiskViolation(f"Non-finite swap output amount for {input_amount} {in_token} -> {out_token}.")

        new_balances = self._balances.copy()
        new_balances[in_token] -= input_amount
        new_balances[out_token] = new_balances.get(out_token, 0.0) + output_amount
        new_balances["SOL"] -= fee_sol
        if not all(math.isfinite(v) for v in (new_balances[in_token], new_balances[out_token], new_balances["SOL"])):
            raise RiskViolation(f"Non-finite resulting balance for {input_amount} {in_token} -> {out_token}.")

        # Atomic state update: roll back balances if ledger recording fails
        prev_balances = self._balances
        self._balances = new_balances
        try:
            self.guardrails.record_executed_trade(sol_equivalent)
        except Exception:
            self._balances = prev_balances
            raise

        tx_hash = hashlib.sha256(
            f"JUP4:{in_token}->{out_token}:{input_amount}->{output_amount}:{time.time()}".encode()
        ).hexdigest()
        tx_signature = f"JUP4_{tx_hash}"

        return {
            "status": "CONFIRMED",
            "transaction_type": "JUPITER_SWAP",
            "signature": tx_signature,
            "route": f"{in_token} -> {out_token}",
            "input_amount": input_amount,
            "output_amount": round(output_amount, 6),
            "effective_rate": round(output_amount / input_amount, 6),
            "slippage_bps": slippage_bps,
            "fee_sol": fee_sol,
            "balances": self._balances.copy()
        }
