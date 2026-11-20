import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from core.kite_session import (
    EXPIRY_LABEL,
    IST_TZ,
    KiteSession,
    SecretManagerTokenStore,
    SessionState,
    is_token_error,
    next_token_expiry,
)


class NotFound(Exception):
    pass


class TokenException(Exception):
    pass


class FakeSM:
    def __init__(self, exists=True, labels=None, token="tok123"):
        self.exists, self.labels, self.token = exists, labels or {}, token
        self.calls = []

    def get_secret(self, request):
        self.calls.append("get")
        if not self.exists:
            raise NotFound()
        return SimpleNamespace(labels=self.labels)

    def create_secret(self, request):
        self.calls.append("create")
        self.exists = True
        self.labels = request["secret"]["labels"]

    def add_secret_version(self, request):
        self.calls.append("add")
        self.token = request["payload"]["data"].decode()

    def update_secret(self, request):
        self.calls.append("update")
        self.labels = request["secret"]["labels"]

    def access_secret_version(self, request):
        return SimpleNamespace(payload=SimpleNamespace(data=self.token.encode()))


def ist(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=IST_TZ)


class ExpiryTests(unittest.TestCase):
    def test_before_six_expires_same_day(self):
        self.assertEqual(next_token_expiry(ist(2026, 11, 16, 5, 59)), ist(2026, 11, 16, 6))

    def test_at_or_after_six_expires_next_day(self):
        self.assertEqual(next_token_expiry(ist(2026, 11, 16, 6)), ist(2026, 11, 17, 6))
        self.assertEqual(next_token_expiry(ist(2026, 11, 16, 20)), ist(2026, 11, 17, 6))


class ErrorClassTests(unittest.TestCase):
    def test_detects_token_errors(self):
        self.assertTrue(is_token_error(TokenException("x")))
        self.assertTrue(is_token_error(Exception("Invalid api_key or access_token")))
        self.assertFalse(is_token_error(Exception("network timeout")))


class StoreTests(unittest.TestCase):
    def test_save_creates_secret_when_missing(self):
        sm = FakeSM(exists=False)
        SecretManagerTokenStore("p", client=sm).save("abc", ist(2026, 11, 17, 6))
        self.assertEqual(sm.calls, ["get", "create", "add", "update"])
        self.assertEqual(sm.token, "abc")
        self.assertIn(EXPIRY_LABEL, sm.labels)

    def test_load_ignores_expired_token(self):
        now = ist(2026, 11, 16, 12)
        past = str(int((now - timedelta(hours=1)).timestamp()))
        sm = FakeSM(labels={EXPIRY_LABEL: past})
        self.assertIsNone(SecretManagerTokenStore("p", client=sm).load(now))

    def test_load_returns_unexpired_token(self):
        now = ist(2026, 11, 16, 12)
        future = str(int((now + timedelta(hours=5)).timestamp()))
        sm = FakeSM(labels={EXPIRY_LABEL: future})
        self.assertEqual(SecretManagerTokenStore("p", client=sm).load(now), "tok123")

    def test_load_without_label_returns_none(self):
        self.assertIsNone(SecretManagerTokenStore("p", client=FakeSM()).load())


class SessionTests(unittest.TestCase):
    def test_single_alert_until_relogin(self):
        alerts = []
        s = KiteSession(alert_fn=alerts.append)
        s.mark_active("t", persist=False)
        self.assertTrue(s.record_error(TokenException("bad")))
        self.assertTrue(s.record_error(TokenException("bad again")))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(s.state, SessionState.EXPIRED)
        s.mark_active("new", persist=False)
        self.assertEqual(s.state, SessionState.ACTIVE)
        s.record_error(TokenException("bad"))
        self.assertEqual(len(alerts), 2)

    def test_non_token_error_does_not_expire(self):
        s = KiteSession()
        s.mark_active("t", persist=False)
        self.assertFalse(s.record_error(Exception("timeout")))
        self.assertEqual(s.state, SessionState.ACTIVE)

    def test_expires_after_six_am(self):
        now = {"t": ist(2026, 11, 16, 20)}
        s = KiteSession(clock=lambda: now["t"])
        s.mark_active("t", persist=False)
        self.assertTrue(s.is_active)
        now["t"] = ist(2026, 11, 17, 6, 1)
        self.assertFalse(s.is_active)
        self.assertEqual(s.state, SessionState.EXPIRED)

    def test_restore_uses_stored_token(self):
        now = ist(2026, 11, 16, 12)
        sm = FakeSM(labels={EXPIRY_LABEL: str(int((now + timedelta(hours=3)).timestamp()))})
        s = KiteSession(store=SecretManagerTokenStore("p", client=sm), clock=lambda: now)
        self.assertTrue(s.restore())
        self.assertEqual(s.restored_token, "tok123")
        self.assertEqual(s.state, SessionState.ACTIVE)

    def test_persist_failure_does_not_raise(self):
        class Boom:
            def save(self, *a):
                raise RuntimeError("denied")

        s = KiteSession(store=Boom())
        s.mark_active("t")
        self.assertEqual(s.state, SessionState.ACTIVE)

    def test_snapshot_has_no_token(self):
        s = KiteSession()
        s.mark_active("secret-token", persist=False)
        self.assertNotIn("secret-token", str(s.snapshot()))


if __name__ == "__main__":
    unittest.main()


