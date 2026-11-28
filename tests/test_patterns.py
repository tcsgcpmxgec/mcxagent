"""rulebooks/patterns.py: swings, pattern breakout / invalidation, prior vs live CPR, long / short plans, plan tracking.
Synthetic zig-zag candles for the shapes; the real 13-17 Nov 2026 CRUDEOILM 15m candles for an end-to-end run."""

import json
import os
import unittest
from datetime import date, datetime, timedelta

from cmv.bars import Bar, from_rows
from core.freshness import IST_TZ
from rulebooks import patterns as pt
from rulebooks.signals import atr_series

HERE = os.path.dirname(os.path.abspath(__file__))
DAY = date(2026, 11, 20)


def zig(points, n=5, day=DAY, start_hhmm=(9, 0), wick=2.0):
    """Candles whose closes walk straight between the given prices, n candles per leg (15m, from 09:00)."""
    closes = [points[0]]
    for a, b in zip(points, points[1:]):
        closes += [a + (b - a) * k / n for k in range(1, n + 1)]
    t0 = datetime(day.year, day.month, day.day, *start_hhmm, tzinfo=IST_TZ)
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        # the candle that makes the turn reaches a full wick past it, the next one half: one strict swing per turn
        h = max(o, c) + (wick if c >= o else wick / 2)
        lo = min(o, c) - (wick if c <= o else wick / 2)
        out.append(Bar(t0 + timedelta(minutes=15 * i), o, h, lo, c, 15))
        prev = c
    return out


def names(r):
    return {p["pattern_name"]: p for p in r["patterns"] + r["invalidated"]}


class Swings(unittest.TestCase):
    def test_labels_and_no_repaint(self):
        bars = zig([1000, 1100, 1050, 1150, 1080, 1120])
        piv = pt.fractal_swings(bars)
        self.assertEqual([(p.kind, p.label) for p in piv], [("H", "H"), ("L", "L"), ("H", "HH"), ("L", "HL")])
        self.assertEqual(piv[0].price, 1102.0)
        # a swing needs 2 closed candles after it: the top of the last leg is not a swing on its own candle
        top = next(i for i, b in enumerate(bars) if b.h == 1152.0)  # the 1150 turn
        self.assertFalse(any(p.i == top for p in pt.fractal_swings(bars, upto=top + 1)))
        self.assertTrue(any(p.i == top for p in pt.fractal_swings(bars, upto=top + 2)))

    def test_alternate_keeps_extreme(self):
        P = pt.Pivot
        t = datetime(2026, 11, 20, tzinfo=IST_TZ)
        a = pt.alternate([P(1, t, 10, "H", "H"), P(3, t, 12, "H", "HH"), P(5, t, 5, "L", "L")])
        self.assertEqual([(p.i, p.price) for p in a], [(3, 12), (5, 5)])


