import os
import unittest
from datetime import datetime, timedelta

import pandas as pd

from core.freshness import IST_TZ
from quant_engine import QuantEngine


def synthetic_frame():
    rows = []
    price = 6000.0
    for day, drift in ((13, 0.0), (16, 1.2)):
        t = datetime(2026, 11, day, 9, 0, tzinfo=IST_TZ)
        for i in range(60):
            o = price
            c = o + drift + (3 if i % 2 else -3)
            rows.append({
                "timestamp": t + timedelta(minutes=5 * i),
                "open": o, "high": max(o, c) + 4, "low": min(o, c) - 4,
                "close": c, "volume": 100 + i,
            })
            price = c
    return pd.DataFrame(rows)


class StructurePlanTests(unittest.TestCase):
    def setUp(self):
        self.df = synthetic_frame()
        self.now = datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ)

    def snap(self):
        return QuantEngine().evaluate_frame(self.df, symbol="CRUDEOIL", now=self.now, interval_minutes=5)

    def test_levels_and_volatility_populated(self):
        s = self.snap()
        self.assertIn(s.volatility_state, ("CONTRACTING", "NORMAL", "EXPANDING"))
        self.assertTrue(s.nearest_support is not None or s.nearest_resistance is not None)
        if s.nearest_support is not None:
            self.assertLess(s.nearest_support, s.latest_close)
        if s.nearest_resistance is not None:
            self.assertGreater(s.nearest_resistance, s.latest_close)

    def test_baseline_kept_alongside_structure_plan(self):
        s = self.snap()
        self.assertGreater(s.baseline_stop_loss, 0)
        self.assertIn(s.plan_source, ("STRUCTURE", "STRUCTURE_REJECTED", "FIXED_ATR"))

    def test_rejected_plan_never_passes_gate(self):
        s = self.snap()
        if s.plan_rejection:
            self.assertFalse(s.passes_expectancy_gate)

    def test_flag_off_restores_fixed_atr_plan(self):
        os.environ["FEATURE_STRUCTURE_PLAN"] = "false"
        os.environ["ENGINE_CANDLE_FILTER"] = "off"  # the candle filter is a separate switch
        try:
            s = self.snap()
        finally:
            del os.environ["FEATURE_STRUCTURE_PLAN"]
            del os.environ["ENGINE_CANDLE_FILTER"]
        self.assertEqual(s.plan_source, "FIXED_ATR")
        self.assertEqual(s.plan_rejection, "")
        self.assertEqual(s.stop_loss, s.baseline_stop_loss)


if __name__ == "__main__":
    unittest.main()
