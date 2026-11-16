import unittest
from datetime import datetime, timedelta

from core.freshness import IST_TZ
from core.journal import DecisionJournal
from core.paper_trader import manage_open, try_open
from core.trade_manager import decide
from services.redis_client import MemorystoreRedisClient


def ist(h, m=0, d=16):
    return datetime(2026, 11, d, h, m, tzinfo=IST_TZ)


class P:  # minimal position stand-in
    def __init__(self, side="LONG", entry=6000.0, stop=5990.0, peak=None, atr=8.0, opened=None, stop_now=None):
        self.side, self.entry_price, self.initial_stop = side, entry, stop
        self.stop_loss = stop if stop_now is None else stop_now
        self.peak_price, self.atr_at_entry = peak, atr
        self.opened_at = (opened or ist(10)).isoformat()


class DecideTests(unittest.TestCase):
    def test_hold_when_nothing_happens(self):
        self.assertEqual(decide(P(), ltp=6003.0, now=ist(10, 10)).action, "HOLD")

    def test_breakeven_after_one_r(self):
        a = decide(P(peak=6010.0), ltp=6008.0, now=ist(10, 20))  # risk 10 -> +1R at 6010
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 6002.0))

    def test_trail_follows_best_price_and_never_loosens(self):
        a = decide(P(peak=6020.0, stop_now=6002.0), ltp=6019.0, now=ist(10, 30))  # +2R, trail 8 behind 6020
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 6012.0))
        b = decide(P(peak=6020.0, stop_now=6015.0), ltp=6019.0, now=ist(10, 30))  # already tighter
        self.assertEqual(b.action, "HOLD")

    def test_short_side_mirrors(self):
        a = decide(P(side="SHORT", entry=6000.0, stop=6010.0, peak=5990.0), ltp=5992.0, now=ist(10, 20))
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 5998.0))

    def test_stale_trade_exits(self):
        a = decide(P(opened=ist(10)), ltp=6001.0, now=ist(11, 5))
        self.assertEqual(a.action, "EXIT")
        self.assertIn("stale", a.reason)

    def test_stale_not_applied_if_it_made_progress(self):
        self.assertNotEqual(decide(P(opened=ist(10), peak=6006.0), ltp=6001.0, now=ist(11, 5)).action, "EXIT")

    def test_dead_zone_does_not_close_trade(self):
        wed = datetime(2026, 11, 18, 21, 0, tzinfo=IST_TZ)
        losing = decide(P(opened=wed - timedelta(minutes=10)), ltp=5995.0, now=wed)
        self.assertEqual(losing.action, "HOLD")  # hard stop stays, no forced exit
        winning = decide(P(opened=wed - timedelta(minutes=10)), ltp=6004.0, now=wed)
        self.assertEqual((winning.action, winning.new_stop), ("MOVE_STOP", 6002.0))

    def test_scalp_window_manages_faster(self):
        wed = datetime(2026, 11, 18, 21, 10, tzinfo=IST_TZ)
        # +0.8R peak: normal rules would HOLD (breakeven at 1R); scalp breakeven is 0.75R
        a = decide(P(peak=6008.0, opened=wed - timedelta(minutes=5)), ltp=6007.0, now=wed)
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 6002.0))
        # stale after 20 min in scalp mode (normal would wait 60)
        b = decide(P(opened=wed - timedelta(minutes=21)), ltp=6001.0, now=wed)
        self.assertEqual(b.action, "EXIT")

    def test_news_exit_if_losing_lock_if_winning(self):
        self.assertEqual(decide(P(), ltp=5995.0, now=ist(10, 5), news_veto_reason="OPEC cut").action, "EXIT")
        w = decide(P(), ltp=6004.0, now=ist(10, 5), news_veto_reason="OPEC cut")
        self.assertEqual((w.action, w.new_stop), ("MOVE_STOP", 6002.0))

    def test_same_news_as_at_entry_is_ignored(self):
        a = decide(P(), ltp=5995.0, now=ist(10, 5), news_veto_reason="OPEC cut", opened_news_reason="OPEC cut")
        self.assertEqual(a.action, "HOLD")

    def test_story_flagged_at_entry_is_not_new_when_top_headline_changes(self):
        # The reason text embeds the top headline; a different outlet leading the same story must not exit.
        a = decide(P(), ltp=5995.0, now=ist(10, 5),
                   news_veto_reason='headline: "Supertanker sinks" (Times of India)',
                   opened_news_reason='headline: "Tanker hits mine | Reuters" (Reuters)')
        self.assertEqual(a.action, "HOLD")