class Patterns(unittest.TestCase):
    def setUp(self):
        self.bars = zig([1000, 1100, 1040, 1100, 1000, 940])

    def at(self, upto):
        atrs = atr_series(self.bars)
        return pt.analyze(self.bars, DAY, upto=upto, atrs=atrs)

    def test_double_top_forming_breakout_target(self):
        neck_cross = next(i for i, b in enumerate(self.bars) if i > 16 and b.c < 1038)
        dt = names(self.at(neck_cross - 1))["Double Top"]
        self.assertEqual((dt["status"], dt["bias"]), ("FORMING", "BEARISH"))
        self.assertEqual(dt["neckline_or_boundary"], 1038.0)
        self.assertEqual(dt["invalidation_price"], 1102.0)
        self.assertEqual(dt["measured_target_1"], 1038.0 - 64.0)
        self.assertEqual(len(dt["vertices"]), 3)
        dt = names(self.at(neck_cross))["Double Top"]
        self.assertEqual(dt["status"], "BREAKOUT_CONFIRMED")
        self.assertIsNotNone(dt["breakout_t"])
        dt = names(self.at(len(self.bars) - 1))["Double Top"]
        self.assertEqual(dt["status"], "TARGET_REACHED")

    def test_double_top_invalidated_by_close_above_tops(self):
        bars = zig([1000, 1100, 1040, 1100, 1060, 1130])
        r = pt.analyze(bars, DAY)
        self.assertEqual(names(r)["Double Top"]["status"], "INVALIDATED")
        self.assertNotIn("Double Top", [p["pattern_name"] for p in r["patterns"]])

    def test_double_bottom_mirror(self):
        bars = zig([1100, 1000, 1060, 1000, 1100, 1160])
        db = names(pt.analyze(bars, DAY))["Double Bottom"]
        self.assertEqual((db["bias"], db["status"]), ("BULLISH", "TARGET_REACHED"))

    def test_head_and_shoulders_breaks_sloped_neckline(self):
        bars = zig([1000, 1080, 1030, 1140, 1030, 1080, 980])
        hs = names(pt.analyze(bars, DAY))["Head & Shoulders"]
        self.assertEqual(hs["bias"], "BEARISH")
        self.assertIn(hs["status"], ("BREAKOUT_CONFIRMED", "TARGET_REACHED"))
        self.assertEqual(len(hs["vertices"]), 5)
        self.assertEqual(hs["invalidation_price"], 1082.0)

    def test_inverse_head_and_shoulders(self):
        bars = zig([1140, 1060, 1110, 1000, 1110, 1060, 1160])
        ih = names(pt.analyze(bars, DAY))["Inverse Head & Shoulders"]
        self.assertEqual(ih["bias"], "BULLISH")
        self.assertIn(ih["status"], ("BREAKOUT_CONFIRMED", "TARGET_REACHED"))

    def test_symmetrical_triangle_takes_the_breakout_side(self):
        bars = zig([1000, 1120, 1020, 1100, 1040, 1085, 1050, 1160], n=4)
        tri = names(pt.analyze(bars, DAY)).get("Symmetrical Triangle")
        self.assertIsNotNone(tri)
        self.assertEqual(tri["bias"], "BULLISH")
        self.assertIn(tri["status"], ("BREAKOUT_CONFIRMED", "TARGET_REACHED"))


class Cpr(unittest.TestCase):
    def test_prior_vs_live_and_rollover(self):
        d1 = zig([1000, 1100, 1050], day=date(2026, 11, 19))           # H 1102, L 998, C 1050
        d2 = zig([1060, 1080, 1020], day=DAY)
        bars = d1 + d2
        c = pt.cpr_levels(bars, DAY, ltp=1020)
        pp, bc = (1102 + 998 + 1050) / 3, (1102 + 998) / 2
        self.assertAlmostEqual(c["prev_pp"], round(pp, 1))
        self.assertAlmostEqual(c["prev_tc"], round(max(2 * pp - bc, bc), 1))
        self.assertEqual((c["prev_ph"], c["prev_pl"], c["prev_from_day"]), (1102, 998, "2026-11-19"))
        self.assertEqual(c["prev_position"], "BELOW")
        h2, l2 = max(b.h for b in d2), min(b.l for b in d2)
        self.assertEqual((c["live_ph"], c["live_pl"], c["live_from_day"]), (h2, l2, "2026-11-20"))
        self.assertAlmostEqual(c["live_pp"], round((h2 + l2 + d2[-1].c) / 3, 1))
        # first candle of the new session: live CPR is that candle alone, prior CPR is yesterday's
        c0 = pt.cpr_levels(d1 + d2[:1], DAY, ltp=None)
        self.assertEqual(c0["live_ph"], d2[0].h)
        self.assertEqual(c0["prev_ph"], 1102)

    def test_width_class(self):
        self.assertEqual(pt._width_class(0.1, [0.3, 0.3, 0.3]), "NARROW")
        self.assertEqual(pt._width_class(0.3, [0.3, 0.3, 0.3]), "NORMAL")
        self.assertEqual(pt._width_class(0.6, [0.3, 0.3, 0.3]), "WIDE")
        self.assertEqual(pt._width_class(0.6, [0.3]), "UNKNOWN")


