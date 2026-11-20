"""D5 decision layer (owner, 20 Nov 2026): the engines decide together. Default OFF (D5_ENABLED=false): every engine
behaves exactly as before.

With D5_ENABLED=true:
  * every engine's ENTRY signal (after its own rules and filters) is recorded here, also when D5 then blocks it;
  * CMV, STR and VER (trend-followers) may enter only when CONFIRMED: another engine signalled the SAME side for the
    same symbol within the last D5_CONFIRM_MIN minutes (default 120) of the same IST day, and no engine signalled the
    opposite side in that window;
  * SES runs as a SHADOW: its signals are recorded (they confirm the others) but it opens no trades;
  * REJ and EIA trade on their own, as before.

Evidence (research scratch, 20 Nov 2026): real MCX 74 sessions now +4,485 -> D5 +4,733 points per lot (max DD -1,035 ->
-686); 6-month PROXY -2,006 -> +3,457 (max DD -5,017 -> -1,747); both halves positive on both. CMV / STR / VER alone lose,
confirmed they win; SES lost every year 2021-2026 on the PROXY.

The record lives in process memory: a restart forgets earlier signals (at most 2 hours of history matter).
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta
from typing import Any

from core.freshness import IST_TZ

CONFIRM_BOOKS = frozenset({"CMV", "STR", "VER"})
SHADOW_BOOKS = frozenset({"SES"})


def enabled() -> bool:
    return os.getenv("D5_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def window() -> timedelta:
    try:
        m = float(os.getenv("D5_CONFIRM_MIN", "120"))
    except ValueError:
        m = 120.0
    return timedelta(minutes=m if m > 0 else 120.0)


class Registry:
    """Entry signals per symbol: (engine, side, time)."""

    def __init__(self) -> None:
        self._sig: dict[str, list[tuple[str, str, datetime]]] = {}
        self._lock = threading.Lock()

    def record(self, engine: str, symbol: str, side: str, t: datetime) -> None:
        with self._lock:
            lst = self._sig.setdefault(symbol, [])
            lst.append((engine.upper(), side.upper(), t))
            cut = t - timedelta(days=1)
            self._sig[symbol] = [x for x in lst if x[2] >= cut]

    def group(self, engine: str, symbol: str, side: str, t: datetime,
              win: timedelta | None = None) -> tuple[str, list[str], list[str]]:
        """(ALONE | CONFIRMED | CONFLICT | MIXED, engines same side, engines opposite side) in the window before t."""
        win = win or window()
        day = t.astimezone(IST_TZ).date()
        same: list[str] = []
        opp: list[str] = []
        with self._lock:
            for e, s, ti in self._sig.get(symbol, []):
                if e == engine.upper() or not (t - win <= ti <= t) or ti.astimezone(IST_TZ).date() != day:
                    continue
                (same if s == side.upper() else opp).append(e)
        g = "MIXED" if same and opp else "CONFIRMED" if same else "CONFLICT" if opp else "ALONE"
        return g, sorted(set(same)), sorted(set(opp))

    def clear(self) -> None:
        with self._lock:
            self._sig.clear()


REGISTRY = Registry()


def gate(engine: str, symbol: str, side: str, t: datetime, journal: Any = None) -> tuple[bool, str]:
    """Record the signal; (may this engine open the trade?, reason when not). Always records, even when D5 is off."""
    engine = engine.upper()
    REGISTRY.record(engine, symbol, side, t)
    if not enabled():
        return True, ""
    g, same, opp = REGISTRY.group(engine, symbol, side, t)
    allowed, why = True, ""
    if engine in SHADOW_BOOKS:
        allowed, why = False, f"D5: {engine} runs as a shadow (signal recorded, no trade)"
    elif engine in CONFIRM_BOOKS and g != "CONFIRMED":
        mins = int(window().total_seconds() // 60)
        why = (f"D5: {engine} {side} needs another engine {side} in the last {mins} min and none opposite "
               f"({g.lower()}; same: {', '.join(same) or 'none'}; opposite: {', '.join(opp) or 'none'})")
        allowed = False
    if journal is not None:
        try:
            journal.record({"event": "D5_GATE", "engine": engine, "symbol": symbol, "side": side, "time": t.isoformat(),
                            "group": g, "same": same, "opposite": opp, "allowed": allowed, "reason": why})
        except Exception:  # noqa: BLE001 - logging must never block a decision
            pass
    return allowed, why
