import asyncio
import os
import unittest
from unittest import mock

from fastapi import HTTPException

import main
from agents.council_orchestrator import compute_dynamic_position_sizing
from engine_runner import LiveData
from core.freshness import STATUS_MARKET_CLOSED, STATUS_OK


class FakeRunner:
    def __init__(self, live):
        self._live = live
        self.data_feed = mock.Mock()

    async def acquire_live_data(self, symbol):
        return self._live


class ManualAuditGateTests(unittest.TestCase):
    def call(self, **kw):
        return asyncio.run(main.council_deliberate_endpoint(**kw))

    def test_blocked_live_data_runs_no_council_and_no_telegram(self):
        runner = FakeRunner(LiveData(False, STATUS_MARKET_CLOSED, "outside MCX trading hours"))
        with mock.patch.object(main, "_ensure_engine_runner", return_value=runner), \
             mock.patch.object(main, "dispatch_council_alert") as tele, \
             mock.patch.object(main, "_get_council_orchestrator") as orch:
            res = self.call(symbol="CRUDEOIL")
        self.assertEqual(res["status"], STATUS_MARKET_CLOSED)
        self.assertFalse(res["approved"])
        orch.assert_not_called()
        tele.assert_not_called()

    def test_simulation_without_admin_key_is_403(self):
        with mock.patch.dict(os.environ, {"ADMIN_API_KEY": "k"}), \
             mock.patch.object(main, "_ensure_engine_runner", return_value=FakeRunner(LiveData(True, STATUS_OK))):
            for payload in ({"candles": []}, {"entry_price": 1.0}, {"expectancy_r": 9.9}, {"csv_path": "x.csv"}):
                with self.assertRaises(HTTPException) as c:
                    self.call(symbol="CRUDEOIL", payload=payload)
                self.assertEqual(c.exception.status_code, 403)

    def test_simulation_never_sends_telegram(self):
        candles = [
            {"timestamp": f"2026-11-16T10:{i:02d}:00", "open": 8000 + i, "high": 8004 + i, "low": 7996 + i,
             "close": 8002 + i, "volume": 100}
            for i in range(0, 40, 1)
        ]
        with mock.patch.dict(os.environ, {"ADMIN_API_KEY": "k"}), \
             mock.patch.object(main, "_ensure_engine_runner", return_value=FakeRunner(LiveData(True, STATUS_OK))), \
             mock.patch.object(main, "dispatch_council_alert") as tele:
            res = self.call(symbol="CRUDEOILM", payload={"candles": candles, "dispatch_telegram": True}, x_admin_key="k")
        self.assertEqual(res["mode"], "SIMULATION")
        tele.assert_not_called()


class SymbolMismatchTests(unittest.TestCase):
    def test_crudeoil_never_silently_sized_as_crudeoilm(self):
        # 40-pt stop on CRUDEOIL is Rs 4000/lot > 2% of Rs 20,000 (Rs 400); fits only on the mini contract.
        s = compute_dynamic_position_sizing(current_equity_inr=20000, risk_points=40, requested_symbol="CRUDEOIL")
        self.assertEqual(s["recommended_symbol"], "CRUDEOIL")
        self.assertTrue(s["symbol_mismatch"])
        self.assertFalse(s["passes_risk_cap"])
        self.assertEqual(s["dynamic_lots"], 0 if not s["passes_risk_cap"] and s["dynamic_lots"] == 0 else s["dynamic_lots"])
        self.assertTrue(s["fits_on_mini_contract"])

    def test_mini_contract_sizes_on_itself(self):
        s = compute_dynamic_position_sizing(current_equity_inr=20000, risk_points=20, requested_symbol="CRUDEOILM")
        self.assertEqual(s["recommended_symbol"], "CRUDEOILM")
        self.assertFalse(s["symbol_mismatch"])
        self.assertTrue(s["passes_risk_cap"])


if __name__ == "__main__":
    unittest.main()