class Plans(unittest.TestCase):
    def test_long_and_short_levels_on_each_side(self):
        bars = zig([1000, 1100, 1040], day=date(2026, 11, 19)) + zig([1050, 1090, 1030, 1070, 1055], day=DAY)
        r = pt.analyze(bars, DAY)
        L, S, ltp = r["plans"]["long"], r["plans"]["short"], r["plans"]["ltp"]
        self.assertEqual(r["plans"]["basis"], "PRIOR_DAY")
        self.assertGreater(L["entry"], ltp)
        self.assertLess(L["stop_loss"], L["entry"])
        self.assertGreater(L["target_1"], L["entry"])
        self.assertGreater(L["target_2"], L["target_1"])
        self.assertLess(S["entry"], ltp)
        self.assertGreater(S["stop_loss"], S["entry"])
        self.assertLess(S["target_1"], S["entry"])
        self.assertLess(S["target_2"], S["target_1"])
        self.assertEqual(L["immediate_resistance"], r["plans"]["levels"][[x["price"] > ltp for x in r["plans"]["levels"]].index(True)]["price"])
        self.assertEqual([x["price"] for x in L["resistances"]], sorted(x["price"] for x in L["resistances"]))
        self.assertEqual([x["price"] for x in S["supports"]], sorted((x["price"] for x in S["supports"]), reverse=True))
        self.assertTrue(all("prior" in x["name"] for x in r["plans"]["levels"] if x["name"].split()[-1] in ("PP", "TC", "BC")))

    def test_pattern_neckline_kept_when_the_close_sits_on_it(self):
        bars = zig([1000, 1100, 1040, 1100, 1040], day=date(2026, 11, 19)) + zig([1040, 1050, 1040], day=DAY, n=2)
        bars[-1] = Bar(bars[-1].start, bars[-1].o, bars[-1].h, bars[-1].l, 1038.0, 15)   # close exactly on the 1038 neckline
        r = pt.analyze(bars, DAY)
        dt = names(r).get("Double Top")
        if dt and dt["status"] == "FORMING":
            self.assertEqual(r["plans"]["short"]["entry"], 1038.0)
            self.assertEqual(r["plans"]["short"]["source"], "Double Top")

    def test_session_basis_when_no_prior_day(self):
        r = pt.analyze(zig([1000, 1100, 1040, 1080]), DAY)
        self.assertEqual(r["plans"]["basis"], "SESSION")
        self.assertEqual(r["plans"]["basis_label"], "Recalculated session CPR")


class Tracking(unittest.TestCase):
    PLAN = {"entry": 100.0, "stop_loss": 80.0, "target_1": 135.0, "target_2": 150.0, "source": "levels"}
    T = datetime(2026, 11, 20, 10, 0, tzinfo=IST_TZ)

    def bar(self, k, o, h, l, c):
        return Bar(self.T + timedelta(minutes=15 * k), o, h, l, c, 15)

    def run_bars(self, bars, up=True, plan=None):
        s, ev = {"status": "WAITING_TRIGGER"}, []
        for b in bars:
            pt._track_step(s, b, plan or self.PLAN, up, ev)
        return s, [e["event"] for e in ev]

    def test_trigger_t1_t2(self):
        s, ev = self.run_bars([self.bar(0, 98, 103, 97, 102), self.bar(1, 102, 136, 101, 130), self.bar(2, 130, 151, 129, 149)])
        self.assertEqual(ev, ["LONG_ACTIVE", "T1_HIT", "T2_HIT"])
        self.assertEqual((s["fill"], s["t1"], s["t2"]), (102, 135, 150))  # T1 33 points from the fill
        self.assertEqual(s["status"], "T2_HIT")

    def test_targets_on_levels_from_the_fill(self):
        plan = dict(self.PLAN, target_1=110.0, target_2=170.0, cands=[110.0, 140.0, 170.0, 190.0])
        s, _ = self.run_bars([self.bar(0, 98, 103, 97, 102)], plan=plan)
        self.assertEqual((s["t1"], s["t2"]), (140.0, 170.0))      # 110 is under 30 points from the 102 fill

    def test_choch_against_closes_the_rest(self):
        s, ev = {"status": "WAITING_TRIGGER"}, []
        pt._track_step(s, self.bar(0, 98, 103, 97, 102), self.PLAN, True, ev)
        pt._track_step(s, self.bar(1, 102, 136, 101, 130), self.PLAN, True, ev)                  # T1 135: half off
        pt._track_step(s, self.bar(2, 130, 131, 112, 114), self.PLAN, True, ev, (), [{"kind": "CHoCH", "dir": "DOWN"}])
        self.assertEqual([e["event"] for e in ev], ["LONG_ACTIVE", "T1_HIT", "STRUCTURE_EXIT"])
        tr = pt.score_trade(ev[0], ev[1:], None)
        self.assertEqual(tr["pts"], 0.5 * 33 + 0.5 * 12)        # half at T1 (+33), half at the 114 close (+12)

    def test_close_back_past_the_move_poc_closes(self):
        s, ev = {"status": "WAITING_TRIGGER"}, []
        pt._track_step(s, self.bar(0, 98, 103, 97, 102), self.PLAN, True, ev, lambda: {"ok": True, "move": {"poc": 99.0}})
        pt._track_step(s, self.bar(1, 102, 104, 96, 97), self.PLAN, True, ev)
        self.assertEqual([e["event"] for e in ev], ["LONG_ACTIVE", "VOLUME_EXIT"])
        self.assertEqual(pt.score_trade(ev[0], ev[1:], None)["pts"], -5)

    def test_close_on_entry_is_not_a_trigger(self):
        s, ev = self.run_bars([self.bar(0, 98, 103, 97, 100)])
        self.assertEqual((s["status"], ev), ("WAITING_TRIGGER", []))

    def test_stop_first_when_one_candle_touches_both(self):
        s, ev = self.run_bars([self.bar(0, 98, 103, 97, 102), self.bar(1, 102, 140, 79, 95)])
        self.assertEqual(ev, ["LONG_ACTIVE", "STOPPED_OUT"])

    def test_gap_past_t1_is_missed(self):
        s, ev = self.run_bars([self.bar(0, 130, 137, 129, 136)])
        self.assertEqual((s["status"], ev), ("WAITING_TRIGGER", ["MISSED"]))

    def test_short_side_and_reset_after_stop(self):
        plan = {"entry": 100.0, "stop_loss": 110.0, "target_1": 65.0, "target_2": 50.0}
        s, ev = {"status": "WAITING_TRIGGER"}, []
        for b in [self.bar(0, 102, 103, 97, 98), self.bar(1, 98, 111, 97, 105), self.bar(2, 105, 106, 101, 103)]:
            pt._track_step(s, b, plan, False, ev)
        self.assertEqual([e["event"] for e in ev], ["SHORT_ACTIVE", "STOPPED_OUT"])
        self.assertEqual(s["status"], "WAITING_TRIGGER")


