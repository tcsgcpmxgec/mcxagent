"""Outside drivers of crude, live: WTI, Brent, USDINR, dollar index, VIX, US equity futures.

MCX crude follows NYMEX WTI x USDINR. This module measures how those have moved over the last 15 minutes, 1 hour
and 4 hours and stores a compact copy in every journal cycle, so the daily analysis can test what actually leads MCX.

Source: Yahoo Finance public chart API (unofficial). IMPORTANT: its futures quotes can be delayed by 10+ minutes, so
this is for measurement and context, NOT for live entries. The refresh runs on its own daemon thread: a slow or
unreachable source can never delay a trading cycle. If a source fails it is reported UNAVAILABLE; nothing is filled in.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Any, Callable, Final
from urllib.parse import quote
from urllib.request import Request, urlopen

from core.global_markets import Bar, _at_or_before, _pct, parse_chart

logger = logging.getLogger("mcxagent.drivers")

INSTRUMENTS: Final[dict[str, str]] = {
    "WTI": "CL=F", "BRENT": "BZ=F", "USDINR": "USDINR=X", "DXY": "DX-Y.NYB", "VIX": "^VIX", "SPX_FUT": "ES=F",
}
URL: Final[str] = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=15m&range=2d"
TIMEOUT_S: Final[float] = 6.0
REFRESH_S: Final[float] = 120.0
STALE_AFTER_MIN: Final[float] = 90.0   # a quote older than this (market closed, weekend) is flagged STALE


def http_fetch(sym: str) -> bytes:
    req = Request(URL.format(sym=quote(sym)), headers={"User-Agent": "Mozilla/5.0 (mcxagent)"})
    with urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 (fixed https host)
        return resp.read()


def _move(bars: list[Bar], minutes: int) -> float | None:
    last = bars[-1]
    ref = _at_or_before(bars, last.ts - timedelta(minutes=minutes))
    return _pct(last.close, ref.close) if ref else None


def compute(series: dict[str, list[Bar]], errors: dict[str, str], now: datetime) -> dict[str, Any]:
    """Pure: measured moves per instrument, plus the WTI x USDINR (rupee crude) move."""
    inst: dict[str, Any] = {}
    for name, sym in INSTRUMENTS.items():
        bars = series.get(name)
        if not bars:
            inst[name] = {"symbol": sym, "status": "UNAVAILABLE", "error": errors.get(name, "no data")}
            continue
        age_min = (now - bars[-1].ts).total_seconds() / 60.0
        inst[name] = {"symbol": sym, "status": "OK" if age_min <= STALE_AFTER_MIN else "STALE", "last": round(bars[-1].close, 4),
                      "age_min": round(age_min, 1), "chg_15m_pct": _move(bars, 15), "chg_1h_pct": _move(bars, 60),
                      "chg_4h_pct": _move(bars, 240)}
    parity: dict[str, float | None] = {"chg_1h_pct": None, "chg_4h_pct": None}
    for key in parity:
        w, f = inst.get("WTI", {}).get(key), inst.get("USDINR", {}).get(key)
        if w is not None and f is not None:
            parity[key] = round(((1 + w / 100.0) * (1 + f / 100.0) - 1.0) * 100.0, 3)
    spread = None
    if inst.get("WTI", {}).get("last") and inst.get("BRENT", {}).get("last"):
        spread = round(inst["BRENT"]["last"] - inst["WTI"]["last"], 2)
    return {"as_of": now.isoformat(), "source": "Yahoo Finance (unofficial, quotes may be delayed 10+ min)",
            "instruments": inst, "wti_x_usdinr": parity, "brent_wti_spread_usd": spread}


def compact(view: dict[str, Any]) -> dict[str, Any]:
    """Small copy for the journal: only measured numbers."""
    if not view or "instruments" not in view:
        return {"status": view.get("status", "WARMING_UP") if view else "WARMING_UP"}
    out: dict[str, Any] = {k: {"last": v.get("last"), "m15": v.get("chg_15m_pct"), "h1": v.get("chg_1h_pct"),
                               "h4": v.get("chg_4h_pct"), "st": v.get("status")}
                           for k, v in view["instruments"].items()}
    out["parity_h1"] = view["wti_x_usdinr"]["chg_1h_pct"]
    out["parity_h4"] = view["wti_x_usdinr"]["chg_4h_pct"]
    out["brent_wti"] = view.get("brent_wti_spread_usd")
    return out


class DriversMonitor:
    """Refreshes in a background thread; `latest()` never blocks and never raises."""

    def __init__(self, fetch: Callable[[str], bytes] = http_fetch, refresh_s: float = REFRESH_S,
                 clock: Callable[[], datetime] | None = None) -> None:
        self._fetch = fetch
        self._refresh_s = refresh_s
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._view: dict[str, Any] = {"status": "WARMING_UP"}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def refresh(self) -> dict[str, Any]:
        series: dict[str, list[Bar]] = {}
        errors: dict[str, str] = {}
        for name, sym in INSTRUMENTS.items():
            try:
                series[name] = parse_chart(self._fetch(sym))
            except Exception as exc:  # noqa: BLE001 - one source failing must not stop the others
                errors[name] = f"{type(exc).__name__}: {str(exc)[:100]}"
        view = compute(series, errors, self._clock())
        with self._lock:
            self._view = view
        return view

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.refresh()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Drivers refresh failed: %s", exc)
                self._stop.wait(self._refresh_s)

        self._thread = threading.Thread(target=loop, name="mcx-drivers", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def latest(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._view)

    def compact(self) -> dict[str, Any]:
        try:
            return compact(self.latest())
        except Exception:  # noqa: BLE001
            return {"status": "ERROR"}
