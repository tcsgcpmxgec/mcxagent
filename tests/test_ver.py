import asyncio
import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest import mock

from core.freshness import IST_TZ
from ver import rules
from ver.rules import VerConfig


def rows(day, closes, start=time(9, 0), vol=10):
    t0 = datetime.combine(day, start, tzinfo=IST_TZ)
    return [{"timestamp": t0 + timedelta(minutes=5 * i), "open": c, "high": c + 2, "low": c - 2, "close": c, "volume": vol}
            for i, c in enumerate(closes)]


class VerRuleTests(unittest.TestCase):
    cfg = VerConfig()

    def test_vwap_ema_rsi_build(self):
        b = rules.build(rows(date(2026, 11, 18), [100.0, 110.0, 120.0]))
        self.assertAlmostEqual(b[-1].vwap, 110.0)            # equal volume: average of typical prices
        self.assertGreater(b[-1].ema, 100.0)
        self.assertEqual(round(b[-1].rsi), 100)

    def bars(self, last):
        t = datetime(2026, 11, 17, 18, 55, tzinfo=IST_TZ)  # bar 18:55-19:00, inside the window, Tuesday (no EIA)
        filler = [rules.Bar5(t - timedelta(minutes=5 * (30 - i)), 100, 101, 99, 100, 10) for i in range(30)]
        return filler + [last]

    def test_long_and_short_entries_follow_the_three_conditions(self):
        self.cfg = VerConfig(vwap_slope_atr=0.0, structure_filter=False)    # the original three conditions only
        t = datetime(2026, 11, 17, 18, 55, tzinfo=IST_TZ)
        buy = rules.Bar5(t, 8100, 8106, 8094, 8104, 10, vwap=8090.0, ema=8096.0, rsi=52.0)   # above VWAP, dipped to EMA, held
        side, why, ctx = rules.entry_signal(self.bars(buy), self.cfg)
        self.assertEqual((side, ctx["bias"], ctx["session"]), ("LONG", "LONG", "US"), why)
        self.assertEqual(rules.session_of(datetime(2026, 11, 17, 13, 0, tzinfo=IST_TZ)), "LONDON")
        sell = rules.Bar5(t, 8100, 8106, 8094, 8095, 10, vwap=8110.0, ema=8100.0, rsi=45.0)  # below VWAP, rose to EMA, held
        self.assertEqual(rules.entry_signal(self.bars(sell), self.cfg)[0], "SHORT")
        hot = rules.Bar5(t, 8100, 8106, 8094, 8104, 10, vwap=8090.0, ema=8096.0, rsi=68.0)   # RSI overextended
        side, why, _ = rules.entry_signal(self.bars(hot), self.cfg)
        self.assertIsNone(side)
        self.assertIn("RSI 68", why)
        no_pull = rules.Bar5(t, 8100, 8106, 8099, 8104, 10, vwap=8090.0, ema=8096.0, rsi=52.0)  # never touched the EMA
        self.assertIn("no pullback", rules.entry_signal(self.bars(no_pull), self.cfg)[1])

    def test_entry_checks_vwap_slope_and_structure(self):
        """Owner 18 Nov: VER shorted three times into rising lows on a flat VWAP. A SHORT needs VWAP falling >= 0.2 ATR
        over the last 6 bars and no rising lows; a LONG mirrored."""
        t = datetime(2026, 11, 17, 18, 55, tzinfo=IST_TZ)
        def series(vwaps, lows, highs):
            return [rules.Bar5(t - timedelta(minutes=5 * (len(vwaps) - 1 - i)), 100, highs[i], lows[i], 100, 10, vwap=vwaps[i], atr=10.0)
                    for i in range(len(vwaps))]
        flat = series([110.0] * 12, [95.0] * 12, [105.0] * 12)
        self.assertIn("VWAP flat", rules.entry_checks(flat, "SHORT", self.cfg))
        falling = series([120.0 - i for i in range(12)], [95.0] * 12, [105.0] * 12)          # -6 over 6 bars >= 2 (0.2 ATR)
        self.assertEqual(rules.entry_checks(falling, "SHORT", self.cfg), "")
        rising_lows = series([120.0 - i for i in range(12)], [90.0] * 6 + [95.0] * 6, [105.0] * 12)
        self.assertIn("lows rising", rules.entry_checks(rising_lows, "SHORT", self.cfg))
        self.assertIn("VWAP flat or against", rules.entry_checks(falling, "LONG", self.cfg))
        rising = series([100.0 + i for i in range(12)], [95.0] * 12, [110.0] * 6 + [105.0] * 6)
        self.assertIn("highs falling", rules.entry_checks(rising, "LONG", self.cfg))
        self.assertEqual(rules.entry_checks(rising, "LONG", VerConfig(structure_filter=False)), "")

    def test_no_entry_outside_the_window(self):
        d = date(2026, 11, 18)
        b = rules.build(rows(d, [8000.0 + i for i in range(40)], start=time(9, 0)))  # ends ~12:20
        side, why, _ = rules.entry_signal(b, self.cfg)
        self.assertIsNone(side)
        self.assertIn("outside the entry window", why)

    def test_live_exit_on_vwap_cross_rsi_and_flatten(self):
        last = rules.Bar5(datetime(2026, 11, 18, 19, 0, tzinfo=IST_TZ), 100, 101, 99, 100, 10, vwap=99.0,
                          avg_gain=1.0, avg_loss=1.0)
        now = datetime(2026, 11, 18, 19, 7, tzinfo=IST_TZ)  # Wednesday, but 19:07 is before the EIA pre-close (20:45)
        self.assertEqual(rules.live_exit("LONG", 100.5, last, now, self.cfg), (False, ""))
        self.assertTrue(rules.live_exit("LONG", 98.5, last, now, self.cfg)[0])           # below VWAP
        self.assertIn("RSI", rules.live_exit("LONG", 140.0, last, now, self.cfg)[1])       # big jump -> RSI >= 75
        self.assertTrue(rules.live_exit("SHORT", 99.5, last, now, self.cfg)[0])          # above VWAP for a short
        late = datetime(2026, 11, 18, 23, 16, tzinfo=IST_TZ)
        self.assertIn("flatten", rules.live_exit("LONG", 100.5, last, late, self.cfg)[1])

    def test_config_from_env(self):
        with mock.patch.dict("os.environ", {"VER_START": "12:30", "VER_ENABLED": "off", "VER_MAX_LOTS": "2", "VER_STOP_ATR": "2.5"}):
            c = VerConfig.from_env()
        self.assertEqual((c.start, c.enabled, c.max_lots, c.stop_atr), ("12:30", False, 2, 2.5))


