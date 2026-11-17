import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from ai import advice, gem_engine, opinion
from ai.gem_engine import GemEngine
from ai.shadow import AiShadow
from cmv.config import CmvConfig
from core import narrator
from core.freshness import IST_TZ
from core.journal import DecisionJournal
from services.redis_client import MemorystoreRedisClient, _InMemoryRedisStore

SYM = "CRUDEOILM"
BAR_END = datetime(2026, 11, 18, 10, 15, tzinfo=IST_TZ)   # Wednesday, inside the 09:30-22:45 entry window
NOW = BAR_END + timedelta(seconds=9)


def signal(stance="LONG", conf=0.7, stop=5480.0, cmv="FLAT", atr=15.0, bar_end=BAR_END, **kw):
    e = {"event": "AI_OPINION", "status": "OK", "symbol": SYM, "bar_start": (bar_end - timedelta(minutes=15)).isoformat(),
         "bar_end": bar_end.isoformat(), "stance": stance, "confidence": conf, "trade_stop": stop, "engine_stance": cmv,
         "engine_action": "NONE" if cmv == "FLAT" else "HOLD", "engine_side": "" if cmv == "FLAT" else cmv, "atr": atr,
         "cmv_missing": "breakout above 5,498 without a daily trend", "reasons": ["held above the range"]}
    e.update(kw)
    return e


def make(ai_enabled=True):
    j = DecisionJournal()
    events = []
    j.add_listener(events.append)
    main = MemorystoreRedisClient(redis_client=_InMemoryRedisStore())
    main.initialize_paper_ledger(force_reset=True)
    owner = SimpleNamespace(journal=j, redis_client=main, cfg=CmvConfig(), ai=SimpleNamespace(enabled=ai_enabled),
                            _clock=lambda: NOW)
    g = GemEngine(owner, enabled=True)
    j.add_listener(g.on_journal)
    return g, j, events, main


def ev(events, name):
    return [e for e in events if e.get("event") == name]


class SeparateBookTests(unittest.TestCase):
    def test_gemini_book_has_its_own_keys_and_capital(self):
        g, _, _, main = make()
        self.assertEqual(main._capital_key(), "mcx:paper:capital_state")          # CMV's book is unchanged
        self.assertEqual(g.rc._capital_key(), "mcx:paper:gem:capital_state")
        self.assertIs(g.rc.client, main.client)                                   # same Redis connection
        self.assertEqual(g.rc.get_portfolio_summary()["baseline_capital_inr"], 40000.0)

    def test_gemini_trade_never_touches_the_cmv_book(self):
        g, j, events, main = make()
        before = main.get_portfolio_summary()
        j.record(signal())
        g.on_cycle(SYM, 5500.0, NOW)
        self.assertEqual(len(g.positions(SYM)), 1)
        self.assertEqual(main.list_open_positions(), [])
        g.on_cycle(SYM, 5470.0, NOW + timedelta(minutes=1))                      # stop hit: a loss in the Gemini book
        self.assertEqual(main.get_portfolio_summary()["realized_pnl_inr"], before["realized_pnl_inr"])
        self.assertEqual(main.list_closed_trades(), [])
        self.assertLess(g.rc.get_portfolio_summary()["realized_pnl_inr"], 0)


