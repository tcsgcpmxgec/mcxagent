import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from core import engine_config
from core.candles import candle_features, check_entry
from core.freshness import IST_TZ
from core.measured_prob import MeasuredRates, apply_measured, setup_key
from core.trade_plan import PlanRejection, plan_fixed
from core.trend import fast_trend
from quant_engine import QuantEngine
from research.replay import RULE_ONLY, run_sweep, sweep_configs
from tests.test_engine_structure import synthetic_frame
from tests.test_replay import trending_history


def bars(closes, spread=2.0, vol=100):
    return [{"open": c, "high": c + spread, "low": c - spread, "close": c, "volume": vol} for c in closes]


class ConfigTests(unittest.TestCase):
    def test_defaults_and_env_override(self):
        self.assertEqual(engine_config.from_env().max_risk_fraction, 0.02)
        os.environ["MAX_RISK_FRACTION"] = "0.01"
        os.environ["ENGINE_PLAN_MODE"] = "points"
        os.environ["ENGINE_TREND_MODE"] = "nonsense"
        try:
            c = engine_config.from_env()
        finally:
            for k in ("MAX_RISK_FRACTION", "ENGINE_PLAN_MODE", "ENGINE_TREND_MODE"):
                del os.environ[k]
        self.assertEqual((c.max_risk_fraction, c.plan_mode, c.trend_mode), (0.01, "points", "fast"))  # bad value falls back

    def test_use_restores_previous(self):
        before = engine_config.get()
        with engine_config.use(replace(before, plan_mode="atr")):
            self.assertEqual(engine_config.get().plan_mode, "atr")
        self.assertEqual(engine_config.get(), before)


class TrendTests(unittest.TestCase):
    def up(self):
        closes = []
        p = 6000.0
        for i in range(60):
            p += 3.0 if i % 6 else -4.0
            closes.append(p)
        return bars(closes)

    def test_rising_market_is_bullish_and_falling_is_bearish(self):
        up = self.up()
        bias, detail = fast_trend(up, up, up[-1]["close"])
        self.assertEqual(bias, "BULLISH", detail)
        down = bars([12000.0 - b["close"] for b in up])
        self.assertEqual(fast_trend(down, down, down[-1]["close"])[0], "BEARISH")

    def test_flat_market_is_neutral(self):
        flat = bars([6000.0 + (1 if i % 2 else -1) for i in range(60)])
        self.assertEqual(fast_trend(flat, flat, 6000.0)[0], "NEUTRAL")

    def test_short_session_gives_no_vwap_or_range_vote(self):
        few = bars([6000.0 + i for i in range(5)])
        bias, _ = fast_trend(few, few, few[-1]["close"])
        self.assertEqual(bias, "NEUTRAL")


class CandleTests(unittest.TestCase):
    def bar(self, o, h, lo, c):
        return {"open": o, "high": h, "low": lo, "close": c}

    def test_features(self):
        f = candle_features(self.bar(100, 110, 90, 105))
        self.assertAlmostEqual(f["close_pos"], 0.75)
        self.assertAlmostEqual(f["upper_wick_pct"], 0.25)
        self.assertAlmostEqual(f["lower_wick_pct"], 0.5)

    def test_long_refused_when_close_in_lower_half(self):
        ok, why, _ = check_entry("LONG", self.bar(105, 110, 90, 95), atr=10, support=None, resistance=None, vwap=None, max_extension_atr=0)
        self.assertFalse(ok)
        self.assertIn("lower half", why)

    def test_long_refused_on_rejection_at_resistance(self):
        # long upper wick reaching the resistance, close still in the upper half
        ok, why, _ = check_entry("LONG", self.bar(100, 120, 99, 112), atr=10, support=None, resistance=119.0, vwap=None, max_extension_atr=0)
        self.assertFalse(ok)
        self.assertIn("rejected at resistance", why)

    def test_short_mirror_and_clean_entry_passes(self):
        ok, why, _ = check_entry("SHORT", self.bar(100, 101, 80, 88), atr=10, support=81.0, resistance=None, vwap=None, max_extension_atr=0)
        self.assertFalse(ok)
        self.assertIn("rejected at support", why)
        ok, _, _ = check_entry("LONG", self.bar(100, 108, 99, 107), atr=10, support=90.0, resistance=130.0, vwap=100.0, max_extension_atr=2.0)
        self.assertTrue(ok)

    def test_stretched_entry_refused(self):
        ok, why, _ = check_entry("LONG", self.bar(100, 128, 99, 127), atr=10, support=None, resistance=None, vwap=100.0, max_extension_atr=2.0)
        self.assertFalse(ok)
        self.assertIn("chasing", why)


