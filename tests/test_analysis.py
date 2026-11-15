import json
import unittest
from datetime import date, datetime, timedelta

import pandas as pd

from core import analysis, daily_jobs
from core.freshness import IST_TZ


def ts(h, m=0):
    return datetime(2026, 11, 16, h, m, tzinfo=IST_TZ)


def opened(tid, t, side="LONG", entry=100.0, stop=90.0, target=130.0, regime="TRENDING", council=True, event="NORMAL", base=(85.0, 120.0)):
    return {"event": "PAPER_OPENED", "trade_id": tid, "journal_ts": t.isoformat(), "symbol": "CRUDEOILM", "side": side,
            "entry": entry, "stop": stop, "target": target, "council_approved": council, "event_mode": event,
            "features": {"regime": regime, "volatility_state": "NORMAL", "plan_source": "STRUCTURE"},
            "baseline_plan": {"baseline_stop_loss": base[0], "baseline_target_price": base[1]}}


def closed(tid, r, reason="TARGET_HIT"):
    return {"event": "PAPER_CLOSED", "trade_id": tid, "realized_r_multiple": r, "realized_pnl_inr": r * 100, "exit_reason": reason}


def bar(t, o, h, l, c):
    return {"timestamp": t, "open": o, "high": h, "low": l, "close": c}


class SimulateTests(unittest.TestCase):
    def test_target_stop_and_same_bar_conservative(self):
        up = [bar(ts(10), 100, 131, 99, 120)]
        self.assertEqual(analysis.simulate_exit("LONG", 100, 90, 130, up), (3.0, "TARGET_HIT"))
        down = [bar(ts(10), 100, 105, 89, 92)]
        self.assertEqual(analysis.simulate_exit("LONG", 100, 90, 130, down), (-1.0, "STOP_LOSS"))
        both = [bar(ts(10), 100, 131, 89, 100)]
        self.assertEqual(analysis.simulate_exit("LONG", 100, 90, 130, both)[1], "STOP_LOSS")

    def test_short_and_open_at_end(self):
        self.assertEqual(analysis.simulate_exit("SHORT", 100, 110, 70, [bar(ts(10), 100, 105, 69, 80)]), (3.0, "TARGET_HIT"))
        r, why = analysis.simulate_exit("LONG", 100, 90, 130, [bar(ts(10), 100, 105, 98, 105)])
        self.assertEqual((r, why), (0.5, "OPEN_AT_END"))


class WilsonTests(unittest.TestCase):
    def test_interval_sanity(self):
        lo, hi = analysis.wilson(5, 10)
        self.assertTrue(0.23 < lo < 0.24 and 0.76 < hi < 0.77)
        self.assertEqual(analysis.wilson(0, 0), (0.0, 1.0))


class AnalyzeTests(unittest.TestCase):
    def entries(self, n):
        out = []
        for i in range(n):
            t = ts(10) + timedelta(minutes=10 * i)
            out += [opened(f"t{i}", t, regime="TRENDING" if i % 2 else "BREAKOUT_EXPANSION"),
                    closed(f"t{i}", 1.5 if i % 3 else -1.0)]
        return out

    def test_few_trades_means_no_recommendation(self):
        rep = analysis.analyze(self.entries(5))
        self.assertFalse(rep["tuning"]["sufficient_sample"])
        self.assertIn("change nothing", rep["tuning"]["notes"][0])

    def test_join_and_stats(self):
        rep = analysis.analyze(self.entries(6))
        self.assertEqual(rep["paper"]["n"], 6)
        self.assertEqual(rep["paper"]["win_rate"], round(4 / 6, 4))
        self.assertIn("TRENDING", rep["paper"]["by_regime"])

    def test_sufficient_sample_flags_negative_bucket(self):
        e = []
        for i in range(40):
            t = ts(10) + timedelta(minutes=5 * i)
            bad = i % 2 == 0
            e += [opened(f"t{i}", t, regime="ROTATIONAL_CHOP" if bad else "TRENDING"), closed(f"t{i}", -1.0 if bad else 1.0)]
        rep = analysis.analyze(e)
        self.assertTrue(rep["tuning"]["sufficient_sample"])
        self.assertTrue(any("ROTATIONAL_CHOP" in n for n in rep["tuning"]["notes"]))

    def test_counterfactual_uses_only_bars_after_entry(self):
        e = [opened("a", ts(10, 0)), closed("a", -1.0, "STOP_LOSS")]
        bars = [bar(ts(9, 55), 100, 200, 50, 100),            # before entry: must be ignored
                bar(ts(10, 5), 100, 131, 99, 125)]            # hits the 130 target
        rep = analysis.analyze(e, bars_for=lambda s: bars)
        cf = rep["counterfactual"]
        self.assertEqual(cf["avg_r_structure_unmanaged"], 3.0)
        self.assertEqual(cf["avg_r_actual_managed"], -1.0)
        self.assertEqual(cf["avg_r_old_fixed_atr_plan"], 1.3333)   # entry 100, stop 85, target 120: +20 pts / 15 risk

    def test_blocked_and_not_opened_counted(self):
        e = [{"event": "CYCLE_BLOCKED", "status": "MARKET_CLOSED"},
             {"event": "CYCLE_EVALUATED", "quant": {"signal": "LONG"}, "paper_note": "cooldown after loss", "council": {}},
             {"event": "CYCLE_EVALUATED", "quant": {"signal": "NO_TRADE"}, "council": {}}]
        rep = analysis.analyze(e)
        self.assertEqual(rep["cycles"]["blocked_by_status"], {"MARKET_CLOSED": 1})
        self.assertEqual(rep["signals"]["not_opened_reasons"], {"cooldown after loss": 1})


