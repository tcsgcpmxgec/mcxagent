import unittest
from datetime import date, datetime, time, timedelta

from core.freshness import IST_TZ
from research import vwap_rsi as vr


def rows(day, prices, vols=None):
    t0 = datetime.combine(day, time(9, 0), tzinfo=IST_TZ)
    return [{"timestamp": t0 + timedelta(minutes=5 * i), "open": p, "high": p + 1, "low": p - 1, "close": p,
             "volume": (vols[i] if vols else 0)} for i, p in enumerate(prices)]


class VwapRsiTests(unittest.TestCase):
    def test_vwap_is_session_anchored_and_volume_weighted(self):
        r = rows(date(2025, 12, 1), [100, 110], vols=[1, 3]) + rows(date(2025, 12, 2), [200], vols=[5])
        b = vr.bars_from_rows(r, 5)
        self.assertAlmostEqual(b[1].vwap, (100 * 1 + 110 * 3) / 4)
        self.assertAlmostEqual(b[2].vwap, 200)  # new session restarts the VWAP

    def test_no_volume_falls_back_to_time_weighted(self):
        b = vr.bars_from_rows(rows(date(2025, 12, 1), [100, 110, 120]), 5)
        self.assertAlmostEqual(b[2].vwap, 110)

    def test_rsi_extremes(self):
        up = vr.bars_from_rows(rows(date(2025, 12, 1), [100 + i for i in range(30)]), 5)
        down = vr.bars_from_rows(rows(date(2025, 12, 1), [200 - i for i in range(30)]), 5)
        self.assertEqual(round(up[-1].rsi), 100)
        self.assertEqual(round(down[-1].rsi), 0)

    def test_eia_time_follows_us_daylight_time(self):
        self.assertEqual(vr.eia_time(date(2025, 7, 2)), time(20, 0))
        self.assertEqual(vr.eia_time(date(2025, 12, 3)), time(21, 0))
        self.assertIsNone(vr.eia_time(date(2025, 12, 4)))


if __name__ == "__main__":
    unittest.main()
