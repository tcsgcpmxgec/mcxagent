import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import engine_runner
from core.freshness import (
    IST_TZ,
    STATUS_MARKET_CLOSED,
    STATUS_NO_LIVE_DATA,
    STATUS_OK,
    STATUS_SESSION_EXPIRED,
    check_freshness,
    interval_minutes,
    parse_timestamp,
)
from core.kite_session import KiteSession
from data_feed import KiteDataFeed, NoLiveDataError, build_candle_dataframe
from services.redis_client import MemorystoreRedisClient

MON_10_IST = datetime(2026, 11, 16, 10, 0, tzinfo=IST_TZ)
SUN_10_IST = datetime(2026, 11, 15, 10, 0, tzinfo=IST_TZ)


def fresh_kwargs(now, **over):
    kw = dict(
        tick_ts=(now - timedelta(seconds=10)).isoformat(),
        tick_source="KITE_CONNECT_QUOTE",
        last_candle_ts=(now - timedelta(minutes=3)).isoformat(),
        candle_source="KITE_CONNECT_API",
        interval="5minute",
        now=now,
    )
    kw.update(over)
    return kw


class FreshnessTests(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(check_freshness(**fresh_kwargs(MON_10_IST)).status, STATUS_OK)

    def test_stale_tick(self):
        r = check_freshness(**fresh_kwargs(MON_10_IST, tick_ts=(MON_10_IST - timedelta(seconds=120)).isoformat()))
        self.assertEqual(r.status, STATUS_NO_LIVE_DATA)

    def test_tick_exactly_at_limit_is_ok_and_just_over_is_not(self):
        at = (MON_10_IST - timedelta(seconds=90)).isoformat()
        over = (MON_10_IST - timedelta(seconds=91)).isoformat()
        self.assertTrue(check_freshness(**fresh_kwargs(MON_10_IST, tick_ts=at)).ok)
        self.assertFalse(check_freshness(**fresh_kwargs(MON_10_IST, tick_ts=over)).ok)

    def test_stale_candle(self):
        r = check_freshness(**fresh_kwargs(MON_10_IST, last_candle_ts=(MON_10_IST - timedelta(minutes=11)).isoformat()))
        self.assertEqual(r.status, STATUS_NO_LIVE_DATA)

    def test_cached_sources_rejected(self):
        self.assertFalse(check_freshness(**fresh_kwargs(MON_10_IST, candle_source="LOCAL_CSV_CACHE:x.csv")).ok)
        self.assertFalse(check_freshness(**fresh_kwargs(MON_10_IST, tick_source="LOCAL_CSV_CACHE:x.csv")).ok)

    def test_missing_or_bad_timestamps_fail_closed(self):
        self.assertFalse(check_freshness(**fresh_kwargs(MON_10_IST, tick_ts="")).ok)
        self.assertFalse(check_freshness(**fresh_kwargs(MON_10_IST, last_candle_ts="garbage")).ok)

    def test_naive_timestamp_is_ist(self):
        naive = datetime(2026, 11, 16, 9, 59, 50)
        self.assertEqual(parse_timestamp(naive).utcoffset(), timedelta(hours=5, minutes=30))
        self.assertTrue(check_freshness(**fresh_kwargs(MON_10_IST, tick_ts=naive)).ok)

    def test_interval_minutes(self):
        self.assertEqual(interval_minutes("5minute"), 5)
        self.assertEqual(interval_minutes("15minute"), 15)
        self.assertEqual(interval_minutes("minute"), 1)


class FeedLiveOnlyTests(unittest.TestCase):
    def test_no_session_raises_instead_of_using_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            feed = KiteDataFeed(api_key="", api_secret="", access_token="", cache_dir=tmp, session=KiteSession())
            with self.assertRaises(NoLiveDataError):
                feed.fetch_intraday_candles("CRUDEOIL")
            with self.assertRaises(NoLiveDataError):
                feed.fetch_live_tick("CRUDEOIL")
            self.assertEqual(feed.last_data_source, "NO_LIVE_DATA")

    def test_test_env_still_allows_seeded_data(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"APP_ENV": "test"}):
            feed = KiteDataFeed(api_key="", api_secret="", access_token="", cache_dir=tmp, session=KiteSession())
            self.assertFalse(feed.fetch_intraday_candles("CRUDEOIL").empty)

    def test_contract_resolution_fails_without_kite(self):
        with tempfile.TemporaryDirectory() as tmp:
            feed = KiteDataFeed(api_key="", api_secret="", access_token="", cache_dir=tmp, session=KiteSession())
            with self.assertRaises(NoLiveDataError):
                feed.resolve_active_mcx_contract("CRUDEOIL")

    def test_roll_rule_skips_contract_expiring_within_window(self):
        today = datetime.now(IST_TZ).date()
        near = (today + timedelta(days=2)).isoformat()
        far = (today + timedelta(days=30)).isoformat()
        kite = mock.MagicMock()
        kite.instruments.return_value = [
            {"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "NEAR", "instrument_token": 1, "expiry": near},
            {"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "FAR", "instrument_token": 2, "expiry": far},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            feed = KiteDataFeed(api_key="k", api_secret="s", access_token="t", cache_dir=tmp, kite_client=kite, session=KiteSession())
            c = feed.resolve_active_mcx_contract("CRUDEOIL")
        self.assertEqual(c["tradingsymbol"], "FAR")
        self.assertEqual(c["days_to_expiry"], 30)

    def test_rolls_to_next_contract_after_the_window_and_reports_it(self):
        today = datetime.now(IST_TZ).date()
        mk = lambda ts, tok, days: {"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": ts, "instrument_token": tok,
                                    "expiry": (today + timedelta(days=days)).isoformat()}
        # one roll rule for the system (cmv.contracts): 5 trading days before expiry
        for days_left, expected_active, expected_next in ((3, "DEC", "JAN"), (2, "DEC", "JAN"), (0, "DEC", "JAN"), (40, "NOV", "DEC")):
            kite = mock.MagicMock()
            kite.instruments.return_value = [mk("NOV", 1, days_left), mk("DEC", 2, days_left + 30), mk("JAN", 3, days_left + 60)]
            with tempfile.TemporaryDirectory() as tmp:
                feed = KiteDataFeed(api_key="k", api_secret="s", access_token="t", cache_dir=tmp, kite_client=kite, session=KiteSession())
                self.assertEqual(feed.resolve_active_mcx_contract("CRUDEOIL")["tradingsymbol"], expected_active, days_left)
                self.assertEqual(feed.next_mcx_contract("CRUDEOIL")["tradingsymbol"], expected_next, days_left)

    def test_no_next_contract_listed_returns_none(self):
        kite = mock.MagicMock()
        kite.instruments.return_value = [{"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "ONLY",
                                          "instrument_token": 1, "expiry": "2099-12-18"}]
        with tempfile.TemporaryDirectory() as tmp:
            feed = KiteDataFeed(api_key="k", api_secret="s", access_token="t", cache_dir=tmp, kite_client=kite, session=KiteSession())
            self.assertIsNone(feed.next_mcx_contract("CRUDEOIL"))

    def test_empty_history_raises(self):
        kite = mock.MagicMock()
        kite.instruments.return_value = [
            {"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "X", "instrument_token": 1, "expiry": "2099-12-18"}
        ]
        kite.historical_data.return_value = []
        with tempfile.TemporaryDirectory() as tmp:
            feed = KiteDataFeed(api_key="k", api_secret="s", access_token="t", cache_dir=tmp, kite_client=kite, session=KiteSession())
            with self.assertRaises(NoLiveDataError):
                feed.fetch_intraday_candles("CRUDEOIL")


def _dump(today):
    mk = lambda ts, tok, days: {"name": "CRUDEOILM", "instrument_type": "FUT", "tradingsymbol": ts, "instrument_token": tok,
                                "expiry": (today + timedelta(days=days)).isoformat(), "lot_size": 1}
    return [mk("M26DEC", 11, 30), mk("M27JAN", 12, 60), mk("M27FEB", 13, 90)]


def bars_15m(end, n, start_price=8000.0, step=0.0):
    """n closed 15-minute bars ending at `end` (IST), oldest first."""
    rows = []
    for i in range(n):
        t = end - timedelta(minutes=15 * (n - i))
        p = start_price + step * i
        rows.append({"timestamp": t, "open": p, "high": p + 5, "low": p - 5, "close": p, "volume": 10})
    return rows


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def to_dict(self, orient="records"):
        return list(self.rows)


class StubFeed:
    """Kite stand-in: instruments dump, quotes for M1/M2, candles by token. Records every call."""

    def __init__(self, now, *, active=True, quote_age_s=2, quotes_fail=False, m1_rows=None, m2_rows=None, days=None):
        self.now, self.calls = now, []
        self.api_key = self.access_token = ""  # no WebSocket in tests: REST quotes
        self.session = mock.Mock(is_active=active, state=mock.Mock(value="ACTIVE" if active else "EXPIRED"),
                                 snapshot=lambda: {"session_state": "ACTIVE" if active else "EXPIRED"})
        self.quote_age_s, self.quotes_fail = quote_age_s, quotes_fail
        end = engine_runner.last_bar_end(now, 15)
        self.m1_rows = m1_rows if m1_rows is not None else bars_15m(end, 80)
        self.m2_rows = m2_rows if m2_rows is not None else bars_15m(end, 80, start_price=7950.0)
        self.days = days if days is not None else [
            {"timestamp": now - timedelta(days=30 - i), "open": 8000, "high": 8010, "low": 7990, "close": 8000, "volume": 1}
            for i in range(30)]

    def mcx_instruments(self):
        self.calls.append("instruments")
        return _dump(self.now.date())

    def fetch_quotes(self, tsyms):
        self.calls.append("quote")
        if self.quotes_fail:
            raise NoLiveDataError("Kite quote failed: ReadTimeout")
        ts = (self.now - timedelta(seconds=self.quote_age_s)).isoformat()
        return {t: {"ltp": 8000.0 if t == "M26DEC" else 7950.0, "timestamp": ts} for t in tsyms}

    def fetch_intraday_candles(self, sym, *, interval, instrument_token, from_date=None, to_date=None, **kw):
        self.calls.append(f"candles:{instrument_token}:{interval}")
        if interval == "day":
            return Rows(self.days)
        return Rows(self.m1_rows if instrument_token == 11 else self.m2_rows)


AT_BAR = MON_10_IST + timedelta(seconds=10)  # 10s after the 09:45-10:00 bar closed


def runner(feed, now=AT_BAR, journal=None):
    from core.journal import DecisionJournal

    return engine_runner.LiveEngineRunner(data_feed=feed, redis_client=MemorystoreRedisClient(), journal=journal or DecisionJournal(),
                                          clock=lambda: now.astimezone(timezone.utc))


class RunnerGateTests(unittest.TestCase):
    def test_market_closed_makes_no_calls(self):
        feed = StubFeed(SUN_10_IST)
        rep = asyncio.run(runner(feed, now=SUN_10_IST).evaluate_symbol("CRUDEOILM"))
        self.assertEqual(rep["status"], STATUS_MARKET_CLOSED)
        self.assertEqual(feed.calls, [])

    def test_expired_session_blocks(self):
        feed = StubFeed(AT_BAR, active=False)
        rep = asyncio.run(runner(feed).evaluate_symbol("CRUDEOILM"))
        self.assertEqual(rep["status"], STATUS_SESSION_EXPIRED)
        self.assertEqual(feed.calls, [])

    def test_quote_failure_blocks(self):
        rep = asyncio.run(runner(StubFeed(AT_BAR, quotes_fail=True)).evaluate_symbol("CRUDEOILM"))
        self.assertEqual(rep["status"], STATUS_NO_LIVE_DATA)

    def test_stale_quote_blocks_before_any_decision(self):
        feed = StubFeed(AT_BAR, quote_age_s=200)
        rep = asyncio.run(runner(feed).evaluate_symbol("CRUDEOILM"))
        self.assertEqual(rep["status"], STATUS_NO_LIVE_DATA)
        self.assertIn("stale", rep["status_reason"])
        self.assertFalse(any(c.startswith("candles") for c in feed.calls))

    def test_missing_closed_bar_is_not_decided_on(self):
        feed = StubFeed(AT_BAR, m1_rows=bars_15m(MON_10_IST - timedelta(minutes=15), 80))  # newest bar is 15 min old
        r = runner(feed)
        rep = asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        self.assertEqual(rep["status"], STATUS_NO_LIVE_DATA)
        self.assertNotIn("CRUDEOILM", r._last_bar)

    def test_fresh_data_decides_once_per_bar_and_journals_the_curve(self):
        records = []
        j = mock.Mock(record=records.append, flush=lambda: 0, add_listener=lambda fn: None, enabled=True)
        feed = StubFeed(AT_BAR)
        r = runner(feed, journal=j)
        rep = asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        self.assertEqual(rep["status"], "OK")
        self.assertEqual((rep["m1"], rep["m2"], rep["live_spread"]), ("M26DEC", "M27JAN", 50.0))
        events = [e["event"] for e in records]
        self.assertIn("CURVE_CONTRACTS", events)
        self.assertEqual(events.count("CMV_DECISION"), 1)
        bar = next(e for e in records if e["event"] == "CURVE_BAR")
        self.assertEqual((bar["m1_close"], bar["m2_close"], bar["spread"]), (8000.0, 7950.0, 50.0))
        dec = next(e for e in records if e["event"] == "CMV_DECISION")
        for k in ("action", "reason", "trend", "spread", "curve", "atr", "lots"):
            self.assertIn(k, dec)
        asyncio.run(r.evaluate_symbol("CRUDEOILM"))  # same bar: no second decision
        self.assertEqual([e["event"] for e in records].count("CMV_DECISION"), 1)
        self.assertEqual(r.connection_status()["symbols"]["CRUDEOILM"]["active_contract"], "M26DEC")


    def test_connection_status_reports_tick_age_that_the_dashboard_reads(self):
        from core.admin_status import FRESH_TICK_S
        from core.journal import DecisionJournal
        from core.today import build_today

        clock = {"now": AT_BAR}
        r = engine_runner.LiveEngineRunner(data_feed=StubFeed(AT_BAR), redis_client=MemorystoreRedisClient(),
                                           journal=DecisionJournal(),
                                           clock=lambda: clock["now"].astimezone(timezone.utc))
        self.assertIsNone(r.connection_status()["symbols"]["CRUDEOILM"]["tick_age_s"])  # no tick yet
        asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        clock["now"] = AT_BAR + timedelta(seconds=7)
        conn = r.connection_status()
        self.assertEqual(conn["symbols"]["CRUDEOILM"]["tick_age_s"], 7.0)
        today = build_today(closed_trades=[], open_positions=[], baseline_capital_inr=20000.0, market_open=True,
                            kite={"session_state": "ACTIVE"}, redis_backend="IN_MEMORY_FALLBACK", news={}, runner={"last_cycle_at": clock["now"].isoformat(), "running": True},
                            connection=conn, now=clock["now"])
        gate = next(g for g in today["gates"] if g["id"] == "data")
        self.assertEqual((gate["ok"], gate["detail"]), (True, "fresh ticks"))
        clock["now"] = AT_BAR + timedelta(seconds=FRESH_TICK_S + 30)  # engine stopped: the age keeps growing
        self.assertGreater(r.connection_status()["symbols"]["CRUDEOILM"]["tick_age_s"], FRESH_TICK_S)


class RunnerTradeTests(unittest.TestCase):
    def enter(self, r, side="LONG", lots=2, stop=7950.0):
        from cmv.decision import Decision

        d = Decision("ENTER", side, "test entry", lots, stop, {"atr": 25.0, "spread_method": "carrymom"})
        with mock.patch("cmv.decision.on_bar", return_value=d):
            return asyncio.run(r.evaluate_symbol("CRUDEOILM"))

    def test_enter_opens_a_sized_paper_position_without_a_target(self):
        r = runner(StubFeed(AT_BAR))
        self.enter(r)
        pos = r.redis_client.list_open_positions(symbol="CRUDEOILM")[0]
        self.assertEqual((pos.side, pos.lots), ("LONG", 2))
        self.assertAlmostEqual(float(pos.entry_price), 8001.0)            # ltp 8000 + 1 pt slippage
        self.assertAlmostEqual(float(pos.stop_loss), 8001.0 - 50.0)        # same stop distance as the decision
        self.assertGreater(float(pos.target_price), 50000)                 # no fixed target
        self.assertTrue(pos.strategy_tag.startswith("cmv"))

    def test_trail_moves_the_stop_then_stop_closes(self):
        feed = StubFeed(AT_BAR)
        r = runner(feed)
        self.enter(r)
        later = AT_BAR + timedelta(minutes=1)
        r._clock = lambda: later.astimezone(timezone.utc)
        feed.now = later
        feed.fetch_quotes = lambda tsyms: {t: {"ltp": 8200.0 if t == "M26DEC" else 8150.0, "timestamp": later.isoformat()} for t in tsyms}
        asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        pos = r.redis_client.list_open_positions(symbol="CRUDEOILM")[0]
        self.assertAlmostEqual(float(pos.stop_loss), 8200.0 - 3.0 * 25.0)  # 3 ATR trail behind the best price
        feed.fetch_quotes = lambda tsyms: {t: {"ltp": 8100.0, "timestamp": later.isoformat()} for t in tsyms}
        asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        self.assertEqual(r.redis_client.list_open_positions(symbol="CRUDEOILM"), [])
        self.assertEqual(r.redis_client.list_closed_trades()[-1]["exit_reason"], "TRAILING_STOP")

    def test_flatten_time_closes(self):
        feed = StubFeed(AT_BAR)
        r = runner(feed)
        self.enter(r)
        late = datetime(2026, 11, 16, 23, 16, tzinfo=IST_TZ)
        r._clock = lambda: late.astimezone(timezone.utc)
        feed.now = late
        asyncio.run(r.evaluate_symbol("CRUDEOILM"))
        self.assertEqual(r.redis_client.list_closed_trades()[-1]["exit_reason"], "END_OF_DAY_FLATTEN")


if __name__ == "__main__":
    unittest.main()
