import unittest

from core import kite_retry


class TokenException(Exception):
    pass


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.slept = []
        self.sleep = self.slept.append

    def test_transient_error_is_retried_then_succeeds(self):
        calls = []
        def fn():
            calls.append(1)
            if len(calls) < 3:
                raise OSError("Connection timed out")
            return "ok"
        self.assertEqual(kite_retry.call(fn, sleep=self.sleep), "ok")
        self.assertEqual(len(calls), 3)

    def test_gives_up_after_max_attempts_and_raises_original(self):
        calls = []
        def fn():
            calls.append(1)
            raise OSError("Too many requests")
        with self.assertRaises(OSError):
            kite_retry.call(fn, sleep=self.sleep)
        self.assertEqual(len(calls), kite_retry.MAX_ATTEMPTS)

    def test_token_error_is_never_retried(self):
        calls = []
        def fn():
            calls.append(1)
            raise TokenException("Incorrect `api_key` or `access_token`.")
        with self.assertRaises(TokenException):
            kite_retry.call(fn, sleep=self.sleep)
        self.assertEqual(len(calls), 1)

    def test_other_errors_not_retried(self):
        calls = []
        def fn():
            calls.append(1)
            raise ValueError("bad argument")
        with self.assertRaises(ValueError):
            kite_retry.call(fn, sleep=self.sleep)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
