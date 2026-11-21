"""Multi-Horizon Range (Month / Week / Prev-Day) + TPO POC + Session AMD (Asia / London / NY) Research & Clarity Check.

Research only: does NOT alter live Monday rules (ctb-engine / main untouched).
Self-contained: runs on both the ``research`` branch (Transitions + CMV clarity) and CTB branches (+ CTB clarity &
CTB Range/AMD/POC unlock comparison).

Computes strictly from closed bars BEFORE/UP TO the current bar (zero look-ahead):
  1. Macro ranges: Previous/Current Month H/L, Previous/Current Week H/L, Previous Day H/L/C.
  2. Market-Profile TPO POC / Value Area (works with or without volume):
       - Developing session POC (``dPOC``) from today's closed bars before the current bar (>= 4 bars)
       - Previous session POC + 70% Value Area (``pPOC``, ``pVAL``, ``pVAH``)
  3. Intraday Regional AMD State (IST):
       - Asia / India  (09:00-13:30): range vs ATR & body efficiency -> ACCUMULATION | TREND_UP | TREND_DN
       - London/Europe (13:30-18:30): candle interaction vs Asia H/L -> INSIDE_COIL | MANIP_UP | MANIP_DN |
                                      MANIP_DN_REV_UP | MANIP_UP_REV_DN | BREAK_UP_HOLD | BREAK_DN_HOLD | BOTH_SIDES_SWEEP
       - New York / US (18:30-23:15): expected distribution / continuation / chop
  4. Signal Clarity Check for any candidate LONG/SHORT signal (CTB / CMV / RuleBooks):
       - Region AMD alignment (ALIGNED / NEUTRAL / CONFLICT)
       - Day-range exhaustion (chasing bottom 15% of >= 5 ATR crash, or top 15% of >= 5 ATR surge)
       - Macro range headroom (is PDH/PDL, Week H/L, or Month H/L sitting < 1R in front of entry?)
       -> Verdict: CLEAR | CAUTION | AVOID with exact plain-English reasons.

Runs:
  Local real MCX smoke check (13-19 Nov 2026, 5 sessions — far too few to judge):
    python3 -m research.region_amd --local --out /tmp/region_amd.json
  Cloud Shell full real MCX (~70+ sessions) + PROXY 6m / 1y:
    python3 -m research.region_amd --hist ~/hist --out research/results/region_amd.json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import date, datetime, time
import json
import os
from typing import Any, Sequence

from cmv import decision as cmv_dec
from cmv.bars import Bar, atr, daily, from_rows, resample
from cmv.config import CmvConfig
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from core.freshness import IST_TZ

ASIA_END = time(13, 30)
LONDON_END = time(18, 30)
SLIP = 1.0
SYMBOL = "CRUDEOILM"
WINDOW = 400

LOCAL_FILES = (
    "tests/data_crude_15m_2026-11-13_17.json",
    "tests/data_crude_2026-11-18_5m_15m.json",
    "docs/analysis/2026-11-19_15m.json",
)


@dataclass(frozen=True, slots=True)
class RangeBox:
    label: str
    low: float
    high: float
    close: float | None = None

    @property
    def height(self) -> float:
        return max(0.0, self.high - self.low)

    def pct(self, price: float) -> float:
        """0.0 = at low, 100.0 = at high (<0 below low, >100 above high)."""
        if self.height <= 0:
            return 50.0
        return round(100.0 * (price - self.low) / self.height, 1)


@dataclass(frozen=True, slots=True)
class ProfileLevels:
    poc: float
    val: float
    vah: float


@dataclass(frozen=True, slots=True)
class RegionContext:
    bar_time: str
    price: float
    atr15: float
    session: str                    # ASIA | LONDON | NY
    day_box: RangeBox
    day_atr_mult: float
    prev_day: RangeBox | None
    cur_week: RangeBox | None
    prev_week: RangeBox | None
    cur_month: RangeBox | None
    prev_month: RangeBox | None
    asia_box: RangeBox | None
    asia_atr_mult: float
    asia_state: str                 # BUILDING | ACCUMULATION | TREND_UP | TREND_DN
    london_box: RangeBox | None
    london_state: str               # WAITING | INSIDE_COIL | MANIP_UP | MANIP_DN | MANIP_DN_REV_UP |
                                    # MANIP_UP_REV_DN | BREAK_UP_HOLD | BREAK_DN_HOLD | BOTH_SIDES_SWEEP
    dpoc: ProfileLevels | None      # developing today's TPO POC/VA (strictly prior bars)
    ppoc: ProfileLevels | None      # previous session TPO POC/VA
    expected_bias: str              # LONG | SHORT | BOTH_BREAKOUT | CHOP_EDGES | NEUTRAL
    expected_note: str


@dataclass(frozen=True, slots=True)
class ClarityReport:
    verdict: str                    # CLEAR | CAUTION | AVOID
    region_align: str               # ALIGNED | NEUTRAL | CONFLICT
    exhaustion_flag: bool
    macro_wall: str                 # "" or description of nearby macro H/L blocking < 1R
    reasons: tuple[str, ...]


def _ist_date(b: Bar) -> date:
    return b.start.astimezone(IST_TZ).date() if b.start.tzinfo else b.start.date()


def _ist_time(b: Bar) -> time:
    return b.start.astimezone(IST_TZ).time() if b.start.tzinfo else b.start.time()


def load_local_15m(paths: Sequence[str] = LOCAL_FILES) -> list[Bar]:
    """Merge the 5 real MCX sessions saved in the repo (13-19 Nov 2026)."""
    rows: dict[str, dict[str, Any]] = {}
    for p in paths:
        with open(p) as fh:
            d = json.load(fh)
        if isinstance(d, dict) and "bars" in d:
            src = [{"timestamp": x["t"], "open": x["o"], "high": x["h"], "low": x["l"], "close": x["c"]} for x in d["bars"]]
        else:
            src = d["15m"] if isinstance(d, dict) else d
        for r in src:
            rows[str(r["timestamp"])] = r
    return from_rows([rows[k] for k in sorted(rows)], 15)


def daily_from_15m(bars15: Sequence[Bar]) -> list[Bar]:
    days: dict[date, list[Bar]] = {}
    for b in bars15:
        days.setdefault(_ist_date(b), []).append(b)
    out: list[Bar] = []
    for d in sorted(days):
        g = days[d]
        start = g[0].start.replace(hour=9, minute=0, second=0, microsecond=0)
        out.append(Bar(start, g[0].o, max(x.h for x in g), min(x.l for x in g), g[-1].c, 24 * 60))
    return out


def load_proxy_15m(path: str, start: date | None = None, end: date | None = None) -> list[Bar]:
    import pandas as pd
    df = pd.read_parquet(path)
    if start is not None:
        df = df[df["timestamp"].dt.date >= start]
    if end is not None:
        df = df[df["timestamp"].dt.date <= end]
    rows = df[["timestamp", "open", "high", "low", "close"]].to_dict(orient="records")
    return from_rows(rows, 15)


def calc_tpo_profile(bars: Sequence[Bar], step: float) -> ProfileLevels | None:
    """Compute Market-Profile TPO Point of Control (POC) and 70% Value Area (VAL/VAH)."""
    if not bars or step <= 0:
        return None
    counts: dict[int, int] = {}
    for b in bars:
        lo_k = int(b.l // step)
        hi_k = int(b.h // step)
        for k in range(lo_k, hi_k + 1):
            counts[k] = counts.get(k, 0) + 1
    if not counts:
        return None
    avg_k = sum(counts) / len(counts)
    poc_k = max(counts, key=lambda k: (counts[k], -abs(k - avg_k)))
    total = sum(counts.values())
    lo_k = hi_k = poc_k
    acc = counts[poc_k]
    ks = sorted(counts)
    while acc < 0.70 * total and (lo_k > ks[0] or hi_k < ks[-1]):
        up_v = counts.get(hi_k + 1, -1)
        dn_v = counts.get(lo_k - 1, -1)
        if up_v >= dn_v and hi_k < ks[-1]:
            hi_k += 1
            acc += counts.get(hi_k, 0)
        elif lo_k > ks[0]:
            lo_k -= 1
            acc += counts.get(lo_k, 0)
        else:
            break
    return ProfileLevels(
        poc=round((poc_k + 0.5) * step, 1),
        val=round(lo_k * step, 1),
        vah=round((hi_k + 1) * step, 1),
    )


def _box_from_bars(label: str, bs: Sequence[Bar]) -> RangeBox | None:
    if not bs:
        return None
    return RangeBox(label, round(min(b.l for b in bs), 2), round(max(b.h for b in bs), 2), round(bs[-1].c, 2))


def _macro_ranges(
    today: date,
    today_bars: Sequence[Bar],
    daily_bars: Sequence[Bar],
) -> tuple[RangeBox | None, RangeBox | None, RangeBox | None, RangeBox | None, RangeBox | None]:
    """Build (prev_day, cur_week, prev_week, cur_month, prev_month) strictly up to current closed bar."""
    closed_days = [d for d in daily_bars if _ist_date(d) < today]
    prev_day = RangeBox("PREV_DAY", round(closed_days[-1].l, 2), round(closed_days[-1].h, 2), round(closed_days[-1].c, 2)) if closed_days else None

    cur_iso = today.isocalendar()[:2]
    cur_wk_bars = [d for d in closed_days if _ist_date(d).isocalendar()[:2] == cur_iso] + list(today_bars)
    cur_week = _box_from_bars("CUR_WEEK", cur_wk_bars)

    prev_wk_keys = sorted({_ist_date(d).isocalendar()[:2] for d in closed_days if _ist_date(d).isocalendar()[:2] < cur_iso})
    prev_week = _box_from_bars("PREV_WEEK", [d for d in closed_days if _ist_date(d).isocalendar()[:2] == prev_wk_keys[-1]]) if prev_wk_keys else None

    cur_ym = (today.year, today.month)
    cur_mo_bars = [d for d in closed_days if (_ist_date(d).year, _ist_date(d).month) == cur_ym] + list(today_bars)
    cur_month = _box_from_bars("CUR_MONTH", cur_mo_bars)

    prev_mo_keys = sorted({(_ist_date(d).year, _ist_date(d).month) for d in closed_days if (_ist_date(d).year, _ist_date(d).month) < cur_ym})
    prev_month = _box_from_bars("PREV_MONTH", [d for d in closed_days if (_ist_date(d).year, _ist_date(d).month) == prev_mo_keys[-1]]) if prev_mo_keys else None

    return prev_day, cur_week, prev_week, cur_month, prev_month


def build_region_context(bars15: Sequence[Bar], daily_bars: Sequence[Bar], atr_period: int = 14) -> RegionContext | None:
    """Compute multi-horizon ranges + TPO POC + Asia/London/NY regional state on the latest closed 15m bar."""
    if not bars15:
        return None
    cur = bars15[-1]
    a = atr(list(bars15[-max(40, atr_period + 5):]), atr_period)
    if a <= 0:
        return None

    today = _ist_date(cur)
    cur_t = _ist_time(cur)
    today_bars = [b for b in bars15 if _ist_date(b) == today]
    day_box = _box_from_bars("TODAY", today_bars)
    assert day_box is not None
    day_atr_mult = round(day_box.height / a, 2)

    prev_day, cur_week, prev_week, cur_month, prev_month = _macro_ranges(today, today_bars, daily_bars)

    # Strictly prior closed bars for TPO POC/Value Area
    hist = bars15[:-1]
    step = max(2.0, round(0.15 * a))
    today_hist = [b for b in hist if _ist_date(b) == today]
    prev_dates = sorted({_ist_date(b) for b in hist if _ist_date(b) < today})
    prev_hist = [b for b in hist if prev_dates and _ist_date(b) == prev_dates[-1]]
    dpoc = calc_tpo_profile(today_hist, step) if len(today_hist) >= 4 else None
    ppoc = calc_tpo_profile(prev_hist, step) if len(prev_hist) >= 4 else None

    asia = [b for b in today_bars if _ist_time(b) < ASIA_END]
    london = [b for b in today_bars if ASIA_END <= _ist_time(b) < LONDON_END]
    session = "ASIA" if cur_t < ASIA_END else ("LONDON" if cur_t < LONDON_END else "NY")

    asia_box = _box_from_bars("ASIA", asia)
    asia_atr_mult = round(asia_box.height / a, 2) if asia_box else 0.0
    if not asia or session == "ASIA":
        asia_state = "BUILDING"
    else:
        eff = abs(asia[-1].c - asia[0].o) / asia_box.height if asia_box and asia_box.height > 0 else 0.0
        if asia_atr_mult <= 3.5 and eff < 0.50:
            asia_state = "ACCUMULATION"
        elif asia[-1].c >= asia[0].o:
            asia_state = "TREND_UP"
        else:
            asia_state = "TREND_DN"

    london_box = _box_from_bars("LONDON", london)
    if not london or asia_box is None:
        london_state = "WAITING"
        expected_bias = "NEUTRAL"
        expected_note = "Asia building range; watch 13:30 London open"
    else:
        a_hi, a_lo = asia_box.high, asia_box.low
        swept_hi = any(b.h > a_hi for b in london)
        swept_lo = any(b.l < a_lo for b in london)
        closed_hi = any(b.c > a_hi for b in london)
        closed_lo = any(b.c < a_lo for b in london)
        l_end = london[-1].c
        first_hi = next((idx for idx, b in enumerate(london) if b.h > a_hi), 999)
        first_lo = next((idx for idx, b in enumerate(london) if b.l < a_lo), 999)

        if swept_hi and swept_lo:
            if first_lo < first_hi and l_end > a_hi:
                london_state = "MANIP_DN_REV_UP"
                expected_bias = "LONG"
                expected_note = f"London swept Asia low {a_lo:.0f}, reversed & broke Asia high {a_hi:.0f} -> bullish bias"
            elif first_hi < first_lo and l_end < a_lo:
                london_state = "MANIP_UP_REV_DN"
                expected_bias = "SHORT"
                expected_note = f"London swept Asia high {a_hi:.0f}, reversed & broke Asia low {a_lo:.0f} -> bearish bias"
            else:
                london_state = "BOTH_SIDES_SWEEP"
                expected_bias = "CHOP_EDGES"
                expected_note = f"London swept both Asia high {a_hi:.0f} & low {a_lo:.0f} -> whipsaw/range edges only"
        elif swept_hi and l_end <= a_hi:
            london_state = "MANIP_UP"
            expected_bias = "SHORT"
            expected_note = f"London manipulated above Asia high {a_hi:.0f} & closed back inside -> expect distribution toward {a_lo:.0f}"
        elif swept_lo and l_end >= a_lo:
            london_state = "MANIP_DN"
            expected_bias = "LONG"
            expected_note = f"London manipulated below Asia low {a_lo:.0f} & closed back inside -> expect distribution toward {a_hi:.0f}"
        elif closed_hi and l_end > a_hi:
            london_state = "BREAK_UP_HOLD"
            expected_bias = "LONG"
            expected_note = f"London clean breakout & hold above Asia high {a_hi:.0f} -> expect continuation UP"
        elif closed_lo and l_end < a_lo:
            london_state = "BREAK_DN_HOLD"
            expected_bias = "SHORT"
            expected_note = f"London clean breakdown & hold below Asia low {a_lo:.0f} -> expect continuation DOWN"
        else:
            london_state = "INSIDE_COIL"
            expected_bias = "BOTH_BREAKOUT"
            expected_note = f"London stayed inside Asia box {a_lo:.0f}-{a_hi:.0f} -> coiled for NY expansion breakout"

    return RegionContext(
        bar_time=f"{cur.end:%Y-%m-%d %H:%M}",
        price=round(cur.c, 2),
        atr15=round(a, 2),
        session=session,
        day_box=day_box,
        day_atr_mult=day_atr_mult,
        prev_day=prev_day,
        cur_week=cur_week,
        prev_week=prev_week,
        cur_month=cur_month,
        prev_month=prev_month,
        asia_box=asia_box,
        asia_atr_mult=asia_atr_mult,
        asia_state=asia_state,
        london_box=london_box,
        london_state=london_state,
        dpoc=dpoc,
        ppoc=ppoc,
        expected_bias=expected_bias,
        expected_note=expected_note,
    )


def evaluate_signal_clarity(
    side: str,
    entry: float,
    stop: float,
    ctx: RegionContext,
    *,
    exhaust_atr: float = 5.0,
) -> ClarityReport:
    """Assess clarity of a candidate LONG/SHORT signal against multi-horizon ranges, POC, and Asia/London/NY state."""
    sgn = 1.0 if side == "LONG" else -1.0
    risk = max(1.0, sgn * (entry - stop))
    reasons: list[str] = []

    if ctx.expected_bias == side:
        region_align = "ALIGNED"
        reasons.append(f"AMD aligned ({ctx.london_state} -> {ctx.expected_bias})")
    elif ctx.expected_bias in ("LONG", "SHORT") and ctx.expected_bias != side:
        region_align = "CONFLICT"
        reasons.append(f"AMD conflict: {side} opposes {ctx.london_state} ({ctx.expected_bias})")
    elif ctx.expected_bias == "CHOP_EDGES":
        pos_pct = ctx.day_box.pct(entry)
        if 25.0 <= pos_pct <= 75.0:
            region_align = "CONFLICT"
            reasons.append(f"AMD whipsaw mid-range ({pos_pct:.0f}% of day range after BOTH_SIDES_SWEEP)")
        else:
            region_align = "NEUTRAL"
            reasons.append(f"AMD whipsaw at day edge ({pos_pct:.0f}%)")
    else:
        region_align = "NEUTRAL"
        reasons.append(f"AMD neutral ({ctx.session}/{ctx.london_state})")

    day_pct = ctx.day_box.pct(entry)
    exhaustion_flag = False
    if ctx.day_atr_mult >= exhaust_atr:
        if side == "LONG" and day_pct >= 85.0:
            exhaustion_flag = True
            reasons.append(f"exhausted LONG at {day_pct:.0f}% of {ctx.day_atr_mult:.1f}x ATR day range ({ctx.day_box.low:.0f}-{ctx.day_box.high:.0f})")
        elif side == "SHORT" and day_pct <= 15.0:
            exhaustion_flag = True
            reasons.append(f"exhausted SHORT at {day_pct:.0f}% of {ctx.day_atr_mult:.1f}x ATR day range ({ctx.day_box.low:.0f}-{ctx.day_box.high:.0f})")

    macro_wall = ""
    for box in (ctx.prev_day, ctx.prev_week, ctx.prev_month):
        if box is None:
            continue
        edge = box.high if side == "LONG" else box.low
        dist = sgn * (edge - entry)
        if 0.0 <= dist < risk:
            macro_wall = f"{box.label} {'HIGH' if side == 'LONG' else 'LOW'} {edge:.0f} is only {dist:.0f} pts (< 1R={risk:.0f}) ahead"
            reasons.append(macro_wall)
            break

    if (exhaustion_flag and region_align != "ALIGNED") or (region_align == "CONFLICT" and macro_wall):
        v = "AVOID"
    elif exhaustion_flag or region_align == "CONFLICT" or macro_wall:
        v = "CAUTION"
    else:
        v = "CLEAR"

    return ClarityReport(v, region_align, exhaustion_flag, macro_wall, tuple(reasons))


def _summarize(trades: list[dict[str, Any]], start: date, end: date) -> dict[str, Any]:
    def _stats(ts: list[dict[str, Any]]) -> dict[str, Any]:
        if not ts:
            return {"trades": 0, "wins": 0, "win_rate": 0.0, "net_inr": 0.0, "max_dd_inr": 0.0, "pf": 0.0}
        wins = [t for t in ts if t["net_inr"] > 0]
        losses = [t for t in ts if t["net_inr"] <= 0]
        gp = sum(t["net_inr"] for t in wins)
        gl = abs(sum(t["net_inr"] for t in losses))
        eq = peak = dd = 0.0
        for t in ts:
            eq += t["net_inr"]
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
        return {
            "trades": len(ts), "wins": len(wins), "win_rate": round(100.0 * len(wins) / len(ts), 1),
            "net_inr": round(sum(t["net_inr"] for t in ts), 1), "max_dd_inr": round(dd, 1),
            "pf": round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0),
        }
    mid = str(date.fromordinal((start.toordinal() + end.toordinal()) // 2))
    h1 = [t for t in trades if t["date"] <= mid]
    h2 = [t for t in trades if t["date"] > mid]
    return {"overall": _stats(trades), "h1": _stats(h1), "h2": _stats(h2), "trades": trades}


def _verdict(base: dict[str, Any], cand: dict[str, Any]) -> str:
    o, b = cand["overall"], base["overall"]
    why = []
    if o["trades"] < 20:
        why.append(f"only {o['trades']} trades")
    if o["net_inr"] <= b["net_inr"]:
        why.append("not more net")
    for h in ("h1", "h2"):
        if cand[h]["net_inr"] <= base[h]["net_inr"]:
            why.append(f"not better in {h}")
    if o["max_dd_inr"] > b["max_dd_inr"]:
        why.append("deeper drawdown")
    return "CONVINCING" if not why else "NOT YET: " + "; ".join(why)


def run_cmv_with_clarity(
    bars15: Sequence[Bar],
    daily_bars: Sequence[Bar],
    base_cfg: CmvConfig,
    *,
    start: date,
    end: date,
    skip_verdicts: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Compare CMV entries filtered by Multi-Range + AMD Clarity on 15m bars."""
    mult = float(get_multiplier(base_cfg.symbol))
    equity = 20000.0
    pos: cmv_dec.OpenTrade | None = None
    trades: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    daily_idx = 0

    def close_pos(p: cmv_dec.OpenTrade, px: float, t: datetime, why: str) -> float:
        sgn = 1.0 if p.side == "LONG" else -1.0
        pts = sgn * (px - p.entry)
        net = pts * mult * p.lots - round_trip_cost_inr(side=p.side, entry=p.entry, exit=px, multiplier=mult, lots=p.lots)
        trades.append({
            "opened": f"{p.opened_at:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "date": str(t.date()),
            "side": p.side, "lots": p.lots, "entry": round(p.entry, 2), "stop": round(p.stop, 2),
            "exit": round(px, 2), "pts": round(pts, 1), "net_inr": round(net, 1), "reason": why,
        })
        return net

    for i, b in enumerate(bars15):
        d = _ist_date(b)
        while daily_idx < len(daily_bars) and _ist_date(daily_bars[daily_idx]) < d:
            daily_idx += 1
        if d < start or d > end:
            continue
        if pos is not None:
            sgn = 1.0 if pos.side == "LONG" else -1.0
            exit_px, why = None, ""
            if sgn * (b.o - pos.stop) <= 0:
                exit_px, why = b.o - sgn * SLIP, "stop (gap)"
            else:
                hit, _, _ = cmv_dec.on_price(pos, b.l if sgn > 0 else b.h, base_cfg)
                if hit:
                    exit_px, why = pos.stop - sgn * SLIP, "stop/trail"
                else:
                    cmv_dec.on_price(pos, b.h if sgn > 0 else b.l, base_cfg)
            if exit_px is None and b.end.time() >= time(23, 15):
                exit_px, why = b.c - sgn * SLIP, "23:15 flatten"
            if exit_px is not None:
                equity += close_pos(pos, exit_px, b.end, why)
                pos = None
                if b.end.time() >= time(23, 15):
                    continue
        if b.end.time() >= time(23, 15):
            continue
        win = list(bars15[max(0, i + 1 - WINDOW):i + 1])
        dec = cmv_dec.on_bar(
            now=b.end, bars=win, days=list(daily_bars[:daily_idx]), spreads=[], m1_closes=[], days_between=None,
            position=pos, daily_spreads=[], capital=max(equity, 1000.0), max_risk_fraction=0.05,
            blocked_by_limits="", cfg=base_cfg,
        )
        if dec.action == "EXIT" and pos is not None:
            sgn = 1.0 if pos.side == "LONG" else -1.0
            equity += close_pos(pos, b.c - sgn * SLIP, b.end, dec.reason.split(":")[0])
            pos = None
        elif dec.action == "ENTER" and pos is None:
            rctx = build_region_context(win[-180:], daily_bars[:daily_idx])
            cl = evaluate_signal_clarity(dec.side, b.c, dec.stop, rctx) if rctx else None
            if cl is not None and cl.verdict in skip_verdicts:
                skipped.append({"time": f"{b.end:%Y-%m-%d %H:%M}", "side": dec.side, "entry": b.c,
                                "clarity": cl.verdict, "reasons": list(cl.reasons)})
                continue
            sgn = 1.0 if dec.side == "LONG" else -1.0
            entry = round(b.c + sgn * SLIP, 2)
            stop = round(entry - sgn * abs(b.c - dec.stop), 2)
            pos = cmv_dec.OpenTrade(dec.side, entry, stop, entry, dec.lots, float(dec.context["atr"]), b.end, initial_lots=dec.lots)

    if pos is not None and bars15:
        sgn = 1.0 if pos.side == "LONG" else -1.0
        equity += close_pos(pos, bars15[-1].c - sgn * SLIP, bars15[-1].end, "end of data")
    out = _summarize(trades, start, end)
    out["skipped_by_clarity"] = skipped
    return out