class ManageOpenTests(unittest.TestCase):
    def setUp(self):
        self.r = MemorystoreRedisClient()
        self.r.initialize_paper_ledger(force_reset=True)
        self.j = DecisionJournal()
        q = {"signal": "LONG", "passes_expectancy_gate": True, "stop_loss": 6190.0, "target_price": 6240.0,
             "expectancy_r": 0.5, "atr_14": 8.0}
        d = try_open(redis_client=self.r, journal=self.j, quant=q, ltp=6200.0, now=ist(15), symbol="CRUDEOILM", bar_ts="b")
        self.assertTrue(d.opened, d.reason)

    def test_fields_survive_mark_to_market_and_stop_moves(self):
        manage_open(redis_client=self.r, journal=self.j, symbol="CRUDEOILM", ltp=6213.0, now=ist(15, 10))
        pos = self.r.list_open_positions()[0]
        self.assertEqual(float(pos.initial_stop), 6190.0)
        self.assertEqual(float(pos.peak_price), 6213.0)
        self.assertGreater(float(pos.stop_loss), 6190.0)  # moved to breakeven

    def test_r_multiple_uses_original_stop_after_trailing(self):
        manage_open(redis_client=self.r, journal=self.j, symbol="CRUDEOILM", ltp=6213.0, now=ist(15, 10))
        pos = self.r.list_open_positions()[0]
        c = self.r.close_paper_position(pos.trade_id, 6212.0, exit_reason="STOP_LOSS")
        # entry 6201, initial stop 6190 -> risk 11; +11 pts = +1.0R (not inflated by the moved stop)
        self.assertAlmostEqual(c.realized_r_multiple, 1.0, places=2)

    def test_managed_exit_when_losing_on_news(self):
        out = manage_open(redis_client=self.r, journal=self.j, symbol="CRUDEOILM", ltp=6197.0,
                          now=ist(15, 10), news_veto_reason="Pipeline attack")
        self.assertEqual(out[0]["action"], "EXIT")
        self.assertEqual(self.r.list_open_positions(), [])
        self.assertEqual(self.r.list_closed_trades()[-1]["exit_reason"], "MANAGED_EXIT")

    def test_hard_stop_still_fires(self):
        manage_open(redis_client=self.r, journal=self.j, symbol="CRUDEOILM", ltp=6189.0, now=ist(15, 10))
        self.assertEqual(self.r.list_closed_trades()[-1]["exit_reason"], "STOP_LOSS")


if __name__ == "__main__":
    unittest.main()


class PointsTrailTests(unittest.TestCase):
    def setUp(self):
        import core.trade_manager as tm
        self.tm = tm
        self._old = tm.TRAIL_MODE
        tm.TRAIL_MODE = "points"

    def tearDown(self):
        self.tm.TRAIL_MODE = self._old

    def test_breakeven_after_8_points_on_a_30_point_stop(self):
        a = decide(P(entry=6000.0, stop=5970.0, peak=6008.0), ltp=6007.0, now=ist(10, 20))
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 6002.0))

    def test_trail_12_points_behind_after_20(self):
        a = decide(P(entry=6000.0, stop=5970.0, peak=6030.0, stop_now=6002.0), ltp=6028.0, now=ist(10, 30))
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 6018.0))

    def test_giveback_exit(self):
        a = decide(P(entry=6000.0, stop=5970.0, peak=6030.0, stop_now=6018.0), ltp=6014.0, now=ist(10, 40))
        self.assertEqual(a.action, "EXIT")
        self.assertIn("gave back", a.reason)

    def test_short_side_mirrors(self):
        a = decide(P(side="SHORT", entry=6000.0, stop=6030.0, peak=5992.0), ltp=5993.0, now=ist(10, 20))
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 5998.0))

    def test_default_mode_unchanged(self):
        self.tm.TRAIL_MODE = "r"
        self.assertEqual(decide(P(entry=6000.0, stop=5970.0, peak=6008.0), ltp=6007.0, now=ist(10, 20)).action, "HOLD")
