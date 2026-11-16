import unittest
from core.levels import Level
from core.range_mode import significant_zones, range_setup, zone_levels


def bar(o, h, l, c, v=100):
    return {"open": o, "high": h, "low": l, "close": c, "volume": v}


class RangeModeTests(unittest.TestCase):
    def test_micro_swings_merge_into_one_zone(self):
        lv = [Level(8320, "SWING_HIGH"), Level(8322, "SWING_HIGH"), Level(8321, "SWING_HIGH")]
        z = significant_zones(lv, [], atr=15.0)
        self.assertEqual(len(z), 1)
        self.assertEqual(z[0].touches, 3)

    def test_lone_swing_is_dropped_but_structural_kept(self):
        lv = [Level(8300, "SWING_LOW"), Level(8400, "PRIOR_HIGH")]
        z = significant_zones(lv, [], atr=15.0)
        self.assertEqual([round(x.mid) for x in z], [8400])

    def test_long_bounce_off_support_zone(self):
        lv = [Level(8300, "PRIOR_LOW"), Level(8360, "PRIOR_HIGH")]
        b = bar(8302, 8312, 8299, 8310)  # touched support, closed up with a lower wick
        side, plan, why = range_setup(8310, b, 14.0, lv, [], vwap=8330.0, near_atr=0.5, buffer_atr=0.3,
                                      target_points=20, min_stop_points=8, max_stop_points=25, min_rr=1.0,
                                      max_extension_atr=0)
        self.assertEqual(side, "LONG", why)
        self.assertLess(plan.stop, 8300)
        self.assertAlmostEqual(plan.reward, 20, places=3)

    def test_no_trade_in_the_middle(self):
        lv = [Level(8300, "PRIOR_LOW"), Level(8400, "PRIOR_HIGH")]
        b = bar(8348, 8354, 8346, 8352)
        side, plan, why = range_setup(8350, b, 14.0, lv, [], vwap=None, near_atr=0.5, buffer_atr=0.3,
                                      target_points=20, min_stop_points=8, max_stop_points=25, min_rr=1.0,
                                      max_extension_atr=0)
        self.assertIsNone(side)
        self.assertIn("not at a significant level", why)

    def test_zone_levels_returns_levels(self):
        out = zone_levels([Level(8300, "PRIOR_LOW")], [], 14.0)
        self.assertEqual(out[0].kind, "ZONE")


if __name__ == "__main__":
    unittest.main()


class HourOutlookTests(unittest.TestCase):
    def test_band_and_position(self):
        from core.hour_outlook import hour_outlook, describe
        recs = [bar(8300 + (i % 6), 8300 + (i % 6) + 4, 8300 + (i % 6) - 4, 8300 + (i % 6)) for i in range(120)]
        o = hour_outlook(recs, 8296.0)
        self.assertIsNotNone(o)
        self.assertGreater(o["median_range"], 0)
        self.assertLess(o["low"], o["high"])
        self.assertIn("next hour usually spans", describe(o))

    def test_too_little_history_gives_none(self):
        from core.hour_outlook import hour_outlook
        self.assertIsNone(hour_outlook([bar(1, 2, 0, 1)] * 20, 1.0))


class ChainingTests(unittest.TestCase):
    def test_zone_never_wider_than_cluster_gap(self):
        lv = [Level(8300 + 3 * i, "PRIOR_HIGH") for i in range(20)]  # a staircase 3 pts apart
        zones = significant_zones(lv, [], atr=10.0)
        self.assertGreater(len(zones), 3)
        for z in zones:
            self.assertLessEqual(z.high - z.low, 0.5 * 10.0 + 1e-9)


class RangeEntryReachesPaperTraderTests(unittest.TestCase):
    def test_range_plan_is_not_rejected_by_the_trend_min_rr(self):
        from datetime import datetime
        from core.freshness import IST_TZ
        from core.paper_trader import EntryPlan, evaluate_entry
        quant = {"signal": "LONG", "plan_rejection": "", "passes_expectancy_gate": True, "plan_source": "RANGE_BOUNCE",
                 "entry_price": 8300.0, "stop_loss": 8288.0, "target_price": 8316.0, "atr_14": 12.0,
                 "regime": "ROTATIONAL_CHOP", "trend_bias": "NEUTRAL"}  # 1.33R: fine for a range plan (0.6 minimum), below the 1.5 trend minimum
        now = datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ)
        plan = evaluate_entry(quant=quant, ltp=8300.0, now=now, symbol="CRUDEOILM", equity=20000.0, baseline=20000.0,
                              closed_trades=[], open_positions=0)
        self.assertIsInstance(plan, EntryPlan, getattr(plan, "reason", ""))
        quant["plan_source"] = "POINTS"
        plan2 = evaluate_entry(quant=quant, ltp=8300.0, now=now, symbol="CRUDEOILM", equity=20000.0, baseline=20000.0,
                               closed_trades=[], open_positions=0)
        self.assertFalse(isinstance(plan2, EntryPlan))
