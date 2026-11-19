import unittest

from research import book_exits as bx


class BookExitsTest(unittest.TestCase):
    """19 Nov 2026 from the dashboard's 15m candles: the live exits reproduce the live trades."""

    def setUp(self):
        self.days, self.atr, self.pb, self.cl = bx.from_chart("tests/data_chart_2026-11-19_15m.json")
        self.d = min(self.days)

    def run_(self, book, name):
        return bx.run_book(book, bx.VARIANTS.get(name) or bx.STR_ONLY.get(name), self.days, self.atr, self.pb, self.cl,
                           self.d, self.d)

    def test_live_matches_the_live_trades(self):
        (rej,) = self.run_("rej", "live")              # live: SHORT 7730 at 16:30, stop 7800.6 hit (filled 7808)
        self.assertEqual((rej["side"], rej["opened"][11:]), ("SHORT", "16:30"))
        self.assertTrue(rej["exits"].startswith("stop 7802"))
        (ses,) = self.run_("ses", "live")              # live: LONG 7757 at 14:45, stop 7658 hit at 17:00
        self.assertEqual((ses["side"], ses["entry"]), ("LONG", 7757.0))
        self.assertTrue(ses["exits"].startswith("stop 7657"))
        self.assertEqual(self.run_("str", "live"), [])  # live: both longs skipped by the MA20/MA60 filter

    def test_wider_stop_survives_the_sweep(self):
        (ses,) = self.run_("ses", "stop +1 ATR")       # the 7644 dip no longer takes the long out
        self.assertNotIn("stop", ses["exits"])

    def test_reverse_takes_the_rejection_long(self):
        tr = self.run_("rej", "reverse")
        self.assertEqual([t["side"] for t in tr], ["SHORT", "LONG"])


if __name__ == "__main__":
    unittest.main()
