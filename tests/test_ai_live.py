import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from ai import advice, opinion
from ai.shadow import AiShadow
from ai.tracker import Predictions, StopAdvice
from core import narrator
from core.freshness import IST_TZ
from research import ai_score

T0 = datetime(2026, 11, 18, 10, 0, tzinfo=IST_TZ)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def add(self, **kw):
        self.now += timedelta(**kw)


class ListJournal:
    def __init__(self):
        self.entries = []

    def record(self, e):
        self.entries.append(e)

    def events(self, ev):
        return [e for e in self.entries if e.get("event") == ev]


class InlinePool:
    def submit(self, fn, *a):
        fn(*a)


class ScriptedClient:
    """Returns the next scripted answer on each call."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []
        self.models = SimpleNamespace(generate_content=self._gen)

    def _gen(self, *, model, contents, config):
        self.calls.append(contents)
        return SimpleNamespace(text=self.answers.pop(0), usage_metadata=None)


class PredictionTrackerTests(unittest.TestCase):
    def test_direction_and_range_scored_at_the_horizon(self):
        p = Predictions()
        p.add(symbol="S", source="bar", made_at=T0, minutes=60, price=5500, atr=20,
              pred={"direction": "UP", "expected_high": 5530, "expected_low": 5490})
        self.assertEqual(p.on_price("S", 5520, T0 + timedelta(minutes=30)), [])
        self.assertEqual(p.on_price("X", 1, T0 + timedelta(minutes=61)), [])  # other symbol
        (c,) = p.on_price("S", 5512, T0 + timedelta(minutes=61))
        self.assertEqual((c["actual_direction"], c["direction_right"], c["inside_range"], c["move_atr"]), ("UP", True, True, 0.6))
        self.assertEqual(p.pending, [])

    def test_sideways_and_outside_range(self):
        p = Predictions()
        p.add(symbol="S", source="bar", made_at=T0, minutes=60, price=5500, atr=20,
              pred={"direction": "DOWN", "expected_high": 5510, "expected_low": 5470})
        p.on_price("S", 5540, T0 + timedelta(minutes=10))
        (c,) = p.on_price("S", 5503, T0 + timedelta(minutes=60))
        self.assertEqual((c["actual_direction"], c["direction_right"], c["inside_range"]), ("SIDEWAYS", False, False))

    def test_head_to_head_with_cmv_rules(self):
        p = Predictions()
        p.add(symbol="S", source="bar", made_at=T0, minutes=60, price=5500, atr=20, cmv_stance="LONG",
              pred={"direction": "DOWN", "expected_high": 5510, "expected_low": 5470})
        (c,) = p.on_price("S", 5480, T0 + timedelta(minutes=60))
        self.assertEqual(c["cmv"], {"stance": "LONG", "call": "UP", "right": False, "agreed_with_gemini": False})
        self.assertTrue(c["direction_right"])
        self.assertIn("CMV rules held LONG: wrong", narrator.narrate_journal(c)[0][3])
        r = ai_score.score([{**c, "event": "AI_PREDICTION_CHECK"}], horizons=(4,))
        self.assertEqual((r["head_to_head"]["gemini_right_when_disagree"], r["head_to_head"]["cmv_right_when_disagree"]), (1, 0))

    def test_flat_cmv_is_no_call(self):
        p = Predictions()
        p.add(symbol="S", source="bar", made_at=T0, minutes=60, price=5500, atr=20, cmv_stance="FLAT",
              pred={"direction": "UP", "expected_high": 5530, "expected_low": 5490})
        (c,) = p.on_price("S", 5520, T0 + timedelta(minutes=60))
        self.assertIsNone(c["cmv"]["right"])

    def test_late_price_expires(self):
        p = Predictions()
        p.add(symbol="S", source="bar", made_at=T0, minutes=60, price=5500, atr=20,
              pred={"direction": "UP", "expected_high": 5530, "expected_low": 5490})
        (c,) = p.on_price("S", 5600, T0 + timedelta(hours=10))
        self.assertEqual(c["status"], "EXPIRED")

    def test_no_prediction_no_tracking(self):
        self.assertFalse(Predictions().add(symbol="S", source="bar", made_at=T0, minutes=60, price=1, atr=1, pred=None))


class StopAdviceTests(unittest.TestCase):
    def test_tightened_stop_touched_first_wins(self):
        s = StopAdvice()
        s.open(trade_id="t", symbol="S", side="LONG", entry=5500)
        s.add("t", kind="TIGHTEN", at=T0, price=5540, level=5525)
        s.add("t", kind="EXIT_NOW", at=T0 + timedelta(minutes=20), price=5515)
        s.on_price("S", 5524, T0 + timedelta(minutes=5))      # touches 5525 before the exit advice
        r = s.close("t", 5490)                                 # CMV stopped out at 5490
        self.assertEqual((r["result"], r["advice"], r["gemini_points"], r["cmv_points"], r["points_diff"]),
                         ("BETTER", "TIGHTEN", 25.0, -10.0, 35.0))

    def test_exit_now_worse_than_cmv(self):
        s = StopAdvice()
        s.open(trade_id="t", symbol="S", side="SHORT", entry=5500)
        s.add("t", kind="EXIT_NOW", at=T0, price=5495)
        r = s.close("t", 5450)
        self.assertEqual((r["result"], r["points_diff"]), ("WORSE", -45.0))

    def test_never_triggered(self):
        s = StopAdvice()
        s.open(trade_id="t", symbol="S", side="LONG", entry=5500)
        s.add("t", kind="TIGHTEN", at=T0, price=5540, level=5520)
        s.on_price("S", 5530, T0 + timedelta(minutes=1))
        self.assertEqual(s.close("t", 5560)["result"], "NOT_TRIGGERED")
        self.assertIsNone(s.close("unknown", 1))


class RetryTests(unittest.TestCase):
    def test_transient_errors_retry_then_succeed_or_raise(self):
        calls, waits = [], []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return "ok"
        self.assertEqual(opinion.with_retry(flaky, sleep=waits.append), "ok")
        self.assertEqual(waits, [3.0, 8.0])

        def always():
            raise RuntimeError("503 UNAVAILABLE")
        with self.assertRaises(RuntimeError):
            opinion.with_retry(always, sleep=lambda s: None)

        def bad_request():
            calls.append(1)
            raise ValueError("400 INVALID_ARGUMENT")
        calls.clear()
        with self.assertRaises(ValueError):
            opinion.with_retry(bad_request, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)


class ValidationTests(unittest.TestCase):
    def test_prediction_checks(self):
        ok, _ = opinion.check_prediction({"direction": "up", "expected_high": 5530, "expected_low": 5490}, 5500, 20)
        self.assertEqual(ok["direction"], "UP")
        for bad in ({"direction": "UP", "expected_high": 5490, "expected_low": 5530},
                    {"direction": "UP", "expected_high": 5600, "expected_low": 5505},     # price not inside
                    {"direction": "UP", "expected_high": 5700, "expected_low": 5400},     # > 6 ATR wide
                    {"direction": "MOON", "expected_high": 5530, "expected_low": 5490}, None):
            self.assertIsNone(opinion.check_prediction(bad, 5500, 20)[0], bad)

    def test_stop_checks(self):
        self.assertEqual(opinion.check_stop(5480, "LONG", 5500, 20)[0], 5480.0)
        self.assertIsNone(opinion.check_stop(5510, "LONG", 5500, 20)[0])
        self.assertIsNone(opinion.check_stop(5380, "LONG", 5500, 20)[0])   # 6 ATR away
        self.assertIsNone(opinion.check_stop(5480, "FLAT", 5500, 20)[0])

    def test_advice_tighten_must_be_between_stop_and_price(self):
        f = advice.build_facts(symbol="S", now="t", price=5540, position={"side": "LONG", "entry": 5500, "stop": 5480, "atr": 20},
                               trigger="x", recent_prices=[], bars=[], last_decision=None)
        pred = {"direction": "UP", "expected_high": 5560, "expected_low": 5530}
        ok = advice.parse(json.dumps({"action": "TIGHTEN_STOP", "new_stop": 5520, "confidence": 0.6, "next_30min": pred, "reasons": []}), f)
        self.assertEqual((ok["action"], ok["new_stop"]), ("TIGHTEN_STOP", 5520.0))
        bad = advice.parse(json.dumps({"action": "TIGHTEN_STOP", "new_stop": 5545, "confidence": 0.6, "next_30min": pred, "reasons": []}), f)
        self.assertEqual(bad["action"], "HOLD")
        self.assertTrue(bad["flags"])
        with self.assertRaises(ValueError):
            advice.parse(json.dumps({"action": "BUY_MORE", "confidence": 1, "next_30min": pred}), f)


def bar_answer(**kw):
    d = {"verdict": "CONFIRM", "stance": "LONG", "confidence": 0.7, "stop_view": "OK", "target_view": "OK", "reasons": [],
         "next_hour": {"direction": "UP", "expected_high": 5530, "expected_low": 5490}}
    d.update(kw)
    return json.dumps(d)


def watch_answer(action="TIGHTEN_STOP", new_stop=5505.0):
    return json.dumps({"action": action, "new_stop": new_stop, "confidence": 0.6, "reasons": ["momentum fading"],
                       "next_30min": {"direction": "SIDEWAYS", "expected_high": 5540, "expected_low": 5505}})


POS = {"trade_id": "t1", "side": "LONG", "entry": 5500.0, "stop": 5460.0, "best": 5500.0, "lots": 1, "atr": 20.0,
       "targets": [5520.0], "opened_at": "x"}


class LiveFlowTests(unittest.TestCase):
    def make(self, *answers):
        clock, j = Clock(), ListJournal()
        s = AiShadow(journal=j, client=ScriptedClient(*answers), enabled=True, executor=InlinePool(), clock=clock)
        return s, j, clock

    def test_bar_prediction_is_tracked_and_checked_live(self):
        s, j, clock = self.make(bar_answer())
        rec = {"symbol": "S", "bar_start": "b", "bar_end": "e", "action": "NONE", "side": "", "ltp": 5500.0, "atr": 20.0}
        s.submit(rec=rec, bars=[], days=[])
        self.assertTrue(j.events("AI_OPINION")[0]["prediction_tracked"])
        clock.add(minutes=30)
        s.on_price("S", 5515, [])
        clock.add(minutes=31)
        s.on_price("S", 5512, [])
        (c,) = j.events("AI_PREDICTION_CHECK")
        self.assertTrue(c["direction_right"])
        self.assertEqual(s.status()["today"]["predictions"]["bar"]["direction_right"], 1)
        self.assertEqual(s.status()["today"]["head_to_head"], {})  # CMV was FLAT: no head-to-head bar
        self.assertIn("direction right", narrator.narrate_journal(c)[0][3])

    def test_trade_watch_triggers_on_move_and_respects_min_interval(self):
        s, j, clock = self.make(watch_answer())
        s.on_price("S", 5500, [POS])                       # starts watching, no ask yet
        clock.add(minutes=1)
        s.on_price("S", 5512, [POS])                       # moved 0.6 ATR but < 180 s since watch start
        self.assertEqual(j.events("AI_TRADE_ADVICE"), [])
        clock.add(minutes=3)
        s.on_price("S", 5512, [POS])                       # now asks
        (a,) = j.events("AI_TRADE_ADVICE")
        self.assertEqual((a["status"], a["action"], a["new_stop"]), ("OK", "TIGHTEN_STOP", 5505.0))
        self.assertIn("moved +0.60 ATR", a["trigger"])
        self.assertIn("TIGHTEN stop 5,460.0 -> 5,505.0", narrator.narrate_journal({**a, "journal_ts": "2026-11-18T10:04:00"})[0][3])
        clock.add(minutes=4)
        s.on_price("S", 5514, [POS])                       # small move: no new ask
        self.assertEqual(len(j.events("AI_TRADE_ADVICE")), 1)

    def test_near_stop_asks_once_per_stop_level(self):
        s, j, clock = self.make(watch_answer("HOLD", None))
        pos = {**POS, "stop": 5495.0}
        s.on_price("S", 5500, [pos])
        clock.add(minutes=4)
        s.on_price("S", 5499, [pos])                       # within 0.3 ATR (6 pts) of 5495
        clock.add(minutes=4)
        s.on_price("S", 5498, [pos])
        (a,) = j.events("AI_TRADE_ADVICE")
        self.assertIn("of the stop", a["trigger"])

    def test_closed_trade_scores_the_stop_advice(self):
        s, j, clock = self.make(watch_answer(new_stop=5515.0))
        s.on_journal({"event": "PAPER_OPENED", "engine": "CMV", "symbol": "S", "bar_ts": "b", "trade_id": "t1"})
        s.on_price("S", 5500, [POS])
        clock.add(minutes=4)
        s.on_price("S", 5512, [POS])                       # advice: tighten to 5515, above the live price 5512
        a = j.events("AI_TRADE_ADVICE")[0]
        self.assertEqual(a["action"], "HOLD")              # invalid stop: recorded as HOLD with a flag
        s2, j2, clock2 = self.make(watch_answer())
        s2.on_journal({"event": "PAPER_OPENED", "engine": "CMV", "symbol": "S", "bar_ts": "b", "trade_id": "t1"})
        s2.on_price("S", 5500, [POS])
        clock2.add(minutes=4)
        s2.on_price("S", 5512, [POS])                      # tighten to 5505
        clock2.add(minutes=5)
        s2.on_price("S", 5504, [POS])                      # touches 5505
        s2.on_journal({"event": "PAPER_CLOSED", "trade_id": "t1", "exit_price": 5460.0, "realized_pnl_inr": -400.0})
        (c,) = j2.events("AI_TRADE_CHECK")
        self.assertEqual((c["stop_advice"]["result"], c["stop_advice"]["points_diff"]), ("BETTER", 45.0))
        self.assertEqual(s2.status()["today"]["advice"]["BETTER"], 1)
        self.assertIn("BETTER by 45.0 pts", narrator.narrate_journal(c)[0][3])

    def test_bar_suggested_stop_while_holding_becomes_advice(self):
        s, j, clock = self.make(bar_answer(suggested_stop=5490))
        s.on_price("S", 5500, [POS])
        rec = {"symbol": "S", "bar_start": "b", "bar_end": "e", "action": "HOLD", "side": "LONG", "ltp": 5505.0, "atr": 20.0}
        s.submit(rec=rec, bars=[], days=[])
        self.assertTrue(j.events("AI_OPINION")[0]["advice_tracked"])

    def test_disabled_is_inert(self):
        clock, j = Clock(), ListJournal()
        s = AiShadow(journal=j, client=ScriptedClient(), enabled=False, executor=InlinePool(), clock=clock)
        s.on_price("S", 5500, [POS])
        self.assertEqual((j.entries, s.status()["watching"]), ([], []))


if __name__ == "__main__":
    unittest.main()
