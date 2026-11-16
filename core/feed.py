"""In-memory live feed of what the engine sees and decides, newest first for the dashboard.

Small ring buffer (resets on restart; the decision journal is the permanent record). Thread-safe:
the engine loop, the position monitor and the API all touch it.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
import threading
from typing import Any, Callable, Final

from core import narrator
from core.freshness import IST_TZ

MAX_ITEMS: Final[int] = 300
HEARTBEAT_MIN: Final[int] = 15  # ASSUMPTION: say "still watching" at least this often when nothing else happened


class LiveFeed:
    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(IST_TZ))
        self._items: deque[dict[str, Any]] = deque(maxlen=MAX_ITEMS)
        self._lock = threading.Lock()
        self._seq = 0
        self._prev: dict[str, dict[str, Any]] = {}
        self._last_market: dict[str, datetime] = {}

    def add(self, kind: str, text: str, *, symbol: str = "", level: str = "info") -> bool:
        """Append a line unless it repeats the previous line of the same kind and contract."""
        with self._lock:
            for it in reversed(self._items):
                if it["kind"] == kind and it["symbol"] == symbol:
                    if it["text"] == text:
                        return False
                    break
            self._seq += 1
            self._items.append({"id": self._seq, "ts": self._clock().isoformat(), "kind": kind,
                                "symbol": symbol, "level": level, "text": text})
            return True

    def on_journal(self, entry: dict[str, Any]) -> None:
        for kind, level, symbol, text in narrator.narrate_journal(entry):
            self.add(kind, text, symbol=symbol, level=level)

    def observe(self, symbol: str, *, ltp: float, view: dict[str, Any], why: str = "") -> None:
        cur = {
            "symbol": symbol, "ltp": ltp, "atr": view.get("atr"), "trend": view.get("trend"), "curve": view.get("curve"),
            "live_spread": view.get("live_spread"), "news_flag": view.get("news_flag"), "why": why,
            "buy_trigger": ((view.get("watch") or {}).get("buy") or {}).get("trigger")
            if ((view.get("watch") or {}).get("buy") or {}).get("ready") else None,
            "sell_trigger": ((view.get("watch") or {}).get("sell") or {}).get("trigger")
            if ((view.get("watch") or {}).get("sell") or {}).get("ready") else None,
            "next_check": (view.get("watch") or {}).get("next_check"),
        }
        now = self._clock()
        lines = narrator.observe(self._prev.get(symbol), cur)
        self._prev[symbol] = cur
        added = False
        for kind, level, text in lines:
            added = self.add(kind, text, symbol=symbol, level=level) or added
        if added:
            self._last_market[symbol] = now
        elif now - self._last_market.get(symbol, now - timedelta(days=1)) >= timedelta(minutes=HEARTBEAT_MIN):
            kind, level, text = narrator.heartbeat(cur)
            self.add(kind, text + f" ({now:%H:%M})", symbol=symbol, level=level)
            self._last_market[symbol] = now

    def recent(self, *, limit: int = 60, since_id: int = 0) -> dict[str, Any]:
        with self._lock:
            items = [dict(i) for i in self._items if i["id"] > since_id]
            last = self._seq
        return {"items": list(reversed(items))[:limit], "last_id": last}
