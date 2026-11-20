"""Tests for Day-Trend gap fixes (Gap 1 continuous daily, DayTrend, STR close-align, CTB counter-day)
and the 1-slot AUTO_ALL / AUTO_ALL_5 multi-engine live/paper-mirror router."""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import unittest
from unittest import mock

from cmv.bars import Bar
from core.day_trend import evaluate_day_trend
from core.freshness import IST_TZ
from core.live_orders import KiteLiveOrderManager
from ctb.config import CtbConfig
from ctb.decision import on_bar as ctb_on_bar
from data_feed import KiteDataFeed
from rulebooks import signals


def _make_bars(closes: list[float], start: datetime, step_min: int = 15, spread: float = 8.0) -> list[Bar]:
    out: list[Bar] = []
    for idx, c in enumerate(closes):
        t = start + timedelta(minutes=idx * step_min)
        o = closes[idx - 1] if idx else c
        hi = max(o, c) + spread
        lo = min(o, c) - spread
        out.append(Bar(t, o, hi, lo, c, step_min))
    return out


class _JournalStub:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def record(self, ev: dict) -> None:
        self.events.append(dict(ev))


class _FeedStub:
    class _Sess:
        is_active = True
        state = type("S", (), {"value": "ACTIVE"})()

    def __init__(self, ltp: float = 6000.0) -> None:
        self.session = self._Sess()
        self.kite = None
        self._ltp = ltp

    def resolve_active_mcx_contract(self, sym: str) -> dict:
        return {"tradingsymbol": f"{sym}26DECFUT", "instrument_token": 111}

    def fetch_live_tick(self, sym: str):
        return type("T", (), {"ltp": self._ltp})()


