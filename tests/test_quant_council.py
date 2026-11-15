"""Phase 7: Comprehensive Stress Testing, Expectancy Gate, Drawdown Risk & Telemetry Suite (`tests/test_quant_council.py`).

Covers:
1. Extreme market volatility shock (`ATR > 1.5%` of price) triggering immediate fail-safe `"REJECT"`.
2. Missing, empty, or truncated data feeds (`None`, `[]`, `< 3` bars) triggering fail-safe `"REJECT"` without crashing.
3. Zero-volume / illiquid bars (`volume == 0`) triggering immediate fail-safe `"REJECT"`.
4. Institutional Expectancy Gate ($E \ge 0.35\text{R}$) rejecting sub-par setups ($E < 0.35\text{R}$).
5. Simulated drawdown & 2% compounding risk limits mathematically rejecting trades when 1-lot risk exceeds 2% of live `current_equity`, and scaling lots when equity compounds.
6. `/api/analytics/live` aggregation of historical trade performance, win rate, profit factor, drawdown, slippage, and structured JSON telemetry logs.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
import sys
import unittest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agents.council_orchestrator import (
    DeterministicAuditCouncilOrchestrator,
    compute_dynamic_position_sizing,
)
from broker_executor import BrokerExecutor
from core.telemetry import get_recent_telemetry_events
from data_feed import build_candle_dataframe
import main
from quant_engine import QuantEngine
from services.redis_client import MemorystoreRedisClient


class TestQuantCouncilStressAndHardening(unittest.TestCase):
    """Production stress tests for QuantEngine, DeterministicAuditCouncilOrchestrator, and Live Analytics."""

    def setUp(self) -> None:
        self.orchestrator = DeterministicAuditCouncilOrchestrator(use_live_llm=False)
        self.quant = QuantEngine(symbol="CRUDEOILM")

    def test_zero_volume_bars_trigger_failsafe_reject(self) -> None:
        """Zero-volume bars must trigger immediate fail-safe REJECT in QuantEngine and Council."""
        zero_vol_rows = [
            {"timestamp": f"2026-11-14T10:{i:02d}:00+05:30", "open": 6200.0 + i, "high": 6205.0 + i, "low": 6198.0 + i, "close": 6204.0 + i, "volume": 0.0, "oi": 1000.0}
            for i in range(10)
        ]
        df = build_candle_dataframe(zero_vol_rows)
        snapshot = self.quant.evaluate_frame(df, symbol="CRUDEOILM")

        self.assertEqual(snapshot.regime, "ZERO_VOLUME_ILLIQUID")
        self.assertEqual(snapshot.signal, "NO_TRADE")
        self.assertFalse(snapshot.passes_expectancy_gate)
        self.assertEqual(snapshot.expectancy_r, 0.0)

        audit = self.orchestrator.audit(snapshot, symbol="CRUDEOILM", current_equity_inr=20000.0)
        self.assertEqual(audit["decision"], "REJECT")
        self.assertFalse(audit["approved"])
        self.assertFalse(audit["unanimous_consensus"])
        self.assertEqual(audit["quant_audit"]["vote"], "REJECT")
        self.assertIn("zero-volume", audit["quant_audit"]["rationale"].lower())

    def test_extreme_volatility_triggers_failsafe_reject(self) -> None:
        """Extreme 5-minute volatility shock (>1.5% ATR of price) must trigger immediate fail-safe REJECT."""
        shock_rows = [
            {
                "timestamp": f"2026-11-14T11:{i:02d}:00+05:30",
                "open": 6200.0,
                "high": 6420.0,  # 350-point intrabar range (~5.6% of price)
                "low": 6070.0,
                "close": 6350.0 + i * 5.0,
                "volume": 25000.0,
                "oi": 15000.0,
            }
            for i in range(10)
        ]
        df = build_candle_dataframe(shock_rows)
        snapshot = self.quant.evaluate_frame(df, symbol="CRUDEOILM")

        self.assertEqual(snapshot.regime, "EXTREME_VOLATILITY_SHOCK")
        self.assertEqual(snapshot.signal, "NO_TRADE")
        self.assertFalse(snapshot.passes_expectancy_gate)

        audit = self.orchestrator.audit(snapshot, symbol="CRUDEOILM", current_equity_inr=20000.0)
        self.assertEqual(audit["decision"], "REJECT")
        self.assertFalse(audit["approved"])
        self.assertFalse(audit["programmatic_precheck"]["passed"])
        self.assertEqual(audit["quant_audit"]["vote"], "REJECT")
        self.assertEqual(audit["risk_audit"]["vote"], "REJECT")

    def test_missing_or_empty_data_feeds_trigger_failsafe_reject_without_crashing(self) -> None:
        """Missing (`None`), empty (`[]`), or truncated (`< 3` bars) feeds must return REJECT without crashing."""
        # 1. None metrics
        res_none = self.orchestrator.deliberate(None, symbol="CRUDEOILM")
        self.assertEqual(res_none.decision, "REJECT")
        self.assertFalse(res_none.approved)

        # 2. Empty dict
        res_empty = self.orchestrator.deliberate({}, symbol="CRUDEOILM")
        self.assertEqual(res_empty.decision, "REJECT")
        self.assertFalse(res_empty.approved)

        # 3. Truncated candle DataFrame (< 3 bars) passed to deliberate_on_candles
        res_short = self.orchestrator.deliberate_on_candles(
            [{"timestamp": "2026-11-14T10:00:00", "open": 6200, "high": 6210, "low": 6195, "close": 6205, "volume": 100}],
            symbol="CRUDEOILM",
        )
        self.assertEqual(res_short.decision, "REJECT")
        self.assertFalse(res_short.approved)

        # 4. FastAPI endpoint `/api/council/deliberate` with empty `candles: []`
        # Supplying own candles is a SIMULATION and now requires the admin key.
        from unittest import mock as _mock

        with _mock.patch.dict("os.environ", {"ADMIN_API_KEY": "test-admin-key"}):
            api_res = asyncio.run(
                main.council_deliberate_endpoint(
                    symbol="CRUDEOILM",
                    payload={"symbol": "CRUDEOILM", "candles": [], "dispatch_telegram": False},
                    x_admin_key="test-admin-key",
                )
            )
        self.assertEqual(api_res["decision"], "REJECT")
        self.assertFalse(api_res["approved"])

    def test_expectancy_gate_strictly_rejects_sub_035r_setups(self) -> None:
        """Any trade setup with E < 0.35R must be mathematically rejected by pre-check and Risk Manager."""
        sub_par_metrics = {
            "symbol": "CRUDEOILM",
            "trend_bias": "BULLISH",
            "regime": "BREAKOUT_EXPANSION",
            "signal": "LONG",
            "atr_14": 14.0,
            "cpr_width_pct": 0.12,
            "cpr_is_compressed": True,
            "poc_price": 6210.0,
            "latest_close": 6230.0,
            "entry_price": 6230.0,
            "stop_loss": 6215.0,  # 15 pts risk -> ₹150 risk on CRUDEOILM (well within ₹400 cap)
            "target_price": 6250.0,
            "reward_to_risk_ratio": 1.33,
            "win_probability": 0.48,
            "expectancy_r": 0.24,  # < 0.35R threshold
            "total_volume": 18000.0,
        }
        audit = self.orchestrator.audit(sub_par_metrics, symbol="CRUDEOILM", current_equity_inr=20000.0)
        self.assertEqual(audit["decision"], "REJECT")
        self.assertFalse(audit["approved"])
        self.assertFalse(audit["programmatic_precheck"]["passes_expectancy_gate"])
        self.assertEqual(audit["risk_audit"]["vote"], "REJECT")
        self.assertIn("0.240R < required 0.35R", audit["risk_audit"]["rationale"])

    def test_simulated_drawdown_and_2pct_compounding_risk_limits(self) -> None:
        """Under drawdown, 2% live-equity cap shrinks and rejects trades that exceed 2% of reduced equity."""
        valid_metrics = {
            "symbol": "CRUDEOILM",
            "trend_bias": "BULLISH",
            "regime": "BREAKOUT_EXPANSION",
            "signal": "LONG",
            "atr_14": 14.22,
            "cpr_width_pct": 0.11,
            "cpr_is_compressed": True,
            "poc_price": 6210.0,
            "latest_close": 6232.0,
            "entry_price": 6232.0,
            "stop_loss": 6214.93,  # 17.07 pts risk -> ₹170.70 per 1 lot CRUDEOILM
            "target_price": 6272.96,
            "reward_to_risk_ratio": 2.40,
            "win_probability": 0.53,
            "expectancy_r": 0.802,
            "total_volume": 24000.0,
        }

        # Case A: Simulated drawdown to ₹8,000 equity (-60% drawdown) -> 2% max risk = ₹160.00 < ₹170.70 (1 lot CRUDEOILM)
        drawdown_audit = self.orchestrator.audit(
            valid_metrics,
            symbol="CRUDEOILM",
            current_equity_inr=8000.0,
        )
        self.assertEqual(drawdown_audit["decision"], "REJECT")
        self.assertFalse(drawdown_audit["approved"])
        self.assertEqual(drawdown_audit["risk_audit"]["vote"], "REJECT")
        self.assertEqual(drawdown_audit["risk_audit"]["metrics_evaluated"]["max_allowed_risk_inr"], 160.0)
        self.assertEqual(drawdown_audit["risk_audit"]["metrics_evaluated"]["dynamic_lots"], 0)

        # Case B: Baseline ₹20,000 equity -> 2% max risk = ₹400.00 -> approves 2 lots CRUDEOILM (₹341.40 risk)
        baseline_audit = self.orchestrator.audit(
            valid_metrics,
            symbol="CRUDEOILM",
            current_equity_inr=20000.0,
        )
        self.assertEqual(baseline_audit["decision"], "APPROVE")
        self.assertTrue(baseline_audit["approved"])
        self.assertEqual(baseline_audit["risk_audit"]["metrics_evaluated"]["dynamic_lots"], 2)

        # Case C: Compounded ₹30,000 equity (+50% growth) -> 2% max risk = ₹600.00 -> scales to 3 lots CRUDEOILM (₹512.10 risk)
        compounded_audit = self.orchestrator.audit(
            valid_metrics,
            symbol="CRUDEOILM",
            current_equity_inr=30000.0,
        )
        self.assertEqual(compounded_audit["decision"], "APPROVE")
        self.assertTrue(compounded_audit["approved"])
        self.assertEqual(compounded_audit["risk_audit"]["metrics_evaluated"]["dynamic_lots"], 3)

    def test_live_analytics_endpoint_and_structured_telemetry(self) -> None:
        """Verify `/api/analytics/live` aggregates win rate, profit factor, drawdown, slippage, and telemetry."""
        rc = main._ensure_redis_client()
        rc.initialize_paper_ledger(initial_capital=Decimal("20000.00"), force_reset=True)
        executor = BrokerExecutor(trading_mode="PAPER", redis_client=rc)
        main.runtime.broker_executor = executor

        # Trade 1: Winning trade (+40 pts on 2 lots CRUDEOILM = +₹800.00)
        rec1 = executor.execute_order(
            {
                "symbol": "CRUDEOILM",
                "direction": "LONG",
                "lots": 2,
                "entry_price": 6200.0,
                "stop_loss": 6180.0,
                "target_price": 6250.0,
                "order_type": "LIMIT",
            }
        )
        rc.close_paper_position(rec1.position_id, exit_price=6240.0, exit_reason="TARGET_HIT")

        # Trade 2: Losing trade (-15 pts on 2 lots CRUDEOILM = -₹300.00)
        rec2 = executor.execute_order(
            {
                "symbol": "CRUDEOILM",
                "direction": "LONG",
                "lots": 2,
                "entry_price": 6250.0,
                "stop_loss": 6235.0,
                "target_price": 6290.0,
                "order_type": "LIMIT",
            }
        )
        rc.close_paper_position(rec2.position_id, exit_price=6235.0, exit_reason="STOP_LOSS")

        analytics = asyncio.run(main.get_live_analytics_endpoint())

        self.assertEqual(analytics["initial_baseline_inr"], 20000.0)
        self.assertEqual(analytics["realized_pnl_inr"], 500.0)
        self.assertEqual(analytics["current_equity_inr"], 20500.0)
        self.assertEqual(analytics["compounded_growth_pct"], 2.5)
        self.assertEqual(analytics["total_closed_trades"], 2)
        self.assertEqual(analytics["winning_trades"], 1)
        self.assertEqual(analytics["losing_trades"], 1)
        self.assertEqual(analytics["win_rate_pct"], 50.0)
        self.assertEqual(analytics["gross_profit_inr"], 800.0)
        self.assertEqual(analytics["gross_loss_inr"], 300.0)
        self.assertAlmostEqual(analytics["profit_factor"], 2.6667, places=3)
        self.assertEqual(analytics["max_drawdown_inr"], 300.0)

        events = get_recent_telemetry_events(limit=20)
        event_types = {e["event"] for e in events}
        self.assertIn("COUNCIL_AUDIT_DECISION", event_types)
        self.assertIn("BROKER_ORDER_EXECUTED", event_types)
        self.assertIn("LEDGER_PNL_ADJUSTMENT", event_types)

    def test_config_loader_checks_env_first_and_handles_permission_denied_gracefully(self) -> None:
        """Verify core/config.py checks os.environ.get(...) first and logs debug on Secret Manager PermissionDenied."""
        import os
        from unittest.mock import MagicMock, patch
        from core.config import SecretManagerConfigLoader

        mock_sm_client = MagicMock()
        mock_sm_client.access_secret_version.side_effect = PermissionError(
            "403 PermissionDenied: Permission 'secretmanager.versions.access' denied"
        )

        # Case 1: BROKER_API_KEY, BROKER_API_SECRET, BROKER_ACCESS_TOKEN set in os.environ -> never queries Secret Manager for them
        with patch.dict(
            os.environ,
            {
                "BROKER_API_KEY": "env-kite-key",
                "BROKER_API_SECRET": "env-kite-secret",
                "BROKER_ACCESS_TOKEN": "env-kite-token",
                "TELEGRAM_BOT_TOKEN": "env-tg-token",
                "TELEGRAM_CHAT_ID": "env-tg-chat",
                "GEMINI_API_KEY": "env-gemini-key",
            },
            clear=False,
        ):
            loader = SecretManagerConfigLoader(project_id="mcx01-514711", client=mock_sm_client)
            cfg = loader.load()
            self.assertEqual(cfg.broker_api_key, "env-kite-key")
            self.assertEqual(cfg.broker_api_secret, "env-kite-secret")
            self.assertEqual(cfg.broker_access_token, "env-kite-token")
            mock_sm_client.access_secret_version.assert_not_called()

        # Case 2: Missing/empty env vars -> falls back to Secret Manager, catches PermissionDenied at debug level without crashing
        with patch.dict(
            os.environ,
            {
                "BROKER_API_KEY": "",
                "BROKER_API_SECRET": "",
                "BROKER_ACCESS_TOKEN": "",
                "TELEGRAM_BOT_TOKEN": "",
                "TELEGRAM_CHAT_ID": "",
                "GEMINI_API_KEY": "",
            },
            clear=False,
        ):
            loader_fallback = SecretManagerConfigLoader(project_id="mcx01-514711", client=mock_sm_client)
            with self.assertLogs("core.config", level="DEBUG") as cm:
                cfg_fallback = loader_fallback.load()
            self.assertEqual(cfg_fallback.broker_api_key, "")
            self.assertEqual(cfg_fallback.broker_api_secret, "")
            self.assertIsNone(cfg_fallback.broker_access_token)
            self.assertTrue(any("PermissionDenied" in msg for msg in cm.output))
            self.assertFalse(any(msg.startswith("WARNING:") or msg.startswith("ERROR:") for msg in cm.output))

    def test_auto_stop_target_exits_dynamic_mcx_contract_and_alert_lock(self) -> None:
        """Verify auto SL/Target exits on live ticks, dynamic MCX contract lookup, margin gate, and Redis alert lock."""
        from datetime import datetime, timezone
        from unittest.mock import MagicMock
        from data_feed import KiteDataFeed
        from engine_runner import is_mcx_market_open

        rc = MemorystoreRedisClient()
        rc.initialize_paper_ledger(force_reset=True)

        # 1. Auto Target & Stop-Loss exit on live tick updates
        pos_long = rc.open_paper_position(
            symbol="CRUDEOILM",
            side="LONG",
            entry_price=6200.0,
            stop_loss=6180.0,
            target_price=6240.0,
            lots=2,
        )
        closed_hit = rc.evaluate_and_close_triggered_positions("CRUDEOILM", current_price=6245.0)
        self.assertEqual(len(closed_hit), 1)
        self.assertEqual(closed_hit[0].trade_id, pos_long.trade_id)
        self.assertEqual(closed_hit[0].exit_reason, "TARGET_HIT")
        self.assertEqual(float(closed_hit[0].realized_pnl_inr), 900.0)

        # 2. Cross-instance Redis alert deduplication lock
        self.assertTrue(rc.acquire_alert_dedup_lock("CRUDEOILM", "2026-11-14T10:00:00", "LONG"))
        self.assertFalse(rc.acquire_alert_dedup_lock("CRUDEOILM", "2026-11-14T10:00:00", "LONG"))

        # 3. Dynamic MCX futures contract resolution via kite.instruments("MCX")
        mock_kite = MagicMock()
        mock_kite.instruments.return_value = [
            {
                "name": "CRUDEOILM",
                "instrument_type": "FUT",
                "tradingsymbol": "CRUDEOILM26DECFUT",
                "instrument_token": 998877,
                "expiry": "2099-12-18",
            }
        ]
        feed = KiteDataFeed(kite_client=mock_kite)
        contract = feed.resolve_active_mcx_contract("CRUDEOILM")
        self.assertEqual(contract["tradingsymbol"], "CRUDEOILM26DECFUT")
        self.assertEqual(contract["instrument_token"], 998877)

        # 4. MCX Market Hours gate (Monday 10:00 IST -> open; Sunday 10:00 IST -> closed)
        mon_utc = datetime(2026, 11, 16, 4, 30, tzinfo=timezone.utc)  # Mon 10:00 IST
        sun_utc = datetime(2026, 11, 15, 4, 30, tzinfo=timezone.utc)  # Sun 10:00 IST
        self.assertTrue(is_mcx_market_open(mon_utc))
        self.assertFalse(is_mcx_market_open(sun_utc))


if __name__ == "__main__":
    unittest.main()