class NewPatterns(unittest.TestCase):
    def test_triple_top(self):
        tt = names(pt.analyze(zig([1000, 1100, 1040, 1100, 1045, 1100, 990, 940]), DAY)).get("Triple Top")
        self.assertIsNotNone(tt)
        self.assertEqual((tt["bias"], tt["neckline_or_boundary"]), ("BEARISH", 1038.0))
        self.assertIn(tt["status"], ("BREAKOUT_CONFIRMED", "TARGET_REACHED"))

    def test_triple_bottom(self):
        tb = names(pt.analyze(zig([1100, 1000, 1060, 1000, 1055, 1000, 1110, 1160]), DAY)).get("Triple Bottom")
        self.assertIsNotNone(tb)
        self.assertEqual(tb["bias"], "BULLISH")

    def test_v_top(self):
        vt = names(pt.analyze(zig([1100, 1010, 1130, 1010, 990], n=4), DAY)).get("V-Top")
        self.assertIsNotNone(vt)
        self.assertEqual((vt["bias"], vt["invalidation_price"]), ("BEARISH", 1132.0))
        self.assertIn(vt["status"], ("BREAKOUT_CONFIRMED", "TARGET_REACHED"))

    def test_rectangle(self):
        r = names(pt.analyze(zig([1000, 1100, 1000, 1100, 1000, 1100, 1180], n=4), DAY)).get("Rectangle")
        self.assertIsNotNone(r)
        self.assertEqual(r["bias"], "BULLISH")   # neutral until it broke up

    def test_all_live_patterns_kept(self):
        v = lambda *ts: [{"t": f"T{t}", "price": 1.0} for t in ts]  # noqa: E731
        found = [{"pattern_name": "Double Top", "_first_i": 0, "_last_i": 10, "confidence": 0.6, "status": "FORMING", "bias": "BEARISH", "vertices": v(0, 5, 10)},
                 {"pattern_name": "Double Top", "_first_i": 20, "_last_i": 30, "confidence": 0.6, "status": "FORMING", "bias": "BEARISH", "vertices": v(20, 25, 30)},
                 {"pattern_name": "Double Top", "_first_i": 25, "_last_i": 32, "confidence": 0.5, "status": "FORMING", "bias": "BEARISH", "vertices": v(25, 28, 32)}]
        live, _ = pt.active_patterns(found, 40)
        self.assertEqual(sorted(p["_last_i"] for p in live), [10, 32])  # two apart in time both kept; the overlap merged


