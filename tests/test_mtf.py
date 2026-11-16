import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest import mock

from core import engine_config, mtf
from core.freshness import IST_TZ


def rows_for(day: datetime, prices: list[tuple[float, float, float, float]]) -> list[dict]:
    t = day.replace(hour=9, minute=0, second=0, microsecond=0, tzinfo=IST_TZ)
    return [{"timestamp": t + timedelta(minutes=5 * i), "open": o, "high": h, "low": l, "close": c, "volume": 10}
            for i, (o, h, l, c) in enumerate(prices)]


class CandleTests(unittest.TestCase):
    def test_15m_candles_anchor_at_0900_and_skip_incomplete(self):
        rows = rows_for(datetime(2026, 11, 16), [(1, 2, 0, 1), (1, 3, 1, 2), (2, 4, 2, 3), (3, 5, 1, 4)])
        now = rows[-1]["timestamp"] + timedelta(minutes=5)  # 09:20: second 15m candle not complete
        c = mtf.candles(rows, 15, now)
        self.assertEqual(len(c), 1)
        self.assertEqual((c[0].o, c[0].h, c[0].l, c[0].c), (1, 4, 0, 3))
        self.assertEqual(c[0].start.hour * 60 + c[0].start.minute, 9 * 60)

    def test_structure(self):
        def C(h, l):
            t = datetime(2026, 11, 16, 9, tzinfo=IST_TZ)
            return mtf.Candle(t, t, l, h, l, h)
        up = [C(10, 5), C(12, 7), C(11, 6), C(14, 9), C(13, 8), C(16, 11)]
        down = [C(16, 11), C(14, 9), C(15, 10), C(12, 7), C(13, 8), C(10, 5)]
        self.assertEqual(mtf.structure(up), "UP")
        self.assertEqual(mtf.structure(down), "DOWN")
        self.assertEqual(mtf.structure(up[:3]), "RANGE")

    def test_merge_zones(self):
        self.assertEqual(mtf.merge([100, 103, 150, 101], gap=5), [(100, 103), (150, 150)])


class DecideTests(unittest.TestCase):
    def setUp(self):
        flat = [(100, 101, 99, 100)] * 170
        self.prior = rows_for(datetime(2026, 11, 13), flat)
        # today: 09:00..10:25 = 18 bars; setup candle 10:00-10:15, confirm candle 10:15-10:30
        self.today = rows_for(datetime(2026, 11, 16), [(100, 101, 99, 100)] * 18)
        self.now = datetime(2026, 11, 16, 10, 30, tzinfo=IST_TZ)
        setup_candle = mtf.Candle(self.now - timedelta(minutes=30), self.now - timedelta(minutes=15), 100, 101, 95, 100.8)
        self.setup = mtf._Setup("REJECTION", "LONG", (95.0, 96.0), setup_candle, 4.0, ("UP", "RANGE", "UP"), "UP", 130.0)

    def test_needs_previous_session(self):
        self.assertIsNone(mtf.decide(self.today, self.now).side)

    def test_confirmed_buy_has_reason_stop_and_expected(self):
        today = self.today[:-1] + [{**self.today[-1], "close": 103.0, "high": 103.5}]  # confirm close > setup high 101
        with mock.patch("core.mtf._setup_at", return_value=self.setup):
            d = mtf.decide(self.prior + today, self.now)
        self.assertEqual(d.side, "LONG", d.reason)
        self.assertEqual(d.entry, 103.0)
        self.assertAlmostEqual(d.stop, 94.0)       # min(zone low 95, candle low 95) - 0.25*4
        self.assertEqual(d.expected, 130.0)
        self.assertIn("BUY", d.reason)
        self.assertIn("confirmed", d.reason)

    def test_not_confirmed(self):
        with mock.patch("core.mtf._setup_at", return_value=self.setup):
            d = mtf.decide(self.prior + self.today, self.now)  # close 100 <= setup high 101
        self.assertIsNone(d.side)
        self.assertIn("not confirmed", d.reason)

    def test_only_right_after_a_15m_close(self):
        with mock.patch("core.mtf._setup_at", return_value=self.setup):
            d = mtf.decide(self.prior + self.today, self.now + timedelta(minutes=5))
        self.assertIsNone(d.side)
        self.assertIn("next decision", d.reason)


