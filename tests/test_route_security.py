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

    def test_admin_status_needs_key_and_returns_rows_with_it(self):
        self.assertEqual(self.c.get("/api/admin/status").status_code, 403)
        self.assertEqual(self.c.get("/api/admin/status", headers={"X-Admin-Key": "wrong"}).status_code, 403)
        r = self.c.get("/api/admin/status", headers={"X-Admin-Key": "test-key"})
        self.assertEqual(r.status_code, 200, r.text[:300])
        body = r.json()
        ids = {row["id"] for row in body["rows"]}
        self.assertTrue({"kite", "redis", "engine", "contracts", "costs", "winprob", "secrets"} <= ids)
        self.assertIn(body["overall"], ("OK", "WARN", "FAIL"))

    def test_pages_and_feed_are_served(self):
        self.assertIn("Engine admin", self.c.get("/admin").text)
        self.assertIn("Agent feed", self.c.get("/").text)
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
    def test_rag_grounding_has_no_statistics(self):
        from rag_knowledge import INSTITUTIONAL_MCX_CORPUS, MCXRAGKnowledgeBase

        for d in INSTITUTIONAL_MCX_CORPUS:
            self.assertEqual((d.historical_win_rate, d.avg_expectancy_r), (0.0, 0.0))
            self.assertNotRegex(d.content, r"\d+(\.\d+)?\s*%|\d+(\.\d+)?R\b")
        out = MCXRAGKnowledgeBase().query_knowledge_base(
            {"regime": "TRENDING", "cpr_width_pct": 0.2, "cpr_atr_ratio": 0.5, "cpr_is_compressed": True}
        )
        self.assertIsNone(out["composite_historical_win_rate"])
        self.assertIsNone(out["composite_historical_expectancy_r"])
        self.assertNotIn("historical_win_rate", out["historical_regime_match"])

    def test_candle_injection_endpoint_needs_key(self):
        with mock.patch.dict("os.environ", {"APP_ENV": "test", "ADMIN_API_KEY": "k"}):
            from fastapi.testclient import TestClient

            import main

            c = TestClient(main.app)
            self.assertEqual(c.post("/pubsub/candles", json={}).status_code, 403)
            self.assertEqual(c.post("/api/v1/pubsub/candles", json={}).status_code, 403)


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