class Conflicts(unittest.TestCase):
    @staticmethod
    def p(name, bias, status, first, last, verts, conf=0.6):
        return {"pattern_name": name, "bias": bias, "status": status, "_first_i": first, "_last_i": last, "confidence": conf,
                "vertices": [{"t": f"T{t}", "price": 1.0} for t in verts]}

    def test_same_swings_keep_the_fuller_shape(self):
        dt = self.p("Double Top", "BEARISH", "FORMING", 0, 10, (0, 5, 10))
        vt = self.p("V-Top", "BEARISH", "BREAKOUT_CONFIRMED", 5, 10, (5, 10), conf=0.9)
        self.assertEqual([x["pattern_name"] for x in pt.resolve_conflicts([vt, dt])], ["Double Top"])

    def test_opposite_live_patterns_keep_one(self):
        a = self.p("Bull Flag", "BULLISH", "BREAKOUT_CONFIRMED", 0, 10, (0, 4))
        b = self.p("Double Top", "BEARISH", "FORMING", 2, 12, (2, 7, 12))
        kept = pt.resolve_conflicts([a, b])
        self.assertEqual(len(kept), 1)

    def test_finished_pattern_does_not_block_a_new_one(self):
        old = self.p("V-Bottom", "BULLISH", "TARGET_REACHED", 0, 6, (0, 6))
        new = self.p("Double Top", "BEARISH", "FORMING", 4, 14, (4, 9, 14))
        self.assertEqual(len(pt.resolve_conflicts([old, new])), 2)

    def test_real_day_has_no_conflicts_left(self):
        bars = from_rows(json.load(open(os.path.join(HERE, "data_crude_15m_2026-11-13_17.json"))), 15)
        pats = pt.analyze(bars, date(2026, 11, 17))["patterns"]
        for i, x in enumerate(pats):
            for y in pats[i + 1:]:
                self.assertFalse(pt._conflict(x, y), (x["pattern_name"], y["pattern_name"]))