class VerRunnerTests(unittest.TestCase):
    """VER trades its own positions; CMV never manages or counts them."""

    def setUp(self):
        from tests.test_live_only import AT_BAR, StubFeed, runner
        self.feed = StubFeed(AT_BAR)
        self.r = runner(self.feed)
        self.AT_BAR = AT_BAR

    def test_ver_position_is_separate_from_cmv(self):
        from core import paper_trader
        rc = self.r.redis_client
        p = paper_trader.open_position(redis_client=rc, journal=self.r.journal, symbol="CRUDEOILM", side="LONG", ltp=8000.0,
                                       stop_points=1000.0, lots=1, atr=0.0, bar_ts="b", reason="test", context={},
                                       strategy_tag="ver|5m|LONG")
        self.assertEqual(self.r._cmv_positions("CRUDEOILM"), [])            # CMV does not see it
        self.assertEqual([x.trade_id for x in self.r.ver.positions("CRUDEOILM")], [p.trade_id])
        asyncio.run(self.r.evaluate_symbol("CRUDEOILM"))                      # a CMV cycle must not close or trail it
        still = rc.list_open_positions(symbol="CRUDEOILM")
        self.assertEqual([x.trade_id for x in still if x.strategy_tag.startswith("ver")], [p.trade_id])

    def test_ver_exit_closes_only_its_own_position(self):
        from core import paper_trader
        rc = self.r.redis_client
        cmv = paper_trader.open_position(redis_client=rc, journal=self.r.journal, symbol="CRUDEOILM", side="LONG", ltp=8000.0,
                                         stop_points=50.0, lots=1, atr=25.0, bar_ts="b", reason="cmv", context={"spread_method": "carrymom"})
        ver = paper_trader.open_position(redis_client=rc, journal=self.r.journal, symbol="CRUDEOILM", side="LONG", ltp=8000.0,
                                         stop_points=1000.0, lots=1, atr=0.0, bar_ts="b", reason="ver", context={},
                                         strategy_tag="ver|5m|LONG")
        self.r.ver._bars["CRUDEOILM"] = [rules.Bar5(self.AT_BAR, 8000, 8001, 7999, 8000, 10, vwap=8010.0, avg_gain=1, avg_loss=1)]
        self.r.ver._manage("CRUDEOILM", 8001.0, self.AT_BAR, {})          # 8001 < VWAP 8010 -> VER exit
        open_ids = [p.trade_id for p in rc.list_open_positions(symbol="CRUDEOILM")]
        self.assertIn(cmv.trade_id, open_ids)
        self.assertNotIn(ver.trade_id, open_ids)
        self.assertEqual(rc.list_closed_trades()[-1]["exit_reason"], "VER_EXIT")

    def test_atr_stop_closes_a_ver_trade(self):
        from core import paper_trader
        rc = self.r.redis_client
        ver = paper_trader.open_position(redis_client=rc, journal=self.r.journal, symbol="CRUDEOILM", side="LONG", ltp=8000.0,
                                         stop_points=65.0, lots=1, atr=21.6, bar_ts="b", reason="ver", context={},
                                         strategy_tag="ver|5m|LONG|US")
        self.r.ver._bars["CRUDEOILM"] = [rules.Bar5(self.AT_BAR, 8000, 8001, 7999, 8000, 10, vwap=7900.0, avg_gain=1, avg_loss=1)]
        self.r.ver._manage("CRUDEOILM", 7950.0, self.AT_BAR, {})          # above the 7936 stop and VWAP: stays open
        self.assertIn(ver.trade_id, [p.trade_id for p in rc.list_open_positions(symbol="CRUDEOILM")])
        self.r.ver._manage("CRUDEOILM", 7930.0, self.AT_BAR, {})          # below 8001 - 65 = 7936: ATR stop
        self.assertNotIn(ver.trade_id, [p.trade_id for p in rc.list_open_positions(symbol="CRUDEOILM")])
        self.assertEqual(rc.list_closed_trades()[-1]["exit_reason"], "VER_EXIT")

    def test_ver_error_never_stops_cmv(self):
        with mock.patch.object(self.r.ver, "on_cycle", side_effect=RuntimeError("boom")):
            rep = asyncio.run(self.r.evaluate_symbol("CRUDEOILM"))
        self.assertEqual(rep["status"], "OK")
        self.assertIn("boom", rep["ver"]["error"])


if __name__ == "__main__":
    unittest.main()


class VerTrendTests(unittest.TestCase):
    def test_4h_trend_up_down_and_unavailable(self):
        d0 = datetime(2026, 10, 1, 9, 0, tzinfo=IST_TZ)
        up, down = [], []
        k = 0
        for day in range(30):
            for i in range(174):
                t = d0 + timedelta(days=day, minutes=5 * i)
                k += 1  # accelerating trend: MACD keeps rising above its signal (a straight line makes them converge)
                up.append({"timestamp": t, "open": 0, "high": 0, "low": 0, "close": 8000 + 0.0002 * k * k})
                down.append({"timestamp": t, "open": 0, "high": 0, "low": 0, "close": 9000 - 0.0002 * k * k})
        now = d0 + timedelta(days=30)
        self.assertEqual(rules.trend_htf(up, now)[0], "UP")
        self.assertEqual(rules.trend_htf(down, now)[0], "DOWN")
        self.assertEqual(rules.trend_htf(up[:300], now)[0], "UNAVAILABLE")
