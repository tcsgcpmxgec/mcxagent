import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from ai import opinion
from ai.shadow import AiShadow
from cmv.bars import Bar
from core import narrator
from core.freshness import IST_TZ
from research import ai_score

T0 = datetime(2026, 11, 17, 9, 0, tzinfo=IST_TZ)


def bars(closes, minutes=15):
    return [Bar(T0 + timedelta(minutes=minutes * i), c, c + 5, c - 5, c, minutes) for i, c in enumerate(closes)]


def rec(action="ENTER", side="LONG", bar_start=None):
    return {"event": "CMV_DECISION", "symbol": "CRUDEOILM", "bar_start": bar_start or T0.isoformat(),
            "bar_end": (T0 + timedelta(minutes=15)).isoformat(), "action": action, "side": side, "reason": "test",
            "ltp": 5512.0, "trend": "UP", "breakout": True, "strength": 0.4, "daily": "UP", "atr": 18.5,
            "spread": -12.0, "curve": "BULL", "curve_value": 0.8, "curve_change": 0.1}


def ans(verdict="CONFIRM", stance="LONG", **kw):
    d = {"verdict": verdict, "stance": stance, "confidence": 0.5, "stop_view": "OK", "target_view": "NA", "reasons": []}
    d.update(kw)
    return json.dumps(d)


class ListJournal:
    def __init__(self):
        self.entries = []

    def record(self, e):
        self.entries.append(e)


class InlinePool:
    """Runs the submitted job at once so tests are deterministic."""

    def submit(self, fn, *a):
        fn(*a)


class FakeClient:
    def __init__(self, text=None, exc=None):
        self.calls = []
        self.models = SimpleNamespace(generate_content=self._gen)
        self._text, self._exc = text, exc

    def _gen(self, *, model, contents, config):
        self.calls.append((model, contents, config))
        if self._exc:
            raise self._exc
        return SimpleNamespace(text=self._text, usage_metadata=None)


class OpinionTests(unittest.TestCase):
    def facts(self, action="ENTER", side="LONG"):
        return opinion.build_facts(rec=rec(action, side), bars=bars([5500 + i for i in range(30)]), days=bars([5400, 5450], 1440))

    def test_facts_keep_only_recent_bars(self):
        f = self.facts()
        self.assertEqual(len(f["bars_15m_oldest_first"]), opinion.BARS_SENT)
        self.assertEqual(f["engine"]["decision"], "ENTER")

    def test_engine_stance(self):
        self.assertEqual(opinion.engine_stance("ENTER", "SHORT"), "SHORT")
        self.assertEqual(opinion.engine_stance("HOLD", "LONG"), "LONG")
        for a in ("EXIT", "NONE", "BLOCK", "SKIP"):
            self.assertEqual(opinion.engine_stance(a, "LONG"), "FLAT")

    def test_agreement_and_veto_are_derived_in_code(self):
        f = self.facts()
        o = opinion.parse(ans("REJECT", "FLAT", confidence=1.7, reasons=["mixed"]), f)
        self.assertFalse(o["agrees"])
        self.assertTrue(o["would_veto"])
        self.assertEqual(o["confidence"], 1.0)
        o = opinion.parse(ans("CONFIRM", "LONG", confidence=0.6), f)
        self.assertTrue(o["agrees"])
        self.assertFalse(o["would_veto"])

    def test_no_veto_when_engine_did_not_enter(self):
        o = opinion.parse(ans("REJECT", "SHORT"), self.facts("NONE", ""))
        self.assertFalse(o["would_veto"])
        self.assertFalse(o["agrees"])

    def test_malformed_answers_raise(self):
        f = self.facts()
        for raw in ("not json", "[]", ans(stance="BUY"), ans(confidence="high"), ans(verdict="MAYBE")):
            with self.assertRaises(ValueError):
                opinion.parse(raw, f)

    def test_unsupported_numbers_flags_invented_prices_only(self):
        f = self.facts()
        o = opinion.parse(ans(reasons=["price 5512 above the 20-bar range, ATR 18.5", "resistance at 5,650"]), f)
        self.assertEqual(o["unsupported_numbers"], [5650.0])