class MeasuredProbTests(unittest.TestCase):
    def test_none_below_min_then_rate(self):
        r = MeasuredRates(30)
        k = setup_key("TRENDING", "LONG")
        for i in range(29):
            r.add(k, 1.0 if i < 10 else -1.0)
        self.assertIsNone(r.get(k))
        r.add(k, -1.0)
        p, n = r.get(k)
        self.assertEqual(n, 30)
        self.assertAlmostEqual(p, 10 / 30)

    def test_from_closed_trades_reads_setup_tag(self):
        trades = [{"setup": "auto_rule|TRENDING|LONG", "realized_r_multiple": 1.2}] * 3 + [{"setup": "", "realized_r_multiple": 1.0}]
        r = MeasuredRates.from_closed_trades(trades, min_trades=3)
        self.assertEqual(r.count("TRENDING|LONG"), 3)
        self.assertEqual(r.get("TRENDING|LONG")[0], 1.0)

    def test_apply_measured_blocks_a_losing_setup(self):
        rates = MeasuredRates(5)
        for i in range(10):
            rates.add("TRENDING|LONG", 1.0 if i < 2 else -1.0)   # 20% wins
        q = {"probability_basis": "unmeasured (0/5 trades): pass/fail rules only", "passes_expectancy_gate": True,
             "regime": "TRENDING", "signal": "LONG", "reward_to_risk_ratio": 1.5}
        out = apply_measured(q, rates, 0.35)
        self.assertFalse(out["passes_expectancy_gate"])
        self.assertTrue(out["probability_basis"].startswith("measured on 10"))
        # setups without enough trades are untouched
        q2 = {**q, "regime": "BREAKOUT_EXPANSION"}
        self.assertIs(apply_measured(q2, rates, 0.35), q2)


class PlanTests(unittest.TestCase):
    def test_plan_fixed_geometry_and_rr_floor(self):
        p = plan_fixed("LONG", 6000.0, 50.0, 75.0)
        self.assertEqual((p.stop, p.target, p.reward_risk), (5950.0, 6075.0, 1.5))
        s = plan_fixed("SHORT", 6000.0, 50.0, 75.0)
        self.assertEqual((s.stop, s.target), (6050.0, 5925.0))
        self.assertIsInstance(plan_fixed("LONG", 6000.0, 50.0, 50.0), PlanRejection)
        self.assertNotIsInstance(plan_fixed("LONG", 6000.0, 50.0, 50.0, min_rr=1.0), PlanRejection)


class EngineUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.df = synthetic_frame()
        self.now = datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ)

    def snap(self, cfg=None, rates=None):
        e = QuantEngine()
        e.rates = rates
        if cfg is None:
            return e.evaluate_frame(self.df, symbol="CRUDEOIL", now=self.now, interval_minutes=5)
        with engine_config.use(cfg):
            return e.evaluate_frame(self.df, symbol="CRUDEOIL", now=self.now, interval_minutes=5)

    def test_unmeasured_probability_is_labelled_and_not_invented(self):
        s = self.snap()
        self.assertTrue(s.probability_basis.startswith("unmeasured"), s.probability_basis)
        self.assertEqual(s.win_probability, 0.0)
        self.assertEqual(s.expectancy_r, 0.0)

    def test_assumed_mode_keeps_old_guess(self):
        s = self.snap(replace(engine_config.get(), prob_mode="assumed"))
        self.assertEqual(s.probability_basis, "assumed")
        self.assertGreater(s.win_probability, 0.0)

    def test_fixed_points_plan_geometry(self):
        s = self.snap(replace(engine_config.get(), plan_mode="points", stop_points=50, target_points=75, candle_filter=False, trend_mode="half"))
        if s.trend_bias != "NEUTRAL":
            self.assertEqual(s.plan_source, "FIXED_POINTS")
            self.assertAlmostEqual(abs(s.latest_close - s.stop_loss), 50.0, places=2)
            self.assertAlmostEqual(abs(s.target_price - s.latest_close), 75.0, places=2)

    def test_snapshot_carries_trend_and_candle_fields(self):
        s = self.snap()
        self.assertIn("swing", s.trend_detail)
        self.assertIsNotNone(s.candle_close_pos)

    def test_candidate_plans_shown_for_both_sides_even_without_a_trade(self):
        s = self.snap()
        c = s.candidate_plans
        self.assertEqual(set(c), {"LONG", "SHORT"})
        for side in ("LONG", "SHORT"):
            if "stop" in c[side]:
                self.assertEqual((c[side]["stop"] < c[side]["entry"] < c[side]["target"]), side == "LONG")
                self.assertGreater(c[side]["reward_risk"], 0)
            else:
                self.assertTrue(c[side]["blocked"])

    def test_candidate_plans_flow_to_the_dashboard_view(self):
        from core.today import symbol_view
        s = self.snap()
        v = symbol_view("CRUDEOILM", {"status": "OK", "ltp": s.latest_close, "view": s.to_dict(), "direction": "NO_TRADE"})
        self.assertEqual(set(v["candidates"]), {"LONG", "SHORT"})
        self.assertIn("probability_basis", v)

    def test_measured_losing_setup_blocks_engine_gate(self):
        base = self.snap(replace(engine_config.get(), trend_mode="half", candle_filter=False))
        if base.signal not in ("LONG", "SHORT"):
            self.skipTest("fixture produced no signal")
        rates = MeasuredRates(5)
        for i in range(10):
            rates.add(setup_key(base.regime, base.signal), 1.0 if i < 2 else -1.0)
        s = self.snap(replace(engine_config.get(), trend_mode="half", candle_filter=False), rates=rates)
        self.assertEqual(s.signal, "NO_TRADE")
        self.assertTrue(s.probability_basis.startswith("measured on 10"))


