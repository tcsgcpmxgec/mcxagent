import unittest
from datetime import datetime, timedelta, timezone

from agents.council_orchestrator import MacroRAGStrategistAgent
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

    def test_macro_agent_vetoes_on_news(self):
        q = {"signal": "LONG", "news_veto_reason": "high-impact headline: X"}
        v = MacroRAGStrategistAgent().evaluate(q, {})
        self.assertFalse(v.approved)
        self.assertIn("high-impact headline", v.rationale)
        self.assertTrue(MacroRAGStrategistAgent().evaluate({"signal": "LONG"}, {}).approved)

    def test_term_flagging(self):
        self.assertTrue(flag_terms("Missile attack hits pipeline"))
        self.assertFalse(flag_terms("Oil prices edge higher"))


if __name__ == "__main__":
    unittest.main()
