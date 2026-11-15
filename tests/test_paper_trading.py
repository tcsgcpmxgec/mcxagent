import os
import unittest
from datetime import datetime, timedelta

from core.freshness import IST_TZ
from core.journal import DecisionJournal
from core.paper_trader import try_open, close_triggered, flatten_all
from core.risk_limits import check_limits
from services.redis_client import MemorystoreRedisClient


def ist(h, m=0, d=16):
    return datetime(2026, 11, d, h, m, tzinfo=IST_TZ)


def trade(closed_at, pnl):
    return {"closed_at": closed_at.isoformat(), "realized_pnl_inr": pnl}


class LimitTests(unittest.TestCase):
    def chk(self, trades, now=ist(15), open_positions=0):
        return check_limits(now=now, closed_trades=trades, open_positions=open_positions, baseline_capital_inr=20000)

    def test_clean_day_allowed(self):
        self.assertTrue(self.chk([]).allowed)

    def test_open_position_blocks(self):
        self.assertFalse(self.chk([], open_positions=1).allowed)

    def test_cooldown_after_loss_then_released(self):
        t = [trade(ist(14, 50), -100)]
        self.assertFalse(self.chk(t, now=ist(15, 0)).allowed)
        self.assertTrue(self.chk(t, now=ist(15, 6)).allowed)

    def test_daily_loss_limit(self):
        t = [trade(ist(10), -500), trade(ist(11), 100), trade(ist(12), -450)]
        r = self.chk(t)
        self.assertFalse(r.allowed)
        self.assertIn("daily loss", r.reason)

    def test_three_consecutive_losses(self):
        t = [trade(ist(10), -50), trade(ist(11), -50), trade(ist(12), -50)]
        self.assertFalse(self.chk(t, now=ist(20)).allowed)

    def test_yesterdays_losses_do_not_count(self):
        t = [trade(ist(10, d=13), -9000)]
        self.assertTrue(self.chk(t).allowed)

    def test_max_trades_per_day(self):
        t = [trade(ist(10 + i), 10) for i in range(6)]
        self.assertFalse(self.chk(t, now=ist(20)).allowed)

    def test_kill_switch(self):
        os.environ["TRADING_KILL_SWITCH"] = "true"
        try:
            self.assertFalse(self.chk([]).allowed)
        finally:
            del os.environ["TRADING_KILL_SWITCH"]


