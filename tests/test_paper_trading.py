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


if __name__ == "__main__":
    unittest.main()
