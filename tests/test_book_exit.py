import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from cmv.config import CmvConfig
from core import book_exit


def pos(side="LONG", entry=7797.0, stop=7751.0, peak=None, lots=1, atr=23.5):
    return SimpleNamespace(side=side, entry_price=Decimal(str(entry)), stop_loss=Decimal(str(stop)), initial_stop=Decimal(str(stop)),
                           peak_price=Decimal(str(peak if peak is not None else entry)), lots=lots, atr_at_entry=Decimal(str(atr)),
                           targets_hit=0, initial_lots=lots, trade_id="t1", management_log="", symbol="CRUDEOILM")


CFG = CmvConfig(targets_atr="1/2/3", trail_atr=3.0)


class BookExitTest(unittest.TestCase):
    def test_switches_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(book_exit.cmv_exit_on())
            self.assertIsNone(book_exit.profit_lock())
        with mock.patch.dict(os.environ, {"PROFIT_LOCK": "0.5/0.5", "BOOKS_CMV_EXIT": "true"}):
            self.assertEqual(book_exit.profit_lock(), (0.5, 0.5))
            self.assertTrue(book_exit.cmv_exit_on())
        with mock.patch.dict(os.environ, {"PROFIT_LOCK": "0.5/1.5"}):
            self.assertRaises(ValueError, book_exit.profit_lock)

    def test_lock_keeps_share_of_best_and_never_loosens(self):
        self.assertEqual(book_exit.lock_stop("LONG", 7797, 7823, 7751, 23.5, (0.5, 0.5)), 7810.0)
        self.assertIsNone(book_exit.lock_stop("LONG", 7797, 7805, 7751, 23.5, (0.5, 0.5)))   # 8 pts < 0.5 ATR
        self.assertIsNone(book_exit.lock_stop("LONG", 7797, 7823, 7815, 23.5, (0.5, 0.5)))   # stop already tighter
        self.assertEqual(book_exit.lock_stop("SHORT", 7780, 7738, 7835, 28.0, (0.5, 0.5)), 7759.0)

    def test_18_nov_rej_long_books_t1_like_cmv(self):
        p = pos()
        with mock.patch.object(book_exit.paper_trader, "take_target") as tt, \
                mock.patch.object(book_exit.paper_trader, "close_position") as cp:
            done, why = book_exit.manage(redis_client=None, journal=None, pos=p, ltp=7821.0, cfg=CFG, label="REJ",
                                         cmv_exit=True, lock=None)
        self.assertTrue(done)
        self.assertIn("T1 7820.50", why)
        self.assertEqual(tt.call_args.kwargs["lots"], 1)
        cp.assert_not_called()

    def test_two_lots_split_like_cmv(self):
        p = pos(lots=2)
        with mock.patch.object(book_exit.paper_trader, "take_target") as tt:
            done, _ = book_exit.manage(redis_client=None, journal=None, pos=p, ltp=7821.0, cfg=CFG, label="REJ",
                                       cmv_exit=True, lock=None)
        self.assertFalse(done)
        self.assertEqual(tt.call_args.kwargs["lots"], 1)

    def test_own_stop_when_cmv_exit_off(self):
        p = pos()
        with mock.patch.object(book_exit.paper_trader, "close_position") as cp:
            done, _ = book_exit.manage(redis_client=None, journal=None, pos=p, ltp=7750.0, cfg=CFG, label="REJ",
                                       cmv_exit=False, lock=(0.5, 0.5))
        self.assertTrue(done)
        self.assertEqual(cp.call_args.kwargs["exit_reason"], "STOP_LOSS")


if __name__ == "__main__":
    unittest.main()
