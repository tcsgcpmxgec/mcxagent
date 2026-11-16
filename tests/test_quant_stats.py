import unittest

from core import quant_stats as q


class QuantStatsTests(unittest.TestCase):
    def test_folds_are_consecutive_and_equal(self):
        f = q.walk_forward([1, 1, -1, -1, 2, 2], folds=3)
        self.assertEqual([x["n"] for x in f], [2, 2, 2])
        self.assertEqual([x["avg_r"] for x in f], [1.0, -1.0, 2.0])

    def test_bootstrap_interval_brackets_the_mean_and_is_repeatable(self):
        rs = [1.0, -1.0, 0.5, -0.5, 1.5, -1.0, 0.7, 0.2] * 5
        lo, hi = q.bootstrap_ci(rs)
        self.assertLess(lo, sum(rs) / len(rs))
        self.assertGreater(hi, sum(rs) / len(rs))
        self.assertEqual((lo, hi), q.bootstrap_ci(rs))

    def test_verdicts(self):
        good = [{"n": 10, "avg_r": 0.3}] * 3
        self.assertIn("TOO FEW", q.verdict(12, 0.5, good, 0.1, 0.0))
        self.assertIn("NO EDGE", q.verdict(40, -0.1, good, -0.3, 0.0))
        self.assertIn("random", q.verdict(40, 0.1, good, 0.0, 0.2))
        mixed = [{"n": 10, "avg_r": 0.3}, {"n": 10, "avg_r": -0.2}, {"n": 10, "avg_r": -0.1}]
        self.assertIn("UNSTABLE", q.verdict(40, 0.2, mixed, 0.1, 0.0))
        self.assertTrue(q.verdict(40, 0.2, good, 0.05, 0.0).startswith("ADOPT"))
        self.assertTrue(q.verdict(40, 0.2, good, -0.05, 0.0).startswith("PROMISING"))


if __name__ == "__main__":
    unittest.main()
