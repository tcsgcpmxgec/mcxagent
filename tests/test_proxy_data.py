import unittest
from datetime import date, time

import pandas as pd

from research import proxy_data as pdx


def frame(stamps_ist, price=70.0):
    ts = pd.to_datetime(stamps_ist).tz_localize("Asia/Kolkata")
    return pd.DataFrame({"timestamp": ts, "open": price, "high": price + 0.1, "low": price - 0.1, "close": price, "volume": 1.0})


class ProxyDataTests(unittest.TestCase):
    def test_mcx_close_follows_us_daylight_time(self):
        self.assertEqual(pdx.mcx_close(date(2025, 7, 1)), time(23, 55))   # US summer time
        self.assertEqual(pdx.mcx_close(date(2025, 12, 1)), time(23, 30))  # US standard time

    def test_trading_hours_keep_only_mcx_session_bars(self):
        df = frame(["2025-12-01 08:59", "2025-12-01 09:00", "2025-12-01 23:29", "2025-12-01 23:30",
                    "2025-07-01 23:54", "2025-07-01 23:55", "2025-12-06 10:00"])  # last one is a Saturday
        kept = sorted(pdx.trading_hours(df)["timestamp"].dt.strftime("%m-%d %H:%M").tolist())
        self.assertEqual(kept, ["07-01 23:54", "12-01 09:00", "12-01 23:29"])

    def test_rupee_price_uses_the_previous_days_rate_no_lookahead(self):
        fx = pd.DataFrame({"date": [date(2025, 12, 1), date(2025, 12, 2)], "usdinr": [88.0, 90.0]})
        out, stale = pdx.add_rupees(frame(["2025-12-02 10:00", "2025-12-03 10:00"]), fx)
        self.assertEqual(out["usdinr"].tolist(), [88.0, 90.0])          # 2 Dec uses 1 Dec's rate
        self.assertEqual(out["close"].tolist(), [6160.0, 6300.0])
        self.assertEqual(out["close_usd"].tolist(), [70.0, 70.0])
        self.assertTrue(out["is_proxy"].all())
        self.assertIn("not MCX", out["source"].iloc[0])
        self.assertEqual(stale, [])
        none_before, _ = pdx.add_rupees(frame(["2025-12-01 10:00"]), fx)  # no earlier rate: dropped, never guessed
        self.assertEqual(len(none_before), 0)

    def test_resample_anchors_at_0900_ist(self):
        df = frame([f"2025-12-01 09:{m:02d}" for m in range(0, 20)])
        fx = pd.DataFrame({"date": [date(2025, 11, 28)], "usdinr": [88.0]})
        m1, _ = pdx.add_rupees(df, fx)
        r15 = pdx.resample(m1, 15)
        self.assertEqual(r15["timestamp"].dt.strftime("%H:%M").tolist(), ["09:00", "09:15"])
        self.assertTrue(r15["is_proxy"].all())


if __name__ == "__main__":
    unittest.main()
