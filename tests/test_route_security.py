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

    def test_health_endpoints_are_open_and_honest(self):
        self.assertEqual(self.c.get("/healthz").status_code, 200)
        r = self.c.get("/api/health/deep")
        self.assertEqual(r.status_code, 200)
        self.assertIn("checks", r.json())


if __name__ == "__main__":
    unittest.main()