class SweepTests(unittest.TestCase):
    def test_list_is_fixed_and_rule_only(self):
        cfgs = sweep_configs()
        self.assertEqual(len(cfgs), 9)
        self.assertTrue(all(c.min_trades_for_prob == RULE_ONLY for _, c in cfgs))

    def test_scalp_list_is_fixed_points_around_20(self):
        from research.replay import sweep_configs as sc
        cfgs = sc("scalp")
        self.assertEqual(len(cfgs), 6)
        self.assertTrue(all(c.plan_mode == "points" and c.target_points == 20 for _, c in cfgs))

    def test_runs_end_to_end_on_small_history(self):
        import research.replay as rp
        orig = rp.sweep_configs
        rp.sweep_configs = lambda *a: orig()[:2]
        try:
            rows = run_sweep([("k", trending_history(days=4))], "CRUDEOILM")
        finally:
            rp.sweep_configs = orig
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertIn("edge_vs_random", r)
            self.assertIn("holds", r)


if __name__ == "__main__":
    unittest.main()


class ShadowOutcomeTests(unittest.TestCase):
    def test_blocked_and_qualified_plans_are_scored_on_later_bars(self):
        from core.analysis import analyze, block_kind
        t0 = datetime(2026, 11, 16, 10, 0, tzinfo=IST_TZ)

        def bar(i, hi, lo, cl):
            return {"timestamp": (t0 + timedelta(minutes=5 * i)).isoformat(), "high": hi, "low": lo, "close": cl}
        # after the signal bar (i=0) price rises 60 points: a LONG with stop 6000 / target 6030 wins, the SHORT loses
        bars = [bar(0, 6012, 5998, 6010), bar(1, 6040, 6005, 6035)]
        cyc = {"event": "CYCLE_EVALUATED", "symbol": "CRUDEOILM", "bar_ts": bars[0]["timestamp"], "quant": {"signal": "NO_TRADE", "candidate_plans": {
            "LONG": {"entry": 6010.0, "stop": 5990.0, "target": 6030.0, "reward_risk": 1.0, "risk_points": 20.0, "blocked": ""},
            "SHORT": {"entry": 6010.0, "stop": 6025.0, "target": 5980.0, "reward_risk": 2.0, "risk_points": 15.0, "blocked": "candle filter: stretched 2.3 ATR above VWAP"},
        }}}
        rep = analyze([cyc, dict(cyc)], bars_for=lambda _s: bars)  # duplicate cycle must count once
        g = rep["shadow"]["by_block_reason"]
        self.assertEqual(rep["shadow"]["n_plans"], 2)
        self.assertEqual(g["qualified"]["n"], 1)
        self.assertGreater(g["qualified"]["avg_r"], 0)
        self.assertLess(g["candle filter"]["avg_r"], 0)

    def test_block_kind_labels(self):
        from core.analysis import block_kind
        self.assertEqual(block_kind(""), "qualified")
        self.assertEqual(block_kind("trend is bearish"), "against trend")
        self.assertEqual(block_kind("no room: nearest R1 gives 0.4R"), "no room")