class EntryTests(unittest.TestCase):
    def test_enters_on_cmv_missed_with_geminis_exact_stop(self):
        g, j, events, _ = make()
        j.record(signal())
        g.on_cycle(SYM, 5500.0, NOW)
        (p,) = g.positions(SYM)
        self.assertEqual((p.side, float(p.stop_loss), p.lots), ("LONG", 5480.0, 1))
        self.assertEqual(p.strategy_tag, "gem|CMV_MISSED|LONG")
        (o,) = ev(events, "PAPER_OPENED")
        self.assertEqual(o["engine"], "GEM")
        (d,) = ev(events, "GEM_DECISION")
        self.assertEqual((d["action"], d["relation"], d["lag_s"]), ("ENTER", "CMV_MISSED", 9.0))
        kind, level, _, text = narrator.narrate_journal(o)[0]
        self.assertEqual(kind, "AI")                                              # Gemini feed, not the Engine feed
        self.assertIn("Gemini book OPENED LONG", text)
        self.assertIn("CMV_MISSED", text)

    def test_relation_labels(self):
        self.assertEqual(gem_engine.relation("LONG", "FLAT"), "CMV_MISSED")
        self.assertEqual(gem_engine.relation("LONG", "SHORT"), "AGAINST_CMV")
        self.assertEqual(gem_engine.relation("SHORT", "SHORT"), "SAME_AS_CMV")

    def test_signal_is_used_once(self):
        g, j, events, _ = make()
        j.record(signal())
        g.on_cycle(SYM, 5500.0, NOW)
        g.on_cycle(SYM, 5501.0, NOW + timedelta(seconds=5))
        self.assertEqual(len(ev(events, "GEM_DECISION")), 1)

    def check_skip(self, sig, ltp=5500.0, now=NOW, ai=True, want="SKIP"):
        g, j, events, _ = make(ai_enabled=ai)
        j.record(sig)
        g.on_cycle(SYM, ltp, now)
        self.assertEqual(g.positions(SYM), [])
        (d,) = ev(events, "GEM_DECISION")
        self.assertEqual(d["action"], want, d["reason"])
        return d["reason"]

    def test_code_checks_block_bad_entries(self):
        self.assertIn("confidence 0.50", self.check_skip(signal(conf=0.5)))
        self.assertIn("no usable trade_stop", self.check_skip(signal(stop=None, trade_stop_error="missing")))
        self.assertIn("3.33 ATR", self.check_skip(signal(stop=5450.0)))                    # 50 pts = 3.3 ATR: too wide
        self.assertIn("0.33 ATR", self.check_skip(signal(stop=5495.0)))                    # 5 pts: too tight
        self.assertIn("already beyond", self.check_skip(signal(stop=5480.0), ltp=5479.0))  # price moved through it
        self.assertIn("after the bar close", self.check_skip(signal(), now=BAR_END + timedelta(minutes=4)))
        late = BAR_END.replace(hour=22, minute=45) + timedelta(minutes=15)
        self.assertIn("entry window", self.check_skip(signal(bar_end=late), now=late + timedelta(seconds=9)))
        self.assertIn("AI_SHADOW_ENABLED", self.check_skip(signal(), ai=False))
        self.assertIn("ATR unavailable", self.check_skip(signal(atr=0)))

    def test_flat_answer_does_nothing(self):
        g, j, events, _ = make()
        j.record(signal(stance="FLAT", stop=None))
        g.on_cycle(SYM, 5500.0, NOW)
        self.assertEqual(g.positions(SYM), [])
        self.assertEqual(ev(events, "GEM_DECISION")[0]["action"], "NONE")
        self.assertEqual(narrator.narrate_journal(ev(events, "GEM_DECISION")[0]), [])


