"""D5 decision layer and the body-swing exit (owner, 20 Nov 2026)."""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

from cmv.bars import Bar
from core import body_swing, d5
from core.freshness import IST_TZ

T0 = datetime(2026, 11, 20, 14, 0, tzinfo=IST_TZ)


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def record(self, r: dict) -> None:
        self.rows.append(r)


class D5GateTests(unittest.TestCase):
    def setUp(self) -> None:
        d5.REGISTRY.clear()

    def test_off_allows_everything_but_still_records(self) -> None:
        with mock.patch.dict(os.environ, {"D5_ENABLED": "false"}):
            self.assertEqual(d5.gate("CMV", "CRUDEOILM", "SHORT", T0), (True, ""))
            self.assertEqual(d5.gate("SES", "CRUDEOILM", "SHORT", T0), (True, ""))
        g, same, _ = d5.REGISTRY.group("STR", "CRUDEOILM", "SHORT", T0)
        self.assertEqual((g, same), ("CONFIRMED", ["CMV", "SES"]))

    def test_trend_followers_need_confirmation(self) -> None:
        with mock.patch.dict(os.environ, {"D5_ENABLED": "true"}):
            ok, why = d5.gate("CMV", "CRUDEOILM", "SHORT", T0)
            self.assertFalse(ok)
            self.assertIn("alone", why)
            self.assertTrue(d5.gate("REJ", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=15))[0])   # REJ trades alone
            self.assertTrue(d5.gate("STR", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=30))[0])   # confirmed by CMV/REJ
            self.assertTrue(d5.gate("VER", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=45))[0])

    def test_opposite_signal_blocks(self) -> None:
        with mock.patch.dict(os.environ, {"D5_ENABLED": "true"}):
            d5.gate("REJ", "CRUDEOILM", "LONG", T0)
            d5.gate("SES", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=10))
            ok, why = d5.gate("CMV", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=15))
            self.assertFalse(ok)
            self.assertIn("mixed", why)

    def test_ses_is_a_shadow_that_confirms(self) -> None:
        j = Journal()
        with mock.patch.dict(os.environ, {"D5_ENABLED": "true"}):
            ok, why = d5.gate("SES", "CRUDEOILM", "SHORT", T0, j)
            self.assertFalse(ok)
            self.assertIn("shadow", why)
            self.assertTrue(d5.gate("CMV", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=15), j)[0])
        self.assertEqual([r["event"] for r in j.rows], ["D5_GATE", "D5_GATE"])

    def test_window_and_day(self) -> None:
        with mock.patch.dict(os.environ, {"D5_ENABLED": "true", "D5_CONFIRM_MIN": "120"}):
            d5.gate("REJ", "CRUDEOILM", "SHORT", T0)
            self.assertFalse(d5.gate("CMV", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=121))[0])
            d5.REGISTRY.clear()
            d5.gate("REJ", "CRUDEOILM", "SHORT", T0.replace(hour=22, minute=30))
            nxt = (T0 + timedelta(days=1)).replace(hour=9, minute=45)
            self.assertFalse(d5.gate("CMV", "CRUDEOILM", "SHORT", nxt)[0])   # not across days

    def test_other_symbol_does_not_confirm(self) -> None:
        with mock.patch.dict(os.environ, {"D5_ENABLED": "true"}):
            d5.gate("REJ", "CRUDEOIL", "SHORT", T0)
            self.assertFalse(d5.gate("CMV", "CRUDEOILM", "SHORT", T0 + timedelta(minutes=5))[0])


def bars_from(path: list[tuple[float, float]], start: datetime = T0) -> list[Bar]:
    """(open, close) pairs -> 15m bars with 2-pt wicks."""
    return [Bar(start + timedelta(minutes=15 * i), o, max(o, c) + 2, min(o, c) - 2, c, 15) for i, (o, c) in enumerate(path)]


