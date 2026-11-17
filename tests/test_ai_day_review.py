import json
import unittest
from dataclasses import replace
from types import SimpleNamespace

from ai import day_review
from cmv.config import CmvConfig
from core import narrator
from research import cmv_backtest

CFG = CmvConfig()


def journal():
    t = lambda h, m: f"2026-11-18T{h:02d}:{m:02d}:00+05:30"  # noqa: E731
    e = [{"event": "CURVE_BAR", "symbol": "S", "bar_start": t(9 + i // 4, 15 * (i % 4)),
          "m1_close": 5500 + 10 * i, "spread": -12, "curve": "BULL"} for i in range(8)]
    e.append({"event": "CMV_DECISION", "symbol": "S", "bar_start": t(9, 30), "action": "ENTER", "side": "LONG",
              "trend": "UP", "breakout": True, "curve": "BULL", "atr": 18.0, "reason": "breakout"})
    e.append({"event": "AI_OPINION", "symbol": "S", "bar_start": t(9, 30), "status": "OK", "verdict": "CONFIRM",
              "stance": "LONG", "confidence": 0.7})
    e.append({"event": "PAPER_OPENED", "engine": "CMV", "bar_ts": t(9, 30), "side": "LONG", "entry": 5520, "trade_id": "t1"})
    e.append({"event": "PAPER_CLOSED", "trade_id": "t1", "exit_price": 5570, "realized_pnl_inr": 480.0, "exit_reason": "TRAILING_STOP"})
    return e


class FakeClient:
    def __init__(self, text):
        self.models = SimpleNamespace(generate_content=lambda **kw: SimpleNamespace(text=text))


class DayReviewTests(unittest.TestCase):
    def test_facts_carry_the_live_day(self):
        f = day_review.day_facts(journal(), CFG, "2026-11-18")
        self.assertEqual(len(f["price_path"]), 8)
        self.assertEqual(f["cmv_decisions"][0]["gemini"]["verdict"], "CONFIRM")
        self.assertEqual(f["tunable"]["stop_atr"]["current"], CFG.stop_atr)

    def test_suggestions_are_checked(self):
        ok, _ = day_review.check_suggestion({"param": "stop_atr", "value": "2.5", "why": "x"}, CFG)
        self.assertEqual((ok["to"], ok["backtest_flag"]), (2.5, "--set stop_atr=2.5"))
        ok, _ = day_review.check_suggestion({"param": "daily_bias", "value": "false"}, CFG)
        self.assertEqual(ok["backtest_flag"], "--set daily_bias=false")
        for bad in ({"param": "max_risk_fraction", "value": "0.1"}, {"param": "stop_atr", "value": "9"},
                    {"param": "stop_atr", "value": "wide"}, {"param": "curve_mode", "value": "maybe"},
                    {"param": "ma_fast", "value": "80"}, {"param": "stop_atr", "value": str(CFG.stop_atr)},
                    {"param": "targets_atr", "value": "3,1"}, {"param": "last_entry", "value": "25:00"}):
            got, why = day_review.check_suggestion(bad, CFG)
            self.assertIsNone(got, bad)
            self.assertTrue(why)

    def test_review_ok_and_rejects_listed(self):
        ans = json.dumps({"day_summary": "rally from 5500 to 5570", "big_moves": ["09:00-10:45 up 70"], "cmv_right": ["caught it"],
                          "cmv_wrong": [], "gemini_verdicts": "confirm was right", "stop_feedback": "ok",
                          "change_required": True,
                          "suggestions": [{"param": "trail_atr", "value": "2.5", "why": "gave back", "evidence_times": ["09:15", "09:45"]},
                                          {"param": "magic", "value": "1", "why": "?", "evidence_times": ["09:15", "09:30"]}]})
        r = day_review.review_day(journal(), client=FakeClient(ans), model="m", cfg=CFG, day="2026-11-18")
        self.assertEqual(r["status"], "OK")
        self.assertEqual([s["param"] for s in r["suggestions"]], ["trail_atr"])
        self.assertEqual(len(r["rejected_suggestions"]), 1)
        self.assertIn("suggests (backtest first): trail_atr 3.0 -> 2.5", narrator.narrate_journal(r)[0][3])

    def test_no_change_unless_required_and_evidenced(self):
        def run(required, times):
            ans = json.dumps({"day_summary": "x", "big_moves": [], "cmv_right": [], "cmv_wrong": [], "stop_feedback": "",
                              "change_required": required,
                              "suggestions": [{"param": "trail_atr", "value": "2.5", "why": "w", "evidence_times": times}]})
            return day_review.review_day(journal(), client=FakeClient(ans), model="m", cfg=CFG, day="d")
        r = run(False, ["09:15", "09:45"])
        self.assertEqual((r["suggestions"], r["change_required"]), ([], False))
        self.assertIn("no change is required", r["rejected_suggestions"][0]["rejected_because"])
        r = run(True, ["09:15", "13:00"])  # 13:00 is not a bar of the day
        self.assertEqual(r["suggestions"], [])
        self.assertIn("evidence on 1", r["rejected_suggestions"][0]["rejected_because"])
        r = run(True, ["09:15", "09:30"])
        self.assertEqual(r["suggestions"][0]["evidence_times"], ["09:15", "09:30"])

    def test_review_never_raises(self):
        r = day_review.review_day(journal(), client=FakeClient("nope"), model="m", cfg=CFG, day="d")
        self.assertEqual(r["status"], "ERROR")
        self.assertEqual(day_review.review_day([], client=FakeClient("{}"), model="m", cfg=CFG, day="d")["status"], "NO_DATA")


class BacktestCompareTests(unittest.TestCase):
    def test_parse_set(self):
        cfg = cmv_backtest.parse_set(["stop_atr=2.5", "daily_bias=false", "targets_atr=1,2"], CFG)
        self.assertEqual((cfg.stop_atr, cfg.daily_bias, cfg.target_levels()), (2.5, False, [1.0, 2.0]))
        with self.assertRaises(ValueError):
            cmv_backtest.parse_set(["nope=1"], CFG)

    def test_convincing_needs_full_period_both_halves_and_trades(self):
        b = {"trades": 30, "net_inr": 1000, "max_drawdown_inr": 500}
        c = {"trades": 30, "net_inr": 1500, "max_drawdown_inr": 400}
        good = [({"net_inr": 400}, {"net_inr": 600}), ({"net_inr": 600}, {"net_inr": 900})]
        self.assertEqual(cmv_backtest.verdict(b, c, good), "CONVINCING")
        bad_half = [good[0], ({"net_inr": 600}, {"net_inr": 500})]
        self.assertIn("half 2", cmv_backtest.verdict(b, c, bad_half))
        self.assertIn("only 5 trades", cmv_backtest.verdict(b, replace_d(c, trades=5), good))


def replace_d(d, **kw):
    return {**d, **kw}


if __name__ == "__main__":
    unittest.main()
