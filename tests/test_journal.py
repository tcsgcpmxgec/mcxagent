import json
import unittest
from datetime import datetime

from core.freshness import IST_TZ
from core.journal import DecisionJournal

NOW = datetime(2026, 11, 16, 10, 0, 5, tzinfo=IST_TZ)


class JournalTests(unittest.TestCase):
    def test_disabled_without_writer(self):
        j = DecisionJournal()
        j.record({"a": 1})
        self.assertEqual(j.flush(), 0)

    def test_flush_writes_jsonl_under_ist_date(self):
        out = {}
        j = DecisionJournal(writer=lambda k, b: out.__setitem__(k, b), clock=lambda: NOW)
        j.record({"event": "X", "symbol": "CRUDEOIL", "when": NOW})
        self.assertEqual(j.flush(), 1)
        (key, body), = out.items()
        self.assertTrue(key.startswith("journal/2026-11-16/100005_"))
        line = json.loads(body.strip())
        self.assertEqual(line["symbol"], "CRUDEOIL")
        self.assertIn("journal_ts", line)

    def test_auto_flush_at_threshold(self):
        out = {}
        j = DecisionJournal(writer=lambda k, b: out.__setitem__(k, b), clock=lambda: NOW, flush_every=3)
        for i in range(3):
            j.record({"i": i})
        self.assertEqual(len(out), 1)

    def test_failed_flush_keeps_entries_and_retries(self):
        calls = {"n": 0}
        stored = {}

        def writer(k, b):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("gcs down")
            stored[k] = b

        j = DecisionJournal(writer=writer, clock=lambda: NOW)
        j.record({"i": 1})
        self.assertEqual(j.flush(), 0)  # fails, no exception
        j.record({"i": 2})
        self.assertEqual(j.flush(), 2)  # retried with the new entry
        self.assertEqual(len(next(iter(stored.values())).strip().splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