class PaperTraderTests(unittest.TestCase):
    def setUp(self):
        self.redis = MemorystoreRedisClient()
        self.redis.initialize_paper_ledger(force_reset=True)
        self.journal = DecisionJournal()
        self.q = {"signal": "LONG", "passes_expectancy_gate": True, "stop_loss": 6190.0,
                  "target_price": 6230.0, "expectancy_r": 0.5, "atr_14": 10.0}

    def open(self, **kw):
        args = dict(redis_client=self.redis, journal=self.journal, quant=self.q, ltp=6200.0,
                    now=ist(15), symbol="CRUDEOILM", bar_ts="b1")
        args.update(kw)
        return try_open(**args)

    def test_opens_with_slippage_and_closes_at_target(self):
        d = self.open()
        self.assertTrue(d.opened, d.reason)
        pos = self.redis.list_open_positions()[0]
        self.assertEqual(float(pos.entry_price), 6201.0)  # 1 point slippage against a long
        self.assertEqual(close_triggered(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", ltp=6231.0), [pos.trade_id])
        self.assertEqual(self.redis.list_closed_trades()[-1]["exit_reason"], "TARGET_HIT")

    def test_second_entry_blocked_while_open(self):
        self.assertTrue(self.open().opened)
        self.assertFalse(self.open(bar_ts="b2").opened)

    def test_rejects_when_price_beyond_plan(self):
        self.assertFalse(self.open(ltp=6235.0).opened)

    def test_rejects_poor_reward_risk_at_live_price(self):
        self.assertFalse(self.open(ltp=6215.0).opened)  # risk 26, reward 14

    def test_rejects_plan_rejection_and_no_signal(self):
        self.assertFalse(self.open(quant={**self.q, "plan_rejection": "no room"}).opened)
        self.assertFalse(self.open(quant={**self.q, "signal": "NO_TRADE"}).opened)

    def test_blocked_only_in_eia_dead_zone(self):
        dead = datetime(2026, 11, 18, 21, 0, tzinfo=IST_TZ)
        self.assertFalse(self.open(now=dead).opened)

    def test_trades_in_eia_scalp_window_smaller_with_worse_fill(self):
        normal = self.open(now=datetime(2026, 11, 18, 20, 0, tzinfo=IST_TZ))
        self.assertTrue(normal.opened, normal.reason)
        n_pos = self.redis.list_open_positions()[0]
        self.redis.close_paper_position(n_pos.trade_id, 6201.0, exit_reason="TEST")
        self.redis.initialize_paper_ledger(force_reset=True)
        scalp = self.open(now=datetime(2026, 11, 18, 21, 10, tzinfo=IST_TZ), bar_ts="b9")
        self.assertTrue(scalp.opened, scalp.reason)
        s_pos = self.redis.list_open_positions()[0]
        self.assertEqual(float(s_pos.entry_price), 6203.0)  # 3 point event slippage
        self.assertLessEqual(s_pos.lots, n_pos.lots)

    def test_flatten_closes_everything(self):
        self.open()
        self.assertEqual(len(flatten_all(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", ltp=6205.0, reason="END_OF_DAY_FLATTEN")), 1)
        self.assertEqual(self.redis.list_open_positions(), [])


class CostsAndSlippageTests(unittest.TestCase):
    def setUp(self):
        self.redis = MemorystoreRedisClient()
        self.redis.initialize_paper_ledger(force_reset=True)
        self.journal = DecisionJournal()
        self.q = {"signal": "LONG", "passes_expectancy_gate": True, "stop_loss": 6190.0,
                  "target_price": 6230.0, "expectancy_r": 0.5, "atr_14": 10.0}

    def open_long(self):
        return try_open(redis_client=self.redis, journal=self.journal, quant=self.q, ltp=6200.0,
                        now=ist(15), symbol="CRUDEOILM", bar_ts="b1")

    def test_round_trip_cost_is_positive_and_scales_with_lots(self):
        from core.costs import round_trip_cost_inr

        one = round_trip_cost_inr(side="LONG", entry=6200, exit=6210, multiplier=10, lots=1)
        two = round_trip_cost_inr(side="LONG", entry=6200, exit=6210, multiplier=10, lots=2)
        self.assertGreater(one, 40.0)  # at least two flat brokerage orders
        self.assertGreater(two, one)
        self.assertLess(two, 2 * one)  # the flat brokerage is not doubled

    def test_closed_trade_is_net_of_costs_and_stop_slips(self):
        self.assertTrue(self.open_long().opened)
        pos = self.redis.list_open_positions()[0]
        close_triggered(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", ltp=6189.0)
        t = self.redis.list_closed_trades()[-1]
        self.assertEqual(t["exit_reason"], "STOP_LOSS")
        self.assertEqual(float(t["exit_price"]), 6188.0)  # 1 point of slippage past the stop print
        self.assertGreater(float(t["costs_inr"]), 0.0)
        self.assertAlmostEqual(float(t["realized_pnl_inr"]), float(t["gross_pnl_inr"]) - float(t["costs_inr"]), places=2)
        self.assertLess(float(t["realized_pnl_inr"]), -13.0 * 10 * pos.lots)

    def test_target_gets_no_slippage(self):
        self.assertTrue(self.open_long().opened)
        close_triggered(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", ltp=6231.0)
        self.assertEqual(float(self.redis.list_closed_trades()[-1]["exit_price"]), 6231.0)

    def test_flatten_slips_and_charges(self):
        self.open_long()
        flatten_all(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", ltp=6205.0, reason="END_OF_DAY_FLATTEN")
        t = self.redis.list_closed_trades()[-1]
        self.assertEqual(float(t["exit_price"]), 6204.0)
        self.assertGreater(float(t["costs_inr"]), 0.0)

    def test_margin_caps_lots_and_can_reject(self):
        from core.costs import max_lots_by_margin

        self.assertEqual(max_lots_by_margin(price=8400, multiplier=10, equity=20000), 1)
        self.assertEqual(max_lots_by_margin(price=8400, multiplier=100, equity=20000), 0)
        self.assertEqual(max_lots_by_margin(price=8400, multiplier=10, equity=5000), 0)

    def test_margin_limit_rejects_entry_when_equity_too_small(self):
        from core.paper_trader import evaluate_entry, PaperDecision

        q = {**self.q, "stop_loss": 8390.0, "target_price": 8430.0}
        r = evaluate_entry(quant=q, ltp=8400.0, now=ist(15), symbol="CRUDEOILM", equity=6000.0,
                           baseline=6000.0, closed_trades=[], open_positions=0)
        self.assertIsInstance(r, PaperDecision)
        self.assertFalse(r.opened)
        self.assertIn("margin", r.reason)


if __name__ == "__main__":
    unittest.main()
