"""Overnight / US market behaviour for the pre-market brief.

MCX crude follows NYMEX WTI x USDINR, and trades with US risk tone and the dollar. This module reads
real quotes (Yahoo Finance chart API: unofficial but public), computes measured moves and applies
fixed, named rules. If a source is unreachable the instrument is reported UNAVAILABLE and nothing
is filled in: no default or remembered price is ever used.

Everything is relative to the previous MCX close, because that is the gap MCX will have to make up.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import json
import logging
import math
import os
from typing import Any, Callable, Final
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

logger = logging.getLogger("mcxagent.global_markets")

NY: Final[ZoneInfo] = ZoneInfo("America/New_York")
URL: Final[str] = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=15m&range=5d"
TIMEOUT_S: Final[float] = 6.0

INSTRUMENTS: Final[dict[str, str]] = {
    "WTI": "CL=F", "BRENT": "BZ=F", "USDINR": "USDINR=X", "DXY": "DX-Y.NYB",
    "SPX_FUT": "ES=F", "NASDAQ_FUT": "NQ=F", "VIX": "^VIX", "US10Y": "^TNX",
}
# ASSUMPTIONS (named, fixed in advance; they label moves, they do not predict prices)
CRUDE_MOVE_PCT: Final[float] = 0.5      # beyond this the overnight crude move counts as UP/DOWN
CRUDE_LARGE_PCT: Final[float] = 1.5
EQUITY_MOVE_PCT: Final[float] = 0.7
VIX_JUMP_PCT: Final[float] = 5.0
DOLLAR_MOVE_PCT: Final[float] = 0.4
INR_MOVE_PCT: Final[float] = 0.3
GAP_PCT: Final[float] = 0.4             # implied MCX gap beyond this is called a gap up/down
MAX_QUOTE_AGE_H: Final[float] = 30.0    # older than this (e.g. weekend) is flagged stale, still shown


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float


def parse_chart(payload: bytes | str) -> list[Bar]:
    data = json.loads(payload)
    res = (data.get("chart") or {}).get("result")
    if not res:
        raise ValueError(f"no chart result: {(data.get('chart') or {}).get('error')}")
    r = res[0]
    q = (r.get("indicators", {}).get("quote") or [{}])[0]
    bars: list[Bar] = []
    for i, t in enumerate(r.get("timestamp") or []):
        try:
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        except (KeyError, IndexError):
            continue
        if None in (o, h, l, c):
            continue
        bars.append(Bar(datetime.fromtimestamp(int(t), tz=timezone.utc), float(o), float(h), float(l), float(c)))
    if not bars:
        raise ValueError("chart has no complete bars")
    return bars


def http_fetch(sym: str) -> bytes:
    req = Request(URL.format(sym=quote(sym)), headers={"User-Agent": "Mozilla/5.0 (mcxagent)"})
    with urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 (fixed https host)
        return resp.read()


def _at_or_before(bars: list[Bar], ts: datetime) -> Bar | None:
    prior = [b for b in bars if b.ts <= ts]
    return prior[-1] if prior else None


def _pct(new: float, old: float) -> float | None:
    return round((new / old - 1.0) * 100.0, 3) if old else None


def _bar_vol_pct(bars: list[Bar]) -> float | None:
    rets = [math.log(b.close / a.close) for a, b in zip(bars, bars[1:]) if a.close > 0 and b.close > 0]
    if len(rets) < 8:
        return None
    mean = sum(rets) / len(rets)
    return round(math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)) * 100.0, 4)


def summarize(bars: list[Bar], now: datetime, ref_ts: datetime) -> dict[str, Any]:
    """Measured moves for one instrument. `ref_ts` = previous MCX close."""
    last = bars[-1]
    age_h = (now - last.ts).total_seconds() / 3600.0
    ref = _at_or_before(bars, ref_ts)
    b4 = _at_or_before(bars, last.ts - timedelta(hours=4))
    b24 = _at_or_before(bars, last.ts - timedelta(hours=24))
    w24 = [b for b in bars if b.ts > last.ts - timedelta(hours=24)]
    prev24 = [b for b in bars if last.ts - timedelta(hours=48) < b.ts <= last.ts - timedelta(hours=24)]
    hi, lo = max(b.high for b in w24), min(b.low for b in w24)
    v_now, v_prev = _bar_vol_pct(w24), _bar_vol_pct(prev24)
    return {
        "status": "OK" if age_h <= MAX_QUOTE_AGE_H else "STALE",
        "last": round(last.close, 4), "last_bar_utc": last.ts.isoformat(), "age_hours": round(age_h, 1),
        "ref_price": round(ref.close, 4) if ref else None,
        "chg_since_mcx_close_pct": _pct(last.close, ref.close) if ref else None,
        "chg_4h_pct": _pct(last.close, b4.close) if b4 else None,
        "chg_24h_pct": _pct(last.close, b24.close) if b24 else None,
        "range_24h_pct": _pct(hi, lo),
        "position_in_24h_range": round((last.close - lo) / (hi - lo), 2) if hi > lo else None,
        "bar_volatility_pct": v_now,
        "volatility_vs_prior_day": round(v_now / v_prev, 2) if v_now and v_prev else None,
    }


def last_us_cash_session(bars: list[Bar], now: datetime) -> dict[str, Any] | None:
    """OHLC of the most recent completed US cash session (09:30-16:00 New York) found in the bars."""
    by_day: dict[Any, list[Bar]] = {}
    for b in bars:
        n = b.ts.astimezone(NY)
        if n.weekday() < 5 and time(9, 30) <= n.time() < time(16, 0):
            by_day.setdefault(n.date(), []).append(b)
    now_ny = now.astimezone(NY)
    for d in sorted(by_day, reverse=True):
        if d == now_ny.date() and now_ny.time() < time(16, 0):
            continue  # still in progress
        day = by_day[d]
        o, c = day[0].open, day[-1].close
        hi, lo = max(b.high for b in day), min(b.low for b in day)
        return {
            "date": d.isoformat(), "open": round(o, 4), "close": round(c, 4), "high": round(hi, 4), "low": round(lo, 4),
            "change_pct": _pct(c, o), "close_position_in_range": round((c - lo) / (hi - lo), 2) if hi > lo else None,
        }
    return None


def classify(m: dict[str, dict[str, Any]], gap_pct: float | None) -> dict[str, Any]:
    """Fixed rules over measured moves. Missing inputs give 'UNKNOWN', never a guess."""
    def mv(name: str, key: str = "chg_since_mcx_close_pct") -> float | None:
        v = m.get(name, {})
        return v.get(key) if v.get("status") in ("OK", "STALE") else None

    factors: list[str] = []
    wti, es, vix, dxy, inr = mv("WTI"), mv("SPX_FUT"), mv("VIX"), mv("DXY"), mv("USDINR")

    crude = "UNKNOWN"
    if wti is not None:
        crude = "UP" if wti >= CRUDE_MOVE_PCT else "DOWN" if wti <= -CRUDE_MOVE_PCT else "FLAT"
        size = "LARGE" if abs(wti) >= CRUDE_LARGE_PCT else "NORMAL"
        factors.append(f"WTI {wti:+.2f}% since the MCX close ({size} move)")
    risk = "UNKNOWN"
    if es is not None:
        if es <= -EQUITY_MOVE_PCT and (vix is not None and vix >= VIX_JUMP_PCT):
            risk = "RISK_OFF"
        elif es >= EQUITY_MOVE_PCT and (vix is None or vix < VIX_JUMP_PCT):
            risk = "RISK_ON"
        else:
            risk = "MIXED"
        factors.append(f"US equity futures {es:+.2f}%" + (f", VIX {vix:+.1f}%" if vix is not None else ""))
    dollar = "UNKNOWN"
    if dxy is not None:
        dollar = "STRONG" if dxy >= DOLLAR_MOVE_PCT else "WEAK" if dxy <= -DOLLAR_MOVE_PCT else "STABLE"
        factors.append(f"Dollar index {dxy:+.2f}%")
    rupee = "UNKNOWN"
    if inr is not None:
        rupee = "WEAKER" if inr >= INR_MOVE_PCT else "STRONGER" if inr <= -INR_MOVE_PCT else "STABLE"
        factors.append(f"USDINR {inr:+.2f}% (rupee {rupee.lower()})")

    gap = "UNKNOWN"
    if gap_pct is not None:
        gap = "GAP_UP" if gap_pct >= GAP_PCT else "GAP_DOWN" if gap_pct <= -GAP_PCT else "NEAR_FLAT"
    conflicts: list[str] = []
    if crude == "UP" and risk == "RISK_OFF":
        conflicts.append("crude up while US risk is off: move may be supply-driven, expect less follow-through")
    if crude == "DOWN" and risk == "RISK_ON":
        conflicts.append("crude down while US risk is on: weakness looks crude-specific")
    if crude == "UP" and dollar == "STRONG":
        conflicts.append("crude up against a stronger dollar: unusual, treat the move with caution")
    return {"crude_tone": crude, "us_risk_tone": risk, "dollar": dollar, "rupee": rupee,
            "implied_mcx_open": gap, "factors": factors, "conflicts": conflicts}


def us_session_clock(now: datetime) -> dict[str, Any]:
    """Is the US cash session open, and when is the next open/close in IST (DST handled)."""
    from core.freshness import IST_TZ

    n = now.astimezone(NY)
    d = n.date()
    if n.weekday() >= 5 or n.time() >= time(16, 0):
        d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
    open_ny = datetime.combine(d, time(9, 30), tzinfo=NY)
    close_ny = datetime.combine(d, time(16, 0), tzinfo=NY)
    is_open = n.weekday() < 5 and time(9, 30) <= n.time() < time(16, 0)
    return {
        "us_cash_open_now": is_open,
        "next_us_cash_session_date": d.isoformat(),
        "next_us_open_ist": open_ny.astimezone(IST_TZ).strftime("%a %H:%M"),
        "next_us_close_ist": close_ny.astimezone(IST_TZ).strftime("%a %H:%M"),
    }


def build_view(
    now: datetime, prior_mcx_close: datetime | None, fetch: Callable[[str], bytes] = http_fetch,
) -> dict[str, Any]:
    """Full US/overnight view. `prior_mcx_close` is the last stored MCX bar time (None -> 24h ago, flagged)."""
    ref_assumed = prior_mcx_close is None
    ref = prior_mcx_close or (now - timedelta(hours=24))
    series: dict[str, list[Bar]] = {}
    out: dict[str, dict[str, Any]] = {}
    for name, sym in INSTRUMENTS.items():
        try:
            series[name] = parse_chart(fetch(sym))
            out[name] = {"symbol": sym, **summarize(series[name], now, ref)}
        except Exception as exc:
            out[name] = {"symbol": sym, "status": "UNAVAILABLE", "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
            logger.warning("Global market %s unavailable: %s", name, exc)

    gap_inr = gap_pct = None
    if "WTI" in series and "USDINR" in series:
        w_now, f_now = series["WTI"][-1].close, series["USDINR"][-1].close
        w_ref, f_ref = _at_or_before(series["WTI"], ref), _at_or_before(series["USDINR"], ref)
        if w_ref and f_ref:
            parity_now, parity_ref = w_now * f_now, w_ref.close * f_ref.close
            gap_inr, gap_pct = round(parity_now - parity_ref, 2), _pct(parity_now, parity_ref)
    spread = None
    if out.get("WTI", {}).get("last") and out.get("BRENT", {}).get("last"):
        spread = round(out["BRENT"]["last"] - out["WTI"]["last"], 2)

    available = [k for k, v in out.items() if v["status"] in ("OK", "STALE")]
    return {
        "generated_at": now.isoformat(), "source": "Yahoo Finance chart API (15m bars, 5 days)",
        "reference": {"previous_mcx_close": ref.isoformat(), "assumed_24h_ago": ref_assumed},
        "available": available, "unavailable": [k for k in out if k not in available],
        "instruments": out,
        "implied_mcx_move": {"parity_gap_inr_per_bbl": gap_inr, "parity_gap_pct": gap_pct,
                             "note": "WTI x USDINR now versus at the previous MCX close; excludes premium and duty."},
        "brent_wti_spread_usd": spread,
        "last_us_cash_session": {k: last_us_cash_session(series[k], now) for k in ("WTI", "SPX_FUT") if k in series},
        "us_clock": us_session_clock(now),
        "behaviour": classify(out, gap_pct),
    }
