import unittest

from ai import ledger


class FakeBlob:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def exists(self):
        return self.key in self.store

    def download_as_text(self):
        return self.store[self.key]

    def upload_from_string(self, s, content_type=None):
        self.store[self.key] = s


class FakeBucket:
    def __init__(self):
        self.store = {}

    def blob(self, key):
        return FakeBlob(self.store, key)


def review(day, *sugg):
    return {"event": "AI_DAY_REVIEW", "status": "OK", "day": day, "suggestions": [
        {"param": p, "from": f, "to": t, "why": f"why {day}", "backtest_flag": f"--set {p}={t}"} for p, f, t in sugg]}


class LedgerTests(unittest.TestCase):
    def test_accumulates_across_days_and_dedupes_a_day(self):
        led = ledger.empty()
        ledger.add_review(led, review("2026-11-18", ("stop_atr", 2.0, 2.5)))
        ledger.add_review(led, review("2026-11-18", ("stop_atr", 2.0, 2.5)))
        ledger.add_review(led, review("2026-11-19", ("stop_atr", 2.0, 2.5), ("trail_atr", 3.0, 2.5)))
        e = led["suggestions"]["stop_atr=2.5"]
        self.assertEqual((e["times_suggested"], e["first_suggested"], e["last_suggested"], e["status"]),
                         (2, "2026-11-18", "2026-11-19", "NEW"))
        self.assertEqual(len(e["whys"]), 2)
        self.assertEqual(ledger.add_review(led, {"status": "ERROR"}), [])

    def test_approval_needs_a_test_and_only_records(self):
        led = ledger.empty()
        ledger.add_review(led, review("2026-11-18", ("stop_atr", 2.0, 2.5)))
        with self.assertRaises(ValueError):
            ledger.decide(led, "stop_atr=2.5", "APPROVED", "", "t")
        with self.assertRaises(ValueError):
            ledger.decide(led, "stop_atr=2.5", "DEPLOY", "", "t")
        with self.assertRaises(KeyError):
            ledger.decide(led, "nope=1", "REJECTED", "", "t")
        ledger.attach_test(led, "stop_atr=2.5", {"verdict": "CONVINCING", "since_suggested": {"net_gain_inr": 900}})
        self.assertEqual(led["suggestions"]["stop_atr=2.5"]["status"], "TESTED")
        e = ledger.decide(led, "stop_atr=2.5", "approved", "looks good", "t")
        self.assertEqual((e["status"], e["decision"]["by"]), ("APPROVED", "owner"))

    def test_ranking_open_first_then_live_gain(self):
        led = ledger.empty()
        ledger.add_review(led, review("2026-11-18", ("stop_atr", 2.0, 2.5), ("trail_atr", 3.0, 2.5), ("breakout_n", 8, 6)))
        ledger.attach_test(led, "stop_atr=2.5", {"since_suggested": {"net_gain_inr": -200}})
        ledger.attach_test(led, "trail_atr=2.5", {"since_suggested": {"net_gain_inr": 700}})
        ledger.attach_test(led, "breakout_n=6", {"since_suggested": {"net_gain_inr": 5000}})
        ledger.decide(led, "breakout_n=6", "REJECTED", "", "t")
        self.assertEqual([e["id"] for e in ledger.ranked(led)], ["trail_atr=2.5", "stop_atr=2.5", "breakout_n=6"])

    def test_bucket_round_trip(self):
        b = FakeBucket()
        self.assertEqual(ledger.load(b), ledger.empty())
        led = ledger.empty()
        ledger.add_review(led, review("2026-11-18", ("stop_atr", 2.0, 2.5)))
        ledger.save(b, led)
        self.assertIn("stop_atr=2.5", ledger.load(b)["suggestions"])


if __name__ == "__main__":
    unittest.main()