class ManagementTests(unittest.TestCase):
    def opened(self):
        g, j, events, main = make()
        j.record(signal())
        g.on_cycle(SYM, 5500.0, NOW)
        return g, j, events

    def test_stance_change_exits_and_reverses(self):
        g, j, events = self.opened()
        j.record(signal(stance="SHORT", stop=5525.0, cmv="LONG", bar_end=BAR_END + timedelta(minutes=15)))
        g.on_cycle(SYM, 5505.0, NOW + timedelta(minutes=15))
        (c,) = ev(events, "PAPER_CLOSED")
        self.assertEqual(c["exit_reason"], "GEMINI_STANCE")
        (p,) = g.positions(SYM)
        self.assertEqual((p.side, p.strategy_tag), ("SHORT", "gem|AGAINST_CMV|SHORT"))
        self.assertEqual(ev(events, "GEM_DECISION")[-1]["action"], "REVERSE")

    def test_flat_answer_closes_the_position(self):
        g, j, events = self.opened()
        j.record(signal(stance="FLAT", stop=None, bar_end=BAR_END + timedelta(minutes=15)))
        g.on_cycle(SYM, 5510.0, NOW + timedelta(minutes=15))
        self.assertEqual(g.positions(SYM), [])
        self.assertEqual(ev(events, "GEM_DECISION")[-1]["action"], "EXIT")
        self.assertIn("Gemini book CLOSED", narrator.narrate_journal(ev(events, "PAPER_CLOSED")[0])[0][3])

    def test_bar_check_can_only_tighten_the_stop(self):
        g, j, events = self.opened()
        j.record(signal(stop=5470.0, bar_end=BAR_END + timedelta(minutes=15)))        # wider: ignored
        g.on_cycle(SYM, 5510.0, NOW + timedelta(minutes=15))
        self.assertEqual(float(g.positions(SYM)[0].stop_loss), 5480.0)
        j.record(signal(stop=5495.0, bar_end=BAR_END + timedelta(minutes=30)))        # tighter: moved
        g.on_cycle(SYM, 5512.0, NOW + timedelta(minutes=30))
        self.assertEqual(float(g.positions(SYM)[0].stop_loss), 5495.0)

    def test_trade_watch_advice_is_executed_on_the_gemini_book_only(self):
        g, j, events = self.opened()
        tid = g.positions(SYM)[0].trade_id
        j.record({"event": "AI_TRADE_ADVICE", "book": "CMV", "status": "OK", "trade_id": tid, "action": "EXIT_NOW"})
        g.on_cycle(SYM, 5512.0, NOW + timedelta(minutes=5))
        self.assertEqual(len(g.positions(SYM)), 1)                                    # CMV advice is never executed
        j.record({"event": "AI_TRADE_ADVICE", "book": "GEM", "status": "OK", "trade_id": tid, "action": "TIGHTEN_STOP",
                  "new_stop": 5470.0})
        g.on_cycle(SYM, 5512.0, NOW + timedelta(minutes=6))
        self.assertEqual(float(g.positions(SYM)[0].stop_loss), 5480.0)              # widening ignored
        j.record({"event": "AI_TRADE_ADVICE", "book": "GEM", "status": "OK", "trade_id": tid, "action": "TIGHTEN_STOP",
                  "new_stop": 5505.0})
        g.on_cycle(SYM, 5512.0, NOW + timedelta(minutes=7))
        self.assertEqual(float(g.positions(SYM)[0].stop_loss), 5505.0)
        j.record({"event": "AI_TRADE_ADVICE", "book": "GEM", "status": "OK", "trade_id": tid, "action": "EXIT_NOW",
                  "reasons": ["move is done"]})
        g.on_cycle(SYM, 5515.0, NOW + timedelta(minutes=8))
        self.assertEqual(g.positions(SYM), [])
        self.assertEqual(ev(events, "PAPER_CLOSED")[0]["exit_reason"], "GEMINI_EXIT_NOW")

    def test_stop_and_flatten(self):
        g, j, events = self.opened()
        g.on_cycle(SYM, 5480.0, NOW + timedelta(minutes=2))
        self.assertEqual(ev(events, "PAPER_CLOSED")[0]["exit_reason"], "STOP_LOSS")
        g2, j2, events2 = self.opened()
        g2.on_cycle(SYM, 5505.0, BAR_END.replace(hour=23, minute=15))
        self.assertEqual(ev(events2, "PAPER_CLOSED")[0]["exit_reason"], "END_OF_DAY_FLATTEN")


