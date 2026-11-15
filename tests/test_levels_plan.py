import unittest

from core.levels import Level, build_levels, nearest_levels, pivot_levels, session_vwap, swing_points
from core.trade_plan import PlanRejection, TradePlan, plan_trade
from core.volatility import volatility_state


def b(h, l, c, v=100):
    return {"high": h, "low": l, "close": c, "volume": v}


class LevelTests(unittest.TestCase):
    def test_pivot_levels_hand_checked(self):
        p = pivot_levels(110, 88, 100)
        self.assertAlmostEqual(p["PIVOT"], 99.3333, places=3)
        self.assertAlmostEqual(p["CPR_BC"], 99.0, places=3)
        self.assertAlmostEqual(p["CPR_TC"], 99.6667, places=3)
        self.assertAlmostEqual(p["R1"], 110.6667, places=3)  # 2*pivot - low
        self.assertAlmostEqual(p["S1"], 88.6667, places=3)  # 2*pivot - high

    def test_vwap(self):
        self.assertAlmostEqual(session_vwap([b(11, 9, 10, 100), b(14, 12, 13, 300)]), 12.25)
        self.assertIsNone(session_vwap([b(11, 9, 10, 0)]))

    def test_swings_need_confirmation_bars(self):
        highs = [10, 11, 13, 11, 10, 12, 14]
        lows = [9, 10, 12, 10, 9, 11, 13]
        recs = [b(h, l, h) for h, l in zip(highs, lows)]
        sw = swing_points(recs)
        self.assertIn(Level(13, "SWING_HIGH"), sw)
        self.assertIn(Level(9, "SWING_LOW"), sw)
        self.assertEqual(len(sw), 2)  # the newest two bars (12, 14) are never swings

    def test_nearest_levels_strict(self):
        lv = [Level(90, "A"), Level(95, "B"), Level(105, "C"), Level(110, "D")]
        self.assertEqual(nearest_levels(100, lv), (Level(95, "B"), Level(105, "C")))
        self.assertEqual(nearest_levels(95, lv), (Level(90, "A"), Level(105, "C")))  # a level at price is neither
        self.assertEqual(nearest_levels(80, lv), (None, Level(90, "A")))

    def test_build_levels_contains_expected_kinds(self):
        cur = [b(11, 9, 10, 100), b(14, 12, 13, 300)]
        kinds = {lv.kind for lv in build_levels(prior_hlc=(110, 88, 100), window=cur * 3, current_session=cur, poc=100, vah=105, val=95)}
        self.assertTrue({"PRIOR_HIGH", "PRIOR_LOW", "PRIOR_CLOSE", "PIVOT", "R1", "S1", "CPR_TC", "CPR_BC", "POC", "VAH", "VAL", "VWAP"} <= kinds)


class PlanTests(unittest.TestCase):
    def test_long_uses_support_for_stop_and_resistance_for_target(self):
        p = plan_trade("LONG", 100, 2, [Level(98, "S"), Level(106, "R")])
        self.assertIsInstance(p, TradePlan)
        self.assertEqual((p.stop, p.target, p.risk, p.reward, p.reward_risk), (97.5, 106, 2.5, 6, 2.4))
        self.assertEqual((p.stop_level, p.target_level), ("S", "R"))

    def test_short_is_mirrored(self):
        p = plan_trade("SHORT", 100, 2, [Level(102, "R"), Level(94, "S")])
        self.assertEqual((p.stop, p.target, p.reward_risk), (102.5, 94, 2.4))

    def test_no_room_is_rejected(self):
        r = plan_trade("LONG", 100, 2, [Level(98, "S"), Level(102, "R")])  # 2 / 2.5 = 0.8R
        self.assertIsInstance(r, PlanRejection)
        self.assertIn("no room", r.reason)

    def test_far_structural_stop_is_rejected(self):
        r = plan_trade("LONG", 100, 2, [Level(90, "S"), Level(130, "R")])  # stop 89.5, 10.5 away > 4
        self.assertIsInstance(r, PlanRejection)
        self.assertIn("max", r.reason)

    def test_too_tight_stop_is_widened_to_minimum(self):
        p = plan_trade("LONG", 100, 2, [Level(99.9, "S"), Level(106, "R")])  # raw risk 0.6 < 1.0 (0.5 ATR)
        self.assertEqual((p.stop, p.risk, p.reward_risk), (99.0, 1.0, 6.0))

    def test_missing_levels_and_bad_input(self):
        self.assertIsInstance(plan_trade("LONG", 100, 2, [Level(106, "R")]), PlanRejection)
        self.assertIsInstance(plan_trade("LONG", 100, 2, [Level(98, "S")]), PlanRejection)
        self.assertIsInstance(plan_trade("LONG", 100, 0, [Level(98, "S"), Level(106, "R")]), PlanRejection)
        self.assertIsInstance(plan_trade("FLAT", 100, 2, []), PlanRejection)


class VolatilityTests(unittest.TestCase):
    prior = [b(11, 9, 10), b(11, 9, 10)]  # true ranges 2 and 2 -> average 2.0

    def test_states(self):
        w = self.prior
        self.assertEqual(volatility_state(atr=3.0, prior_session_records=self.prior, window_records=w).state, "EXPANDING")
        self.assertEqual(volatility_state(atr=1.4, prior_session_records=self.prior, window_records=w).state, "CONTRACTING")
        s = volatility_state(atr=2.0, prior_session_records=self.prior, window_records=w)
        self.assertEqual((s.state, s.expansion_ratio, s.recent_range_ratio), ("NORMAL", 1.0, 1.0))


if __name__ == "__main__":
    unittest.main()
