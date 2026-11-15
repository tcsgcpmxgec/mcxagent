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
        for days_left, expected_active, expected_next in ((3, "NOV", "DEC"), (2, "DEC", "JAN"), (0, "DEC", "JAN"), (40, "NOV", "DEC")):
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


class StubQuant:
    def __init__(self, symbol):
        pass

    def evaluate_frame(self, df, symbol=None, **kw):
        return mock.Mock(to_dict=lambda: {"latest_timestamp": "bar1", "atr_14": 1.0})


class StubCouncil:
    def __init__(self):
        self.calls = 0

    def audit(self, *a, **k):
        self.calls += 1
        return {"approved": False, "decision": "REJECT", "direction": "NO_TRADE", "unanimous_consensus": False}


class StubFeed:
    def __init__(self, tick, rows, source="KITE_CONNECT_API", raises=None, active=True):
        self.session = KiteSession()
        if active:
            self.session.mark_active("t", persist=False)
        self._tick, self._rows, self.last_data_source, self._raises = tick, rows, source, raises
        self.calls = 0
        self._cached_mcx_contracts = {}

    def fetch_live_tick(self, symbol):
        self.calls += 1
        if self._raises:
            raise self._raises
        return self._tick

    def fetch_intraday_candles(self, symbol, interval="5minute"):
        return build_candle_dataframe(self._rows)


def tick_at(ts, source="KITE_CONNECT_QUOTE"):
    return {"ltp": 8000.0, "volume": 1, "oi": 1, "timestamp": ts, "source": source}


def candle_rows(last_ts):
    return [{"timestamp": last_ts, "open": 1, "high": 2, "low": 1, "close": 2, "volume": 10, "oi": 5}]


class RunnerGateTests(unittest.TestCase):
    def runner(self, feed, now):
        council = StubCouncil()
        r = engine_runner.LiveEngineRunner(
            data_feed=feed,
            redis_client=MemorystoreRedisClient(),
            council_orchestrator=council,
            dispatch_alerts=False,
            clock=lambda: now.astimezone(timezone.utc),
        )
        return r, council

    def run_eval(self, r):
        with mock.patch.object(engine_runner, "QuantEngine", StubQuant):
            return asyncio.run(r.evaluate_symbol("CRUDEOIL"))

    def test_market_closed_makes_no_calls(self):
        feed = StubFeed(tick_at(SUN_10_IST.isoformat()), candle_rows(SUN_10_IST.isoformat()))
        r, council = self.runner(feed, SUN_10_IST)
        rep = self.run_eval(r)
        self.assertEqual(rep.status, STATUS_MARKET_CLOSED)
        self.assertEqual((feed.calls, council.calls), (0, 0))

    def test_expired_session_blocks(self):
        feed = StubFeed(tick_at(MON_10_IST.isoformat()), candle_rows(MON_10_IST.isoformat()), active=False)
        r, council = self.runner(feed, MON_10_IST)
        self.assertEqual(self.run_eval(r).status, STATUS_SESSION_EXPIRED)
        self.assertEqual((feed.calls, council.calls), (0, 0))

    def test_no_live_data_blocks(self):
        feed = StubFeed(None, [], raises=NoLiveDataError("down"))
        r, council = self.runner(feed, MON_10_IST)
        self.assertEqual(self.run_eval(r).status, STATUS_NO_LIVE_DATA)
        self.assertEqual(council.calls, 0)

    def test_stale_tick_blocks_before_council(self):
        old = (MON_10_IST - timedelta(minutes=10)).isoformat()
        feed = StubFeed(tick_at(old), candle_rows((MON_10_IST - timedelta(minutes=2)).isoformat()))
        r, council = self.runner(feed, MON_10_IST)
        rep = self.run_eval(r)
        self.assertEqual(rep.status, STATUS_NO_LIVE_DATA)
        self.assertEqual(council.calls, 0)

    def test_cached_source_blocks(self):
        feed = StubFeed(
            tick_at((MON_10_IST - timedelta(seconds=5)).isoformat()),
            candle_rows((MON_10_IST - timedelta(minutes=2)).isoformat()),
            source="LOCAL_CSV_CACHE:x.csv",
        )
        r, council = self.runner(feed, MON_10_IST)
        self.assertEqual(self.run_eval(r).status, STATUS_NO_LIVE_DATA)
        self.assertEqual(council.calls, 0)

    def test_fresh_data_reaches_council_and_status_endpoint_data(self):
        feed = StubFeed(
            tick_at((MON_10_IST - timedelta(seconds=5)).isoformat()),
            candle_rows((MON_10_IST - timedelta(minutes=2)).isoformat()),
        )
        r, council = self.runner(feed, MON_10_IST)
        rep = self.run_eval(r)
        self.assertEqual(rep.status, STATUS_OK)
        self.assertEqual(council.calls, 1)
        status = r.connection_status()
        self.assertEqual(status["session_state"], "ACTIVE")
        self.assertTrue(status["market_open"])
        self.assertEqual(status["symbols"]["CRUDEOIL"]["tick_age_s"], 5.0)
        self.assertNotIn("access_token", str(status))


if __name__ == "__main__":
    unittest.main()


class RunnerJournalAndAlertDefaultTests(unittest.TestCase):
    def test_alerts_off_by_default_and_cycle_is_journaled(self):
        from core.journal import DecisionJournal

        written = {}
        journal = DecisionJournal(writer=lambda k, b: written.__setitem__(k, b))
        feed = StubFeed(
            tick_at((MON_10_IST - timedelta(seconds=5)).isoformat()),
            candle_rows((MON_10_IST - timedelta(minutes=2)).isoformat()),
        )
        with mock.patch.dict(os.environ, {"ENGINE_ALERTS_ENABLED": ""}):
            r = engine_runner.LiveEngineRunner(
                data_feed=feed, redis_client=MemorystoreRedisClient(), council_orchestrator=StubCouncil(),
                journal=journal, clock=lambda: MON_10_IST.astimezone(timezone.utc),
            )
        self.assertFalse(r.dispatch_alerts)
        with mock.patch.object(engine_runner, "QuantEngine", StubQuant):
            asyncio.run(r.run_single_cycle())
        body = "".join(written.values())
        self.assertIn("CYCLE_EVALUATED", body)
        self.assertIn('"alerts_enabled":false', body)
