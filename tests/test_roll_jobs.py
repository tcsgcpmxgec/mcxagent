import unittest
from datetime import datetime
from unittest import mock

from core import daily_jobs
from core.freshness import IST_TZ


class Feed:
    def mcx_instruments(self):
        out = []
        for sym in ("CRUDEOIL", "CRUDEOILM"):
            for i, (m, exp) in enumerate((("26NOV", "2026-11-13"), ("26DEC", "2026-12-17"), ("27JAN", "2027-01-19"),
                                          ("27FEB", "2027-02-18"))):
                out.append({"name": sym, "instrument_type": "FUT", "tradingsymbol": f"{sym}{m}FUT",
                            "instrument_token": 100 * i + len(sym), "expiry": exp})
        return out


class RollJobTests(unittest.TestCase):
    def test_daily_history_stores_m1_m2_and_m3(self):
        calls = []

        def fake_backfill(kite, store, *, symbol, contract, **kw):
            calls.append((symbol, contract["tradingsymbol"]))
            return {"symbol": symbol, "contract": contract["tradingsymbol"], "rows_added": 1, "total_rows": 1, "aborted": False, "quality": {}}

        with mock.patch.object(daily_jobs, "backfill", fake_backfill):
            res = daily_jobs.append_daily_history(object(), Feed(), object(), datetime(2026, 11, 16, tzinfo=IST_TZ))
        self.assertNotIn(("CRUDEOILM", "CRUDEOILM26NOVFUT"), calls)  # expired
        for m in ("26DEC", "27JAN", "27FEB"):
            self.assertIn(("CRUDEOILM", f"CRUDEOILM{m}FUT"), calls)
        self.assertEqual({r["role"] for r in res}, {"m1", "m2", "m3"})

    def test_brief_warns_when_no_m2_is_listed(self):
        now = datetime(2026, 11, 16, 8, 45, tzinfo=IST_TZ)
        contracts = {
            "CRUDEOIL": {"tradingsymbol": "CRUDEOIL26NOVFUT", "days_to_expiry": 3, "next_tradingsymbol": "CRUDEOIL26DECFUT"},
            "CRUDEOILM": {"tradingsymbol": "CRUDEOILM26NOVFUT", "days_to_expiry": 2, "next_tradingsymbol": None},
        }
        b = daily_jobs.pre_market_brief(now=now, session={"session_state": "ACTIVE"}, contracts=contracts, levels={}, news={"status": "OK"})
        text = " | ".join(b["warnings"])
        self.assertIn("Kite lists no contract after CRUDEOILM26NOVFUT", text)
        self.assertNotIn("CRUDEOIL26NOVFUT", text)
        self.assertEqual(b["settings"]["engine"]["spread_method"], "carrymom")


if __name__ == "__main__":
    unittest.main()
