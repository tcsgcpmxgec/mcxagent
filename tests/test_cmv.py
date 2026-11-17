import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest import mock

from cmv import curve, decision, momentum, report, sizing
from cmv.bars import Bar, atr, daily, resample
from cmv.config import CmvConfig
from cmv.contracts import Contract, futures_from_dump, roll_date, select, trading_days_between
from core.freshness import IST_TZ

CFG = CmvConfig()


def bars(closes, minutes=15, spread=5.0, start=datetime(2026, 11, 16, 9, 0, tzinfo=IST_TZ)):
    return [Bar(start + timedelta(minutes=minutes * i), c, c + spread, c - spread, c, minutes) for i, c in enumerate(closes)]


def days(closes):
    return bars(closes, minutes=24 * 60, start=datetime(2026, 9, 1, 9, 0, tzinfo=IST_TZ))


# ------------------------------------------------------------------ contracts and rollover
class ContractTests(unittest.TestCase):
    def dump(self):
        rows = [{"name": "CRUDEOILM", "instrument_type": "FUT", "tradingsymbol": t, "instrument_token": i, "expiry": e, "lot_size": 1}
                for i, (t, e) in enumerate((("M26NOV", "2026-11-19"), ("M26DEC", "2026-12-17"), ("M27JAN", "2027-01-19")))]
        rows.append({"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "BIG", "instrument_token": 9, "expiry": "2026-11-19"})
        rows.append({"name": "CRUDEOILM", "instrument_type": "CE", "tradingsymbol": "OPT", "instrument_token": 8, "expiry": "2026-11-19"})
        return rows

    def test_dump_parsing_keeps_only_this_symbols_futures_sorted(self):
        fs = futures_from_dump(self.dump(), "CRUDEOILM")
        self.assertEqual([f.tradingsymbol for f in fs], ["M26NOV", "M26DEC", "M27JAN"])
        self.assertEqual(fs[0].expiry, date(2026, 11, 19))

    def test_roll_date_counts_trading_days_not_calendar_days(self):
        # 19 Nov 2026 is a Thursday; 5 trading days back: 18, 17, 16 (Mon), 13 (Fri), 12 (Thu)
        self.assertEqual(roll_date(date(2026, 11, 19), 5), date(2026, 11, 12))
        self.assertEqual(trading_days_between(date(2026, 11, 13), date(2026, 11, 16)), 1)  # weekend skipped

    def test_select_before_and_after_the_roll(self):
        fs = futures_from_dump(self.dump(), "CRUDEOILM")
        before = select(fs, date(2026, 11, 11), 5)
        self.assertEqual((before.m1.tradingsymbol, before.m2.tradingsymbol, before.rolled), ("M26NOV", "M26DEC", False))
        self.assertEqual(before.days_between, 28)
        after = select(fs, date(2026, 11, 12), 5)
        self.assertEqual((after.m1.tradingsymbol, after.m2.tradingsymbol, after.rolled), ("M26DEC", "M27JAN", True))
        self.assertEqual(after.roll_date, date(2026, 11, 12))

    def test_no_m2_listed(self):
        p = select([Contract("ONLY", date(2026, 12, 17), 1)], date(2026, 11, 16), 5)
        self.assertIsNone(p.m2)
        self.assertIsNone(p.days_between)

    def test_nothing_unexpired_raises(self):
        with self.assertRaises(ValueError):
            select([Contract("OLD", date(2026, 10, 19), 1)], date(2026, 11, 16), 5)


# ------------------------------------------------------------------ bars
class BarTests(unittest.TestCase):
    def test_resample_anchors_at_0900_and_drops_the_incomplete_last_bar(self):
        t0 = datetime(2026, 11, 16, 9, 0, tzinfo=IST_TZ)
        rows = [{"timestamp": t0 + timedelta(minutes=5 * i), "open": i, "high": i + 1, "low": i - 1, "close": i} for i in range(5)]
        b = resample(rows, 15)
        self.assertEqual(len(b), 1)  # 09:15 bar has only 2 of 3 five-minute candles
        self.assertEqual((b[0].start.hour, b[0].start.minute, b[0].o, b[0].h, b[0].l, b[0].c), (9, 0, 0, 3, -1, 2))
        self.assertEqual(len(daily(rows)), 1)

    def test_atr(self):
        self.assertEqual(atr(bars([100.0] * 20), 14), 10.0)
        self.assertEqual(atr(bars([100.0] * 5), 14), 0.0)


# ------------------------------------------------------------------ momentum (A)
class MomentumTests(unittest.TestCase):
    cfg = replace(CFG, daily_bias=False)

    def test_up_trend_with_breakout(self):
        m = momentum.evaluate(bars([8000 + 10 * i for i in range(80)]), [], self.cfg)  # steps larger than the bar range
        self.assertEqual((m.trend, m.breakout), ("UP", True))
        self.assertGreater(m.strength, 0)

    def test_down_trend_without_breakout(self):
        closes = [8100 - i for i in range(79)] + [8030.0]  # last bar bounces back inside the range
        m = momentum.evaluate(bars(closes), [], self.cfg)
        self.assertFalse(m.breakout)

    def test_flat_is_none_and_short_history_says_so(self):
        self.assertEqual(momentum.evaluate(bars([8000.0] * 80), [], self.cfg).trend, "NONE")
        self.assertIn("need", momentum.evaluate(bars([8000.0] * 10), [], self.cfg).reason)

    def test_daily_bias_must_agree_and_fails_closed_without_history(self):
        cfg = replace(CFG, daily_bias=True, daily_fast=5, daily_slow=20)
        up = bars([8000 + 10 * i for i in range(80)])
        self.assertEqual(momentum.evaluate(up, days([7000 + 10 * i for i in range(30)]), cfg).trend, "UP")
        self.assertEqual(momentum.evaluate(up, days([9000 - 10 * i for i in range(30)]), cfg).trend, "NONE")
        r = momentum.evaluate(up, days([8000.0] * 5), cfg)
        self.assertEqual(r.trend, "NONE")
        self.assertIn("fail closed", r.reason)


# ------------------------------------------------------------------ curve (B)
class CurveTests(unittest.TestCase):
    def test_zscore_tight_and_loose(self):
        cfg = replace(CFG, spread_method="zscore", z_window=20)
        base = [50.0 + (i % 2) for i in range(40)]
        self.assertEqual(curve.evaluate(base + [60.0], [8000.0] * 41, None, 20.0, cfg).signal, "TIGHT")
        self.assertEqual(curve.evaluate(base + [40.0], [8000.0] * 41, None, 20.0, cfg).signal, "LOOSE")
        self.assertEqual(curve.evaluate([50.0] * 5, [8000.0] * 5, None, 20.0, cfg).signal, "UNAVAILABLE")

    def test_raw_positive_spread_is_not_read_as_tight(self):
        # M1 above M2 every bar, but steady: z-score says nothing special
        cfg = replace(CFG, spread_method="zscore", z_window=20, z_change=5.0)
        s = curve.evaluate([80.0 + (i % 5) for i in range(40)] + [82.0], [8000.0] * 41, None, 20.0, cfg)
        self.assertEqual(s.signal, "NEUTRAL")
        self.assertFalse(s.supports_long or s.supports_short)

    def test_carry_adjusted(self):
        cfg = replace(CFG, spread_method="carry", carry_rate=0.0730, carry_band_atr=0.5)
        # theoretical carry = 10000 x 0.073 x 50 / 365 = 100: a spread of -100 is exactly "normal carry"
        self.assertEqual(curve.evaluate([-100.0] * 6, [10000.0] * 6, 50, 20.0, cfg).signal, "NEUTRAL")
        self.assertEqual(curve.evaluate([-80.0] * 6, [10000.0] * 6, 50, 20.0, cfg).signal, "TIGHT")
        self.assertEqual(curve.evaluate([-120.0] * 6, [10000.0] * 6, 50, 20.0, cfg).signal, "LOOSE")
        self.assertEqual(curve.evaluate([-80.0], [10000.0], None, 20.0, cfg).signal, "UNAVAILABLE")

    def test_carry_momentum_vs_daily_mean_and_tightening(self):
        cfg = replace(CFG, spread_method="carrymom", carry_days=5, carry_band_atr=0.5, z_change=0.5, trend_bars=4)
        daily_sp = [50.0] * 5
        self.assertEqual(curve.evaluate([62.0] * 6, [8000.0] * 6, None, 20.0, cfg, daily_sp).signal, "TIGHT")
        self.assertEqual(curve.evaluate([38.0] * 6, [8000.0] * 6, None, 20.0, cfg, daily_sp).signal, "LOOSE")
        rising = curve.evaluate([44.0, 46.0, 50.0, 54.0, 56.0, 58.0], [8000.0] * 6, None, 20.0, cfg, daily_sp)
        self.assertEqual(rising.signal, "TIGHTENING")
        self.assertTrue(rising.supports_long)
        self.assertEqual(curve.evaluate([62.0], [8000.0], None, 20.0, cfg, [50.0] * 3).signal, "UNAVAILABLE")

    def test_tight_but_loosening_fast_is_mixed_and_supports_neither(self):
        cfg = replace(CFG, spread_method="carrymom", carry_days=5, carry_band_atr=0.5, z_change=0.5, trend_bars=4)
        s = curve.evaluate([90.0, 85.0, 80.0, 75.0, 70.0, 65.0], [8000.0] * 6, None, 20.0, cfg, [50.0] * 5)
        self.assertEqual(s.signal, "MIXED")
        self.assertFalse(s.supports_long or s.supports_short)


# ------------------------------------------------------------------ sizing (C)
class SizingTests(unittest.TestCase):
    def test_lots_formula(self):
        # budget 100,000 x 2% = 2,000; stop 2 x 20 = 40 pts x 10 (CRUDEOILM) = 400/lot -> floor(5.0) = 5, margin caps
        with mock.patch("cmv.sizing.max_lots_by_margin", return_value=99):
            s = sizing.size(symbol="CRUDEOILM", capital=100000, max_risk_fraction=0.02, atr_points=20, stop_atr=2.0, price=8000)
        self.assertEqual((s.lots, s.stop_points, s.risk_per_lot_inr, s.budget_inr), (5, 40.0, 400.0, 2000.0))

    def test_multiplier_differs_by_contract(self):
        mini = sizing.size(symbol="CRUDEOILM", capital=20000, max_risk_fraction=0.05, atr_points=25, stop_atr=2.0, price=8000)
        big = sizing.size(symbol="CRUDEOIL", capital=20000, max_risk_fraction=0.05, atr_points=25, stop_atr=2.0, price=8000)
        self.assertEqual((mini.lots, mini.risk_per_lot_inr), (1, 500.0))
        self.assertEqual((big.lots, big.risk_per_lot_inr), (0, 5000.0))
        self.assertIn("under 1 lot", big.reason)

    def test_margin_caps_and_fixed_one_lot(self):
        capped = sizing.size(symbol="CRUDEOILM", capital=20000, max_risk_fraction=0.5, atr_points=10, stop_atr=2.0, price=8000)
        self.assertEqual(capped.lots, 1)
        self.assertIn("margin cap", capped.reason)
        with mock.patch("cmv.sizing.max_lots_by_margin", return_value=99):
            fixed = sizing.size(symbol="CRUDEOILM", capital=100000, max_risk_fraction=0.02, atr_points=20, stop_atr=2.0,
                                price=8000, vol_sizing=False)
        self.assertEqual(fixed.lots, 1)

    def test_no_atr_no_trade(self):
        self.assertEqual(sizing.size(symbol="CRUDEOILM", capital=20000, max_risk_fraction=0.05, atr_points=0,
                                     stop_atr=2.0, price=8000).lots, 0)


# ------------------------------------------------------------------ decision (one rule set)
NOW = datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ)


class DecisionTests(unittest.TestCase):
    cfg = replace(CFG, daily_bias=False, spread_method="carrymom", carry_days=5)

    def call(self, closes, spreads, pos=None, limits="", now=NOW, cfg=None, capital=20000.0):
        return decision.on_bar(now=now, bars=bars(closes), days=[], spreads=spreads, m1_closes=[closes[-1]] * len(spreads),
                               days_between=None, position=pos, daily_spreads=[50.0] * 5, capital=capital,
                               max_risk_fraction=0.05, blocked_by_limits=limits, cfg=cfg or self.cfg)

    up = [8000.0 + 10 * i for i in range(80)]
    down = [9000.0 - 10 * i for i in range(80)]
    tight, loose = [62.0] * 6, [38.0] * 6

    def test_long_needs_a_tight_curve(self):
        d = self.call(self.up, self.tight)
        self.assertEqual((d.action, d.side, d.lots), ("ENTER", "LONG", 1))
        self.assertLess(d.stop, self.up[-1])
        for k in ("trend", "spread", "curve", "atr", "lots"):
            self.assertIn(k, d.context)

    def test_disagreement_blocks_with_the_reason(self):
        d = self.call(self.up, self.loose)
        self.assertEqual((d.action, d.side), ("BLOCK", "LONG"))
        self.assertIn("disagree", d.reason)
        self.assertEqual(self.call(self.down, self.tight).action, "BLOCK")
        self.assertEqual(self.call(self.down, self.loose).side, "SHORT")

    def test_veto_mode_lets_momentum_trade_when_the_curve_is_neutral_or_missing(self):
        veto = replace(self.cfg, curve_mode="veto")
        neutral = [50.0] * 6
        self.assertEqual(self.call(self.up, neutral).action, "BLOCK")              # require: neutral blocks
        d = self.call(self.up, neutral, cfg=veto)
        self.assertEqual(d.action, "ENTER")
        self.assertIn("momentum only", d.reason)
        self.assertEqual(self.call(self.up, [], cfg=veto).action, "ENTER")        # no M2 data
        self.assertEqual(self.call(self.up, self.loose, cfg=veto).action, "BLOCK")  # against still blocks
        self.assertIn("curve agrees", self.call(self.up, self.tight, cfg=veto).reason)

    def test_curve_filter_off_ignores_the_curve(self):
        self.assertEqual(self.call(self.up, self.loose, cfg=replace(self.cfg, curve_filter=False)).action, "ENTER")

    def test_limits_window_and_size(self):
        self.assertEqual(self.call(self.up, self.tight, limits="daily loss limit reached").action, "BLOCK")
        self.assertEqual(self.call(self.up, self.tight, now=NOW.replace(hour=22, minute=50)).action, "NONE")
        self.assertEqual(self.call(self.up, self.tight, capital=1000.0).action, "SKIP")

    def test_exits_on_trend_flip_and_curve_turning(self):
        long = decision.OpenTrade("LONG", 8000.0, 7980.0, 8000.0, 1, 10.0)
        self.assertIn("trend flip", self.call(self.down, self.tight, pos=long).reason)
        self.assertIn("curve turned", self.call(self.up, self.loose, pos=long).reason)
        self.assertEqual(self.call(self.up, self.tight, pos=long).action, "HOLD")

    def test_stop_and_trail_on_live_prices(self):
        t = decision.OpenTrade("SHORT", 8000.0, 8020.0, 8000.0, 1, 10.0)  # 2 ATR stop, 3 ATR trail
        self.assertEqual(decision.on_price(t, 8010.0, self.cfg), (False, "", None))
        hit, _, new = decision.on_price(t, 7940.0, self.cfg)
        self.assertEqual((hit, new), (False, 7970.0))           # 3 ATR = 30 behind the best price 7940
        self.assertEqual(decision.on_price(t, 7960.0, self.cfg)[2], None)  # never loosened
        self.assertTrue(decision.on_price(t, 7971.0, self.cfg)[0])

    def test_staged_targets_off_by_default(self):
        t = decision.OpenTrade("LONG", 8000.0, 7980.0, 8000.0, 3, 10.0, initial_lots=3)
        self.assertEqual(decision.on_target(t, 8100.0, self.cfg), (0, ""))

    def test_staged_targets_close_a_share_each_and_the_last_closes_the_rest(self):
        cfg = replace(self.cfg, targets_atr="1,2,3")
        t = decision.OpenTrade("SHORT", 8000.0, 8020.0, 8000.0, 3, 10.0, initial_lots=3)
        self.assertEqual(decision.target_prices(t, cfg), [7990.0, 7980.0, 7970.0])
        self.assertEqual(decision.on_target(t, 7995.0, cfg)[0], 0)
        n, why = decision.on_target(t, 7990.0, cfg)
        self.assertEqual((n, t.targets_hit), (1, 1))
        self.assertIn("T1", why)
        t.lots -= n
        self.assertEqual(decision.on_target(t, 7990.0, cfg)[0], 0)  # T1 is taken once
        n, _ = decision.on_target(t, 7969.0, cfg)                    # a gap through T2 and T3 closes the rest
        self.assertEqual((n, t.targets_hit), (2, 3))

    def test_target_lot_split(self):
        self.assertEqual(decision.target_lots(3, 3), [1, 1, 1])
        self.assertEqual(decision.target_lots(4, 3), [2, 1, 1])
        self.assertEqual(decision.target_lots(1, 3), [1, 0, 0])      # 1 lot exits whole at T1

    def test_targets_do_not_change_the_stop_or_trail(self):
        cfg = replace(self.cfg, targets_atr="1,2,3")
        a = decision.OpenTrade("SHORT", 8000.0, 8020.0, 8000.0, 1, 10.0)
        b = decision.OpenTrade("SHORT", 8000.0, 8020.0, 8000.0, 1, 10.0)
        for px in (8010.0, 7940.0, 7960.0, 7971.0):
            self.assertEqual(decision.on_price(a, px, self.cfg), decision.on_price(b, px, cfg))

    def test_targets_accept_slash_for_gcloud_env(self):
        self.assertEqual(replace(self.cfg, targets_atr="1/2/3").target_levels(), [1.0, 2.0, 3.0])

    def test_bad_targets_rejected(self):
        with self.assertRaises(ValueError):
            replace(self.cfg, targets_atr="2,1").target_levels()


# ------------------------------------------------------------------ report and watchdog
class ReportTests(unittest.TestCase):
    def test_stats_profit_factor_and_drawdown(self):
        s = report.trade_stats([30.0, -10.0, -10.0, 20.0], [290.0, -110.0, -110.0, 190.0])
        self.assertEqual((s["trades"], s["win_pct"], s["avg_win_pts"], s["avg_loss_pts"], s["profit_factor"]), (4, 50, 25.0, -10.0, 2.5))
        self.assertEqual(s["max_drawdown_inr"], -220.0)

    def test_watchdog(self):
        bt = {"period": ["a", "b"], "runs": {"C momentum + curve + vol sizing (carrymom)": {"trades": 40, "win_pct": 47, "profit_factor": 2.0}}}
        few = [{"setup": "cmv|carrymom|LONG", "realized_points": 10, "realized_pnl_inr": 50, "closed_at": "x", "exit_reason": "STOP_LOSS"}]
        self.assertTrue(report.watchdog(few, bt, CFG)["verdict"].startswith("TOO_EARLY"))
        bad = [{"setup": "cmv|carrymom|LONG", "realized_points": -10, "realized_pnl_inr": -110, "closed_at": f"{i:03d}"} for i in range(25)]
        self.assertTrue(report.watchdog(bad, bt, CFG)["verdict"].startswith("DRIFT"))
        old = [{"setup": "auto_rule|TRENDING|LONG", "realized_points": -10, "realized_pnl_inr": -110}] * 30
        self.assertEqual(report.watchdog(old, bt, CFG)["live_trades"], 0)  # old engine trades are not counted
        self.assertTrue(report.watchdog([], None, CFG)["verdict"].startswith("NO_BACKTEST"))

    def test_curve_day_summary(self):
        e = [{"event": "CURVE_BAR", "spread": 50.0, "m1": "A", "m2": "B", "curve": "TIGHT", "bar_start": "t1"},
             {"event": "CURVE_BAR", "spread": 40.0, "m1": "A", "m2": "B", "curve": "LOOSE", "bar_start": "t2"},
             {"event": "CMV_DECISION", "action": "BLOCK", "reason": "trend UP but curve LOOSE"}]
        s = report.curve_day(e)
        self.assertEqual((s["bars"], s["spread"]["min"], s["blocked_by_curve"]), (2, 40.0, 1))


class ConfigTests(unittest.TestCase):
    def test_env_overrides_and_validation(self):
        with mock.patch.dict("os.environ", {"CMV_SPREAD_METHOD": "zscore", "CMV_DAILY_BIAS": "off", "CMV_STOP_ATR": "1.5"}):
            c = CmvConfig.from_env()
        self.assertEqual((c.spread_method, c.daily_bias, c.stop_atr), ("zscore", False, 1.5))
        with mock.patch.dict("os.environ", {"CMV_SPREAD_METHOD": "raw"}), self.assertRaises(ValueError):
            CmvConfig.from_env()


if __name__ == "__main__":
    unittest.main()


class PlanTests(unittest.TestCase):
    cfg = replace(CFG, daily_bias=False, spread_method="carrymom", carry_days=5)

    def watch(self, closes, spreads, pos=None, cfg=None):
        d = decision.on_bar(now=NOW, bars=bars(closes), days=[], spreads=spreads, m1_closes=[closes[-1]] * len(spreads),
                            days_between=None, position=pos, daily_spreads=[50.0] * 5, capital=20000.0,
                            max_risk_fraction=0.05, cfg=cfg or self.cfg)
        return d.context["watch"]

    def test_flat_up_trend_gives_buy_trigger_stop_and_no_target(self):
        closes = [8000.0 + 10 * i for i in range(80)]
        w = self.watch(closes, [62.0] * 6)
        self.assertTrue(w["buy"]["ready"])
        self.assertEqual(w["buy"]["trigger"], max(c + 5 for c in closes[-8:]))  # the 8-bar high the next close must beat
        self.assertAlmostEqual(w["buy"]["stop"], w["buy"]["trigger"] - 2 * w["atr"], delta=0.11)
        self.assertFalse(w["sell"]["ready"])
        self.assertIn("MA20", " ".join(w["sell"]["needs"]))
        self.assertTrue(w["summary"].startswith("Looking for: BUY"))
        self.assertIn("trailing stop", w["target"])
        self.assertEqual(w["next_check"], "05:15")  # bar times are IST in the test helper; next close after the last bar

    def test_require_mode_lists_the_curve_condition_and_veto_does_not(self):
        closes = [8000.0 + 10 * i for i in range(80)]
        self.assertIn("curve TIGHT/TIGHTENING (now NEUTRAL)", self.watch(closes, [50.0] * 6)["buy"]["needs"])
        veto = self.watch(closes, [50.0] * 6, cfg=replace(self.cfg, curve_mode="veto"))
        self.assertTrue(veto["buy"]["ready"])
        self.assertEqual(veto["buy"]["curve_role"], "momentum only (curve neutral)")

    def test_in_a_trade_lists_the_exits(self):
        pos = decision.OpenTrade("LONG", 8700.0, 8650.0, 8790.0, 1, 10.0)
        w = self.watch([8000.0 + 10 * i for i in range(80)], [62.0] * 6, pos=pos)
        self.assertEqual(w["position"]["stop"], 8650.0)
        self.assertTrue(any("trail" in x for x in w["position"]["exits"]))
        self.assertTrue(any("23:15" in x for x in w["position"]["exits"]))


class ResearchEntryTests(unittest.TestCase):
    cfg = replace(CFG, daily_bias=False, curve_filter=False)

    def test_pullback_needs_a_dip_to_the_fast_average_and_a_close_back_up(self):
        closes = [8000.0 + 10 * i for i in range(80)]
        b = bars(closes)
        ma20 = sum(closes[-20:]) / 20
        dip = Bar(b[-1].start, ma20 + 5, ma20 + 40, ma20 - 1, ma20 + 30, 15)   # low touches MA20, green, closes above
        m = momentum.evaluate(b[:-1] + [dip], [], replace(self.cfg, entry_mode="pullback"))
        self.assertTrue(m.breakout, m.reason)
        self.assertIn("pullback", m.reason)
        no_dip = Bar(b[-1].start, closes[-1], closes[-1] + 5, closes[-1] - 5, closes[-1] + 2, 15)  # far above MA20
        self.assertFalse(momentum.evaluate(b[:-1] + [no_dip], [], replace(self.cfg, entry_mode="pullback")).breakout)

    def test_volatility_filter_blocks_quiet_periods(self):
        closes = [8000.0 + 10 * i for i in range(80)]
        quiet = [Bar(datetime(2026, 8, 1, tzinfo=IST_TZ) + timedelta(days=i), 8000, 8000 + (100 if i < 55 else 40), 8000, 8000, 1440)
                 for i in range(60)]
        cfg = replace(self.cfg, vol_filter_min=1.0)
        d = decision.on_bar(now=NOW, bars=bars(closes), days=quiet, spreads=[], m1_closes=[], days_between=None,
                            position=None, capital=20000.0, max_risk_fraction=0.05, cfg=cfg)
        self.assertEqual(d.action, "NONE")
        self.assertIn("volatility filter", d.reason)
        busy = quiet[:55] + [Bar(q.start, q.o, q.o + 150, q.l, q.c, 1440) for q in quiet[55:]]
        d2 = decision.on_bar(now=NOW, bars=bars(closes), days=busy, spreads=[], m1_closes=[], days_between=None,
                             position=None, capital=20000.0, max_risk_fraction=0.05, cfg=cfg)
        self.assertEqual(d2.action, "ENTER")


class NoLimitsSizingTests(unittest.TestCase):
    def test_paper_no_limits_never_skips_for_risk_or_margin(self):
        import os
        from unittest import mock
        from cmv import sizing
        kw = dict(symbol="CRUDEOILM", capital=5000.0, max_risk_fraction=0.02, atr_points=40.0, stop_atr=2.0, price=8000.0)
        self.assertEqual(sizing.size(**kw).lots, 0)                      # default: under 1 lot -> skip
        with mock.patch.dict(os.environ, {"PAPER_NO_LIMITS": "true"}):
            s = sizing.size(**kw)
            self.assertEqual(s.lots, 1)
            self.assertIn("no capital limits", s.reason)
            self.assertEqual(sizing.size(**{**kw, "capital": 400000.0}).lots, 10)  # 8,000 risk / 800 per lot: risk size kept, no margin cap
