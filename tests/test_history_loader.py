import tempfile
import unittest
from datetime import datetime, timedelta

import pandas as pd

from core.freshness import IST_TZ
from core.history_loader import backfill, merge_frames, records_to_frame, stored_report
from core.history_quality import quality_report
from core.history_store import HistoryStore

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=IST_TZ)
CONTRACT = {"instrument_token": 7, "tradingsymbol": "CRUDEOIL26DECFUT"}


def bars(start, n, step=5, price=8000.0):
    return [
        {"date": start + timedelta(minutes=step * i), "open": price, "high": price + 2, "low": price - 2,
         "close": price + 1, "volume": 100, "oi": 50}
        for i in range(n)
    ]


class FakeKite:
    def __init__(self, available_from, fail_on=None, token_error_on=None):
        self.available_from, self.fail_on, self.token_error_on = available_from, fail_on, token_error_on
        self.calls = []

    def historical_data(self, instrument_token, from_date, to_date, interval, continuous, oi):
        self.calls.append((from_date, to_date, continuous))
        assert (to_date - from_date).days <= 100
        if self.token_error_on and len(self.calls) == self.token_error_on:
            raise Exception("Invalid api_key or access_token")
        if self.fail_on and len(self.calls) == self.fail_on:
            raise ValueError("unexpected chunk failure")
        # one 09:00-10:00 session (13 bars) per weekday inside the window
        out, d = [], from_date.replace(hour=0, minute=0, second=0, microsecond=0)
        while d <= to_date:
            if d.weekday() < 5 and d >= self.available_from:
                out += bars(d.replace(hour=9), 13)
            d += timedelta(days=1)
        return [r for r in out if from_date <= r["date"] <= to_date]


def run(kite, store, **kw):
    return backfill(kite, store, symbol="CRUDEOIL", contract=CONTRACT, continuous=False,
                    now=NOW, sleep=lambda s: None, **kw)


class LoaderTests(unittest.TestCase):
    def test_backfill_stores_rows_with_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(local_dir=tmp)
            res = run(FakeKite(NOW - timedelta(days=30)), store, lookback_days=100)
            df = store.read(res["store_key"])
            self.assertGreater(len(df), 0)
            self.assertEqual(set(df["source"]), {"KITE_HISTORICAL"})
            self.assertEqual(set(df["contract"]), {"CRUDEOIL26DECFUT"})
            self.assertTrue(res["quality"]["ok"])

    def test_rerun_is_idempotent_and_incremental(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(local_dir=tmp)
            kite = FakeKite(NOW - timedelta(days=30))
            first = run(kite, store, lookback_days=100)
            n_calls = len(kite.calls)
            second = run(kite, store, lookback_days=100)
            self.assertEqual(second["total_rows"], first["total_rows"])
            self.assertEqual(second["quality"]["duplicates"], 0)
            self.assertEqual(len(kite.calls) - n_calls, 1)  # only the recent window is re-fetched

    def test_chunk_error_does_not_lose_other_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(local_dir=tmp)
            res = run(FakeKite(NOW - timedelta(days=500), fail_on=2), store, lookback_days=400)
            self.assertTrue(any("error" in c for c in res["chunks"]))
            self.assertGreater(res["total_rows"], 0)
            self.assertIsNone(res["aborted"])

    def test_token_error_aborts_but_keeps_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(local_dir=tmp)
            res = run(FakeKite(NOW - timedelta(days=500), token_error_on=3), store, lookback_days=400)
            self.assertIn("log in again", res["aborted"])
            self.assertGreater(res["total_rows"], 0)

    def test_merge_newer_wins_and_sorts(self):
        t = datetime(2026, 11, 16, 9, 0, tzinfo=IST_TZ)
        old = records_to_frame(bars(t, 3, price=100.0), contract="X", continuous=False, fetched_at=NOW)
        new = records_to_frame(bars(t + timedelta(minutes=5), 3, price=200.0), contract="X", continuous=False, fetched_at=NOW)
        m = merge_frames(old, new)
        self.assertEqual(len(m), 4)
        self.assertTrue(m["timestamp"].is_monotonic_increasing)
        self.assertEqual(m.iloc[1]["open"], 200.0)

    def test_report_lists_files_without_candles(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(local_dir=tmp)
            run(FakeKite(NOW - timedelta(days=30)), store, lookback_days=100)
            rep = stored_report(store)
            self.assertEqual(len(rep["files"]), 1)
            self.assertNotIn("open", str(rep).replace("opened", ""))


class QualityTests(unittest.TestCase):
    def frame(self, rows):
        return records_to_frame(rows, contract="X", continuous=False, fetched_at=NOW)

    def test_clean_data_is_ok(self):
        r = quality_report(self.frame(bars(datetime(2026, 11, 16, 9, 0, tzinfo=IST_TZ), 20)))
        self.assertTrue(r["ok"])
        self.assertEqual(r["bars_outside_session"], 0)

    def test_flags_bad_ohlc_dupes_spikes_gaps_session(self):
        t = datetime(2026, 11, 16, 9, 0, tzinfo=IST_TZ)
        rows = bars(t, 5)
        rows.append(dict(rows[0]))  # duplicate timestamp
        rows.append({"date": t + timedelta(minutes=25), "open": 8000, "high": 7990, "low": 8010, "close": 8000, "volume": 0, "oi": 1})
        rows.append({"date": t + timedelta(minutes=90), "open": 8000, "high": 8700, "low": 8000, "close": 8700, "volume": 5, "oi": 1})
        rows.append({"date": datetime(2026, 11, 15, 10, 0, tzinfo=IST_TZ), "open": 8000, "high": 8001, "low": 7999, "close": 8000, "volume": 5, "oi": 1})  # Sunday
        r = quality_report(self.frame(rows))
        self.assertFalse(r["ok"])
        self.assertEqual(r["duplicates"], 1)
        self.assertEqual(r["ohlc_invalid"], 1)
        self.assertEqual(r["zero_volume_bars"], 1)
        self.assertGreaterEqual(r["price_spikes"], 1)
        self.assertGreaterEqual(r["intraday_gaps_over_limit"], 1)
        self.assertEqual(r["bars_outside_session"], 1)

    def test_empty(self):
        self.assertFalse(quality_report(None)["ok"])


if __name__ == "__main__":
    unittest.main()


class TransientRetryTests(unittest.TestCase):
    def test_transient_timeout_is_retried_and_no_chunk_lost(self):
        from unittest import mock

        class Flaky(FakeKite):
            def historical_data(self, *a, **kw):
                if len(self.calls) == 1 and not getattr(self, "_failed", False):
                    self._failed = True
                    self.calls.append(("x", "x", False))
                    raise Exception("NetworkException: timeout")
                return super().historical_data(*a, **kw)

        with tempfile.TemporaryDirectory() as tmp, mock.patch("core.kite_retry.time.sleep"):
            store = HistoryStore(local_dir=tmp)
            res = run(Flaky(NOW - timedelta(days=500)), store, lookback_days=400)
            self.assertFalse(any("error" in c for c in res["chunks"]))