class DailyJobTests(unittest.TestCase):
    def test_parse_jsonl_skips_garbage(self):
        out = daily_jobs.parse_jsonl(['{"a":1}\nnot json\n{"b":2}\n'])
        self.assertEqual(out, [{"a": 1}, {"b": 2}])

    def test_session_day_before_six_is_previous(self):
        self.assertEqual(daily_jobs.session_day(datetime(2026, 11, 17, 0, 10, tzinfo=IST_TZ)), date(2026, 11, 16))
        self.assertEqual(daily_jobs.session_day(datetime(2026, 11, 16, 23, 58, tzinfo=IST_TZ)), date(2026, 11, 16))

    def test_prior_session_levels(self):
        rows = []
        for d, base in ((13, 100), (16, 200)):
            for i in range(3):
                rows.append({"timestamp": datetime(2026, 11, d, 9, 5 * i, tzinfo=IST_TZ), "open": base, "high": base + 10 + i,
                             "low": base - 10, "close": base + i})
        lv = daily_jobs.prior_session_levels(pd.DataFrame(rows), date(2026, 11, 16))
        self.assertEqual(lv["session"], "2026-11-13")
        self.assertEqual((lv["high"], lv["low"], lv["close"]), (112.0, 90.0, 102.0))
        self.assertIn("R1", lv["levels"])

    def test_pre_market_warns_when_session_expired(self):
        rep = daily_jobs.pre_market_brief(now=datetime(2026, 11, 16, 8, 45, tzinfo=IST_TZ),
                                          session={"session_state": "EXPIRED"}, contracts={}, levels={}, news={"status": "UNAVAILABLE"})
        self.assertTrue(any("Kite session" in w for w in rep["warnings"]))
        self.assertTrue(any("News" in w for w in rep["warnings"]))


if __name__ == "__main__":
    unittest.main()


class OvernightNewsTests(unittest.TestCase):
    def test_flagged_headlines_since_close_are_surfaced_in_warnings(self):
        from datetime import timezone

        from core.news import Headline

        close = datetime(2026, 11, 13, 18, 20, tzinfo=timezone.utc)
        hs = [Headline("Tanker sinks after hitting mine in Hormuz", "https://x/1", "Deccan Herald", close + timedelta(hours=40), ("hormuz",)),
              Headline("Old OPEC cut", "https://x/2", "Reuters", close - timedelta(hours=5), ("opec",)),
              Headline("Oil steady", "https://x/3", "AP", close + timedelta(hours=41), ())]
        out = daily_jobs.overnight_high_impact(hs, close)
        self.assertEqual([h["title"] for h in out], ["Tanker sinks after hitting mine in Hormuz"])
        rep = daily_jobs.pre_market_brief(now=datetime(2026, 11, 16, 8, 45, tzinfo=IST_TZ), session={"session_state": "ACTIVE"},
                                          contracts={}, levels={}, news={"status": "OK"}, overnight_news=out)
        self.assertTrue(any("high-impact headline" in w and "Hormuz" in w for w in rep["warnings"]))
        self.assertEqual(daily_jobs.overnight_high_impact(hs, None), [])