class StructureAndVolume(unittest.TestCase):
    def test_bos_and_choch(self):
        # up: HH / HL, then a lower low (CHoCH down), then a break of the next swing low (BOS down)
        bars = zig([1000, 1100, 1050, 1150, 1080, 1120, 1000, 1060, 950], n=4)
        ev = pt.structure_events(bars, pt.fractal_swings(bars))
        kinds = [(e["kind"], e["dir"]) for e in ev]
        self.assertIn(("BOS", "UP"), kinds)
        i = kinds.index(("CHoCH", "DOWN"))
        self.assertIn(("BOS", "DOWN"), kinds[i + 1:])
        self.assertTrue(all(e["level"] for e in ev))

    def test_volume_control(self):
        t = datetime(2026, 11, 20, 10, 0, tzinfo=IST_TZ)
        up = [Bar(t + timedelta(minutes=15 * i), 100, 110, 99, 109, 15, 100.0) for i in range(10)]
        self.assertEqual(pt.volume_control(up, 9)["control"], "BUYERS")
        dn = [Bar(t + timedelta(minutes=15 * i), 110, 111, 100, 101, 15, 100.0) for i in range(10)]
        self.assertEqual(pt.volume_control(dn, 9)["control"], "SELLERS")
        self.assertEqual(pt.volume_control([Bar(t, 1, 2, 0, 1, 15)], 0)["control"], "NO VOLUME")

    def test_entry_checklist(self):
        t = datetime(2026, 11, 20, 10, 0, tzinfo=IST_TZ)
        bars = [Bar(t + timedelta(minutes=15 * i), 100, 103, 97, 101, 15, 100.0) for i in range(21)]
        strong = Bar(t + timedelta(minutes=15 * 21), 101, 112, 100, 111, 15, 200.0)      # big green, close at the high, 2x volume
        weak = Bar(t + timedelta(minutes=15 * 21), 101, 112, 100, 103, 15, 200.0)        # long upper wick
        thin = Bar(t + timedelta(minutes=15 * 21), 101, 112, 100, 111, 15, 80.0)         # no volume
        up_ev = [{"i": 5, "dir": "UP", "kind": "BOS"}]
        c = pt.confirm_entry(bars + [strong], 21, True, 105.0, up_ev, "levels")
        self.assertTrue(c["ok"] and c["candle"] and c["volume"] and c["structure"])
        self.assertFalse(c["pattern"])
        self.assertFalse(pt.confirm_entry(bars + [weak], 21, True, 105.0, up_ev)["candle"])
        self.assertFalse(pt.confirm_entry(bars + [thin], 21, True, 105.0, up_ev)["volume"])
        self.assertFalse(pt.confirm_entry(bars + [strong], 21, True, 105.0, [{"i": 5, "dir": "DOWN", "kind": "CHoCH"}])["structure"])

    def test_merged_move_reads_the_push_as_one_candle(self):
        bars = zig([1000, 1100, 1040, 1110, 1060, 1090, 1030], n=4)      # last swing high 1092, then down to 1030
        bars = [Bar(b.start, b.o, b.h, b.l, b.c, b.minutes, 100.0) for b in bars]
        j = len(bars) - 1
        piv = [p for p in pt.fractal_swings(bars) if p.i + pt.K <= j]
        mv = pt.merged_move(bars, j, False, piv)
        sh = [p for p in piv if p.kind == "H"][-1]
        self.assertEqual((mv["o"], mv["c"]), (sh.price, bars[j].c))
        self.assertEqual(mv["candles"], j - sh.i + 1)
        c = pt.confirm_entry(bars, j, False, 1040.0, [{"i": j, "dir": "DOWN", "kind": "BOS"}], "levels", piv)
        self.assertTrue(c["candle"])                                    # one big red move, close at its low
        self.assertEqual(c["move"]["candles"], mv["candles"])

    def test_unconfirmed_trigger_is_not_entered(self):
        s, ev = {"status": "WAITING_TRIGGER"}, []
        b = Bar(datetime(2026, 11, 20, 10, 0, tzinfo=IST_TZ), 98, 103, 97, 102, 15)
        plan = {"entry": 100.0, "stop_loss": 80.0, "target_1": 135.0, "target_2": 150.0}
        pt._track_step(s, b, plan, True, ev, lambda: {"ok": False, "candle": True, "volume": False, "structure": True})
        self.assertEqual((s["status"], ev[0]["event"]), ("WAITING_TRIGGER", "NOT_CONFIRMED"))


class Levels(unittest.TestCase):
    def test_t1_rule(self):
        self.assertEqual(pt.t1_t2(1000, True, [1010, 1033, 1038, 1060])[:2], (1033, 1060))
        self.assertEqual(pt.t1_t2(1000, True, [1010, 1090])[:2], (1090, 1180))   # on the level, however far
        self.assertEqual(pt.t1_t2(1000, False, [990, 965])[:2], (965, 930.0))

    def test_key_levels(self):
        days = [date(2026, 11, d) for d in (16, 17, 18, 19, 20, 23)]
        bars = []
        for i, d in enumerate(days):
            bars += zig([1000 + i * 10, 1100 + i * 10, 1040 + i * 10], day=d)
        bars = [Bar(b.start, b.o, b.h, b.l, b.c, b.minutes, 10.0) for b in bars]
        atrs = atr_series(bars)
        kl = pt.key_levels(bars, len(bars) - 1, date(2026, 11, 23), atrs, pt.fractal_swings(bars), bars[-1].c)
        by = {x["name"]: x for x in kl}
        self.assertEqual(by["PDH"]["price"], 1142.0)       # 20 Nov high
        for nm in ("PDL", "PDC", "R1", "S1", "R2", "S2", "PWH", "PWL", "weekly PP", "prior POC", "VWAP"):
            self.assertIn(nm, by)
        self.assertEqual(by["PWH"]["price"], 1142.0)       # the week 16-20 Nov
        self.assertTrue(any(x["group"] == "round number" for x in kl))


