import unittest
from datetime import datetime
from unittest import mock

from core import daily_jobs
from core.freshness import IST_TZ


class Feed:
    def resolve_active_mcx_contract(self, sym):
        return {"tradingsymbol": f"{sym}26DECFUT", "expiry": "2026-12-19"}

    def next_mcx_contract(self, sym):
        return {"tradingsymbol": f"{sym}27JANFUT", "expiry": "2027-01-19"}


class RollJobTests(unittest.TestCase):
    def test_daily_history_stores_active_and_next_contract(self):
        calls = []

        def fake_backfill(kite, store, *, symbol, contract, **kw):
            calls.append((symbol, contract["tradingsymbol"]))
            return {"symbol": symbol, "contract": contract["tradingsymbol"], "rows_added": 1, "total_rows": 1, "aborted": False, "quality": {}}

        with mock.patch.object(daily_jobs, "backfill", fake_backfill):
            res = daily_jobs.append_daily_history(object(), Feed(), object(), datetime(2026, 11, 16, tzinfo=IST_TZ))
        self.assertIn(("CRUDEOILM", "CRUDEOILM26DECFUT"), calls)
        self.assertIn(("CRUDEOILM", "CRUDEOILM27JANFUT"), calls)
        self.assertEqual({r["role"] for r in res}, {"active", "next"})

    def test_brief_warns_on_last_session_before_roll_and_when_no_next_contract(self):
        now = datetime(2026, 11, 16, 8, 45, tzinfo=IST_TZ)
        contracts = {
            "CRUDEOIL": {"tradingsymbol": "CRUDEOIL26NOVFUT", "days_to_expiry": 3, "next_tradingsymbol": "CRUDEOIL26DECFUT"},
            "CRUDEOILM": {"tradingsymbol": "CRUDEOILM26NOVFUT", "days_to_expiry": 2, "next_tradingsymbol": None},
        }
        b = daily_jobs.pre_market_brief(now=now, session={"session_state": "ACTIVE"}, contracts=contracts, levels={}, news={"status": "OK"})
        text = " | ".join(b["warnings"])
        self.assertIn("rolls to CRUDEOIL26DECFUT tomorrow", text)
        self.assertIn("Kite lists no later contract", text)


if __name__ == "__main__":
    unittest.main()