class FeedIntegrationTests(unittest.TestCase):
    def test_token_rejection_expires_session_and_stops_kite_use(self):
        import tempfile

        from data_feed import KiteDataFeed

        class DeadKite:
            def quote(self, keys):
                raise TokenException("Invalid api_key or access_token")

            def instruments(self, exchange):
                return [{"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "CRUDEOIL26DECFUT",
                         "instrument_token": 1, "expiry": "2099-12-18"}]

        alerts = []
        sess = KiteSession(alert_fn=alerts.append)
        with tempfile.TemporaryDirectory() as tmp:
            feed = KiteDataFeed(
                api_key="k", api_secret="s", access_token="t",
                cache_dir=tmp, kite_client=DeadKite(), session=sess,
            )
            self.assertEqual(sess.state, SessionState.ACTIVE)
            with self.assertRaises(Exception) as ctx:
                feed.fetch_live_tick("CRUDEOIL")
            self.assertEqual(type(ctx.exception).__name__, "NoLiveDataError")
            self.assertEqual(sess.state, SessionState.EXPIRED)
            self.assertEqual(len(alerts), 1)
            self.assertIsNone(feed.kite)

    def test_try_reload_session_restores_fresh_secret_and_rate_limits(self):
        import os
        import tempfile
        from unittest import mock

        from data_feed import KiteDataFeed

        now = ist(2026, 11, 20, 9, 10)
        past = str(int((now - timedelta(hours=3)).timestamp()))
        future = str(int((now + timedelta(hours=10)).timestamp()))
        sm = FakeSM(labels={EXPIRY_LABEL: past}, token="old_tok")
        sess = KiteSession(store=SecretManagerTokenStore("p", client=sm), clock=lambda: now)
        empty_loader = SimpleNamespace(
            load=lambda: SimpleNamespace(broker_api_key="k", broker_api_secret="s", broker_access_token="")
        )
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BROKER_ACCESS_TOKEN": ""}, clear=False):
            feed = KiteDataFeed(
                api_key="k", api_secret="s", access_token="", cache_dir=tmp,
                session=sess, secret_loader=empty_loader,
            )
            self.assertFalse(feed.session.is_active)
            # First reload finds expired token -> returns False
            self.assertFalse(feed.try_reload_session(min_interval_s=30.0))
            # Update Secret Manager with fresh token; rate-limit suppresses immediate re-check
            sm.labels = {EXPIRY_LABEL: future}
            sm.token = "fresh_tok"
            self.assertFalse(feed.try_reload_session(min_interval_s=30.0))
            # Once interval passes (min_interval_s=0), reload succeeds and clears caches
            feed._instruments_cached_date = "2026-11-19"
            self.assertTrue(feed.try_reload_session(min_interval_s=0.0))
            self.assertTrue(feed.session.is_active)
            self.assertEqual(feed.access_token, "fresh_tok")
            self.assertIsNone(feed._instruments_cached_date)

    def test_premarket_check_alerts_before_open_and_reloads_when_ready(self):
        import asyncio
        import tempfile

        from data_feed import KiteDataFeed
        from engine_runner import LiveEngineRunner, STATUS_MARKET_CLOSED
        from services.redis_client import MemorystoreRedisClient

        t_pre = ist(2026, 11, 20, 8, 30)  # Friday 08:30 IST (pre-market)
        alerts = []
        sm = FakeSM(labels={EXPIRY_LABEL: str(int((t_pre - timedelta(hours=2)).timestamp()))}, token="stale")
        sess = KiteSession(store=SecretManagerTokenStore("p", client=sm), alert_fn=alerts.append, clock=lambda: t_pre)

        with tempfile.TemporaryDirectory() as tmp:
            feed = KiteDataFeed(api_key="k", api_secret="s", access_token="stale", cache_dir=tmp, session=sess)
            # Simulate yesterday's token expiring at 06:00 IST today while process stayed alive overnight
            sess.expires_at = ist(2026, 11, 20, 6, 0)
            rc = MemorystoreRedisClient()
            rc.initialize_paper_ledger(force_reset=True)
            runner = LiveEngineRunner(
                symbols=["CRUDEOILM"], data_feed=feed, redis_client=rc,
                respect_market_hours=True, clock=lambda: t_pre,
            )
            rep = asyncio.run(runner.evaluate_symbol("CRUDEOILM"))
            self.assertEqual(rep["status"], STATUS_MARKET_CLOSED)
            self.assertEqual(sess.state, SessionState.EXPIRED)
            self.assertEqual(len(alerts), 1)  # Alert fired at 08:30 BEFORE 09:00 open!

    def test_price_stream_reset_closes_socket_and_clears_cache(self):
        from types import SimpleNamespace
        from cmv.ticks import PriceStream

        closed_calls = []

        class FakeTicker:
            def stop_retry(self):
                closed_calls.append("stop_retry")

            def close(self):
                closed_calls.append("close")

            def stop(self):
                closed_calls.append("STOP_SHOULD_NOT_BE_CALLED")

        feed = SimpleNamespace(api_key="k", access_token="tok1")
        stream = PriceStream(feed)
        stream._ticker = FakeTicker()
        stream._ws_token = "tok1"
        stream._cache[123] = (7900.0, ist(2026, 11, 20, 9, 15))
        stream.reset_for_new_session()
        self.assertEqual(closed_calls, ["stop_retry", "close"])
        self.assertEqual(stream._cache, {})
