import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

from cmv import decision as D
from cmv import liquidity as L
from cmv.bars import Bar
from cmv.config import CmvConfig
from core.freshness import IST_TZ
from research import cmv_sweep
from research.ctb_backtest import _daily_from_15m
from research.ctb_sweep import load_local_15m

T0 = datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ)


def bar(i: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(T0 + timedelta(minutes=15 * i), o, h, l, c, 15)


def equal_lows_day() -> list[Bar]:
    """Confirmed equal swing lows at 100 (bars 2 and 6, k=2 -> known at bar 8)."""
    out = []
    for i in range(9):
        if i in (2, 6):
            out.append(bar(i, 105, 107, 100, 106))
        else:
            out.append(bar(i, 104, 108, 103, 106))
    return out


class CmvLiquidityConfigTest(unittest.TestCase):
    def test_defaults_are_off(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CMV_")}
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = CmvConfig.from_env()
        self.assertEqual((cfg.liq_exit, cfg.liq_tighten, cfg.liq_reclaim_bars), (False, False, 2))
        self.assertEqual(cfg, CmvConfig())

    def test_env_overrides(self):
        with mock.patch.dict(os.environ, {"CMV_LIQ_EXIT": "true", "CMV_LIQ_TIGHTEN": "false", "CMV_LIQ_RECLAIM_BARS": "3"}):
            cfg = CmvConfig.from_env()
        self.assertEqual((cfg.liq_exit, cfg.liq_tighten, cfg.liq_reclaim_bars), (True, False, 3))


class CmvLiquidityLogicTest(unittest.TestCase):
    def test_opposite_sweep_reclaim_for_short_same_bar_and_next_bar_once_only(self):
        # Equal lows at 100 known at bar 8; bar 9 sweeps to 96 & closes below 100; bar 10 closes back above 100
        bars = equal_lows_day() + [bar(9, 104, 105, 96, 98), bar(10, 98, 104, 97, 102), bar(11, 102, 105, 101, 104)]
        self.assertIsNone(L.opposite_sweep_reclaim(bars[:10], [], 10.0, "SHORT"))   # still below 100
        sr = L.opposite_sweep_reclaim(bars[:11], [], 10.0, "SHORT")
        self.assertIsNotNone(sr)
        assert sr is not None
        self.assertEqual((sr.side, sr.pool_level, sr.extreme), ("LONG", 100.0, 96.0))
        self.assertIsNone(L.opposite_sweep_reclaim(bars[:12], [], 10.0, "SHORT"))   # already reclaimed on bar 10
        # Not opposite for a LONG position
        self.assertIsNone(L.opposite_sweep_reclaim(bars[:11], [], 10.0, "LONG"))

    def test_mirror_equal_highs_for_long(self):
        day = [bar(i, 104, 110, 102, 103) if i in (2, 6) else bar(i, 104, 107, 102, 104) for i in range(9)]
        day.append(bar(9, 105, 114, 104, 108))  # sweeps above 110 and closes back below on same bar
        sr = L.opposite_sweep_reclaim(day, [], 10.0, "LONG")
        self.assertIsNotNone(sr)
        assert sr is not None
        self.assertEqual((sr.side, sr.pool_level, sr.extreme), ("SHORT", 110.0, 114.0))

    def test_tightened_stop_never_loosens(self):
        b = bar(10, 98, 104, 97, 102)
        # SHORT: tighter stop is lower (104 + 1 = 105)
        self.assertEqual(L.tightened_stop("SHORT", 115.0, b), 105.0)
        self.assertIsNone(L.tightened_stop("SHORT", 104.0, b))     # already tighter -> do NOT loosen
        # LONG: tighter stop is higher (97 - 1 = 96)
        self.assertEqual(L.tightened_stop("LONG", 90.0, b), 96.0)
        self.assertIsNone(L.tightened_stop("LONG", 98.0, b))       # already tighter -> do NOT loosen


class CmvParityAndSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bars = load_local_15m()
        cls.daily = _daily_from_15m(cls.bars)
        cls.base_cfg = CmvConfig(curve_filter=False, daily_bias=False, vol_sizing=False)

    def test_zero_entry_conflict_when_flat(self):
        """liq_exit and liq_tighten MUST NOT change a single flat-bar decision across all 277 real MCX bars."""
        cfg_exit = CmvConfig(curve_filter=False, daily_bias=False, vol_sizing=False, liq_exit=True)
        cfg_tight = CmvConfig(curve_filter=False, daily_bias=False, vol_sizing=False, liq_tighten=True)
        di = 0
        for i, b in enumerate(self.bars):
            while di < len(self.daily) and self.daily[di].start.date() < b.start.date():
                di += 1
            win = self.bars[max(0, i + 1 - 400):i + 1]
            kwargs = dict(now=b.end, bars=win, days=self.daily[:di], spreads=[], m1_closes=[], days_between=None,
                          position=None, daily_spreads=[], capital=20000.0, max_risk_fraction=0.05)
            d0 = D.on_bar(**kwargs, cfg=self.base_cfg)
            d1 = D.on_bar(**kwargs, cfg=cfg_exit)
            d2 = D.on_bar(**kwargs, cfg=cfg_tight)
            self.assertEqual(d0, d1)
            self.assertEqual(d0, d2)

    def test_local_13_19_nov_protection_preserves_entries_and_cuts_trap_loss(self):
        res = cmv_sweep.compare_15m(self.bars, self.daily, self.base_cfg,
                                    self.bars[0].start.date(), self.bars[-1].start.date())
        base_net = res["cmv as it is"]["overall"]["net_inr"]
        for name in ("cmv + liq_exit", "cmv + liq_tighten"):
            r = res[name]
            d = r["vs_cmv_as_it_is"]
            self.assertEqual((d["same"], len(d["added"]), len(d["removed"]), len(d["changed"])), (4, 0, 0, 1))
            self.assertGreater(r["overall"]["net_inr"], base_net)
            self.assertLess(r["overall"]["max_dd_inr"], res["cmv as it is"]["overall"]["max_dd_inr"])
            self.assertEqual(d["changed"][0]["before"]["opened"], "2026-11-19 13:30")


if __name__ == "__main__":
    unittest.main()
