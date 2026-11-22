import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

from cmv.bars import Bar
from core import market_state as M
from core.freshness import IST_TZ


def _bar(d, hh, mm, o, h, l, c):
    return Bar(datetime(2026, 11, d, hh, mm, tzinfo=IST_TZ), o, h, l, c, 15)


def _day(d, base=8000.0, swing=20.0):
    out, t = [], datetime(2026, 11, d, 9, 0, tzinfo=IST_TZ)
    px = base
    while t.hour < 23 or (t.hour == 23 and t.minute < 30):
        o = px; c = px + (swing if (t.minute // 15) % 2 == 0 else -swing)
        out.append(Bar(t, o, max(o, c) + 5, min(o, c) - 5, c, 15))
        px = c; t += timedelta(minutes=15)
    return out


class Indicators(unittest.TestCase):
    def test_fallback_matches_reference_values(self):
        h = [10, 11, 12, 11, 13, 14, 13, 15, 16, 15, 17, 18, 17, 19, 20, 19, 21]
        l = [x - 2 for x in h]; c = [x - 1 for x in h]
        tal = M._talib
        try:
            M._talib = None
            n = M.natr(h, l, c, 3); ch = M.chop(h, l, c, 3)
        finally:
            M._talib = tal
        # NATR(3): ATR seeded at bar 3 with mean of TR[1..3]
        tr = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, 4)]
        self.assertAlmostEqual(n[3], sum(tr) / 3 / c[3] * 100, places=9)
        self.assertTrue(all(x != x for x in n[:3]))
        self.assertTrue(ch[3] == ch[3])
        if tal is not None:
            import numpy as np
            self.assertTrue(np.allclose(n[3:], tal.NATR(np.array(h, float), np.array(l, float), np.array(c, float), 3)[3:]))
            self.assertTrue(np.allclose(ch[3:], tal.CHOP(np.array(h, float), np.array(l, float), np.array(c, float), 3)[3:]))


class Amd(unittest.TestCase):
    def test_london_break_and_hold_is_long(self):
        asia = [_bar(23, 9 + i // 4, (i % 4) * 15, 8000, 8010, 7990, 8000) for i in range(18)]
        london = [_bar(23, 13, 30, 8000, 8030, 7995, 8025), _bar(23, 13, 45, 8025, 8040, 8020, 8035)]
        st = M.amd_state(asia + london)
        self.assertEqual(st["london_state"], "BREAK_UP_HOLD"); self.assertEqual(st["bias"], "LONG")

    def test_sweep_back_inside_is_short(self):
        asia = [_bar(23, 9 + i // 4, (i % 4) * 15, 8000, 8010, 7990, 8000) for i in range(18)]
        london = [_bar(23, 13, 30, 8000, 8030, 7995, 8005)]
        self.assertEqual(M.amd_state(asia + london)["bias"], "SHORT")

    def test_asia_only_is_neutral(self):
        asia = [_bar(23, 9, 0, 8000, 8010, 7990, 8000)]
        self.assertEqual(M.amd_state(asia)["bias"], "NEUTRAL")


class Gates(unittest.TestCase):
    snap = {"ok": True, "bias": "SHORT", "london_state": "MANIP_UP", "chop14": 70.0, "natr14": 0.1, "natr_median": 0.2, "adr_used": 1.0}
    ny = datetime(2026, 11, 23, 19, 0, tzinfo=IST_TZ)
    lon = datetime(2026, 11, 23, 15, 0, tzinfo=IST_TZ)

    def test_all_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            for b in ("rej", "str", "ctb", "ver", "ses"):
                self.assertTrue(M.check(b, "LONG", self.snap, self.ny)[0])

    def test_each_switch(self):
        with mock.patch.dict(os.environ, {"REJ_AMD": "true", "STR_NATR_GATE": "true", "CTB_AMD_CHOP": "true",
                                          "VER_AMD_CHOP": "true", "NY_ADR_GATE": "0.8"}, clear=True):
            self.assertFalse(M.check("rej", "LONG", self.snap, self.lon)[0])
            self.assertTrue(M.check("rej", "SHORT", self.snap, self.lon)[0])
            self.assertFalse(M.check("str", "SHORT", self.snap, self.lon)[0])          # quiet NATR
            self.assertTrue(M.check("str", "SHORT", self.snap, self.lon, chart="5m")[0])
            self.assertFalse(M.check("ctb", "SHORT", self.snap, self.lon)[0])          # CHOP 70
            self.assertFalse(M.check("ver", "LONG", dict(self.snap, chop14=40), self.lon)[0])   # against AMD
            self.assertTrue(M.check("ver", "SHORT", dict(self.snap, chop14=40), self.lon)[0])
            self.assertFalse(M.check("ses", "SHORT", self.snap, self.ny)[0])           # NY, day used 1.0x ADR
            self.assertTrue(M.check("rej", "SHORT", self.snap, self.ny)[0])            # REJ is not a trend book

    def test_missing_read_fails_open(self):
        with mock.patch.dict(os.environ, {"REJ_AMD": "true"}, clear=True):
            self.assertTrue(M.check("rej", "LONG", None, self.lon)[0])


class Snapshot(unittest.TestCase):
    def test_snapshot_fields(self):
        bars = []
        for d in range(1, 22):
            bars += _day(d) if d <= 21 else []
        s = M.snapshot(bars)
        self.assertTrue(s["ok"])
        for k in ("bias", "chop14", "natr14", "natr_median", "adr14", "adr_used"):
            self.assertIn(k, s)
        self.assertIsNotNone(s["adr14"])


if __name__ == "__main__":
    unittest.main()


class LevelsView(unittest.TestCase):
    def test_levels_month_and_idea(self):
        bars = []
        for d in range(2, 24):
            bars += _day(d, base=8000 + d)
        s = M.snapshot(bars)
        for k in ("levels", "month_open", "month_dir", "near_above", "near_below", "range_idea", "vs_prev_week"):
            self.assertIn(k, s)
        self.assertIn("PDH", s["levels"]); self.assertIn("PWH", s["levels"]); self.assertIn("MH", s["levels"])
        self.assertIn(s["month_dir"], ("UP", "DOWN"))

    def test_gate_logs_context_even_with_switches_off(self):
        recs = []
        owner = mock.Mock(); owner.journal.record = recs.append
        ms = M.MarketState(owner)
        snap = {"ok": True, "bar_end": "x", "month_dir": "UP", "bias": "NEUTRAL", "adr_used": 0.3}
        with mock.patch.object(M.MarketState, "get", return_value=snap), mock.patch.dict(os.environ, {}, clear=True):
            ok, _ = ms.gate("str", "CRUDEOILM", None, "SHORT", datetime(2026, 11, 23, 15, 0, tzinfo=IST_TZ))
        self.assertTrue(ok)
        self.assertEqual(recs[0]["event"], "MARKET_CONTEXT"); self.assertEqual(recs[0]["vs_month"], "AGAINST")