class ShadowTests(unittest.TestCase):
    def shadow(self, client, enabled=True):
        j = ListJournal()
        return AiShadow(journal=j, client=client, enabled=enabled, model="test-model", executor=InlinePool()), j

    def test_disabled_does_nothing(self):
        c = FakeClient(text="{}")
        s, j = self.shadow(c, enabled=False)
        self.assertFalse(s.submit(rec=rec(), bars=bars([1, 2]), days=[]))
        self.assertEqual((c.calls, j.entries), ([], []))

    def test_ok_opinion_is_journaled(self):
        c = FakeClient(text=ans("REJECT", "SHORT", confidence=0.7, reasons=["curve"]))
        s, j = self.shadow(c)
        s.submit(rec=rec(), bars=bars([5500, 5510]), days=[], headlines=lambda: [{"title": "OPEC", "source": "x"}])
        (e,) = j.entries
        self.assertEqual((e["event"], e["status"], e["stance"], e["would_veto"]), ("AI_OPINION", "OK", "SHORT", True))
        self.assertEqual(e["n_headlines"], 1)
        self.assertEqual(len(e["prompt_sha"]), 16)
        self.assertEqual(c.calls[0][0], "test-model")

    def test_model_failure_is_journaled_not_raised(self):
        s, j = self.shadow(FakeClient(exc=TimeoutError("deadline")))
        s.submit(rec=rec(), bars=bars([5500]), days=[])
        (e,) = j.entries
        self.assertEqual(e["status"], "ERROR")
        self.assertIn("deadline", e["error"])
        self.assertEqual(s.status()["pending"], 0)

    def test_news_failure_does_not_block_the_opinion(self):
        def boom():
            raise RuntimeError("rss down")
        s, j = self.shadow(FakeClient(text=ans("CAUTION", "FLAT")))
        s.submit(rec=rec(), bars=bars([5500]), days=[], headlines=boom)
        self.assertEqual(j.entries[0]["status"], "OK")
        self.assertIn("rss down", j.entries[0]["news_error"])

    def test_busy_queue_skips_and_journals(self):
        class Never:
            def submit(self, *a):
                pass
        j = ListJournal()
        s = AiShadow(journal=j, client=FakeClient(text="{}"), enabled=True, executor=Never())
        for _ in range(3):
            s.submit(rec=rec(), bars=[], days=[])
        self.assertEqual([e["status"] for e in j.entries], ["SKIPPED_BUSY"])

    def test_narrator_line(self):
        lines = narrator.narrate_journal({"event": "AI_OPINION", "symbol": "CRUDEOILM", "bar_start": "2026-11-17T09:00:00+05:30",
                                          "status": "OK", "verdict": "REJECT", "stance": "FLAT", "confidence": 0.6,
                                          "engine_action": "ENTER", "engine_side": "LONG", "stop_view": "TOO_TIGHT",
                                          "target_view": "OK", "key_levels": [{"price": 5530, "kind": "RESISTANCE"}],
                                          "reasons": ["curve mixed"], "unsupported_numbers": []})
        self.assertEqual(lines[0][0], "AI")
        self.assertIn("REJECT CMV ENTER LONG", lines[0][3])
        self.assertIn("stop TOO_TIGHT", lines[0][3])
        self.assertIn("R 5,530", lines[0][3])


class LiveCheckTests(unittest.TestCase):
    def test_key_levels_must_come_from_the_facts(self):
        f = opinion.build_facts(rec=rec(), bars=bars([5500, 5520]), days=[])
        o = opinion.parse(ans(key_levels=[{"price": 5525, "kind": "RESISTANCE"}, {"price": 5600, "kind": "RESISTANCE"},
                                          {"price": 5495, "kind": "SIDEWAYS"}]), f)
        self.assertEqual(o["key_levels"], [{"price": 5525.0, "kind": "RESISTANCE"}])  # 5520 + 5 = bar high
        self.assertIn(5600.0, o["unsupported_numbers"])

    def test_plan_is_sent_and_views_validated(self):
        f = opinion.build_facts(rec=rec(), bars=bars([5500]), days=[], plan={"stop": 5475.0, "targets": [5530.0]})
        self.assertEqual(f["engine"]["plan"]["stop"], 5475.0)
        o = opinion.parse(ans(stop_view="WHATEVER", target_view="TOO_FAR"), f)
        self.assertEqual((o["stop_view"], o["target_view"]), ("NA", "TOO_FAR"))

    def scored(self, verdict, pnls):
        j = ListJournal()
        s = AiShadow(journal=j, client=FakeClient(), enabled=True)
        b = T0.isoformat()
        s.on_journal({"event": "PAPER_OPENED", "engine": "CMV", "symbol": "S", "bar_ts": b, "trade_id": "t1"})
        if verdict:
            s.on_journal({"event": "AI_OPINION", "status": "OK", "symbol": "S", "bar_start": b, "verdict": verdict})
        for i, p in enumerate(pnls):
            s.on_journal({"event": "PAPER_CLOSED", "trade_id": "t1", "realized_pnl_inr": p, "partial": i < len(pnls) - 1})
        return s, j

    def test_reject_on_a_loser_is_right(self):
        s, j = self.scored("REJECT", [-250.0])
        (c,) = j.entries
        self.assertEqual((c["event"], c["ai_right"], c["pnl_inr"]), ("AI_TRADE_CHECK", True, -250.0))
        self.assertEqual(s.status()["today"]["right"], 1)

    def test_confirm_with_partial_exits_scores_once_on_the_total(self):
        s, j = self.scored("CONFIRM", [120.0, -40.0])
        (c,) = j.entries
        self.assertEqual((c["pnl_inr"], c["ai_right"]), (80.0, True))

    def test_caution_and_missing_opinion_are_not_scored(self):
        for v, key in (("CAUTION", "caution"), (None, "no_opinion")):
            s, j = self.scored(v, [-10.0])
            self.assertIsNone(j.entries[0]["ai_right"])
            self.assertEqual(s.status()["today"][key], 1)

    def test_trade_check_narrated(self):
        (line,) = narrator.narrate_journal({"event": "AI_TRADE_CHECK", "symbol": "S", "verdict": "REJECT", "pnl_inr": -250,
                                            "ai_right": True, "today": {"right": 1, "wrong": 0, "caution": 0}})
        self.assertIn("Gemini was RIGHT", line[3])