class DayTrendTests(unittest.TestCase):
    def test_evaluate_day_trend_up_down_flat(self) -> None:
        d1 = datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ)
        d2 = datetime(2026, 11, 20, 9, 0, tzinfo=IST_TZ)
        prev = [Bar(d1, 6000.0, 6020.0, 5980.0, 6000.0, 15)]

        # Rising day above PDC (6000) with rising VWAP slope > 0.1 * ATR (ATR=20 -> thr=2)
        up_bars = prev + _make_bars([6005, 6012, 6020, 6030, 6042, 6055], d2)
        dt_up = evaluate_day_trend(up_bars, atr=20.0)
        self.assertEqual(dt_up.direction, "UP")
        self.assertEqual(dt_up.pdc, 6000.0)

        # Falling day below PDC (6000) with falling VWAP slope
        dn_bars = prev + _make_bars([5995, 5988, 5980, 5970, 5958, 5945], d2)
        dt_dn = evaluate_day_trend(dn_bars, atr=20.0)
        self.assertEqual(dt_dn.direction, "DOWN")

        # Sideways / choppy day around PDC -> FLAT
        flat_bars = prev + _make_bars([6002, 5999, 6001, 5998, 6000, 6001], d2)
        dt_flat = evaluate_day_trend(flat_bars, atr=20.0)
        self.assertEqual(dt_flat.direction, "FLAT")

    def test_daily_bars_pdc_overrides_fallback(self) -> None:
        d2 = datetime(2026, 11, 20, 9, 0, tzinfo=IST_TZ)
        daily_bars = [Bar(datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ), 6100, 6120, 6080, 6100, 1440)]
        # Intraday rising from 6000 -> 6055, but STILL below yesterday's close (6100) -> FLAT
        bars = _make_bars([6000, 6010, 6020, 6030, 6042, 6055], d2)
        dt = evaluate_day_trend(bars, atr=20.0, daily_bars=daily_bars)
        self.assertEqual(dt.pdc, 6100.0)
        self.assertEqual(dt.direction, "FLAT")

    def test_str_close_align_blocks_stale_crossover(self) -> None:
        start = datetime(2026, 11, 18, 9, 0, tzinfo=IST_TZ)
        # First 40 bars low (5800), next 19 bars high (6000) so MA20 > MA60, then last bar plunges below MA20 (5900)
        closes = [5800.0] * 40 + [6000.0] * 19 + [5900.0]
        bars = _make_bars(closes, start)
        # Legacy mode (close_align=False): MA20 (~5995) > MA60 (~5865) -> UP even though close crashed to 5900
        self.assertEqual(signals.structure_trend(bars, close_align=False), "UP")
        # Close-aligned mode: close (5900) < MA20 (~5995) -> None (blocks stale LONG)
        self.assertIsNone(signals.structure_trend(bars, close_align=True))
        # Env toggle respected
        with mock.patch.dict(os.environ, {"STR_CLOSE_ALIGN": "true"}):
            self.assertIsNone(signals.structure_trend(bars))
        # Clean uptrend where close > MA20 > MA60 passes
        bars_ok = _make_bars([5800.0] * 40 + [6000.0] * 19 + [6050.0], start)
        self.assertEqual(signals.structure_trend(bars_ok, close_align=True), "UP")

    def test_ctb_block_counter_day_rejects_long_in_down_day(self) -> None:
        d1 = datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ)
        d2 = datetime(2026, 11, 20, 9, 0, tzinfo=IST_TZ)
        # Build prior-day + strong down-day bars, ending with a bullish pin bar
        prev = _make_bars([6200.0] * 25, d1)
        dn = _make_bars([6190, 6175, 6160, 6145, 6130, 6115, 6100, 6085, 6070, 6055], d2)
        # Add a synthetic bullish engulfing candidate on a strong DOWN day
        pin = Bar(d2 + timedelta(minutes=10 * 15), 6050.0, 6062.0, 6000.0, 6058.0, 15)
        bars = prev + dn + [pin]
        now = pin.end
        cfg = CtbConfig(block_counter_day=True, pin_confirm=False)
        with mock.patch("ctb.decision.detect_all") as det:
            from ctb.patterns import PatternSignal

            det.return_value = [PatternSignal("PIN_BAR", "LONG", 6000.0, 6000.0, 6062.0, True, "bullish pin")]
            dec = ctb_on_bar(bars, [], None, now, cfg)
        self.assertEqual(dec.action, "SKIP")
        self.assertIn("CTB_BLOCK_COUNTER_DAY", dec.reason)


class ContinuousDailyFeedTests(unittest.TestCase):
    def test_daily_interval_uses_continuous_true_and_falls_back(self) -> None:
        calls: list[dict] = []

        class _FakeKite:
            def __init__(self, fail_cont: bool = False) -> None:
                self.fail_cont = fail_cont

            def historical_data(self, **kw):
                calls.append(dict(kw))
                if self.fail_cont and kw.get("continuous"):
                    raise RuntimeError("continuous unsupported")
                return [{"date": datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ), "open": 6000, "high": 6050, "low": 5990, "close": 6040, "volume": 100, "oi": 10}]

        feed = KiteDataFeed()
        with mock.patch.object(KiteDataFeed, "kite", new_callable=mock.PropertyMock, return_value=_FakeKite(fail_cont=False)):
            feed.fetch_intraday_candles("CRUDEOILM", interval="day", instrument_token=999)
            self.assertTrue(calls[-1]["continuous"])

            feed.fetch_intraday_candles("CRUDEOILM", interval="15minute", instrument_token=999)
            self.assertFalse(calls[-1]["continuous"])

        # Fallback to continuous=False if Kite rejects continuous=True
        calls.clear()
        with mock.patch.object(KiteDataFeed, "kite", new_callable=mock.PropertyMock, return_value=_FakeKite(fail_cont=True)):
            df = feed.fetch_intraday_candles("CRUDEOILM", interval="day", instrument_token=999)
        self.assertEqual(len(df), 1)
        self.assertEqual([c["continuous"] for c in calls], [True, False])


