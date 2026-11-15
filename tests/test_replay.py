import unittest
from datetime import datetime, timedelta

import pandas as pd

from core.freshness import IST_TZ
from research.replay import combine, replay


def trending_history(days=6, per_day=60):
    rows, price = [], 6000.0
    d = datetime(2026, 11, 2, 9, 0, tzinfo=IST_TZ)
    produced = 0
    while produced < days:
        if d.weekday() < 5:
            for i in range(per_day):
                o = price
                c = o + (1.4 if i % 5 else -2.0)      # persistent drift with pullbacks
                rows.append({"timestamp": d + timedelta(minutes=5 * i), "open": o, "high": max(o, c) + 2.5,
                             "low": min(o, c) - 2.5, "close": c, "volume": 100 + i, "oi": 0.0, "contract": "CRUDEOILM26DECFUT"})
                price = c
            produced += 1
        d += timedelta(days=1)
        d = d.replace(hour=9, minute=0)
    return pd.DataFrame(rows)


class CombineTests(unittest.TestCase):
    def test_combined_counts_equal_sum_of_contracts(self):
        sets, total = [], 0
        for i in range(2):
            coll = []
            rep = replay(trending_history(), "CRUDEOILM", collect=coll, tid_prefix=f"c{i}")
            sets.append(coll)
            total += rep["paper"]["n"]
        self.assertEqual(combine(sets)["paper"]["n"], total)


class ReplayTests(unittest.TestCase):
    def test_runs_and_accounting_is_consistent(self):
        df = trending_history()
        rep = replay(df, "CRUDEOILM")
        self.assertEqual(rep["period"]["bars"], len(df))
        n = rep["paper"]["n"]
        self.assertGreaterEqual(n, 0)
        # equity change must equal the sum of trade P&L
        self.assertAlmostEqual(rep["equity"]["end"] - rep["equity"]["start"], rep["paper"]["pnl_inr"], places=1)
        self.assertIn("caveats", rep)

    def test_no_lookahead_changing_the_future_does_not_change_past_trades(self):
        df = trending_history()
        cut = int(len(df) * 0.6)
        a = replay(df.iloc[:cut].copy(), "CRUDEOILM")
        future = df.copy()
        future.loc[cut:, ["open", "high", "low", "close"]] *= 1.2   # wreck the future
        b = replay(future, "CRUDEOILM", max_bars=cut)
        self.assertEqual(a["paper"]["n"], b["paper"]["n"])
        self.assertEqual(a["paper"]["pnl_inr"], b["paper"]["pnl_inr"])


if __name__ == "__main__":
    unittest.main()
