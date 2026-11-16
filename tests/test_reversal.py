import unittest
from dataclasses import replace
from datetime import datetime
from unittest import mock

from core import engine_config
from core.freshness import IST_TZ
from core.reversal import structure_shift
from tests.test_engine_structure import synthetic_frame


def b(h, lo, c=None):
    c = (h + lo) / 2 if c is None else c
    return {"open": c, "high": h, "low": lo, "close": c, "volume": 100}


# An up-leg: swing low at 8300 (index 2), rally to 8360, pull back.
UP = [b(8320, 8310), b(8315, 8305), b(8310, 8300), b(8320, 8308), b(8330, 8318),
      b(8345, 8330), b(8360, 8344), b(8352, 8340), b(8345, 8335), b(8335, 8318, 8320), b(8325, 8310, 8312)]


class StructureShiftTests(unittest.TestCase):
    def test_fresh_break_of_swing_low_in_bullish_trend_is_short(self):
        rows = UP + [b(8312, 8290, 8292)]  # previous close 8312 >= 8300, now 8292 < 8300
        side, why = structure_shift(rows, "BULLISH", atr=15.0)
        self.assertEqual(side, "SHORT", why)
        self.assertIn("8300", why)

    def test_neutral_trend_also_allowed(self):
        side, _ = structure_shift(UP + [b(8312, 8290, 8292)], "NEUTRAL", atr=15.0)
        self.assertEqual(side, "SHORT")

    def test_not_against_an_already_bearish_read(self):
        side, _ = structure_shift(UP + [b(8312, 8290, 8292)], "BEARISH", atr=15.0)
        self.assertNotEqual(side, "SHORT")

    def test_fires_only_once_on_the_break(self):
        rows = UP + [b(8312, 8290, 8292), b(8295, 8280, 8285)]  # second bar: previous close already below
        side, why = structure_shift(rows, "BULLISH", atr=15.0)
        self.assertIsNone(side)

    def test_small_leg_is_not_a_reversal(self):
        side, why = structure_shift(UP + [b(8312, 8290, 8292)], "BULLISH", atr=100.0)  # 60 pt leg < 1 ATR
        self.assertIsNone(side)
        self.assertIn("leg up only", why)

    def test_long_mirror(self):
        mirror = [b(16600 - r["low"], 16600 - r["high"], 16600 - r["close"]) for r in UP + [b(8312, 8290, 8292)]]
        side, why = structure_shift(mirror, "BEARISH", atr=15.0)
        self.assertEqual(side, "LONG", why)

    def test_too_few_bars(self):
        self.assertIsNone(structure_shift(UP[:3], "BULLISH", atr=15.0)[0])


class EngineWiringTests(unittest.TestCase):
    def snap(self, cfg):
        from quant_engine import QuantEngine
        with engine_config.use(cfg):
            return QuantEngine().evaluate_frame(synthetic_frame(), symbol="CRUDEOIL",
                                                now=datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ), interval_minutes=5)

    def base(self):
        return replace(engine_config.EngineConfig(), plan_mode="points", stop_points=30, target_points=50,
                       candle_filter=False, min_trades_for_prob=10**9)

    def test_off_by_default(self):
        self.assertEqual(engine_config.EngineConfig().reversal_mode, "off")
        with mock.patch("quant_engine.structure_shift", return_value=("SHORT", "test break")) as m:
            s = self.snap(self.base())
        m.assert_not_called()
        self.assertNotEqual(s.plan_source, "REVERSAL")

    def test_reversal_sets_signal_and_plan(self):
        with mock.patch("quant_engine.structure_shift", return_value=("SHORT", "test break")):
            s = self.snap(replace(self.base(), reversal_mode="on"))
        self.assertEqual(s.plan_source, "REVERSAL")
        self.assertEqual(s.signal, "SHORT")
        self.assertAlmostEqual(s.stop_loss - s.latest_close, 30.0, places=2)
        self.assertAlmostEqual(s.latest_close - s.target_price, 50.0, places=2)
        self.assertIn("test break", s.reversal_setup)

    def test_candle_filter_still_applies_to_reversal(self):
        with mock.patch("quant_engine.structure_shift", return_value=("SHORT", "x")), \
                mock.patch("quant_engine.check_entry", return_value=(False, "closed in the upper half", {})):
            s = self.snap(replace(self.base(), reversal_mode="on", candle_filter=True))
        self.assertEqual(s.signal, "NO_TRADE")
        self.assertIn("candle filter", s.plan_rejection)

    def test_no_break_leaves_engine_unchanged(self):
        cfg = self.base()
        a = self.snap(cfg)
        with mock.patch("quant_engine.structure_shift", return_value=(None, "reversal: no fresh structure break")):
            b2 = self.snap(replace(cfg, reversal_mode="on"))
        self.assertEqual((a.signal, a.stop_loss, a.target_price, a.plan_source),
                         (b2.signal, b2.stop_loss, b2.target_price, b2.plan_source))


class SweepSetTests(unittest.TestCase):
    def test_reversal_set_is_fixed(self):
        from research.replay import RULE_ONLY, sweep_configs
        cfgs = sweep_configs("reversal")
        self.assertEqual(len(cfgs), 5)
        self.assertEqual(cfgs[0][1].reversal_mode, "off")
        self.assertEqual(cfgs[1][1].reversal_mode, "on")
        self.assertTrue(all(c.min_trades_for_prob == RULE_ONLY for _, c in cfgs))


