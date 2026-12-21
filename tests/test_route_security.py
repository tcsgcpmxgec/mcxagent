import unittest
from unittest import mock


class RouteSecurityTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict("os.environ", {"APP_ENV": "test", "ADMIN_API_KEY": "test-key"})
        patcher.start()
        self.addCleanup(patcher.stop)
        from fastapi.testclient import TestClient

        import main

        self.c = TestClient(main.app)

    def test_state_changing_routes_need_key(self):
        for path in ("/api/broker/execute", "/api/kite/session", "/api/engine/run-cycle",
                     "/routines/pre-market", "/routines/post-market",
                     "/api/admin/pre-market-report", "/api/admin/daily-close"):
            r = self.c.post(path, json={})
            self.assertEqual(r.status_code, 403, path)
            r = self.c.post(path, json={}, headers={"X-Admin-Key": "wrong"})
            self.assertIn(r.status_code, (401, 403), path)

    def test_report_read_needs_key(self):
        self.assertEqual(self.c.get("/api/admin/report").status_code, 403)

    def test_admin_status_is_read_only_and_needs_no_key(self):
        r = self.c.get("/api/admin/status")
        self.assertEqual(r.status_code, 200, r.text[:300])
        body = r.json()
        ids = {row["id"] for row in body["rows"]}
        self.assertTrue({"kite", "redis", "engine", "contracts", "costs", "settings", "secrets"} <= ids)
        self.assertIn(body["overall"], ("OK", "WARN", "FAIL"))
        self.assertNotIn("test-key", r.text)
        # actions stay protected
        self.assertEqual(self.c.post("/api/admin/pre-market-report").status_code, 403)

    def test_pages_and_feed_are_served(self):
        self.assertIn("Engine admin", self.c.get("/admin").text)
        page = self.c.get("/").text
        self.assertIn("Engine feed", page)
        self.assertIn("Watchdog", page)
        self.assertNotIn("council audit", page.lower())
        f = self.c.get("/api/v1/feed")
        self.assertEqual(f.status_code, 200)
        self.assertIn("items", f.json())
        t = self.c.get("/api/v1/today").json()
        self.assertIn(t["state"], ("TRADING", "IN A TRADE", "OBSERVING ONLY", "NOT OBSERVING"))

    def test_health_endpoints_are_open_and_honest(self):
        self.assertEqual(self.c.get("/healthz").status_code, 200)
        r = self.c.get("/api/health/deep")
        self.assertEqual(r.status_code, 200)
        self.assertIn("checks", r.json())


if __name__ == "__main__":
    unittest.main()


class NoInventedStatsTests(unittest.TestCase):
    def test_council_and_candle_injection_routes_are_gone(self):
        with mock.patch.dict("os.environ", {"APP_ENV": "test", "ADMIN_API_KEY": "k"}):
            from fastapi.testclient import TestClient

            import main

            c = TestClient(main.app)
            for path in ("/pubsub/candles", "/api/v1/pubsub/candles", "/api/council/audit", "/api/council/deliberate"):
                self.assertEqual(c.post(path, json={}, headers={"X-Admin-Key": "k"}).status_code, 404, path)

    def test_watchdog_without_a_stored_backtest_says_so(self):
        with mock.patch.dict("os.environ", {"APP_ENV": "test", "ADMIN_API_KEY": "k"}):
            from fastapi.testclient import TestClient

            import main

            r = TestClient(main.app).get("/api/v1/watchdog")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["verdict"].startswith("NO_BACKTEST"))


class RedisHonestyTests(unittest.TestCase):
    def test_in_memory_fallback_is_reported(self):
        from services.redis_client import MemorystoreRedisClient

        rc = MemorystoreRedisClient(host="127.0.0.1", port=1)  # nothing listens here
        self.assertEqual(rc.backend, "IN_MEMORY_FALLBACK")

    def test_brief_warns_on_fallback(self):
        from datetime import datetime, timedelta, timezone

        from core import daily_jobs

        rep = daily_jobs.pre_market_brief(now=datetime(2026, 11, 16, 8, 45, tzinfo=timezone(timedelta(hours=5, minutes=30))),
                                          session={"session_state": "ACTIVE"}, contracts={}, levels={}, news={"status": "OK"},
                                          redis_backend="IN_MEMORY_FALLBACK")
        self.assertTrue(any("in-memory fallback" in w for w in rep["warnings"]))



class TelegramWebhookFailClosedTests(unittest.TestCase):
    def test_missing_webhook_secret_is_rejected(self):
        from telegram_webhook import TelegramControlService

        service = TelegramControlService(webhook_secret="")
        with mock.patch.dict("os.environ", {"TELEGRAM_WEBHOOK_SECRET": ""}):
            self.assertFalse(service.verify_webhook_secret(None))
            self.assertFalse(service.verify_webhook_secret("attacker-supplied-value"))

    def test_configured_webhook_secret_must_match(self):
        from telegram_webhook import TelegramControlService

        service = TelegramControlService(webhook_secret="expected-secret")
        self.assertTrue(service.verify_webhook_secret("expected-secret"))
        self.assertFalse(service.verify_webhook_secret(None))
        self.assertFalse(service.verify_webhook_secret("wrong-secret"))


    def test_webhook_routes_reject_missing_secret(self):
        with mock.patch.dict("os.environ", {
            "APP_ENV": "test",
            "ADMIN_API_KEY": "test-key",
            "TELEGRAM_WEBHOOK_SECRET": "",
        }):
            for path in ("/api/telegram/webhook", "/telegram/webhook", "/api/v1/telegram/webhook"):
                response = self.c.post(path, json={"message": {"text": "/status"}})
                self.assertEqual(response.status_code, 403, path)

    def test_required_redis_does_not_fall_back_to_memory(self):
        from services.redis_client import MemorystoreRedisClient

        with mock.patch.dict("os.environ", {
            "APP_ENV": "production",
            "REQUIRE_REDIS": "true",
            "REDIS_HOST": "",
        }):
            client = MemorystoreRedisClient(host="127.0.0.1", port=1)
            with self.assertRaises(RuntimeError):
                _ = client.client