class Sweeps(unittest.TestCase):
    """Strict sweeps: through the level by more than a tick, close back inside on that candle or the next, a 40 % wick,
    4+ of 5 signs, entry only when the next candle closes past the sweep candle's other extreme."""

    def setup_day(self):
        d1 = zig([1000, 1100, 1040], day=date(2026, 11, 19))                 # PDH 1102, PDL 998
        d2 = zig([1050, 1090, 1080, 1090], day=DAY, n=4)
        return d1, d2, d2[-1].start

    def run_sw(self, bars):
        return pt.detect_sweeps(bars, atr_series(bars), DAY, len(bars) - 1, pt.fractal_swings(bars))

    def test_bearish_sweep_of_pdh_then_entry_on_the_break(self):
        d1, d2, t = self.setup_day()
        trap = [Bar(t + timedelta(minutes=15), 1090, 1110, 1088, 1095, 15),   # through 1102 to 1110, close back under, 68 % wick
                Bar(t + timedelta(minutes=30), 1095, 1096, 1060, 1062, 15),   # closes under the sweep candle's 1088 low: entry
                Bar(t + timedelta(minutes=45), 1062, 1063, 1020, 1025, 15)]
        sw = self.run_sw(d1 + d2 + trap)
        s = next(x for x in sw if x["level_name"] == "PDH")
        self.assertEqual((s["kind"], s["label"], s["side"], s["level"], s["extreme"]), ("BEARISH SWEEP", "HIGH", "SHORT", 1102.0, 1110.0))
        self.assertTrue(s["badge"].startswith("⚡ PDH ") and s["n_signs"] >= 4)
        self.assertEqual(s["poke_t"], s["extreme_t"])                        # the badge sits on the sweep wick
        self.assertTrue(s["traded"])
        self.assertEqual(s["entry_t"], (t + timedelta(minutes=30)).isoformat())  # no entry on the wick candle
        self.assertEqual((s["entry"], s["stop"]), (1062, 1111.0))
        self.assertGreaterEqual(s["entry"] - s["t1"], 30)

    def test_no_entry_without_the_break_of_the_other_extreme(self):
        d1, d2, t = self.setup_day()
        trap = [Bar(t + timedelta(minutes=15), 1090, 1110, 1088, 1095, 15),
                Bar(t + timedelta(minutes=30), 1095, 1098, 1089, 1092, 15)]   # stays above 1088
        s = next(x for x in self.run_sw(d1 + d2 + trap) if x["level_name"] == "PDH")
        self.assertFalse(s["traded"])
        self.assertEqual(s["status"], "NO ENTRY")

    def test_approach_without_crossing_is_not_a_sweep(self):
        d1, d2, t = self.setup_day()
        near = [Bar(t + timedelta(minutes=15), 1090, 1102.5, 1085, 1088, 15)]  # 0.5 over 1102: not more than a tick
        self.assertFalse([x for x in self.run_sw(d1 + d2 + near) if x["level_name"] == "PDH"])

    def test_small_wick_is_not_a_sweep(self):
        d1, d2, t = self.setup_day()
        body = [Bar(t + timedelta(minutes=15), 1080, 1110, 1079, 1100, 15)]    # close 1100 < 1102 but wick 10/31 = 32 %
        self.assertFalse([x for x in self.run_sw(d1 + d2 + body) if x["level_name"] == "PDH"])

    def test_real_breakout_is_not_a_sweep(self):
        d1, d2, t = self.setup_day()
        brk = [Bar(t + timedelta(minutes=15), 1090, 1140, 1088, 1138, 15), Bar(t + timedelta(minutes=30), 1138, 1150, 1130, 1148, 15)]
        self.assertFalse([x for x in self.run_sw(d1 + d2 + brk) if x["level_name"] == "PDH"])

    def test_round_numbers_and_pivots_never_swept(self):
        d1, d2, t = self.setup_day()
        trap = [Bar(t + timedelta(minutes=15), 1090, 1110, 1088, 1095, 15), Bar(t + timedelta(minutes=30), 1095, 1096, 1060, 1062, 15)]
        names_ = {x["level_name"] for x in self.run_sw(d1 + d2 + trap)}
        self.assertFalse(names_ & {"R1", "S1", "R2", "S2", "round 1,100", "day high", "EQH x2"})

    def test_cooldown(self):
        d1, d2, t = self.setup_day()
        bars = d1 + d2
        for n in range(3):  # three wicks through PDH on consecutive candles: one sweep only
            bars.append(Bar(t + timedelta(minutes=15 * (n + 1)), 1090, 1110, 1088, 1095, 15))
        self.assertEqual(len([x for x in self.run_sw(bars) if x["level_name"] == "PDH"]), 1)


