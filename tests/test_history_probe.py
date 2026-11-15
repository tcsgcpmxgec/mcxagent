import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

from fastapi import HTTPException

from core import admin_auth
from core.freshness import IST_TZ
from core.history_probe import CHUNK_DAYS, run_history_probe

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=IST_TZ)
CONTRACTS = {"CRUDEOIL": {"instrument_token": 1, "tradingsymbol": "CRUDEOIL26DECFUT", "expiry": "2026-12-18"}}


class FakeKite:
    """Returns one candle per day, but only for the last `available_days` days; errors on request."""

    def __init__(self, available_days=45, error_for_continuous=None, token_error=False):
        self.available_days, self.error_for_continuous, self.token_error = available_days, error_for_continuous, token_error
        self.calls = []

    def historical_data(self, instrument_token, from_date, to_date, interval, continuous, oi):
        self.calls.append((from_date, to_date, continuous))
        assert (to_date - from_date).days <= CHUNK_DAYS
        if self.token_error:
            raise Exception("Invalid api_key or access_token")
        if continuous and self.error_for_continuous:
            raise Exception(self.error_for_continuous)
        out, d = [], from_date
        while d <= to_date:
            if d >= NOW - timedelta(days=self.available_days):
                out.append({"date": d, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "oi": 1})
            d += timedelta(days=1)
        return out


class ProbeTests(unittest.TestCase):
    def run_probe(self, kite):
        return run_history_probe(kite, CONTRACTS, now=NOW, sleep=lambda s: None)

    def test_chunks_never_exceed_100_days_and_cover_1095(self):
        kite = FakeKite()
        self.run_probe(kite)
        self.assertTrue(all((to - frm).days <= CHUNK_DAYS for frm, to, _ in kite.calls))
        plain = [c for c in kite.calls if not c[2]]
        self.assertEqual(len(plain), 11)
        self.assertEqual(min(f for f, _, _ in plain), NOW - timedelta(days=1095))

    def test_reports_limited_history_per_lookback(self):
        res = self.run_probe(FakeKite(available_days=45))["symbols"]["CRUDEOIL"]["modes"]["contract_only"]["lookbacks"]
        self.assertLess(res["90"]["rows"], 50)
        self.assertEqual(res["90"]["rows"], res["1095"]["rows"])
        self.assertIsNotNone(res["90"]["first_ts"])

    def test_errors_are_reported_not_raised(self):
        res = self.run_probe(FakeKite(error_for_continuous="InputException: continuous not allowed"))
        cont = res["symbols"]["CRUDEOIL"]["modes"]["continuous"]
        self.assertEqual(cont["lookbacks"]["1095"]["rows"], 0)
        self.assertTrue(cont["lookbacks"]["1095"]["errors"])

    def test_token_error_aborts_run(self):
        res = self.run_probe(FakeKite(token_error=True))
        mode = res["symbols"]["CRUDEOIL"]["modes"]["contract_only"]
        self.assertIn("log in again", mode["aborted"])
        self.assertEqual(len(mode["chunks"]), 1)

    def test_output_has_no_candles_or_secrets(self):
        text = str(self.run_probe(FakeKite()))
        self.assertNotIn("access_token", text.replace("Invalid api_key or access_token", ""))
        self.assertNotIn("'open'", text)


class AdminAuthTests(unittest.TestCase):
    def setUp(self):
        admin_auth._secret_manager_key.cache_clear()

    def test_unset_key_is_403(self):
        with mock.patch.dict(os.environ, {"ADMIN_API_KEY": ""}), mock.patch.object(admin_auth, "_secret_manager_key", return_value=""):
            with self.assertRaises(HTTPException) as c:
                admin_auth.require_admin_key("anything")
            self.assertEqual(c.exception.status_code, 403)

    def test_wrong_and_missing_key_is_403(self):
        with mock.patch.dict(os.environ, {"ADMIN_API_KEY": "right"}):
            for bad in ("wrong", None, ""):
                with self.assertRaises(HTTPException):
                    admin_auth.require_admin_key(bad)

    def test_correct_key_passes(self):
        with mock.patch.dict(os.environ, {"ADMIN_API_KEY": "right"}):
            self.assertIsNone(admin_auth.require_admin_key("right"))


if __name__ == "__main__":
    unittest.main()
