"""Live crude-oil news context. Only real, dated, linked headlines are ever used.

Source: Google News RSS search (public, no key). Every item carries title, link, source and the
publisher's timestamp. Nothing is generated: the context is the headlines themselves plus a
deterministic keyword flag. An LLM may later classify these same headlines, but it never invents
items, and the trade veto below does not depend on it.

Behaviour: if the feed is unreachable the status is UNAVAILABLE, nothing is vetoed, and the
journal says so (we do not pretend the news was checked).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import logging
import os
import time
from typing import Any, Callable, Final
from urllib.parse import quote
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

logger = logging.getLogger("mcxagent.news")

QUERY: Final[str] = os.getenv("NEWS_QUERY", "crude oil OR OPEC OR Brent OR WTI")
FEED_URL: Final[str] = "https://news.google.com/rss/search?q={q}%20when%3A1d&hl=en-US&gl=US&ceid=US%3Aen"
# ASSUMPTIONS (named, fixed in advance):
REFRESH_SECONDS: Final[int] = int(os.getenv("NEWS_REFRESH_SECONDS", "300"))
HIGH_IMPACT_WINDOW_MIN: Final[int] = int(os.getenv("NEWS_HIGH_IMPACT_WINDOW_MIN", "30"))
MAX_ITEMS: Final[int] = 40
FETCH_TIMEOUT_S: Final[float] = 6.0
# ASSUMPTION: after a failed fetch, headlines fetched within this long ago are still used (one bad request must not switch the veto off).
STALE_OK_SECONDS: Final[int] = int(os.getenv("NEWS_STALE_OK_SECONDS", "1800"))

# Terms that, in a crude-oil headline, usually mean a sudden move. A flag means "wait", not a direction.
HIGH_IMPACT_TERMS: Final[tuple[str, ...]] = (
    "opec", "output cut", "production cut", "sanction", "strait of hormuz", "hormuz", "pipeline",
    "refinery fire", "outage", "attack", "missile", "drone strike", "ceasefire", "war ",
    "surprise", "emergency", "embargo", "inventory", "stockpile", "crude stocks", "spr ",
    "strategic petroleum", "rate decision", "fed ", "tariff",
)


@dataclass(frozen=True, slots=True)
class Headline:
    title: str
    link: str
    source: str
    published: datetime | None
    high_impact_terms: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class NewsContext:
    status: str  # OK | UNAVAILABLE
    asof: datetime
    headlines: tuple[Headline, ...] = ()
    recent_high_impact: tuple[Headline, ...] = ()
    error: str = ""

    @property
    def veto_reason(self) -> str | None:
        if not self.recent_high_impact:
            return None
        h = self.recent_high_impact[0]
        return f"high-impact headline in last {HIGH_IMPACT_WINDOW_MIN} min: \"{h.title}\" ({h.source})"

    def to_journal(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error": self.error,
            "asof": self.asof.isoformat(),
            "recent_high_impact": [_h(h) for h in self.recent_high_impact],
            "latest": [_h(h) for h in self.headlines[:5]],
        }


def _h(h: Headline) -> dict[str, Any]:
    return {
        "title": h.title, "link": h.link, "source": h.source,
        "published": h.published.isoformat() if h.published else None,
        "terms": list(h.high_impact_terms),
    }


def flag_terms(title: str) -> tuple[str, ...]:
    low = f" {title.lower()} "
    return tuple(t.strip() for t in HIGH_IMPACT_TERMS if t in low)


def parse_rss(xml_bytes: bytes) -> list[Headline]:
    root = ET.fromstring(xml_bytes)
    out: list[Headline] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue  # never keep an item we cannot cite
        published: datetime | None = None
        raw = item.findtext("pubDate")
        if raw:
            try:
                published = parsedate_to_datetime(raw)
                if published.tzinfo is None:
                    published = published.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                published = None
        source = (item.findtext("source") or "").strip()
        out.append(Headline(title, link, source, published, flag_terms(title)))
        if len(out) >= MAX_ITEMS:
            break
    out.sort(key=lambda h: h.published or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return out


def build_context(headlines: list[Headline], now: datetime) -> NewsContext:
    cutoff = now - timedelta(minutes=HIGH_IMPACT_WINDOW_MIN)
    recent = tuple(
        h for h in headlines
        if h.high_impact_terms and h.published is not None and cutoff <= h.published <= now + timedelta(minutes=5)
    )
    return NewsContext("OK", now, tuple(headlines), recent)


def fetch_rss_bytes(url: str) -> bytes:
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (mcxagent news reader)"})
    with urlopen(req, timeout=FETCH_TIMEOUT_S) as resp:  # noqa: S310 (fixed https URL)
        return resp.read()


class NewsFeed:
    """Cached reader. `fetch` is injectable for tests."""

    def __init__(self, fetch: Callable[[str], bytes] = fetch_rss_bytes, clock: Callable[[], datetime] | None = None) -> None:
        self._fetch = fetch
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._headlines: list[Headline] = []
        self._fetched_at: float = 0.0
        self._error: str = ""
        self._good_at: float | None = None  # monotonic time of the last successful fetch

    def context(self) -> NewsContext:
        now = self._clock()
        if time.monotonic() - self._fetched_at >= REFRESH_SECONDS or self._fetched_at == 0.0:
            self._fetched_at = time.monotonic()
            try:
                self._headlines = parse_rss(self._fetch(FEED_URL.format(q=quote(QUERY))))
                self._error = ""
                self._good_at = time.monotonic()
            except Exception as exc:  # network, parse, anything
                err = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("News fetch failed: %s", err)
                if self._good_at is not None and time.monotonic() - self._good_at < STALE_OK_SECONDS:
                    logger.warning("News: keeping the headlines fetched %ds ago", int(time.monotonic() - self._good_at))
                else:
                    self._error = err
                    self._headlines = []
        if self._error:
            return NewsContext("UNAVAILABLE", now, error=self._error)
        return build_context(self._headlines, now)