class StatusTests(unittest.TestCase):
    def test_book_stats_group_partials_and_drawdown(self):
        s = gem_engine.book_stats([{"trade_id": "a", "realized_pnl_inr": 100}, {"trade_id": "a", "realized_pnl_inr": 50},
                                   {"trade_id": "b", "realized_pnl_inr": -200}, {"trade_id": "c", "realized_pnl_inr": 300}])
        self.assertEqual((s["trades"], s["wins"], s["net_inr"], s["profit_factor"], s["max_drawdown_inr"]),
                         (3, 2, 250.0, 2.25, -200.0))

    def test_status_splits_by_relation_and_says_too_early(self):
        g, j, events = ManagementTests().opened()
        g.on_cycle(SYM, 5520.0, NOW + timedelta(minutes=1))
        j.record(signal(stance="FLAT", stop=None, bar_end=BAR_END + timedelta(minutes=15)))
        g.on_cycle(SYM, 5520.0, NOW + timedelta(minutes=15))
        st = g.status(cmv_closed=[])
        self.assertEqual(st["by_relation"]["CMV_MISSED"]["trades"], 1)
        self.assertGreater(st["by_relation"]["CMV_MISSED"]["net_inr"], 0)
        self.assertEqual(st["by_relation"]["AGAINST_CMV"]["trades"], 0)
        self.assertTrue(st["verdict"].startswith("TOO EARLY: 1 of 30"))
        self.assertEqual(st["cmv_same_period"]["trades"], 0)

    def test_disabled_is_inert(self):
        owner = SimpleNamespace(redis_client=None, ai=SimpleNamespace(enabled=True))
        g = GemEngine(owner, enabled=False)
        self.assertEqual(g.on_cycle(SYM, 1.0, NOW), {})
        self.assertIsNone(g.position_facts(SYM))
        self.assertFalse(g.status()["enabled"])


class GeminiAnswerTests(unittest.TestCase):
    def facts(self):
        return {"last_price": 5500.0, "engine": {"decision": "NONE", "side": None, "atr_15m": 15.0}}

    def ans(self, **kw):
        d = {"verdict": "REJECT", "stance": "LONG", "confidence": 0.7, "stop_view": "NA", "target_view": "NA",
             "next_hour": {"direction": "UP", "expected_high": 5530, "expected_low": 5490}, "reasons": []}
        d.update(kw)
        return json.dumps(d)

    def test_trade_stop_is_checked_for_geminis_own_stance(self):
        o = opinion.parse(self.ans(trade_stop=5480, cmv_missing="no breakout yet but a clean higher low"), self.facts())
        self.assertEqual((o["trade_stop"], o["trade_stop_error"]), (5480.0, None))
        self.assertIn("higher low", o["cmv_missing"])
        self.assertIsNone(opinion.parse(self.ans(trade_stop=5510), self.facts())["trade_stop"])  # wrong side for LONG
        self.assertIn("no trade_stop", opinion.parse(self.ans(), self.facts())["trade_stop_error"])
        self.assertIsNone(opinion.parse(self.ans(stance="FLAT"), self.facts())["trade_stop_error"])

    def test_bar_check_sends_the_gemini_position(self):
        f = opinion.build_facts(rec={"symbol": SYM}, bars=[], days=[], gem_position={"side": "LONG", "stop": 5480.0})
        self.assertEqual(f["gemini_position"]["side"], "LONG")
        self.assertIn("trade_stop", opinion.SCHEMA["properties"])

    def test_trade_watch_on_the_gemini_book_uses_its_own_prompt(self):
        class Pool:
            def submit(self, fn, *a):
                fn(*a)

        calls = []
        client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **k: (calls.append(k), SimpleNamespace(
            text=json.dumps({"action": "TIGHTEN_STOP", "new_stop": 5505, "confidence": 0.6,
                             "next_30min": {"direction": "UP", "expected_high": 5530, "expected_low": 5505},
                             "reasons": []}), usage_metadata=None))[1]))
        clock = [NOW]
        j = []
        s = AiShadow(journal=SimpleNamespace(record=j.append), client=client, enabled=True, executor=Pool(),
                     clock=lambda: clock[0])
        pos = {"trade_id": "g1", "side": "LONG", "entry": 5500.0, "stop": 5480.0, "best": 5500.0, "lots": 1, "atr": 15.0,
               "opened_at": "x", "targets": []}
        s.on_price(SYM, 5500.0, [pos], book="GEM")
        clock[0] += timedelta(minutes=4)
        s.on_price(SYM, 5512.0, [pos], book="GEM")
        (a,) = [e for e in j if e.get("event") == "AI_TRADE_ADVICE"]
        self.assertEqual((a["book"], a["action"], a["new_stop"]), ("GEM", "TIGHTEN_STOP", 5505.0))
        cfg = calls[0]["config"]
        system = cfg["system_instruction"] if isinstance(cfg, dict) else cfg.system_instruction
        self.assertEqual(system, advice.SYSTEM_GEM)
        self.assertIn('"stop":5480.0', calls[0]["contents"])
        self.assertEqual(s.stops.trades if hasattr(s.stops, "trades") else {}, {})          # not compared with CMV
        self.assertIn("Gemini book", narrator.narrate_journal({**a, "journal_ts": "2026-11-18T10:19:00"})[0][3])