def compare_cmv_clarity(bars15: Sequence[Bar], daily_bars: Sequence[Bar], base_cfg: CmvConfig, start: date, end: date) -> dict[str, Any]:
    base = run_cmv_with_clarity(bars15, daily_bars, base_cfg, start=start, end=end)
    out: dict[str, Any] = {"cmv as it is": {**base, "verdict": "reference"}}
    for name, skips in (("cmv + skip AVOID", frozenset({"AVOID"})), ("cmv + CLEAR only", frozenset({"AVOID", "CAUTION"}))):
        res = run_cmv_with_clarity(bars15, daily_bars, base_cfg, start=start, end=end, skip_verdicts=skips)
        out[name] = {**res, "verdict": _verdict(base, res)}
    return out


def run_rulebook_with_clarity(
    book: str,
    bars15: Sequence[Bar],
    daily_bars: Sequence[Bar],
    *,
    start: date,
    end: date,
    skip_verdicts: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Run live REJ / SES / STR signals with Multi-Range + POC + AMD Clarity filtering."""
    from research import book_exits as bx
    from rulebooks import signals as S

    by_day: dict[date, list[Bar]] = {}
    for b in bars15:
        by_day.setdefault(_ist_date(b), []).append(b)

    atrs_by_ts: dict[datetime, float] = {}
    closes_by_ts: dict[datetime, list[float]] = {}
    cl_acc: list[float] = []
    for i, b in enumerate(bars15):
        atrs_by_ts[b.start] = atr(list(bars15[max(0, i - 40):i + 1]), 14)
        cl_acc.append(b.c)
        closes_by_ts[b.start] = list(cl_acc[-120:])

    trades: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    history: list[Bar] = []
    daily_idx = 0

    for d in sorted(by_day):
        while daily_idx < len(daily_bars) and _ist_date(daily_bars[daily_idx]) < d:
            daily_idx += 1
        day = by_day[d]
        if d < start or d > end:
            history.extend(day)
            continue
        atrs = [atrs_by_ts[b.start] for b in day]
        pos: bx.Pos | None = None
        sides_done: set[str] = set()
        keys_done: set[Any] = set()
        for i, b in enumerate(day):
            if pos is not None and pos.t <= b.start:
                if b.end.time() >= bx.FLAT:
                    bx._close(pos, b.o - pos.sg * SLIP, pos.lots, "23:15")
                else:
                    bx.step(pos, b.o, b.h, b.l)
                if pos.lots <= 0:
                    rec = bx.result(pos, book)
                    rec["date"] = rec["day"]
                    trades.append(rec)
                    pos = None
            if b.end.time() > time(22, 45):
                continue
            sub = day[:i + 1]
            if book == "rej":
                sigs = S.rejection_signals(sub, atrs[:i + 1])
            elif book == "ses":
                sigs = [s for s in S.session_signals(sub) if s.side not in sides_done]
            else:
                sigs = [s for s in S.structure_signals(sub, atrs[:i + 1]) if s.key not in keys_done]
                tr = bx.ma_trend(closes_by_ts[b.start], S.STR_TREND_FAST, S.STR_TREND_SLOW)
                sigs = [s for s in sigs if tr == ("UP" if s.side == "LONG" else "DOWN")]
            if not sigs or pos is not None:
                continue
            sig = sigs[0]
            rctx = build_region_context((history + sub)[-180:], daily_bars[:daily_idx])
            sg = 1 if sig.side == "LONG" else -1
            stop_px = (b.c - sg * S.STR_STOP_ATR * atrs[i]) if book == "str" else sig.stop
            cl = evaluate_signal_clarity(sig.side, b.c, stop_px, rctx) if rctx else None
            if cl is not None and cl.verdict in skip_verdicts:
                skipped.append({"time": f"{b.end:%Y-%m-%d %H:%M}", "side": sig.side, "entry": b.c,
                                "clarity": cl.verdict, "reasons": list(cl.reasons)})
                sides_done.add(sig.side)
                keys_done.add(sig.key)
                continue
            pos = bx.open_pos(book, sig, b, atrs[i], sub, {})
            sides_done.add(sig.side)
            keys_done.add(sig.key)
        if pos is not None:
            bx._close(pos, day[-1].c, pos.lots, "end of data")
            rec = bx.result(pos, book)
            rec["date"] = rec["day"]
            trades.append(rec)
        history.extend(day)

    out = _summarize(trades, start, end)
    out["skipped_by_clarity"] = skipped
    return out


def compare_rulebook_clarity(book: str, bars15: Sequence[Bar], daily_bars: Sequence[Bar], start: date, end: date) -> dict[str, Any]:
    base = run_rulebook_with_clarity(book, bars15, daily_bars, start=start, end=end)
    out: dict[str, Any] = {f"{book} as it is": {**base, "verdict": "reference"}}
    for name, skips in ((f"{book} + skip AVOID", frozenset({"AVOID"})), (f"{book} + CLEAR only", frozenset({"AVOID", "CAUTION"}))):
        res = run_rulebook_with_clarity(book, bars15, daily_bars, start=start, end=end, skip_verdicts=skips)
        out[name] = {**res, "verdict": _verdict(base, res)}
    return out


def compare_ctb_clarity(bars15: Sequence[Bar], daily_bars: Sequence[Bar], start: date, end: date) -> dict[str, Any] | None:
    """Run CTB + Multi-Range/AMD/POC comparisons when the ``ctb`` package is present on this branch."""
    try:
        from cmv import sizing as sizing_mod
        from ctb import decision as ctb_dec
        from ctb.config import CtbConfig
        from ctb.levels import build_levels
        from ctb.patterns import detect_all
        from ctb.structure import analyze_structure, htf_bias
    except ImportError:
        return None

    def _run(skip_verdicts: frozenset[str] = frozenset(), amd_poc_unlock: bool = False) -> dict[str, Any]:
        cfg = CtbConfig()
        mult = float(get_multiplier(SYMBOL))
        eq = cfg.capital_inr
        trades: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        pos: Any = None
        opened_at = ""
        pos_meta: dict[str, Any] = {}
        cur_day: date | None = None
        side_cnt = {"LONG": 0, "SHORT": 0}
        last_ex = -999
        di = 0
        win: list[Bar] = []

        def close_pos(px: float, when: datetime, why: str) -> None:
            nonlocal pos, eq
            sgn = 1.0 if pos.side == "LONG" else -1.0
            fill = px - sgn * SLIP
            pts = sgn * (fill - pos.entry)
            net = pts * mult * pos.lots - round_trip_cost_inr(side=pos.side, entry=pos.entry, exit=fill, multiplier=mult, lots=pos.lots)
            eq += net
            trades.append({
                "opened": opened_at, "closed": f"{when:%Y-%m-%d %H:%M}", "date": str(when.date()),
                "side": pos.side, "pattern": pos.pattern, "lots": pos.lots,
                "entry": round(pos.entry, 2), "stop": round(pos.stop, 2), "target": round(pos.target, 2),
                "exit": round(fill, 2), "pts": round(pts, 1), "net_inr": round(net, 1), "reason": why, **pos_meta,
            })
            pos = None

        for i, b in enumerate(bars15):
            win.append(b)
            d = _ist_date(b)
            t = b.end
            if d != cur_day:
                cur_day = d
                side_cnt = {"LONG": 0, "SHORT": 0}
            while di < len(daily_bars) and _ist_date(daily_bars[di]) < d:
                di += 1
            if d < start or d > end:
                continue
            if pos is not None:
                sgn = 1.0 if pos.side == "LONG" else -1.0
                if (sgn > 0 and b.l <= pos.stop) or (sgn < 0 and b.h >= pos.stop):
                    close_pos(min(b.o, pos.stop) if sgn > 0 else max(b.o, pos.stop), t, "STOP")
                    last_ex = i
                elif pos.target > 0 and ((sgn > 0 and b.h >= pos.target) or (sgn < 0 and b.l <= pos.target)):
                    close_pos(max(b.o, pos.target) if sgn > 0 else min(b.o, pos.target), t, "TARGET")
                    last_ex = i
                elif t.time() >= time(23, 15):
                    close_pos(b.c, t, "FLATTEN")
                    last_ex = i
            if pos is not None or len(win) < ctb_dec.MIN_BARS:
                continue
            if not (time(9, 30) <= t.time() <= time(22, 30)) or (i - last_ex) < cfg.reentry_cooldown_bars:
                continue
            sl = win[-180:]
            a = atr(sl, cfg.atr_period)
            if a <= 0:
                continue
            htf = htf_bias(sl, daily_bars[:di], a)
            struct = analyze_structure(sl, a, cfg)
            if struct.regime == "CHOP":
                continue
            sigs = detect_all(sl, a, cfg)
            if not sigs:
                continue
            rctx = build_region_context(sl, daily_bars[:di])
            levels = build_levels(sl, a, htf, struct, cfg)
            pts_list: list[tuple[str, float]] = []
            if rctx:
                if rctx.dpoc:
                    pts_list.append(("dPOC", rctx.dpoc.poc))
                if rctx.ppoc:
                    pts_list.append(("pPOC", rctx.ppoc.poc))
                if rctx.asia_box and rctx.asia_state != "BUILDING":
                    pts_list.extend([("AsiaL", rctx.asia_box.low), ("AsiaH", rctx.asia_box.high)])
                if rctx.prev_day:
                    pts_list.extend([("PDL", rctx.prev_day.low), ("PDH", rctx.prev_day.high)])

            chosen = None
            for sig in sigs:
                if side_cnt[sig.side] >= cfg.max_trades_per_side_per_day:
                    continue
                sgn = 1.0 if sig.side == "LONG" else -1.0
                ok, _why, conf, stop, target, rr, risk = ctb_dec._evaluate_candidate(sig, b, a, htf, struct, levels, cfg)
                src = "CTB_BASE"
                if not ok and amd_poc_unlock and rctx and rctx.expected_bias == sig.side:
                    if rctx.london_state in ("MANIP_DN", "MANIP_UP", "BREAK_UP_HOLD", "BREAK_DN_HOLD"):
                        touched = [lbl for lbl, px in pts_list if sig.zone_low - 0.6 * a <= px <= sig.zone_high + 0.6 * a]
                        if touched:
                            stop = round(sig.stop_ref - sgn * cfg.stop_buffer_pts, 2)
                            risk = sgn * (b.c - stop)
                            if 0 < risk < cfg.min_stop_atr * a:
                                stop = round(b.c - sgn * cfg.min_stop_atr * a, 2)
                                risk = sgn * (b.c - stop)
                            if 0 < risk <= cfg.max_stop_atr * a:
                                mags = [px for _, px in pts_list if sgn * (px - b.c) >= cfg.min_rr * risk]
                                target = round((min(mags) if sgn > 0 else max(mags)) if mags else (b.c + sgn * cfg.default_rr * risk), 2)
                                rr = sgn * (target - b.c) / risk
                                ok = True
                                src = f"AMD+POC({','.join(touched[:2])})"
                if not ok:
                    continue
                cl = evaluate_signal_clarity(sig.side, b.c, stop, rctx) if rctx else None
                if cl is not None and cl.verdict in skip_verdicts:
                    skipped.append({"time": f"{t:%Y-%m-%d %H:%M}", "side": sig.side, "pattern": sig.pattern,
                                    "entry": b.c, "clarity": cl.verdict, "reasons": list(cl.reasons)})
                    continue
                sz = sizing_mod.size(symbol=SYMBOL, capital=max(eq, 1000.0), max_risk_fraction=cfg.max_risk_fraction,
                                     atr_points=risk, stop_atr=1.0, price=b.c, vol_sizing=cfg.vol_sizing)
                lots = min(sz.lots, cfg.max_lots)
                if lots < 1:
                    continue
                chosen = (sig, stop, target, rr, risk, lots, cl, src)
                break
            if chosen:
                sig, stop, target, rr, risk, lots, cl, src = chosen
                sgn = 1.0 if sig.side == "LONG" else -1.0
                entry = round(b.c + sgn * SLIP, 2)
                pos = ctb_dec.OpenTrade(sig.side, entry, stop, target, lots, a, sig.pattern, max(1.0, sgn * (entry - stop)), entry)
                opened_at = f"{t:%Y-%m-%d %H:%M}"
                pos_meta = {"src": src, "clarity": cl.verdict if cl else "", "amd": rctx.london_state if rctx else ""}
                side_cnt[sig.side] += 1
        if pos is not None and bars15:
            close_pos(bars15[-1].c, bars15[-1].end, "END_OF_DATA")
        out = _summarize(trades, start, end)
        out["skipped_by_clarity"] = skipped
        return out

    base = _run()
    out: dict[str, Any] = {"ctb as it is": {**base, "verdict": "reference"}}
    for name, kw in (
        ("ctb + skip AVOID", dict(skip_verdicts=frozenset({"AVOID"}))),
        ("ctb + CLEAR only", dict(skip_verdicts=frozenset({"AVOID", "CAUTION"}))),
        ("ctb + AMD/POC unlock", dict(skip_verdicts=frozenset({"AVOID"}), amd_poc_unlock=True)),
    ):
        res = _run(**kw)
        out[name] = {**res, "verdict": _verdict(base, res)}
    return out


def session_transition_stats(bars15: Sequence[Bar], daily_bars: Sequence[Bar], start: date, end: date) -> dict[str, Any]:
    """Compute day-by-day Asia -> London -> NY readouts and empirical NY outcome stats per London state."""
    by_day: dict[date, list[Bar]] = {}
    for b in bars15:
        by_day.setdefault(_ist_date(b), []).append(b)

    days_out: list[dict[str, Any]] = []
    by_state: dict[str, list[dict[str, Any]]] = {}
    history: list[Bar] = []
    daily_idx = 0

    for d in sorted(by_day):
        while daily_idx < len(daily_bars) and _ist_date(daily_bars[daily_idx]) < d:
            daily_idx += 1
        day = by_day[d]
        if d < start or d > end:
            history.extend(day)
            continue
        london_end_bars = [b for b in day if _ist_time(b) < LONDON_END]
        ny = [b for b in day if _ist_time(b) >= LONDON_END]
        if not london_end_bars:
            history.extend(day)
            continue
        rctx = build_region_context((history + london_end_bars)[-180:], daily_bars[:daily_idx])
        history.extend(day)
        if rctx is None or rctx.asia_box is None:
            continue

        ny_net = round(ny[-1].c - ny[0].o, 1) if ny else None
        ny_rng = round(max(b.h for b in ny) - min(b.l for b in ny), 1) if ny else None
        ny_up_ext = round(max(b.h for b in ny) - ny[0].o, 1) if ny else None
        ny_dn_ext = round(ny[0].o - min(b.l for b in ny), 1) if ny else None
        rec = {
            "date": str(d),
            "atr15": rctx.atr15,
            "prev_day": f"{rctx.prev_day.low:.0f}-{rctx.prev_day.high:.0f}" if rctx.prev_day else "-",
            "cur_week": f"{rctx.cur_week.low:.0f}-{rctx.cur_week.high:.0f}" if rctx.cur_week else "-",
            "dpoc": rctx.dpoc.poc if rctx.dpoc else None,
            "ppoc": rctx.ppoc.poc if rctx.ppoc else None,
            "asia": f"{rctx.asia_box.low:.0f}-{rctx.asia_box.high:.0f} ({rctx.asia_atr_mult:.1f}x ATR, {rctx.asia_state})",
            "london_state": rctx.london_state,
            "expected_bias": rctx.expected_bias,
            "ny_net": ny_net,
            "ny_rng": ny_rng,
            "ny_up_ext": ny_up_ext,
            "ny_dn_ext": ny_dn_ext,
        }
        days_out.append(rec)
        if ny_net is not None:
            by_state.setdefault(rctx.london_state, []).append(rec)

    summary_by_state: dict[str, dict[str, Any]] = {}
    for st, rows in sorted(by_state.items()):
        n = len(rows)
        up = sum(1 for r in rows if r["ny_net"] > 0)
        dn = sum(1 for r in rows if r["ny_net"] < 0)
        summary_by_state[st] = {
            "days": n,
            "ny_up_pct": round(100.0 * up / n, 1),
            "ny_dn_pct": round(100.0 * dn / n, 1),
            "avg_ny_net": round(sum(r["ny_net"] for r in rows) / n, 1),
            "avg_ny_rng": round(sum(r["ny_rng"] for r in rows) / n, 1),
            "avg_ny_up_ext": round(sum(r["ny_up_ext"] for r in rows) / n, 1),
            "avg_ny_dn_ext": round(sum(r["ny_dn_ext"] for r in rows) / n, 1),
        }
    return {"days": days_out, "by_london_state": summary_by_state}


def _print_table(title: str, cmp: dict[str, Any]) -> None:
    print(f"\n=== {title} ===")
    print(f"{'variant':22s} {'tr':>3s} {'win%':>5s} {'net Rs':>8s} {'maxDD':>7s} {'H1':>7s} {'H2':>7s}  verdict")
    for name, r in cmp.items():
        o = r["overall"]
        print(f"{name:22s} {o['trades']:3d} {o['win_rate']:5.1f} {o['net_inr']:+8.0f} {o['max_dd_inr']:7.0f} "
              f"{r['h1']['net_inr']:+7.0f} {r['h2']['net_inr']:+7.0f}  {r['verdict']}")
        for sk in r.get("skipped_by_clarity", [])[:5]:
            print(f"    skipped {sk['time']} {sk['side']} @{sk['entry']} [{sk['clarity']}]: {'; '.join(sk['reasons'])}")


def _print_report(
    label: str,
    trans: dict[str, Any],
    rb_cmp: dict[str, dict[str, Any]],
    cmv_cmp: dict[str, Any],
    ctb_cmp: dict[str, Any] | None,
) -> None:
    print(f"\n=== {label}: Empirical London State -> New York Outcome ===")
    print(f"{'london_state':18s} {'days':>4s} {'NY up%':>6s} {'NY dn%':>6s} {'avgNet':>7s} {'avgRng':>7s} {'avgUp':>6s} {'avgDn':>6s}")
    for st, s in trans["by_london_state"].items():
        print(f"{st:18s} {s['days']:4d} {s['ny_up_pct']:6.1f} {s['ny_dn_pct']:6.1f} {s['avg_ny_net']:+7.1f} "
              f"{s['avg_ny_rng']:7.1f} {s['avg_ny_up_ext']:6.1f} {s['avg_ny_dn_ext']:6.1f}")
    if len(trans["days"]) <= 10:
        print("\nDay-by-day Multi-Horizon + POC + AMD Readout:")
        for r in trans["days"]:
            print(f"  {r['date']} | PD {r['prev_day']} | WK {r['cur_week']} | dPOC={r['dpoc']} pPOC={r['ppoc']} | "
                  f"Asia {r['asia']} | Lon {r['london_state']} -> exp {r['expected_bias']} | NY net {r['ny_net']:+.0f}")
    for book, cmp_d in rb_cmp.items():
        _print_table(f"{label}: {book.upper()} + Multi-Range / AMD Clarity", cmp_d)
    _print_table(f"{label}: CMV + Multi-Range / AMD Clarity", cmv_cmp)
    if ctb_cmp is not None:
        _print_table(f"{label}: CTB + Multi-Range / AMD / POC", ctb_cmp)
    else:
        print(f"\n({label}: CTB package not on this branch; CTB comparison skipped)")


def _run_all_engines(label: str, bars: Sequence[Bar], daily_bars: Sequence[Bar], cmv_cfg: CmvConfig, start: date, end: date) -> dict[str, Any]:
    trans = session_transition_stats(bars, daily_bars, start, end)
    rb_cmp = {b: compare_rulebook_clarity(b, bars, daily_bars, start, end) for b in ("rej", "ses", "str")}
    cmv_cmp = compare_cmv_clarity(bars, daily_bars, cmv_cfg, start, end)
    ctb_cmp = compare_ctb_clarity(bars, daily_bars, start, end)
    _print_report(label, trans, rb_cmp, cmv_cmp, ctb_cmp)
    return {"transitions": trans, "rulebooks_clarity": rb_cmp, "cmv_clarity": cmv_cmp, "ctb_clarity": ctb_cmp}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser(description="Multi-Horizon Range + POC + Asia/London/NY AMD Research & Clarity Check")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--hist", help="directory with CRUDEOILM26NOVFUT/DECFUT parquet (+ optional PROXY_WTI_INR_15minute.parquet)")
    g.add_argument("--local", action="store_true", help="the 5 real MCX sessions saved in the repo (13-19 Nov, smoke check only)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    report: dict[str, Any] = {}
    if a.local:
        bars = load_local_15m()
        daily_bars = daily_from_15m(bars)
        days = sorted({_ist_date(b) for b in bars})
        print(f"LOCAL 15m candles {days[0]}..{days[-1]} ({len(days)} sessions): smoke check only, far too few to judge")
        report["local"] = _run_all_engines(
            "LOCAL (13-19 Nov)", bars, daily_bars,
            CmvConfig(curve_filter=False, daily_bias=False, vol_sizing=False), days[0], days[-1],
        )
    else:
        from research import cmv_backtest as bt
        from research.rule_variants import stitched_rows
        rows = stitched_rows(bt.load5(os.path.join(a.hist, "CRUDEOILM26NOVFUT.parquet")),
                             bt.load5(os.path.join(a.hist, "CRUDEOILM26DECFUT.parquet")))
        bars = resample(rows, 15)
        daily_bars = daily(rows)
        s0, s1 = date(2026, 8, 10), _ist_date(bars[-1])
        cmv_cfg = CmvConfig(curve_filter=False, daily_bias=True, vol_sizing=False)
        report["mcx_real"] = _run_all_engines(f"REAL MCX ({s0}..{s1})", bars, daily_bars, cmv_cfg, s0, s1)
        proxy = os.path.join(a.hist, "PROXY_WTI_INR_15minute.parquet")
        if os.path.exists(proxy):
            for label, p0, p1 in (("PROXY_6m", date(2026, 5, 1), date(2026, 11, 16)),
                                  ("PROXY_1y", date(2025, 11, 16), date(2026, 11, 16))):
                pb = load_proxy_15m(proxy, start=date.fromordinal(p0.toordinal() - 45), end=p1)
                report[label] = _run_all_engines(f"{label} (WTI x USD/INR, NOT MCX)", pb, daily_from_15m(pb), cmv_cfg, p0, p1)
    with open(a.out, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
