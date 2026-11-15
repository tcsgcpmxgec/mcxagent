import os
import unittest
from datetime import datetime

from agents.council_orchestrator import MacroRAGStrategistAgent, QuantAnalystAgent
from core.events import event_blackout, event_state
from core.freshness import IST_TZ


def ist(y, mo, d, h, m=0):
    return datetime(y, mo, d, h, m, tzinfo=IST_TZ)


class EventTests(unittest.TestCase):
    def mode(self, *a):
        return event_state(ist(*a)).mode

    def test_winter_release_modes(self):
        # Wed 2026-11-18, 10:30 New York (EST, UTC-5) = 21:00 IST
        self.assertEqual(self.mode(2026, 11, 18, 20, 40), "NORMAL")          # 20 min before: trade normally
        self.assertEqual(self.mode(2026, 11, 18, 20, 58), "EVENT_DEAD_ZONE")  # 2 min before
        self.assertEqual(self.mode(2026, 11, 18, 21, 1), "EVENT_DEAD_ZONE")   # 1 min after
        self.assertEqual(self.mode(2026, 11, 18, 21, 10), "EVENT_SCALP")
        self.assertEqual(self.mode(2026, 11, 18, 21, 29), "EVENT_SCALP")
        self.assertEqual(self.mode(2026, 11, 18, 21, 40), "NORMAL")

    def test_summer_release_modes(self):
        # Wed 2026-07-15, 10:30 New York (EDT, UTC-4) = 20:00 IST
        self.assertEqual(self.mode(2026, 7, 15, 20, 0), "EVENT_DEAD_ZONE")
        self.assertEqual(self.mode(2026, 7, 15, 20, 10), "EVENT_SCALP")
        self.assertEqual(self.mode(2026, 7, 15, 21, 0), "NORMAL")

    def test_only_dead_zone_blocks_entries(self):
        self.assertIsNone(event_blackout(ist(2026, 11, 18, 21, 10)))          # scalp window: not a blackout
        self.assertIsNotNone(event_blackout(ist(2026, 11, 18, 21, 0)))

    def test_monday_has_no_eia_window(self):
        self.assertEqual(self.mode(2026, 11, 16, 21, 0), "NORMAL")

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

    def test_macro_approves_in_scalp_window(self):
        q = {**self.LONG, "event_mode": "EVENT_SCALP", "event_note": "EIA scalp window"}
        v = MacroRAGStrategistAgent().evaluate(q, {})
        self.assertTrue(v.approved)
        self.assertIn("Scalp mode", v.rationale)

    def test_macro_vetoes_in_event_window(self):
        v = MacroRAGStrategistAgent().evaluate(dict(self.LONG), {}, event_reason="EIA inventory release")
        self.assertFalse(v.approved)

    def test_macro_vetoes_manual_flag_and_non_signal(self):
        self.assertFalse(MacroRAGStrategistAgent().evaluate(dict(self.LONG), {}, inventory_event_active=True).approved)
        self.assertFalse(MacroRAGStrategistAgent().evaluate({"signal": "NO_TRADE"}, {}).approved)


if __name__ == "__main__":
    unittest.main()
