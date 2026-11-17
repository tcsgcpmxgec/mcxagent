import os
import unittest
from datetime import datetime
from unittest import mock

from core import risk_limits
from core.freshness import IST_TZ
from core.journal import DecisionJournal
from core.paper_trader import close_position, flatten_all, move_stop, open_position, take_target
from services.redis_client import MemorystoreRedisClient


def ist(h, m=0, d=16):
    return datetime(2026, 11, d, h, m, tzinfo=IST_TZ)


def trade(closed_at, pnl):
    return {"closed_at": closed_at.isoformat(), "realized_pnl_inr": pnl}


class LimitTests(unittest.TestCase):
    def block(self, trades, now=ist(15), open_positions=0, unrealized=0.0):
        return risk_limits.entry_block(closed_trades=trades, open_positions=open_positions, unrealized_inr=unrealized,
                                       baseline_capital_inr=20000, now=now)

    def test_clean_day_allowed(self):
        self.assertEqual(self.block([]), "")

    def test_open_position_blocks(self):
        self.assertIn("already open", self.block([], open_positions=1))

    def test_losses_alone_do_not_pause_until_the_daily_limit(self):
        # cooldown, max trades per day and consecutive-loss limits were removed on the owner's instruction
        self.assertEqual(self.block([trade(ist(14, m), -100.0) for m in range(6)]), "")

    def test_zero_fraction_means_no_daily_loss_limit(self):
        with mock.patch.object(risk_limits, "MAX_DAILY_LOSS_FRACTION", 0.0):
            self.assertEqual(self.block([trade(ist(11), -5000.0)], unrealized=-5000.0), "")
            self.assertEqual(risk_limits.daily_loss_hit(closed_trades=[trade(ist(11), -9000.0)], unrealized_inr=0.0,
                                                        baseline_capital_inr=20000, now=ist(15)), "")
        self.assertIn("daily loss limit", self.block([trade(ist(11), -800.0)]))   # default 4% still works

    def test_daily_loss_limit_counts_open_loss_too(self):
        self.assertIn("daily loss limit", self.block([trade(ist(11), -800.0)]))           # 4% of 20,000 = 800
        self.assertEqual(self.block([trade(ist(11), -500.0)]), "")
        self.assertIn("daily loss limit", self.block([trade(ist(11), -500.0)], unrealized=-300.0))

    def test_yesterdays_losses_do_not_count(self):
        self.assertEqual(self.block([trade(ist(15, d=13), -5000.0)]), "")

    def test_kill_switch(self):
        with mock.patch.dict(os.environ, {"TRADING_KILL_SWITCH": "on"}):
            self.assertIn("kill switch", self.block([]))


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.redis = MemorystoreRedisClient()
        self.redis.initialize_paper_ledger(force_reset=True)
        self.records = []
        self.journal = DecisionJournal()
        self.journal.add_listener(self.records.append)

    def open_long(self, lots=1):
        return open_position(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", side="LONG", ltp=6200.0,
                             stop_points=20.0, lots=lots, atr=10.0, bar_ts="b1", reason="test",
                             context={"spread_method": "carrymom", "trend": "UP"})

    def test_open_fills_with_slippage_and_has_no_reachable_target(self):
        pos = self.open_long()
        self.assertEqual(float(pos.entry_price), 6201.0)
        self.assertEqual(float(pos.stop_loss), 6181.0)
        self.assertGreater(float(pos.target_price), 50000.0)
        opened = next(r for r in self.records if r["event"] == "PAPER_OPENED")
        self.assertEqual(opened["context"]["trend"], "UP")

    def test_staged_target_closes_part_and_keeps_the_rest_open(self):
        pos = open_position(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", side="LONG", ltp=6200.0,
                            stop_points=20.0, lots=3, atr=10.0, bar_ts="b1", reason="test",
                            context={"spread_method": "carrymom"}, target_atr=[1, 2, 3])
        self.assertEqual(float(pos.target_price), 6231.0)            # last target: entry 6201 + 3 x 10
        take_target(redis_client=self.redis, journal=self.journal, pos=pos, ltp=6211.0, lots=1, targets_hit=1, detail="T1")
        left = self.redis.list_open_positions()[0]
        self.assertEqual((left.lots, left.targets_hit, left.initial_lots), (2, 1, 3))
        closed = self.redis.list_closed_trades()[-1]
        self.assertEqual((closed["lots"], closed["exit_reason"]), (1, "TARGET_1"))
        take_target(redis_client=self.redis, journal=self.journal, pos=left, ltp=6231.0, lots=2, targets_hit=3, detail="T3")
        self.assertEqual(self.redis.list_open_positions(), [])

    def test_move_stop_is_journaled(self):
        pos = self.open_long()
        move_stop(redis_client=self.redis, journal=self.journal, pos=pos, new_stop=6195.0, ltp=6230.0, reason="trail")
        self.assertEqual(float(self.redis.list_open_positions()[0].stop_loss), 6195.0)
        self.assertEqual(self.records[-1]["event"], "TRADE_MANAGED")

    def test_close_is_net_of_costs_and_slips(self):
        pos = self.open_long()
        close_position(redis_client=self.redis, journal=self.journal, pos=pos, ltp=6181.0, exit_reason="STOP_LOSS")
        t = self.redis.list_closed_trades()[-1]
        self.assertEqual(float(t["exit_price"]), 6180.0)  # 1 point of slippage
        self.assertGreater(float(t["costs_inr"]), 0.0)
        self.assertAlmostEqual(float(t["realized_pnl_inr"]), float(t["gross_pnl_inr"]) - float(t["costs_inr"]), places=2)

    def test_flatten_closes_everything(self):
        self.open_long()
        ids = flatten_all(redis_client=self.redis, journal=self.journal, symbol="CRUDEOILM", ltp=6205.0, reason="END_OF_DAY_FLATTEN")
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.redis.list_open_positions(), [])

    def test_round_trip_cost_is_positive_and_scales_with_lots(self):
        from core.costs import round_trip_cost_inr

        one = round_trip_cost_inr(side="LONG", entry=6200, exit=6210, multiplier=10, lots=1)
        two = round_trip_cost_inr(side="LONG", entry=6200, exit=6210, multiplier=10, lots=2)
        self.assertGreater(one, 40.0)
        self.assertGreater(two, one)
        self.assertLess(two, 2 * one)

    def test_margin_caps_lots(self):
        from core.costs import max_lots_by_margin

        self.assertEqual(max_lots_by_margin(price=8400, multiplier=10, equity=20000), 1)
        self.assertEqual(max_lots_by_margin(price=8400, multiplier=100, equity=20000), 0)


