import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from core import engine_config
from core.analysis import analyze
from core.freshness import IST_TZ
from core.levels import Level
from core.price_action import (
    break_retest, confirmation_block, engulfing, inside_bar_break, pin_bar, price_action_read, push_sequence,
    structure_shift, zone_touch,
)
from quant_engine import QuantEngine
from tests.test_engine_structure import synthetic_frame


def bar(o, h, lo, c, v=100):
    return {"open": o, "high": h, "low": lo, "close": c, "volume": v}


class PatternTests(unittest.TestCase):
    def test_engulfing(self):
        self.assertEqual(engulfing([bar(100, 101, 95, 96), bar(95, 104, 94, 103)], 10), 1)
        self.assertEqual(engulfing([bar(96, 101, 95, 100), bar(101, 102, 92, 93)], 10), -1)
        self.assertEqual(engulfing([bar(100, 101, 95, 96), bar(96, 97, 95, 96.5)], 10), 0)   # body too small

    def test_pin_bar(self):
        self.assertEqual(pin_bar(bar(100, 102, 90, 101), 10), 1)     # long lower wick, close high
        self.assertEqual(pin_bar(bar(100, 110, 98, 99), 10), -1)     # long upper wick, close low
        self.assertEqual(pin_bar(bar(100, 105, 95, 104), 10), 0)     # ordinary bar

    def test_inside_bar_break(self):
        w = [bar(100, 110, 100, 105), bar(104, 108, 102, 106), bar(106, 113, 105, 112)]
        self.assertEqual(inside_bar_break(w), 1)
        w[2] = bar(103, 104, 95, 98)
        self.assertEqual(inside_bar_break(w), -1)
        self.assertEqual(inside_bar_break([bar(100, 110, 100, 105), bar(104, 112, 102, 106), bar(106, 113, 105, 112)]), 0)

    def test_push_sequence_needs_rising_volume(self):
        up = [bar(99, 101, 98, 100, 100), bar(101, 103, 100, 102, 120), bar(103, 105, 102, 104, 140)]
        self.assertEqual(push_sequence(up), 1)
        up[2]["volume"] = 90
        self.assertEqual(push_sequence(up), 0)
        down = [bar(101, 102, 99, 100, 100), bar(99, 100, 97, 98, 120), bar(97, 98, 95, 96, 140)]
        self.assertEqual(push_sequence(down), -1)

    def test_structure_shift_after_an_uptrend(self):
        path = []
        base = 6000.0
        for k in range(10):                       # rising zig-zag: higher highs and higher lows
            for d in (0, 6, 3, 9, 6, 12, 9, 6):
                path.append(base + k * 8 + d * 0.6)
        w = [bar(c, c + 1, c - 1, c) for c in path]
        self.assertEqual(structure_shift(w), 0)
        from core.levels import swing_points
        lows = [p.price for p in swing_points(w) if p.kind == "SWING_LOW"]
        self.assertGreater(w[-1]["close"], lows[-1])
        w.append(bar(lows[-1] + 1, lows[-1] + 2, lows[-1] - 8, lows[-1] - 5))     # first close through the last higher low
        self.assertEqual(structure_shift(w), -1)

    def test_break_and_retest_long(self):
        lv = [Level(6000.0, "R1")]
        w = [bar(5985, 5992, 5984, 5990), bar(5990, 5998, 5988, 5995), bar(5996, 6018, 5995, 6015),
             bar(6015, 6016, 6005, 6008), bar(6008, 6009, 6001, 6004), bar(6004, 6016, 6003, 6014)]
        v, kind = break_retest(w, lv, 10.0)
        self.assertEqual((v, kind), (1, "R1"))
        no_retest = w[:3] + [bar(6015, 6030, 6014, 6028), bar(6028, 6040, 6026, 6038), bar(6038, 6050, 6036, 6048)]
        self.assertEqual(break_retest(no_retest, lv, 10.0)[0], 0)

    def test_demand_zone_touch(self):
        w = [bar(100, 101, 99.5, 100.5) for _ in range(30)]
        w += [bar(100, 101, 98, 99), bar(100, 121, 99, 120, 300), bar(120, 121, 117, 118), bar(118, 120, 116, 119),
              bar(119, 120, 100.5, 105)]
        w[-1] = bar(102, 106, 100.5, 105)
        v, name = zone_touch(w, 10.0)
        self.assertEqual((v, name), (1, "demand zone"))

    def test_read_collects_by_direction(self):
        w = [bar(100, 110, 100, 105), bar(104, 108, 102, 106), bar(106, 113, 105, 112)]
        r = price_action_read(w, [], 10.0)
        self.assertIn("inside-bar break", r["bullish"])
        self.assertEqual(r["bearish"], [])

    def test_confirmation_block(self):
        pa = {"bullish": ["engulfing bar"], "bearish": []}
        self.assertEqual(confirmation_block("LONG", pa, 1), "")
        self.assertIn("no confirming pattern", confirmation_block("SHORT", {"bullish": [], "bearish": []}, 1))
        self.assertIn("argues against", confirmation_block("SHORT", pa, 1))
        self.assertIn("argues against", confirmation_block("SHORT", {"bullish": ["pin bar"], "bearish": ["engulfing bar"]}, 1))
        self.assertIn("(1/2)", confirmation_block("LONG", pa, 2))


