import unittest

from research import book_exits as bx
from research import equal_liquidity as E


class EqualLiquidityTest(unittest.TestCase):
    """19 Nov 2026 from the dashboard's 15m candles."""

    def setUp(self):
        self.days, self.atr, self.pb, self.cl = bx.from_chart("tests/data_chart_2026-11-19_15m.json")
        self.d = min(self.days)
        self.day = self.days[self.d]

    def run_(self, book, v):
        return E.run_book(book, v, self.days, self.atr, self.pb, self.cl, self.d, self.d, {})

    def test_pools_of_the_day(self):
        got = {(p.kind, p.level) for p in E.pools(self.day, self.atr(self.day[-1]))}
        self.assertEqual(got, {("LOW", 7697.0), ("HIGH", 7735.0), ("HIGH", 7770.0)})

    def test_no_look_ahead(self):
        # at 12:45 the second 7697 low is not confirmed yet (k = 2 candles after it)
        i = next(j for j, b in enumerate(self.day) if b.start.strftime("%H:%M") == "12:45")
        sub = self.day[: i + 1]
        self.assertNotIn(("LOW", 7697.0), {(p.kind, p.level) for p in E.pools(sub, self.atr(sub[-1]))})

    def test_without_pool_rules_the_live_books_are_unchanged(self):
        for book in ("rej", "ses", "str"):
            self.assertEqual(self.run_(book, {}), bx.run_book(book, {}, self.days, self.atr, self.pb, self.cl,
                                                              self.d, self.d))

    def test_sweep_and_reclaim_of_the_7697_lows(self):
        tr = self.run_("liq", {"pool_tgt": True})
        self.assertEqual((tr[0]["side"], tr[0]["opened"][11:], tr[0]["entry"]), ("LONG", "13:45", 7699.0))

    def test_liq_exit_closes_the_ses_breakout(self):
        (ses,) = self.run_("ses", {"liq_exit": True})   # the 7735 highs were reclaimed at 15:00
        self.assertTrue(ses["exits"].startswith("liq reclaim"))
        self.assertGreater(ses["net_inr"], self.run_("ses", {})[0]["net_inr"])

    def test_pool_stop_moves_past_a_pool_only(self):
        p = [E.Pool("LOW", 7697.0, 2, 0, None, ("LOW", 7697.0))]
        self.assertEqual(E.pool_stop("LONG", 7696.0, p, 20.0, 5), 7686.0)   # 7697 - 1 - 0.5 x 20
        self.assertEqual(E.pool_stop("LONG", 7650.0, p, 20.0, 5), 7650.0)   # pool far away: unchanged
        self.assertEqual(E.pool_stop("SHORT", 7696.0, p, 20.0, 5), 7696.0)  # wrong side: unchanged


if __name__ == "__main__":
    unittest.main()