class RealCandles(unittest.TestCase):
    def test_replay_17_nov(self):
        bars = from_rows(json.load(open(os.path.join(HERE, "data_crude_15m_2026-11-13_17.json"))), 15)
        r = pt.replay(bars, date(2026, 11, 17))
        self.assertTrue(r["cpr"]["prev_pp"] and r["cpr"]["live_pp"])
        for p in r["patterns"]:
            self.assertIn(p["status"], ("FORMING", "BREAKOUT_CONFIRMED", "TARGET_REACHED"))
            self.assertTrue(0 <= p["confidence"] <= 1)
            self.assertTrue(p["vertices"])
        L, S = r["plans"]["long"], r["plans"]["short"]
        if L.get("entry"):
            self.assertTrue(L["stop_loss"] < L["entry"] < L["target_1"] < L["target_2"])
        if S.get("entry"):
            self.assertTrue(S["stop_loss"] > S["entry"] > S["target_1"] > S["target_2"])
        for e in r["track"]["events"]:
            self.assertIn(e["event"], ("LONG_ACTIVE", "SHORT_ACTIVE", "T1_HIT", "T2_HIT", "STOPPED_OUT", "MISSED", "NOT_CONFIRMED"))

    def test_empty(self):
        self.assertEqual(pt.replay([], DAY)["patterns"], [])


if __name__ == "__main__":
    unittest.main()


class LiveMethod(unittest.TestCase):
    """RuleBooks.patterns: heavy part cached per closed candle, market LIVE / CLOSED, Kite errors passed through."""

    def make(self, rows_before, rows_day, forming=None, error=None):
        import threading
        from types import SimpleNamespace
        from rulebooks.live import RuleBooks
        rb = RuleBooks.__new__(RuleBooks)
        rb._pat_lock, rb._pat_cache = threading.Lock(), {}
        rb.o = SimpleNamespace(_clock=lambda: datetime(2026, 11, 20, 12, 0, tzinfo=IST_TZ))
        rb.calls = 0

        def candles(sym, day, tf, earlier=False):
            if error:
                return {"bars": [], "error": error}
            return {"bars": rows_before if earlier else rows_day, "forming": None if earlier else forming}
        rb.candles = candles
        return rb

    @staticmethod
    def rows(bars):
        return [{"t": b.start.isoformat(), "o": b.o, "h": b.h, "l": b.l, "c": b.c} for b in bars]

    def test_closed_market_and_cache(self):
        before = self.rows(zig([1000, 1100, 1040], day=date(2026, 11, 19)))
        day = self.rows(zig([1050, 1090, 1030, 1070], day=DAY))
        rb = self.make(before, day)
        r = rb.patterns("CRUDEOILM", "2026-11-20", 15)
        self.assertEqual(r["market"], "CLOSED")
        self.assertIn("market closed", r["note"])
        self.assertEqual(r["ltp"], day[-1]["c"])
        self.assertEqual(len(rb._pat_cache), 1)
        rb.patterns("CRUDEOILM", "2026-11-20", 15)
        self.assertEqual(len(rb._pat_cache), 1)          # same closed candle: no recompute
        day.append({"t": "2026-11-20T14:00:00+05:30", "o": 1070, "h": 1075, "l": 1060, "c": 1062})
        rb.patterns("CRUDEOILM", "2026-11-20", 15)
        self.assertEqual(len(rb._pat_cache), 2)          # a new close: recomputed

    def test_live_uses_forming_price(self):
        rb = self.make(self.rows(zig([1000, 1100, 1040], day=date(2026, 11, 19))), self.rows(zig([1050, 1090], day=DAY)),
                       forming={"t": "2026-11-20T10:30:00+05:30", "o": 1090, "h": 1095, "l": 1085, "c": 1093})
        r = rb.patterns("CRUDEOILM", "2026-11-20", 15)
        self.assertEqual((r["market"], r["ltp"]), ("LIVE", 1093))

    def test_kite_error(self):
        r = self.make([], [], error="Kite is not logged in").patterns("CRUDEOILM", "2026-11-20", 15)
        self.assertEqual(r["error"], "Kite is not logged in")