class EngineGateTests(unittest.TestCase):
    def setUp(self):
        self.df = synthetic_frame()
        self.now = datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ)

    def snap(self, cfg):
        with engine_config.use(cfg):
            return QuantEngine().evaluate_frame(self.df, symbol="CRUDEOIL", now=self.now, interval_minutes=5)

    def test_patterns_always_reported_and_switch_off_by_default(self):
        s = self.snap(engine_config.get())
        self.assertIsNotNone(s.pa_bullish)
        self.assertIsNotNone(s.pa_bearish)
        self.assertEqual(engine_config.from_env().price_action, "off")
        for side in ("LONG", "SHORT"):
            self.assertIn("patterns", s.candidate_plans[side]) if "stop" in s.candidate_plans[side] else None

    def test_confirm_mode_blocks_trades_without_a_pattern(self):
        cfg = replace(engine_config.get(), price_action="confirm", pa_min_confirmations=5, candle_filter=False, trend_mode="half")
        s = self.snap(cfg)
        self.assertNotIn(s.signal, ("LONG", "SHORT"))
        if s.trend_bias != "NEUTRAL" and "stop" in s.candidate_plans.get("LONG", {}) and s.plan_rejection:
            self.assertTrue(s.plan_rejection.startswith("price action") or s.plan_source.endswith("REJECTED"))


class ShadowByPatternTests(unittest.TestCase):
    def test_outcomes_grouped_by_pattern(self):
        t0 = datetime(2026, 11, 16, 10, 0, tzinfo=IST_TZ)
        bars = [{"timestamp": (t0 + timedelta(minutes=5 * i)).isoformat(), "high": hi, "low": lo, "close": cl}
                for i, (hi, lo, cl) in enumerate([(6012, 5998, 6010), (6040, 6005, 6035)])]
        cyc = {"event": "CYCLE_EVALUATED", "symbol": "CRUDEOILM", "bar_ts": bars[0]["timestamp"], "quant": {"candidate_plans": {
            "LONG": {"entry": 6010.0, "stop": 5990.0, "target": 6030.0, "blocked": "", "patterns": ["engulfing bar", "break & retest of R1"]},
            "SHORT": {"entry": 6010.0, "stop": 6025.0, "target": 5980.0, "blocked": "trend is bullish", "patterns": []}}}}
        rep = analyze([cyc], bars_for=lambda _s: bars)["shadow"]["by_pattern"]
        self.assertEqual(rep["engulfing bar"]["n"], 1)
        self.assertEqual(rep["break & retest"]["n"], 1)
        self.assertEqual(rep["(no pattern)"]["n"], 1)


class SweepSetTests(unittest.TestCase):
    def test_pa_list_fixed(self):
        from research.replay import sweep_configs
        cfgs = sweep_configs("pa")
        self.assertEqual(len(cfgs), 6)
        self.assertEqual(sum(1 for _, c in cfgs if c.price_action == "confirm"), 4)


if __name__ == "__main__":
    unittest.main()