class ScoreTests(unittest.TestCase):
    def test_forward_scoring_and_veto_book(self):
        ts = [(T0 + timedelta(minutes=15 * i)).isoformat() for i in range(10)]
        closes = [5500, 5490, 5480, 5470, 5460, 5450, 5440, 5430, 5420, 5410]  # falling 10/bar
        e = [{"event": "CURVE_BAR", "symbol": "S", "bar_start": t, "m1_close": c, "m1": "M26DEC"} for t, c in zip(ts, closes)]
        e.append({**rec("ENTER", "LONG", ts[0]), "symbol": "S", "atr": 20.0})
        e.append({"event": "AI_OPINION", "symbol": "S", "bar_start": ts[0], "status": "OK", "stance": "SHORT",
                  "verdict": "REJECT", "engine_stance": "LONG", "agrees": False, "would_veto": True, "unsupported_numbers": []})
        e.append({"event": "PAPER_OPENED", "engine": "CMV", "symbol": "S", "bar_ts": ts[0], "trade_id": "t1"})
        e.append({"event": "PAPER_CLOSED", "trade_id": "t1", "realized_pnl_inr": -300.0, "realized_r_multiple": -1.0})
        r = ai_score.score(e, horizons=(4,))
        h = r["horizons"]["4_bars"]
        self.assertAlmostEqual(h["ai"]["mean_atr"], 2.0)    # short, price fell 40 = 2 ATR
        self.assertAlmostEqual(h["cmv"]["mean_atr"], -2.0)
        self.assertFalse(h["ai"]["trust"])
        vb = r["veto_book"]
        self.assertEqual((vb["vetoed"], vb["vetoed_pnl_inr"], vb["cmv_minus_vetoed_pnl_inr"]), (1, -300.0, 0.0))
        self.assertEqual(vb["by_verdict"]["REJECT"], {"n": 1, "pnl_inr": -300.0, "winners": 0})
        self.assertIn("TOO FEW TO TRUST", ai_score.render(r))

    def test_roll_and_missing_opinion(self):
        ts = [(T0 + timedelta(minutes=15 * i)).isoformat() for i in range(3)]
        e = [{"event": "CURVE_BAR", "symbol": "S", "bar_start": ts[0], "m1_close": 1, "m1": "A"},
             {"event": "CURVE_BAR", "symbol": "S", "bar_start": ts[1], "m1_close": 2, "m1": "B"},
             {**rec("NONE", "", ts[0]), "symbol": "S"}, {**rec("NONE", "", ts[1]), "symbol": "S"},
             {"event": "AI_OPINION", "symbol": "S", "bar_start": ts[0], "status": "OK", "stance": "LONG",
              "engine_stance": "FLAT", "agrees": False, "would_veto": False}]
        r = ai_score.score(e, horizons=(1,))
        self.assertEqual(r["coverage"], {"OK": 1, "MISSING": 1})
        self.assertEqual(r["horizons"]["1_bars"]["ai"], {"n": 0})  # crosses the roll A -> B


if __name__ == "__main__":
    unittest.main()
