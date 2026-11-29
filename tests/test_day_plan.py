"""Today's two plans (rulebooks/day_plan.py): plan levels, the confirmed entry with a fair value gap, and the refusals."""

from datetime import datetime, timedelta
import unittest

from cmv.bars import Bar
from core.freshness import IST_TZ
from rulebooks import day_plan as dp


def bars_of(day, rows, start="09:00"):
    t0 = datetime.fromisoformat(f"{day}T{start}:00").replace(tzinfo=IST_TZ)
    return [Bar(t0 + timedelta(minutes=15 * i), o, h, l, c, 15, 100.0) for i, (o, h, l, c) in enumerate(rows)]


def flat_day(day, px, n=58):
    return bars_of(day, [(px, px + 5, px - 5, px)] * n)


class DayPlanTest(unittest.TestCase):
    def setUp(self):
        self.before = flat_day("2026-11-24", 7800) + flat_day("2026-11-25", 7800) + \
            bars_of("2026-11-26", [(7800, 7850, 7750, 7800)] * 57 + [(7800, 7805, 7795, 7800)])
        self.plan = dp.build_plan(self.before, datetime(2026, 11, 27).date())

    def test_plan_levels_nearest_each_side(self):
        p = self.plan
        self.assertEqual(p["from_day"], "2026-11-26")
        self.assertLessEqual(p["short"]["level"], p["close"] - dp.GAP)
        self.assertGreaterEqual(p["long"]["level"], p["close"] + dp.GAP)
        below = [l["price"] for l in p["levels"] if l["price"] <= p["close"] - dp.GAP]
        self.assertEqual(p["short"]["level"], max(below))

    def test_short_confirms_only_with_a_gap(self):
        lvl = self.plan["short"]["level"]
        today = bars_of("2026-11-27", [(7800, 7802, 7790, 7795), (7795, 7796, lvl + 2, lvl + 4),
                                       (lvl + 4, lvl + 5, lvl - 12, lvl - 10)])  # high lvl+5 < low two before (7790): gap
        r = dp.track(self.plan, self.before, today)
        s = r["short"]
        self.assertEqual(s["state"], "IN_TRADE")
        self.assertEqual(s["entry"], lvl - 10)
        self.assertLessEqual(s["stop0"], lvl + 5 + dp.STOP_BUF + 0.01)
        self.assertIn("book half", s["todo"])

    def test_short_close_without_gap_is_not_an_entry(self):
        lvl = self.plan["short"]["level"]
        today = bars_of("2026-11-27", [(7800, 7802, lvl - 2, 7795), (7795, 7796, lvl - 1, lvl + 4),
                                       (lvl + 4, 7800, lvl - 12, lvl - 10)])  # high 7800 >= low two before: no gap
        s = dp.track(self.plan, self.before, today)["short"]
        self.assertEqual(s["state"], "WATCHING")
        self.assertTrue(any("not an entry" in e["text"] for e in s["events"]))
        self.assertIn("Still valid", s["todo"])

    def test_waiting_and_reasons(self):
        s = dp.track(self.plan, self.before, bars_of("2026-11-27", [(7800, 7803, 7797, 7800)]))["long"]
        self.assertEqual(s["state"], "WAITING")
        self.assertTrue(s["todo"].startswith("Wait."))
        self.assertTrue(any("structure" in w or "price" in w for w in s["why"]))


if __name__ == "__main__":
    unittest.main()
