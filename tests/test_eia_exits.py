import unittest
from datetime import date, datetime, timedelta

from core.contracts import get_multiplier
from research import eia_exits as ex

# 18 Nov 2026 CRUDEOILM 15m candles 20:45-23:30 IST (dashboard Rule books chart); each split into three 5m rows
# open->high, high->low, low->close, so a short sees its adverse move first inside a candle.
C15 = [("20:45", 7845, 7845, 7793, 7815), ("21:00", 7815, 7815, 7778, 7795), ("21:15", 7795, 7822, 7781, 7792),
       ("21:30", 7792, 7801, 7779, 7793), ("21:45", 7793, 7797, 7761, 7762), ("22:00", 7762, 7765, 7731, 7738),
       ("22:15", 7739, 7741, 7650, 7657), ("22:30", 7657, 7665, 7618, 7644), ("22:45", 7644, 7673, 7630, 7671),
       ("23:00", 7671, 7683, 7657, 7665), ("23:15", 7667, 7669, 7624, 7644), ("23:30", 7646, 7668, 7628, 7650)]


def rows():
    out = []
    for hm, o, h, l, c in C15:
        t = datetime.fromisoformat(f"2026-11-18T{hm}:00+05:30")
        for k, (a, b, lo, hi) in enumerate([(o, h, o, h), (h, l, l, h), (l, c, l, c)]):
            out.append({"timestamp": t + timedelta(minutes=5 * k), "open": a, "close": b,
                        "high": max(a, b, lo, hi), "low": min(a, b, lo, hi), "volume": 0})
    return out


class EiaExitsTest(unittest.TestCase):
    def setUp(self):
        self.rows = rows()
        (self.e,) = ex.eia_entries(self.rows, date(2026, 11, 18), date(2026, 11, 18))
        self.mult = float(get_multiplier("CRUDEOILM"))

    def sim(self, name):
        return ex.simulate(self.e, ex.variants()[name], self.rows, self.mult)

    def test_signal_matches_the_live_trade(self):
        self.assertEqual((self.e["side"], self.e["entry"], self.e["stop"]), ("SHORT", 7791, 7823))

    def test_hold_matches_live(self):
        t = self.sim("hold 1 lot (live)")             # live: 7791 -> 7669 at 23:15:02, +122
        self.assertEqual(t["pts_total"], 123.0)       # 23:15 open 7667 + 1 slip = 7668
        self.assertEqual(t["best_pts"], 173.0)        # low 7618

    def test_targets_in_r_and_atr(self):
        self.assertIn("T1", self.sim("T 1..1 R, 1 lot(s)")["exits"])
        t = self.sim("T 1..3 R, 3 lot(s)")            # R = 32: T1 7759, T2 7727, T3 7695
        self.assertEqual(t["exits"].count("T"), 3)
        self.assertEqual(self.sim("T+runner 3 lots (R)")["exits"].split(" + ")[-1][:5], "23:15")


if __name__ == "__main__":
    unittest.main()
