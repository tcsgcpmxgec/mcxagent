import unittest

from research import intraday_engine as ie


class IndicatorTests(unittest.TestCase):
    def test_ema_converges_and_starts_at_first_value(self):
        e = ie.ema([10.0] * 5 + [20.0] * 200, 50)
        self.assertEqual(e[0], 10.0)
        self.assertAlmostEqual(e[-1], 20.0, places=2)

    def test_macd_sign_follows_trend(self):
        m, s = ie.macd([100 + i for i in range(100)])
        self.assertGreater(m[-1], 0)
        m2, _ = ie.macd([200 - i for i in range(100)])
        self.assertLess(m2[-1], 0)

    def test_bollinger_band_width(self):
        up, lo = ie.bollinger([100.0, 102.0] * 15)
        self.assertIsNone(up[18])
        self.assertAlmostEqual(up[-1] - lo[-1], 4.0)  # mean 101, sd 1, k 2


if __name__ == "__main__":
    unittest.main()