class MinRewardPointsTests(unittest.TestCase):
    def test_short_needs_20_points_to_support(self):
        from core.levels import Level
        from core.trade_plan import PlanRejection, plan_trade
        lv = [Level(8320, "ZONE"), Level(8288, "ZONE")]  # support 12 pts below 8300
        r = plan_trade("SHORT", 8300.0, 15.0, lv, min_rr=0.0, min_stop_points=20, max_stop_points=35, min_reward_points=20)
        self.assertIsInstance(r, PlanRejection)
        self.assertIn("12 pts", r.reason)
        lv = [Level(8320, "ZONE"), Level(8270, "ZONE")]  # 30 pts of room
        p = plan_trade("SHORT", 8300.0, 15.0, lv, min_rr=0.0, min_stop_points=20, max_stop_points=35, min_reward_points=20)
        self.assertNotIsInstance(p, PlanRejection)
        self.assertEqual(p.target, 8270.0)
        self.assertGreaterEqual(p.stop - p.entry, 20.0)

    def test_off_by_default(self):
        self.assertEqual(engine_config.EngineConfig().min_reward_points, 0.0)


if __name__ == "__main__":
    unittest.main()


class LocationAndFlipTests(unittest.TestCase):
    def test_cooldown_same_side_only(self):
        from datetime import timedelta
        from core.risk_limits import check_limits
        now = datetime(2026, 11, 16, 15, 25, tzinfo=IST_TZ)
        loss = [{"closed_at": (now - timedelta(minutes=2)).isoformat(), "realized_pnl_inr": -350.0, "side": "SHORT"}]
        kw = dict(now=now, closed_trades=loss, open_positions=0, baseline_capital_inr=20000)
        self.assertFalse(check_limits(**kw, side="LONG").allowed)                       # default: both sides wait
        self.assertTrue(check_limits(**kw, side="LONG", cooldown_same_side=True).allowed)
        self.assertFalse(check_limits(**kw, side="SHORT", cooldown_same_side=True).allowed)

    def test_new_switches_default_off(self):
        c = engine_config.EngineConfig()
        self.assertEqual((c.min_room_points, c.bounce_mode, c.flip_on_signal, c.cooldown_same_side), (0.0, "off", False, False))

    def test_room_check_rejects_sell_into_support(self):
        from quant_engine import QuantEngine
        from core.range_mode import Zone
        cfg = replace(engine_config.EngineConfig(), plan_mode="points", stop_points=30, target_points=50,
                      candle_filter=False, min_trades_for_prob=10**9, reversal_mode="on", min_room_points=20.0)
        with mock.patch("quant_engine.structure_shift", return_value=("SHORT", "x")):
            with engine_config.use(cfg):
                df = synthetic_frame()
                e = QuantEngine()
                base = e.evaluate_frame(df, symbol="CRUDEOIL", now=datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ), interval_minutes=5)
                z = Zone(base.latest_close - 8, base.latest_close - 5, 3, True)  # support zone 5 pts below
                with mock.patch("quant_engine.significant_zones", return_value=[z]):
                    s = e.evaluate_frame(df, symbol="CRUDEOIL", now=datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ), interval_minutes=5)
        self.assertEqual(s.signal, "NO_TRADE")
        self.assertIn("no room: support zone 5 pts", s.plan_rejection)

    def test_close_on_opposite_signal(self):
        from core import paper_trader
        pos = mock.Mock(side="SHORT", trade_id="t1", stop_loss=8330)
        rc = mock.Mock()
        rc.list_open_positions.return_value = [pos]
        rc.close_paper_position.return_value = mock.Mock(trade_id="t1", to_dict=lambda: {"trade_id": "t1"})
        j = mock.Mock()
        q = {"signal": "LONG", "plan_rejection": "", "passes_expectancy_gate": True, "plan_source": "REVERSAL"}
        with engine_config.use(replace(engine_config.EngineConfig(), flip_on_signal=False)):
            self.assertEqual(paper_trader.close_on_opposite_signal(redis_client=rc, journal=j, symbol="CRUDEOILM", quant=q, ltp=8320.0), [])
        with engine_config.use(replace(engine_config.EngineConfig(), flip_on_signal=True)):
            self.assertEqual(paper_trader.close_on_opposite_signal(redis_client=rc, journal=j, symbol="CRUDEOILM", quant=q, ltp=8320.0), ["t1"])
            same = dict(q, signal="SHORT")
            self.assertEqual(paper_trader.close_on_opposite_signal(redis_client=rc, journal=j, symbol="CRUDEOILM", quant=same, ltp=8320.0), ["t1"][:0])

    def test_location_set_is_fixed_and_replay_runs_with_flip(self):
        from research.replay import replay, sweep_configs
        from tests.test_replay import trending_history
        cfgs = sweep_configs("location")
        self.assertEqual(len(cfgs), 5)
        rep = replay(trending_history(days=4), "CRUDEOILM", cfg=cfgs[3][1])
        self.assertIn("equity", rep)
