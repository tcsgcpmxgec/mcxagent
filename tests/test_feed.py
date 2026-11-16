import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import engine_runner
from core import narrator
from core.feed import LiveFeed, MAX_ITEMS
from core.freshness import IST_TZ
from core.journal import DecisionJournal
from services.redis_client import MemorystoreRedisClient
from tests.test_live_only import AT_BAR, StubFeed, runner


def clock_at(h, m=0):
    t = [datetime(2026, 11, 16, h, m, tzinfo=IST_TZ)]
    return t, lambda: t[0]


class NarratorTests(unittest.TestCase):
    def test_trade_lifecycle_lines(self):
        opened = narrator.narrate_journal({"event": "PAPER_OPENED", "symbol": "CRUDEOILM", "side": "LONG", "lots": 2, "entry": 8401,
                                           "stop": 8390, "target": 8430, "slippage_points": 1.0, "event_mode": "NORMAL"})[0]
        self.assertEqual(opened[0], "TRADE")
        self.assertIn("OPENED LONG CRUDEOILM x2 at 8,401.00", opened[3])
        closed = narrator.narrate_journal({"event": "PAPER_CLOSED", "symbol": "CRUDEOILM", "side": "LONG", "exit_reason": "STOP_LOSS",
                                           "exit_price": 8388, "realized_pnl_inr": -172.6, "realized_r_multiple": -1.3, "costs_inr": 62.6})[0]
        self.assertEqual(closed[1], "bad")
        self.assertIn("-₹172.60 net", closed[3])
        moved = narrator.narrate_journal({"event": "TRADE_MANAGED", "symbol": "CRUDEOILM", "action": "MOVE_STOP", "old_stop": 8390,
                                          "new_stop": 8402, "reason": "+1.00R reached; stop to breakeven"})[0]
        self.assertIn("8,390 -> 8,402".replace(",", ""), moved[3].replace(",", ""))

    def test_engine_decisions_are_narrated_with_trend_curve_and_size(self):
        e = {"event": "CMV_DECISION", "symbol": "CRUDEOILM", "action": "BLOCK", "side": "LONG",
             "reason": "trend UP but curve LOOSE: trend and curve disagree, staying flat", "trend": "UP", "curve": "LOOSE",
             "spread_method": "carrymom", "curve_value": -0.8, "spread": 42.0, "atr": 25.0, "lots": 0}
        kind, level, sym, text = narrator.narrate_journal(e)[0]
        self.assertEqual((kind, level), ("AGENT", "warn"))
        self.assertIn("BLOCK LONG: curve LOOSE is against a LONG", text)
        wait = narrator.narrate_journal({**e, "action": "NONE", "bar_start": "2026-11-17T10:00:00+05:30",
                                         "looking_for": "Looking for: BUY on a 15m close above 8245 at 10:30"})[0]
        self.assertEqual(wait[3], "10:00 bar: Looking for: BUY on a 15m close above 8245 at 10:30")
        enter = narrator.narrate_journal({**e, "action": "ENTER", "lots": 2, "ltp": 8240.0, "breakout": True})[0][3]
        self.assertTrue(enter.startswith("ENTER LONG x2 at ~8,240 | trend UP + breakout, curve LOOSE"), enter)

    def test_roll_is_narrated(self):
        t = narrator.narrate_journal({"event": "CURVE_ROLL", "symbol": "CRUDEOILM", "m1": "CRUDEOILM27JANFUT",
                                      "m1_expiry": "2027-01-19", "m2": "CRUDEOILM27FEBFUT"})[0][3]
        self.assertIn("Rolled to CRUDEOILM27JANFUT", t)

    def test_market_observations(self):
        base = {"symbol": "CRUDEOILM", "ltp": 8400.0, "atr": 10.0, "trend": "UP", "curve": "TIGHT", "live_spread": 50.0}
        self.assertIn("Watching CRUDEOILM", narrator.observe(None, base)[0][2])
        text = " | ".join(t for *_, t in narrator.observe(base, {**base, "ltp": 8425.0, "curve": "LOOSENING"}))
        self.assertIn("moved +25 pts (2.5 ATR)", text)
        self.assertIn("curve: TIGHT -> LOOSENING", text)
        self.assertIn("display only", narrator.observe(base, {**base, "news_flag": "Tanker sinks"})[0][2])
        trig = {**base, "buy_trigger": 8410.0, "next_check": "10:30"}
        crossed = " | ".join(t for *_, t in narrator.observe(trig, {**trig, "ltp": 8412.0}))
        self.assertIn("above the BUY trigger 8,410".replace(",", ""), crossed.replace(",", ""))
        self.assertIn("10:30 15m close", crossed)
        self.assertEqual(narrator.observe(base, dict(base)), [])  # nothing changed, nothing said


class FeedTests(unittest.TestCase):
    def test_dedupes_consecutive_identical_lines_but_not_after_a_change(self):
        f = LiveFeed()
        self.assertTrue(f.add("AGENT", "No setup", symbol="A"))
        self.assertFalse(f.add("AGENT", "No setup", symbol="A"))
        self.assertTrue(f.add("AGENT", "Signal LONG", symbol="A"))
        self.assertTrue(f.add("AGENT", "No setup", symbol="A"))
        self.assertTrue(f.add("AGENT", "No setup", symbol="B"))  # other contract is independent

    def test_newest_first_since_and_ring_limit(self):
        f = LiveFeed()
        for i in range(MAX_ITEMS + 25):
            f.add("MARKET", f"line {i}", symbol="A")
        r = f.recent(limit=5)
        self.assertEqual([i["text"] for i in r["items"]][:2], [f"line {MAX_ITEMS + 24}", f"line {MAX_ITEMS + 23}"])
        self.assertEqual(f.recent(since_id=r["last_id"] - 2)["items"][-1]["id"], r["last_id"] - 1)
        self.assertLessEqual(len(f.recent(limit=1000)["items"]), MAX_ITEMS)

    def test_heartbeat_only_after_quiet_period(self):
        t, clock = clock_at(10)
        f = LiveFeed(clock=clock)
        view = {"atr": 10.0, "trend": "UP", "curve": "TIGHT"}
        f.observe("CRUDEOIL", ltp=8400.0, view=view)
        n = len(f.recent()["items"])
        t[0] += timedelta(minutes=5)
        f.observe("CRUDEOIL", ltp=8401.0, view=view)
        self.assertEqual(len(f.recent()["items"]), n)
        t[0] += timedelta(minutes=12)
        f.observe("CRUDEOIL", ltp=8402.0, view=view, why="No setup: trend is neutral")
        self.assertIn("Still watching", f.recent(limit=1)["items"][0]["text"])

    def test_journal_listener_runs_even_without_a_bucket_and_cannot_break_recording(self):
        j = DecisionJournal()  # no writer: disabled
        f = LiveFeed()
        j.add_listener(f.on_journal)
        j.add_listener(lambda e: 1 / 0)
        j.record({"event": "CYCLE_BLOCKED", "symbol": "CRUDEOIL", "status": "STALE", "reason": "old bar"})
        self.assertIn("old bar", f.recent()["items"][0]["text"])


class RunnerFeedTests(unittest.TestCase):
    def test_a_cycle_fills_the_feed(self):
        r = runner(StubFeed(AT_BAR))
        asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        kinds = {i["kind"] for i in r.feed.recent()["items"]}
        self.assertTrue({"MARKET", "SYSTEM"} <= kinds, kinds)


if __name__ == "__main__":
    unittest.main()
