import unittest

from cmv import decision
from research import t1_protect as tp
from research.rule_variants import LIVE_CMV


def short(lots: int = 2) -> decision.OpenTrade:
    # short 7824, ATR 39: stop 2 ATR = 7902, T1 7785, T2 7746
    return decision.OpenTrade("SHORT", 7824.0, 7902.0, 7824.0, lots, 39.0, initial_lots=lots)


class T1ProtectTest(unittest.TestCase):
    def book_t1(self, v, p):
        on_price, on_target = tp.make_on_price(decision.on_price, v), tp.make_on_target(decision.on_target, v)
        self.assertFalse(on_price(p, 7785.0, LIVE_CMV)[0])
        n, _ = on_target(p, 7785.0, LIVE_CMV)
        self.assertEqual(n, 1)
        p.lots -= n
        return on_price, on_target

    def test_live_keeps_the_entry_stop_after_t1(self):
        p = short()
        on_price, _ = self.book_t1({}, p)
        self.assertEqual(p.stop, 7902.0)              # trail 3 ATR behind 7785 = 7902: no tighter
        self.assertFalse(on_price(p, 7890.0, LIVE_CMV)[0])  # a reversal to 7890 is still open: T1's profit is gone

    def test_breakeven_after_t1(self):
        p = short()
        on_price, _ = self.book_t1({"t1_stop_atr": 0.0}, p)
        self.assertEqual(p.stop, 7824.0)
        self.assertTrue(on_price(p, 7824.0, LIVE_CMV)[0])

    def test_breakeven_plus_costs_and_lock(self):
        p = short()
        self.book_t1({"t1_stop_pts": 8.0}, p)
        self.assertEqual(p.stop, 7816.0)
        p = short()
        self.book_t1({"t1_stop_atr": 0.5}, p)
        self.assertEqual(p.stop, 7804.5)

    def test_one_lot_trade_is_untouched(self):
        p = short(lots=1)
        on_target = tp.make_on_target(decision.on_target, {"t1_stop_atr": 0.0})
        decision.on_price(p, 7785.0, LIVE_CMV)
        n, _ = on_target(p, 7785.0, LIVE_CMV)
        self.assertEqual((n, p.stop), (1, 7902.0))    # all out at T1, nothing left to protect

    def test_tighter_trail_only_after_t1(self):
        v = {"t1_trail_atr": 1.5}
        p = short()
        on_price = tp.make_on_price(decision.on_price, v)
        on_price(p, 7790.0, LIVE_CMV)                 # before T1: the live 3 ATR trail (7907) does not tighten 7902
        self.assertEqual(p.stop, 7902.0)
        self.book_t1(v, p)
        on_price(p, 7780.0, LIVE_CMV)                 # after T1: 1.5 ATR behind 7780 = 7838.5
        self.assertEqual(p.stop, 7838.5)

    def test_profit_lock_never_loosens(self):
        p = short()
        on_price = tp.make_on_price(decision.on_price, {"lock": (1.0, 0.5)})
        on_price(p, 7785.0, LIVE_CMV)                 # best run 39 = 1 ATR: keep half -> 7804.5
        self.assertEqual(p.stop, 7804.5)
        on_price(p, 7800.0, LIVE_CMV)
        self.assertEqual(p.stop, 7804.5)

    def test_wrappers_restore_the_live_functions(self):
        op, ot = decision.on_price, decision.on_target
        tp.run({"t1_stop_atr": 0.0}, None, None, tp.date(2026, 11, 2), tp.date(2026, 11, 1))
        self.assertIs(decision.on_price, op)
        self.assertIs(decision.on_target, ot)


if __name__ == "__main__":
    unittest.main()