class AutoAllRouterTests(unittest.TestCase):
    def _mgr(self, auto_engine: str = "AUTO_ALL") -> tuple[KiteLiveOrderManager, _JournalStub]:
        journal = _JournalStub()
        with mock.patch.dict(os.environ, {
            "LIVE_TRADING_ENABLED": "false",
            "TRADING_MODE": "PAPER",
            "LIVE_SYMBOL": "CRUDEOIL",
            "LIVE_LOTS": "1",
            "LIVE_AUTO_ENGINE": auto_engine,
        }, clear=False):
            mgr = KiteLiveOrderManager(
                data_feed=_FeedStub(ltp=6000.0),
                journal=journal,
                ip_fetcher=lambda: "1.2.3.4",
                clock=lambda: datetime(2026, 11, 20, 14, 0, tzinfo=IST_TZ),
            )
        return mgr, journal

    def test_auto_all_accepts_core4_and_rejects_cmv(self) -> None:
        mgr, _ = self._mgr("AUTO_ALL")
        for eng in ("SES", "STR", "REJ", "CTB"):
            self.assertTrue(mgr.accepts_entry(eng))
        self.assertFalse(mgr.accepts_entry("CMV"))

        mgr5, _ = self._mgr("AUTO_ALL_5")
        self.assertTrue(mgr5.accepts_entry("CMV"))

    def test_auto_all_1slot_ownership_and_busy_skip(self) -> None:
        mgr, journal = self._mgr("AUTO_ALL")

        # 1. SES opens the 1-lot slot
        r1 = mgr.try_auto_entry("SES", side="LONG", stop_loss=5950.0, tag="ses_1400", ltp_hint=6000.0)
        self.assertIsNotNone(r1)
        self.assertEqual(r1["action"], "OPENED")
        self.assertEqual(mgr.status()["active_owner_engine"], "SES")
        self.assertTrue(mgr.owns_active_position("SES"))
        self.assertFalse(mgr.owns_active_position("STR"))

        # 2. STR fires while SES is open -> cleanly skipped as LIVE_SLOT_BUSY (no exception, no second order)
        r2 = mgr.try_auto_entry("STR", side="SHORT", stop_loss=6050.0, tag="str_1415", ltp_hint=6010.0)
        self.assertIsNone(r2)
        self.assertTrue(any(e["event"] == "LIVE_SLOT_BUSY" and e["requesting_engine"] == "STR" and e["owner_engine"] == "SES" for e in journal.events))

        # 3. Non-owner (STR) cannot tighten SL or close SES's active position
        self.assertIsNone(mgr.try_auto_modify_stop("STR", 5980.0, reason="STR_TRAIL"))
        self.assertIsNone(mgr.try_auto_close("STR", reason="AUTO_STR_REVERSE", ltp_hint=6010.0))
        self.assertEqual(len(mgr.status()["positions"]), 1)

        # 4. Owner (SES) CAN tighten SL-M and close its own position
        mod = mgr.try_auto_modify_stop("SES", 5985.0, reason="SES_T1")
        self.assertIsNotNone(mod)
        self.assertEqual(mod["new_stop"], 5985.0)
        cls = mgr.try_auto_close("SES", reason="AUTO_SES_CANDLE_EXIT", ltp_hint=6040.0)
        self.assertIsNotNone(cls)
        self.assertEqual(cls["action"], "CLOSED")
        self.assertIsNone(mgr.status()["active_owner_engine"])
        self.assertEqual(mgr.status()["positions"], [])

        # 5. Once flat, STR immediately takes the next 1-lot trade and becomes owner
        r3 = mgr.try_auto_entry("STR", side="SHORT", stop_loss=6090.0, tag="str_1500", ltp_hint=6040.0)
        self.assertIsNotNone(r3)
        self.assertEqual(mgr.status()["active_owner_engine"], "STR")
        self.assertTrue(mgr.owns_active_position("STR"))


if __name__ == "__main__":
    unittest.main()
