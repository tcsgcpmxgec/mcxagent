import os
import unittest
from datetime import datetime

from agents.council_orchestrator import MacroRAGStrategistAgent, QuantAnalystAgent
from core.events import eia_blackout, event_blackout
from core.freshness import IST_TZ


def ist(y, mo, d, h, m=0):
    return datetime(y, mo, d, h, m, tzinfo=IST_TZ)


class EventTests(unittest.TestCase):
    def test_eia_window_winter_time(self):
        # Wed 2026-11-18, 10:30 New York (EST, UTC-5) = 21:00 IST
        self.assertIsNotNone(eia_blackout(ist(2026, 11, 18, 21, 0)))
        self.assertIsNotNone(eia_blackout(ist(2026, 11, 18, 20, 50)))   # 10 min before
        self.assertIsNone(eia_blackout(ist(2026, 11, 18, 20, 30)))      # 30 min before
        self.assertIsNotNone(eia_blackout(ist(2026, 11, 18, 21, 25)))   # 25 min after
        self.assertIsNone(eia_blackout(ist(2026, 11, 18, 21, 40)))      # 40 min after

    def test_eia_window_summer_time(self):
        # Wed 2026-07-15, 10:30 New York (EDT, UTC-4) = 20:00 IST
        self.assertIsNotNone(eia_blackout(ist(2026, 7, 15, 20, 0)))
        self.assertIsNone(eia_blackout(ist(2026, 7, 15, 21, 0)))

    def test_monday_has_no_eia_window(self):
        self.assertIsNone(eia_blackout(ist(2026, 11, 16, 21, 0)))

    def test_manual_blackout_from_env(self):
        os.environ["EXTRA_EVENT_BLACKOUTS"] = "2026-11-26T20:30/2026-11-26T22:30"
        try:
            self.assertIsNotNone(event_blackout(ist(2026, 11, 26, 21, 0)))
            self.assertIsNone(event_blackout(ist(2026, 11, 26, 23, 0)))
        finally:
            del os.environ["EXTRA_EVENT_BLACKOUTS"]


class AgentTests(unittest.TestCase):
    LONG = {"signal": "LONG", "regime": "TRENDING", "trend_bias": "BULLISH", "atr_14": 10.0,
            "latest_close": 6000.0, "total_volume": 1000.0}

    def test_quant_rejects_when_structure_plan_rejected(self):
        ok = QuantAnalystAgent().evaluate(dict(self.LONG))
        self.assertTrue(ok.approved)
        bad = QuantAnalystAgent().evaluate({**self.LONG, "plan_rejection": "no room to target"})
        self.assertFalse(bad.approved)
        self.assertIn("no room to target", bad.rationale)

    def test_macro_ignores_handwritten_statistics(self):
        great = {"composite_historical_win_rate": 0.99, "composite_historical_expectancy_r": 5.0,
                 "historical_regime_match": {"historical_win_rate": 0.99, "avg_expectancy_r": 5.0}}
        awful = {"composite_historical_win_rate": 0.01, "composite_historical_expectancy_r": -5.0,
                 "historical_regime_match": {"historical_win_rate": 0.01, "avg_expectancy_r": -5.0}}
        a = MacroRAGStrategistAgent().evaluate(dict(self.LONG), great)
        b = MacroRAGStrategistAgent().evaluate(dict(self.LONG), awful)
        self.assertEqual(a.approved, b.approved)
        self.assertTrue(a.approved)

    def test_macro_vetoes_in_event_window(self):
        v = MacroRAGStrategistAgent().evaluate(dict(self.LONG), {}, event_reason="EIA inventory release")
        self.assertFalse(v.approved)

    def test_macro_vetoes_manual_flag_and_non_signal(self):
        self.assertFalse(MacroRAGStrategistAgent().evaluate(dict(self.LONG), {}, inventory_event_active=True).approved)
        self.assertFalse(MacroRAGStrategistAgent().evaluate({"signal": "NO_TRADE"}, {}).approved)


if __name__ == "__main__":
    unittest.main()