class CapitalTests(unittest.TestCase):
    def test_changed_capital_tops_up_the_ledger_and_keeps_history(self):
        from decimal import Decimal

        rc = MemorystoreRedisClient()
        rc.initialize_paper_ledger(force_reset=True)
        store = rc.client
        store.hset(rc._capital_key(), mapping={"realized_capital_inr": "19400.00", "realized_pnl_inr": "-600.00"})
        store.rpush(rc._closed_trades_list_key(), '{"trade_id": "old"}')
        rc40 = MemorystoreRedisClient(redis_client=store, initial_capital_inr=Decimal("40000"))
        with mock.patch.dict(os.environ, {"PAPER_CAPITAL_INR": "40000"}):
            rc40.initialize_paper_ledger(force_reset=False)
            raw = store.hgetall(rc40._capital_key())
            self.assertEqual(raw["baseline_capital_inr"], "40000.00")
            self.assertEqual(raw["realized_capital_inr"], "39400.00")  # the -600 already made is kept
            self.assertEqual(len(store.lrange(rc40._closed_trades_list_key(), 0, -1)), 1)
            rc40.initialize_paper_ledger(force_reset=False)  # idempotent
            self.assertEqual(store.hgetall(rc40._capital_key())["realized_capital_inr"], "39400.00")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PAPER_CAPITAL_INR", None)
            MemorystoreRedisClient(redis_client=store).initialize_paper_ledger(force_reset=False)  # no env: untouched
            self.assertEqual(store.hgetall(rc40._capital_key())["baseline_capital_inr"], "40000.00")


if __name__ == "__main__":
    unittest.main()