class BodySwingTests(unittest.TestCase):
    def test_mode_switch(self) -> None:
        with mock.patch.dict(os.environ, {"CMV_EXIT": "body_swing"}):
            self.assertTrue(body_swing.mode_on("CMV_EXIT"))
        with mock.patch.dict(os.environ, {"CMV_EXIT": ""}):
            self.assertFalse(body_swing.mode_on("CMV_EXIT"))

    def test_swings_use_bodies_and_need_k_atr(self) -> None:
        # up to 130, down to 100 (turn 30 >= 1 x 20): swing high 130; small 5-pt wiggles never count
        b = bars_from([(100, 110), (110, 120), (120, 130), (130, 125), (125, 100), (100, 105), (105, 100)])
        sw = body_swing.swings(b, [20.0] * len(b), 1.0)
        self.assertEqual([(k, lv) for _, k, lv in sw], [("H", 130)])
        self.assertEqual(sw[0][0], b[4].end)

    def test_short_trade_exit_and_trail(self) -> None:
        # a short from 100; a bounce to 115 then down confirms a lower high 115; a close above 115 exits
        path = [(140, 130), (130, 110), (110, 100), (100, 108), (108, 115), (115, 95), (95, 90), (90, 105), (105, 117)]
        b = bars_from(path)
        a = [12.0] * len(b)
        opened = b[2].end
        out, lvl = body_swing.check("SHORT", 100.0, opened, b[:6], a[:6], 1.0)
        self.assertFalse(out)
        self.assertEqual(lvl, 140)            # before a new swing: the swing high before entry (above the entry)
        out, lvl = body_swing.check("SHORT", 100.0, opened, b[:7], a[:7], 1.0)
        self.assertFalse(out)
        self.assertEqual(lvl, 115)            # the lower high 115 is confirmed by the 90 close and tightens the level
        out, lvl = body_swing.check("SHORT", 100.0, opened, b[:8], a[:8], 1.0)
        self.assertFalse(out)                 # 105 is below 115
        out, lvl = body_swing.check("SHORT", 100.0, opened, b, a, 1.0)
        self.assertTrue(out)                  # 117 closes above 115
        self.assertEqual(lvl, 115)

    def test_wick_through_level_does_not_exit(self) -> None:
        path = [(140, 130), (130, 110), (110, 100), (100, 108), (108, 115), (115, 95), (95, 90)]
        b = bars_from(path)
        b.append(Bar(b[-1].end, 90, 125, 89, 110, 15))   # wick to 125 above the 115 level, close 110 below it
        out, lvl = body_swing.check("SHORT", 100.0, b[2].end, b, [12.0] * len(b), 1.0)
        self.assertEqual(lvl, 115)
        self.assertFalse(out)

    def test_pre_entry_swing_only_if_beyond_entry(self) -> None:
        sw = [(T0, "H", 120.0), (T0 + timedelta(minutes=30), "H", 90.0)]
        self.assertIsNone(body_swing.exit_level("SHORT", 100.0, T0 + timedelta(minutes=45), sw, T0 + timedelta(hours=2)))
        sw2 = [(T0, "H", 120.0)]
        self.assertEqual(body_swing.exit_level("SHORT", 100.0, T0 + timedelta(minutes=45), sw2, T0 + timedelta(hours=2)), 120.0)


if __name__ == "__main__":
    unittest.main()


class CmvRunnerD5Tests(unittest.TestCase):
    """The live CMV path (engine_runner) with the D5 switches on, on the existing runner test harness."""

    def setUp(self) -> None:
        d5.REGISTRY.clear()

    def _enter(self, r, side="LONG", lots=4):
        import asyncio

        from cmv.decision import Decision

        d = Decision("ENTER", side, "test entry", lots, 7950.0, {"atr": 25.0, "spread_method": "carrymom"})
        with mock.patch("cmv.decision.on_bar", return_value=d):
            return asyncio.run(r.evaluate_symbol("CRUDEOILM"))

    def test_alone_cmv_entry_is_blocked(self) -> None:
        from tests.test_live_only import AT_BAR, StubFeed, runner

        with mock.patch.dict(os.environ, {"D5_ENABLED": "true"}):
            r = runner(StubFeed(AT_BAR))
            self._enter(r)
        self.assertEqual(r.redis_client.list_open_positions(symbol="CRUDEOILM"), [])

    def test_confirmed_cmv_entry_opens_capped_lots_without_targets(self) -> None:
        import engine_runner
        from tests.test_live_only import AT_BAR, StubFeed, runner

        d5.REGISTRY.record("REJ", "CRUDEOILM", "LONG", AT_BAR - timedelta(minutes=30))
        with mock.patch.dict(os.environ, {"D5_ENABLED": "true", "CMV_EXIT": "body_swing"}), \
                mock.patch.object(engine_runner, "CMV_MAX_LOTS", 2):
            r = runner(StubFeed(AT_BAR))
            self._enter(r, lots=4)
        pos = r.redis_client.list_open_positions(symbol="CRUDEOILM")[0]
        self.assertEqual((pos.side, pos.lots), ("LONG", 2))
        self.assertGreater(float(pos.target_price), 50000)   # no fixed target in body-swing mode

    def test_body_swing_mode_has_no_atr_trail(self) -> None:
        import asyncio

        from tests.test_live_only import AT_BAR, StubFeed, runner

        d5.REGISTRY.record("REJ", "CRUDEOILM", "LONG", AT_BAR - timedelta(minutes=30))
        with mock.patch.dict(os.environ, {"D5_ENABLED": "true", "CMV_EXIT": "body_swing"}):
            feed = StubFeed(AT_BAR)
            r = runner(feed)
            self._enter(r, lots=2)
            stop0 = float(r.redis_client.list_open_positions(symbol="CRUDEOILM")[0].stop_loss)
            later = AT_BAR + timedelta(minutes=1)
            r._clock = lambda: later.astimezone(timezone.utc)
            feed.now = later
            feed.fetch_quotes = lambda tsyms: {t: {"ltp": 8200.0, "timestamp": later.isoformat()} for t in tsyms}
            asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        pos = r.redis_client.list_open_positions(symbol="CRUDEOILM")[0]
        self.assertAlmostEqual(float(pos.stop_loss), stop0)   # the stop did not trail; exits come from 15m closes



