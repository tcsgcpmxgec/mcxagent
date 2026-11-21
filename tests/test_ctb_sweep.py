import json
import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest import mock

from cmv.bars import Bar
from core.freshness import IST_TZ
from ctb import decision as D
from ctb.config import CtbConfig
from ctb.levels import KeyLevel, find_sweep_reclaims, pool_stop
from research import ctb_sweep
from research.ctb_backtest import _daily_from_15m, run_backtest

T0 = datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ)


def bar(i, o, h, l, c):
    return Bar(T0 + timedelta(minutes=15 * i), o, h, l, c, 15)


def base(i):
    return bar(i, 104, 108, 104, 107)


def equal_lows():
    """Two lower-wick touches at 100 (candles 2 and 6), everything else 104-108."""
    return [bar(i, 104, 107, 100, 106) if i in (2, 6) else base(i) for i in range(9)]


class SwitchesOffTest(unittest.TestCase):
    """Owner 21 Nov 2026: with the sweep switches off, CTB must not change at all (same decisions, same trades)."""

    def test_defaults_are_off(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CTB_")}
        with mock.patch.dict(os.environ, env, clear=True):
            c = CtbConfig.from_env()
        self.assertEqual((c.sweep_pattern, c.sweep_confluence, c.sweep_stop), (False, False, False))
        self.assertEqual(c, CtbConfig())

    def test_master_and_single_switches(self):
        with mock.patch.dict(os.environ, {"CTB_SWEEP": "true", "CTB_SWEEP_STOP": "false"}):
            c = CtbConfig.from_env()
        self.assertEqual((c.sweep_pattern, c.sweep_confluence, c.sweep_stop), (True, True, False))

    def test_every_decision_and_trade_matches_ctb_before_the_change(self):
        # tests/data_ctb_baseline_local.json was recorded on ctb-engine 7a4b59c before the sweep code existed
        with open("tests/data_ctb_baseline_local.json") as fh:
            ref = json.load(fh)
        bars = ctb_sweep.load_local_15m()
        daily = _daily_from_15m(bars)
        cfg = CtbConfig()
        got, di = [], 0
        for i, b in enumerate(bars):
            while di < len(daily) and daily[di].start.date() < b.start.date():
                di += 1
            d = D.on_bar(bars[max(0, i - 179):i + 1], daily[:di], None, b.end, cfg)
            got.append([b.start.isoformat(), d.action, d.side, d.pattern, d.reason, d.stop, d.target, d.lots])
        self.assertEqual(len(got), 277)
        self.assertEqual(got, ref["decisions"])
        res = run_backtest(bars, daily, cfg, start=bars[0].start.date(), end=bars[-1].start.date())
        self.assertEqual(res["trades"], ref["trades"])


class SweepDetectionTest(unittest.TestCase):
    cfg = CtbConfig()

    def test_sweep_and_close_back_inside_on_the_same_candle(self):
        bars = equal_lows() + [bar(9, 104, 105, 97, 102)]
        (s,) = [x for x in find_sweep_reclaims(bars, 10.0, self.cfg) if x.pool_lo == 100]
        self.assertEqual((s.side, s.extreme, s.sweep_idx), ("LONG", 97, 9))

    def test_nothing_before_the_sweep(self):
        self.assertEqual([x for x in find_sweep_reclaims(equal_lows(), 10.0, self.cfg) if x.pool_lo == 100], [])

    def test_close_back_inside_on_a_later_candle_once_only(self):
        bars = equal_lows() + [bar(9, 104, 105, 97, 99), bar(10, 99, 104, 98, 103), bar(11, 103, 106, 102, 105)]
        lows = lambda n: [x for x in find_sweep_reclaims(bars[:n], 10.0, self.cfg) if x.pool_lo == 100]  # noqa: E731
        self.assertEqual(lows(10), [])                       # the sweep candle closed below: not yet
        (s,) = lows(11)                                       # first close back above: the signal
        self.assertEqual((s.side, s.extreme, s.sweep_idx), ("LONG", 97, 9))
        self.assertEqual(lows(12), [])                       # already reclaimed on the previous candle

    def test_too_late_after_the_sweep(self):
        bars = equal_lows() + [bar(9, 104, 105, 97, 99), bar(10, 99, 100, 98, 99), bar(11, 99, 100, 98, 99),
                               bar(12, 99, 104, 98, 103)]
        self.assertEqual([x for x in find_sweep_reclaims(bars, 10.0, self.cfg) if x.pool_lo == 100], [])

    def test_mirror_for_equal_highs(self):
        bars = [bar(i, 106, 110, 103, 104) if i in (2, 6) else bar(i, 106, 106, 102, 103) for i in range(9)]
        bars.append(bar(9, 104, 113, 103, 108))
        (s,) = [x for x in find_sweep_reclaims(bars, 10.0, self.cfg) if x.pool_hi == 110]
        self.assertEqual((s.side, s.extreme), ("SHORT", 113))


class PoolStopTest(unittest.TestCase):
    cfg = CtbConfig()
    lv = [KeyLevel(100.5, 100.0, 101.0, "SUPPORT", 2, False, "WICK_CLUSTER")]

    def test_stop_just_inside_a_cluster_moves_past_it(self):
        self.assertEqual(pool_stop("LONG", 99.0, self.lv, 20.0, self.cfg), 89.0)    # 100 - 1 - 0.5 x 20

    def test_other_stops_unchanged(self):
        self.assertEqual(pool_stop("LONG", 80.0, self.lv, 20.0, self.cfg), 80.0)    # cluster far above the stop
        self.assertEqual(pool_stop("LONG", 105.0, self.lv, 20.0, self.cfg), 105.0)  # already past the cluster
        swing = [replace(self.lv[0], source="SWING")]
        self.assertEqual(pool_stop("LONG", 99.0, swing, 20.0, self.cfg), 99.0)       # wick clusters only


class SweepInCtbTest(unittest.TestCase):
    """Local 13-19 Nov candles: what the switches change (a smoke check, far too few sessions to judge)."""

    @classmethod
    def setUpClass(cls):
        bars = ctb_sweep.load_local_15m()
        cls.res = ctb_sweep.compare(bars, _daily_from_15m(bars), bars[0].start.date(), bars[-1].start.date())

    def test_sweep_pattern_goes_through_ctb_and_reports_the_trade_difference(self):
        r = self.res["sweep pattern"]
        added = {t["opened"]: t["pattern"] for t in r["vs_ctb_as_it_is"]["added"]}
        self.assertEqual(added.get("2026-11-18 13:45"), "SWEEP_RECLAIM")   # 3 equal highs 7816 swept, back below
        # the 18 Nov 14:15 engulfing short is lost: the sweep short was still open (one position)
        self.assertEqual([t["opened"] for t in r["vs_ctb_as_it_is"]["removed"]], ["2026-11-18 14:15"])

    def test_sweep_stop_only_moves_the_stop(self):
        d = self.res["sweep stop"]["vs_ctb_as_it_is"]
        self.assertEqual((d["added"], d["removed"], len(d["changed"])), ([], [], 1))
        self.assertGreater(d["changed"][0]["after"]["stop"], d["changed"][0]["before"]["stop"])  # short: further up

    def test_sweep_exit_and_tighten_cut_loss_without_changing_entries(self):
        base = self.res["ctb as it is"]["overall"]
        for name in ("sweep exit", "sweep tighten"):
            r = self.res[name]
            d = r["vs_ctb_as_it_is"]
            self.assertEqual((len(d["added"]), len(d["removed"]), len(d["changed"])), (0, 0, 1))
            self.assertGreater(r["overall"]["net_inr"], base["net_inr"])
            self.assertLess(r["overall"]["max_dd_inr"], base["max_dd_inr"])

    def test_sweep_exit_and_tighten_env_defaults_and_independent_of_master(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CTB_")}
        with mock.patch.dict(os.environ, env, clear=True):
            c = CtbConfig.from_env()
        self.assertEqual((c.sweep_exit, c.sweep_tighten), (False, False))
        with mock.patch.dict(os.environ, {"CTB_SWEEP": "true"}):
            c2 = CtbConfig.from_env()
        self.assertEqual((c2.sweep_exit, c2.sweep_tighten), (False, False))
        with mock.patch.dict(os.environ, {"CTB_SWEEP_EXIT": "true", "CTB_SWEEP_TIGHTEN": "true"}):
            c3 = CtbConfig.from_env()
        self.assertEqual((c3.sweep_exit, c3.sweep_tighten), (True, True))

    def test_sweep_tighten_never_loosens_existing_stop(self):
        bars = [bar(i, 104, 108, 104, 107) for i in range(25)] + equal_lows() + [bar(34, 104, 105, 97, 102)]
        # Re-timestamp continuously so bar order is valid
        bars = [Bar(T0 + timedelta(minutes=15 * i), b.o, b.h, b.l, b.c, 15) for i, b in enumerate(bars)]
        ot = D.OpenTrade(side="SHORT", entry=101.0, stop=103.0, target=90.0, lots=1, atr=10.0,
                         pattern="ENGULFING", risk_points=2.0, peak=97.0)
        cfg = CtbConfig(sweep_tighten=True)
        # Reclaim bar high is 105 -> cand stop 106 > existing stop 103 -> MUST NOT loosen
        dec = D.on_bar(bars, [], ot, bars[-1].end, cfg)
        self.assertEqual((dec.action, dec.stop), ("HOLD", 0.0))


if __name__ == "__main__":
    unittest.main()