class RunnerIntegrationTests(unittest.TestCase):
    """Through the real engine loop: CMV decides the bar, Gemini answers, the Gemini book trades on the next cycle."""

    def test_bar_check_answer_becomes_a_gemini_book_trade(self):
        import asyncio
        import os
        from unittest import mock

        from tests.test_live_only import AT_BAR, StubFeed, runner

        answer = json.dumps({"verdict": "REJECT", "stance": "LONG", "confidence": 0.72, "stop_view": "NA",
                             "target_view": "NA", "next_hour": {"direction": "UP", "expected_high": 8030,
                                                                "expected_low": 7990},
                             "trade_stop": 7985, "cmv_missing": "range is tight and building higher lows",
                             "reasons": []})

        class Pool:
            def submit(self, fn, *a):
                fn(*a)

        client = SimpleNamespace(models=SimpleNamespace(
            generate_content=lambda **k: SimpleNamespace(text=answer, usage_metadata=None)))
        with mock.patch.dict(os.environ, {"GEM_ENGINE_ENABLED": "true"}):
            r = runner(StubFeed(AT_BAR))
        r.ai = AiShadow(journal=r.journal, client=client, enabled=True, executor=Pool(), clock=lambda: AT_BAR)
        r.journal.add_listener(r.ai.on_journal)
        seen = []
        r.journal.add_listener(seen.append)
        asyncio.run(r.evaluate_symbol(SYM))                     # CMV decides the bar; Gemini answers (inline)
        (op,) = [e for e in seen if e.get("event") == "AI_OPINION"]
        self.assertEqual((op["status"], op["trade_stop"]), ("OK", 7985.0), op.get("error"))
        rep = asyncio.run(r.evaluate_symbol(SYM))               # next 5 s cycle: the Gemini book reads it and trades
        self.assertEqual(rep["gem"]["action"], "ENTER", rep["gem"].get("reason"))
        (p,) = r.gem.positions(SYM)
        self.assertEqual((p.side, float(p.stop_loss)), ("LONG", 7985.0))
        self.assertEqual(r._cmv_positions(SYM), [])              # CMV's book has no trade
        self.assertEqual(r.redis_client.list_open_positions(), [])

    def test_gemini_book_error_never_stops_cmv(self):
        import asyncio
        import os
        from unittest import mock

        from tests.test_live_only import AT_BAR, StubFeed, runner

        with mock.patch.dict(os.environ, {"GEM_ENGINE_ENABLED": "true"}):
            r = runner(StubFeed(AT_BAR))
        with mock.patch.object(r.gem, "on_cycle", side_effect=RuntimeError("boom")):
            rep = asyncio.run(r.evaluate_symbol(SYM))
        self.assertEqual(rep["status"], "OK")
        self.assertIn("boom", rep["gem"]["error"])


if __name__ == "__main__":
    unittest.main()