class StrBodySwingTests(unittest.TestCase):
    """STR_EXIT=body_swing inside the live rule-book runner: a 15m close through the body swing closes the trade."""

    def test_close_through_the_swing_closes_the_str_trade(self) -> None:
        from core import paper_trader
        from rulebooks import signals as sg
        from tests.test_rulebooks import make

        rb, events, main, clock = make("str")
        start = datetime.now(IST_TZ).replace(second=0, microsecond=0) - timedelta(hours=3)
        bars = bars_from([(140, 130), (130, 110), (110, 100), (100, 105), (105, 145)], start)
        with mock.patch.dict(os.environ, {"STR_EXIT": "body_swing", "BODY_SWING_ATR": "0.5", "D5_ENABLED": "false"}):
            p = paper_trader.open_position(redis_client=rb.books["str"], journal=rb.o.journal, symbol="CRUDEOILM",
                                           side="SHORT", ltp=100.0, stop_points=300.0, lots=3, atr=20.0,
                                           bar_ts=bars[2].start.isoformat(), reason="test", context={"engine": "STR"},
                                           strategy_tag="str|SHORT|test|90|80")
            self.assertEqual(len(rb.positions("str", "CRUDEOILM")), 1)
            rb._bars["CRUDEOILM"] = bars
            rb._manage_str(p, 140.0, bars[-1].end)            # live price: no targets / trail, the far stop holds
            self.assertEqual(len(rb.positions("str", "CRUDEOILM")), 1)
            clock["now"] = bars[-1].end + timedelta(seconds=6)
            rb._on_bar_str("CRUDEOILM", bars, sg.atr_series(bars), 145.0, clock["now"])
        self.assertEqual(rb.positions("str", "CRUDEOILM"), [])
        closed = rb.books["str"].list_closed_trades()
        self.assertEqual(closed[-1]["exit_reason"], "BODY_SWING_EXIT")

from datetime import timezone  # noqa: E402  (used by the runner tests above)


class RejFilterTests(unittest.TestCase):
    """REJ_FILTER: rejection only after a 2-4 ATR move against the trade from the open, stop >= 1 ATR away."""

    def _day(self, open_, wick_bar, confirm_close):
        from cmv.bars import Bar as B
        t = datetime(2026, 11, 16, 11, 0, tzinfo=IST_TZ)
        o, h, l, c = wick_bar
        return [B(t, open_, open_ + 1, 95, 96, 15), B(t + timedelta(minutes=15), 96, 97, 85, 86, 15),
                B(t + timedelta(minutes=30), o, h, l, c, 15),
                B(t + timedelta(minutes=45), c, confirm_close + 2, c - 1, confirm_close, 15)]

    def _sigs(self, day, env):
        from rulebooks import signals as sg
        with mock.patch.dict(os.environ, {"REJ_STOP_BUFFER_ATR": "0", **env}):
            return [s.side for s in sg.rejection_signals(day, [10.0] * len(day))]

    def test_off_keeps_the_live_rule(self) -> None:
        day = self._day(125, (86, 87, 72, 80), 88)                        # 5.3 ATR fall from the open
        self.assertEqual(self._sigs(day, {"REJ_FILTER": "false"}), ["LONG"])

    def test_two_to_four_atr_against_passes(self) -> None:
        day = self._day(100, (86, 87, 72, 80), 88)                        # 2.8 ATR fall, stop 71 -> 1.7 ATR risk
        self.assertEqual(self._sigs(day, {"REJ_FILTER": "true"}), ["LONG"])

    def test_runaway_move_is_skipped(self) -> None:
        day = self._day(125, (86, 87, 72, 80), 88)                        # 5.3 ATR fall: a trend day
        self.assertEqual(self._sigs(day, {"REJ_FILTER": "true"}), [])

    def test_tight_stop_is_skipped(self) -> None:
        day = self._day(100, (76, 78, 72, 77), 79)                        # stop 71 only 0.8 ATR from 79
        self.assertEqual(self._sigs(day, {"REJ_FILTER": "false"}), ["LONG"])
        self.assertEqual(self._sigs(day, {"REJ_FILTER": "true"}), [])