class ManagerTests(unittest.TestCase):
    def pos(self, peak, stop=8270.0, log="NEWS_AT_OPEN:|EXPECTED:8350"):
        return mock.Mock(side="LONG", entry_price=8300.0, stop_loss=stop, initial_stop=8270.0, peak_price=peak,
                         atr_at_entry=20.0, management_log=log, opened_at=None)

    def decide(self, pos, ltp):
        from core import trade_manager
        with mock.patch.object(trade_manager, "TRAIL_MODE", "mtf"):
            return trade_manager.decide(pos, ltp=ltp, now=datetime(2026, 11, 17, 14, 0, tzinfo=IST_TZ))

    def test_hold_before_one_atr(self):
        self.assertEqual(self.decide(self.pos(8315.0), 8312.0).action, "HOLD")

    def test_breakeven_then_trail(self):
        a = self.decide(self.pos(8320.0), 8318.0)  # +20 = 1 ATR: breakeven+2 (trail 8290 is lower)
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 8302.0))
        a = self.decide(self.pos(8340.0, stop=8302.0), 8338.0)  # trail 1.5 ATR = 30 behind 8340
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 8310.0))

    def test_tighter_trail_after_expected_zone(self):
        a = self.decide(self.pos(8355.0, stop=8310.0), 8352.0)  # 8350 reached: 0.75 ATR = 15 behind
        self.assertEqual((a.action, a.new_stop), ("MOVE_STOP", 8340.0))
        self.assertIn("expected zone reached", a.reason)

    def test_no_stale_exit(self):
        p = self.pos(8302.0)
        p.opened_at = (datetime(2026, 11, 17, 10, 0, tzinfo=IST_TZ)).isoformat()
        self.assertEqual(self.decide(p, 8301.0).action, "HOLD")


class EngineWiringTests(unittest.TestCase):
    def snap(self, cfg, decision):
        from quant_engine import QuantEngine
        from tests.test_engine_structure import synthetic_frame
        with engine_config.use(cfg), mock.patch("quant_engine.mtf_rules.decide", return_value=decision):
            return QuantEngine().evaluate_frame(synthetic_frame(), symbol="CRUDEOILM",
                                                now=datetime(2026, 11, 16, 14, 0, tzinfo=IST_TZ), interval_minutes=5)

    def test_default_strategy_is_classic(self):
        self.assertEqual(engine_config.EngineConfig().strategy, "classic")

    def test_mtf_signal_replaces_classic(self):
        d = mtf.MtfDecision("SHORT", "SELL: test", entry=8300.0, stop=8330.0, expected=8250.0, setup="REJECTION",
                            atr15=20.0)
        s = self.snap(replace(engine_config.EngineConfig(), strategy="mtf", min_trades_for_prob=10**9), d)
        self.assertEqual(s.signal, "SHORT")
        self.assertEqual(s.plan_source, "MTF_REJECTION")
        self.assertEqual(s.stop_loss, 8330.0)
        self.assertLess(s.target_price, 7400)  # far placeholder, never a real target
        self.assertEqual(s.mtf_expected, 8250.0)
        self.assertEqual(s.mtf_atr15, 20.0)

    def test_mtf_no_signal_blocks_classic(self):
        s = self.snap(replace(engine_config.EngineConfig(), strategy="mtf", min_trades_for_prob=10**9,
                              candle_filter=False, trend_mode="half"), mtf.MtfDecision(None, "mtf: no setup"))
        self.assertEqual(s.signal, "NO_TRADE")
        self.assertEqual(s.plan_rejection, "mtf: no setup")


if __name__ == "__main__":
    unittest.main()
