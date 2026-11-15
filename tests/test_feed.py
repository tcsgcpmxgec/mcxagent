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
from tests.test_live_only import MON_10_IST, StubCouncil, StubFeed, StubQuant, candle_rows, tick_at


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

    def test_signal_shows_each_agents_vote_and_the_paper_outcome(self):
        lines = narrator.narrate_journal({
            "event": "CYCLE_EVALUATED", "symbol": "CRUDEOIL", "paper_note": "opened",
            "quant": {"signal": "LONG", "stop_loss": 8390, "target_price": 8430, "reward_to_risk_ratio": 2.0},
            "council": {"decision": "REJECT", "votes_for_approve": 3},
            "agents": {"quant_audit": {"vote": "APPROVE"}, "risk_audit": {"vote": "APPROVE"},
                       "macro_audit": {"vote": "REJECT", "rationale": "high-impact headline"}, "execution_audit": {"vote": "APPROVE"}},
        })
        text = " ".join(t for *_, t in lines)
        self.assertIn("Signal LONG", text)
        self.assertIn("Macro NO (high-impact headline)", text)
        self.assertIn("Paper trade: opened", text)

    def test_no_signal_line_gives_the_reason(self):
        t = narrator.narrate_journal({"event": "CYCLE_EVALUATED", "symbol": "CRUDEOIL", "quant": {"plan_rejection": "no room: R1 gives 0.8R"}})[0][3]
        self.assertIn("no room", t)

    def test_market_observations(self):
        base = {"symbol": "CRUDEOIL", "ltp": 8400.0, "atr": 10.0, "trend": "LONG", "regime": "TRENDING", "volatility": "NORMAL",
                "support": 8380.0, "support_kind": "CPR_BC", "resistance": 8420.0, "resistance_kind": "R1", "event_mode": "NORMAL"}
        self.assertIn("Watching CRUDEOIL", narrator.observe(None, base)[0][2])
        up = {**base, "ltp": 8425.0}
        text = " | ".join(t for *_, t in narrator.observe(base, up))
        self.assertIn("broke above R1 8,420".replace(",", ""), text.replace(",", ""))
        self.assertIn("moved +25 pts (2.5 ATR)", text)
        self.assertIn("EIA window", narrator.observe(base, {**base, "event_mode": "EVENT_DEAD_ZONE"})[0][2])
        flagged = narrator.observe(base, {**base, "news_flag": "Tanker sinks in Hormuz"})
        self.assertIn("News flag", flagged[0][2])
        self.assertIn("cleared", narrator.observe({**base, "news_flag": "x"}, base)[0][2])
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
        view = {"atr_14": 10.0, "trend_bias": "LONG", "regime": "TRENDING", "volatility_state": "NORMAL"}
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
        feed = StubFeed(tick_at((MON_10_IST - timedelta(seconds=5)).isoformat()), candle_rows((MON_10_IST - timedelta(minutes=2)).isoformat()))
        r = engine_runner.LiveEngineRunner(data_feed=feed, redis_client=MemorystoreRedisClient(), council_orchestrator=StubCouncil(),
                                           dispatch_alerts=False, clock=lambda: MON_10_IST.astimezone(timezone.utc))
        with mock.patch.object(engine_runner, "QuantEngine", StubQuant):
            asyncio.run(r.evaluate_symbol("CRUDEOIL"))
        kinds = {i["kind"] for i in r.feed.recent()["items"]}
        self.assertTrue({"MARKET", "AGENT"} <= kinds, kinds)


if __name__ == "__main__":
    unittest.main()
