import unittest
from datetime import datetime, timedelta, timezone

from core.news import NewsFeed, build_context, flag_terms, parse_rss

NOW = datetime(2026, 11, 16, 9, 0, tzinfo=timezone.utc)


def rss(items):
    body = "".join(
        f"<item><title>{t}</title><link>{l}</link><source>{s}</source><pubDate>{p}</pubDate></item>"
        for t, l, s, p in items
    )
    return f"<rss><channel>{body}</channel></rss>".encode()


def rfc(dt):
    return dt.strftime("%a, %d %b %Y %H:%M:%S GMT")


class NewsTests(unittest.TestCase):
    def test_flags_and_parse(self):
        xml = rss([
            ("OPEC announces surprise output cut", "https://x/1", "Reuters", rfc(NOW - timedelta(minutes=10))),
            ("Oil steady ahead of data", "https://x/2", "AP", rfc(NOW - timedelta(minutes=5))),
            ("No link item", "", "AP", rfc(NOW)),
        ])
        items = parse_rss(xml)
        self.assertEqual(len(items), 2)  # uncitable item dropped
        ctx = build_context(items, NOW)
        self.assertEqual(len(ctx.recent_high_impact), 1)
        self.assertIn("OPEC announces", ctx.veto_reason)

    def test_old_high_impact_headline_does_not_veto(self):
        xml = rss([("OPEC announces surprise output cut", "https://x/1", "Reuters", rfc(NOW - timedelta(hours=3)))])
        self.assertIsNone(build_context(parse_rss(xml), NOW).veto_reason)

    def test_fetch_failure_is_unavailable_not_veto(self):
        def boom(url):
            raise OSError("no network")
        ctx = NewsFeed(fetch=boom, clock=lambda: NOW).context()
        self.assertEqual(ctx.status, "UNAVAILABLE")
        self.assertIsNone(ctx.veto_reason)

    def test_feed_caches_between_calls(self):
        calls = []
        def fetch(url):
            calls.append(1)
            return rss([])
        feed = NewsFeed(fetch=fetch, clock=lambda: NOW)
        feed.context(); feed.context()
        self.assertEqual(len(calls), 1)

    def test_falls_back_to_bing_and_backs_off_after_a_429(self):
        import core.news as news
        calls = []
        def fetch(url):
            calls.append("google" if "google" in url else "bing")
            if "google" in url:
                raise OSError("HTTP Error 429: Too Many Requests")
            return rss([("Oil jumps", "https://x/2", "Reuters", rfc(NOW - timedelta(minutes=5)))])
        feed = NewsFeed(fetch=fetch, clock=lambda: NOW)
        self.assertEqual(feed.context().status, "OK")
        self.assertEqual((calls, feed.source), (["google", "bing"], "bing"))
        feed._fetched_at = 0.0  # force the next refresh
        feed.context()
        self.assertEqual(calls[2:], ["bing"])  # google is skipped during the back-off
        self.assertGreater(news.RATE_LIMIT_BACKOFF_S, 0)

    def test_term_flagging(self):
        self.assertTrue(flag_terms("Missile attack hits pipeline"))
        self.assertFalse(flag_terms("Oil prices edge higher"))


if __name__ == "__main__":
    unittest.main()


class StaleNewsTests(unittest.TestCase):
    def _feed(self, behaviours):
        calls = iter(behaviours)

        def fetch(url):
            b = next(calls)
            if isinstance(b, Exception):
                raise b
            return b

        return NewsFeed(fetch=fetch, clock=lambda: NOW)

    def _good(self):
        return rss([("OPEC announces surprise output cut", "https://x/1", "Reuters", rfc(NOW - timedelta(minutes=10)))])

    def test_one_failed_fetch_keeps_recent_headlines(self):
        import core.news as news
        feed = self._feed([self._good(), TimeoutError("slow")])
        self.assertEqual(feed.context().status, "OK")
        feed._fetched_at = 0.0  # force a refetch
        ctx = feed.context()
        self.assertEqual(ctx.status, "OK")
        self.assertTrue(ctx.veto_reason)  # the earlier high-impact headline still counts

    def test_failure_with_no_history_is_unavailable(self):
        feed = self._feed([TimeoutError("down")])
        self.assertEqual(feed.context().status, "UNAVAILABLE")

    def test_failure_after_the_stale_window_is_unavailable(self):
        import core.news as news
        old = news.STALE_OK_SECONDS
        news.STALE_OK_SECONDS = 0
        try:
            feed = self._feed([self._good(), TimeoutError("slow")])
            feed.context()
            feed._fetched_at = 0.0
            self.assertEqual(feed.context().status, "UNAVAILABLE")
        finally:
            news.STALE_OK_SECONDS = old
