"""Multi-Horizon Range (Month / Week / Prev-Day) + Session AMD (Asia / London / NY) Region Context & CTB Clarity Check.

Research only: does NOT alter live Monday rules (ctb-engine / main untouched).

Computes strictly from closed bars up to the current bar (zero look-ahead):
  1. Macro ranges: Previous/Current Month H/L, Previous/Current Week H/L, Previous Day H/L/C.
  2. Intraday Regional State (IST):
       - Asia / India  (09:00-13:30): range vs ATR & body efficiency -> ACCUMULATION | TREND_UP | TREND_DN
       - London/Europe (13:30-18:30): candle interaction vs Asia H/L -> INSIDE_COIL | MANIP_UP | MANIP_DN |
                                      MANIP_DN_REV_UP | MANIP_UP_REV_DN | BREAK_UP_HOLD | BREAK_DN_HOLD | BOTH_SIDES_SWEEP
       - New York / US (18:30-23:15): expected distribution / continuation / chop + remaining room
  3. Signal Clarity Check for CTB (or any candidate LONG/SHORT signal):
       - Region AMD alignment (ALIGNED / NEUTRAL / CONFLICT)
       - Day-range exhaustion (chasing bottom 15% of a >= 5 ATR crash, or top 15% of a >= 5 ATR surge)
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
from datetime import date, time
import json
import os
from typing import Any, Sequence

from cmv.bars import Bar, atr, daily, resample
from core.freshness import IST_TZ
from ctb import decision as ctb_dec
from ctb.config import CtbConfig
from research import cmv_backtest as bt
from research.ctb_backtest import _daily_from_15m, _load_proxy_15m, run_backtest
from research.ctb_sweep import load_local_15m, trade_diff, verdict

ASIA_END = time(13, 30)
LONDON_END = time(18, 30)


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
    """Compute multi-horizon ranges + Asia/London/NY regional state on the latest closed 15m bar."""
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
        # Track chronological order if both sides broke
        first_hi = next((idx for idx, b in enumerate(london) if b.h > a_hi), 999)
        first_lo = next((idx for idx, b in enumerate(london) if b.l < a_lo), 999)

        if swept_hi and swept_lo:
            if first_lo < first_hi and l_end > a_hi:
                london_state = "MANIP_DN_REV_UP"
                expected_bias = "LONG"
                expected_note = f"London swept Asia low {a_lo:.0f}, reversed & broke Asia high {a_hi:.0f} -> bullish bias (watch exhaustion if stretched)"
            elif first_hi < first_lo and l_end < a_lo:
                london_state = "MANIP_UP_REV_DN"
                expected_bias = "SHORT"
                expected_note = f"London swept Asia high {a_hi:.0f}, reversed & broke Asia low {a_lo:.0f} -> bearish bias (watch exhaustion if stretched)"
            else:
                london_state = "BOTH_SIDES_SWEEP"
                expected_bias = "CHOP_EDGES"
                expected_note = f"London swept both Asia high {a_hi:.0f} & low {a_lo:.0f} and closed inside -> whipsaw/range edges only"
        elif swept_hi and l_end <= a_hi:
            london_state = "MANIP_UP"
            expected_bias = "SHORT"
            expected_note = f"London manipulated above Asia high {a_hi:.0f} & closed back inside -> expect distribution toward Asia low {a_lo:.0f}"
        elif swept_lo and l_end >= a_lo:
            london_state = "MANIP_DN"
            expected_bias = "LONG"
            expected_note = f"London manipulated below Asia low {a_lo:.0f} & closed back inside -> expect distribution toward Asia high {a_hi:.0f}"
        elif closed_hi and l_end > a_hi:
            london_state = "BREAK_UP_HOLD"
            expected_bias = "LONG"
            expected_note = f"London clean breakout & hold above Asia high {a_hi:.0f} -> expect continuation UP (retest {a_hi:.0f} = support)"
        elif closed_lo and l_end < a_lo:
            london_state = "BREAK_DN_HOLD"
            expected_bias = "SHORT"
            expected_note = f"London clean breakdown & hold below Asia low {a_lo:.0f} -> expect continuation DOWN (retest {a_lo:.0f} = resistance)"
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
    """Assess clarity of a candidate LONG/SHORT signal against multi-horizon ranges and Asia/London/NY state."""
    sgn = 1.0 if side == "LONG" else -1.0
    risk = max(1.0, sgn * (entry - stop))
    reasons: list[str] = []

    # 1. Regional AMD alignment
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

    # 2. Day-range exhaustion check (avoid chasing the very extreme of an already-stretched day)
    day_pct = ctx.day_box.pct(entry)
    exhaustion_flag = False
    if ctx.day_atr_mult >= exhaust_atr:
        if side == "LONG" and day_pct >= 85.0:
            exhaustion_flag = True
            reasons.append(f"exhausted LONG at {day_pct:.0f}% of {ctx.day_atr_mult:.1f}x ATR day range ({ctx.day_box.low:.0f}-{ctx.day_box.high:.0f})")
        elif side == "SHORT" and day_pct <= 15.0:
            exhaustion_flag = True
            reasons.append(f"exhausted SHORT at {day_pct:.0f}% of {ctx.day_atr_mult:.1f}x ATR day range ({ctx.day_box.low:.0f}-{ctx.day_box.high:.0f})")

    # 3. Macro boundary headroom check (Prev Day / Prev Week / Prev Month opposing edge < 1R ahead)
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

    # 4. Overall clarity verdict
    if (exhaustion_flag and region_align != "ALIGNED") or (region_align == "CONFLICT" and macro_wall):
        v = "AVOID"
    elif exhaustion_flag or region_align == "CONFLICT" or macro_wall:
        v = "CAUTION"
    elif region_align == "ALIGNED":
        v = "CLEAR"
    else:
        v = "CLEAR"

    return ClarityReport(v, region_align, exhaustion_flag, macro_wall, tuple(reasons))


def run_ctb_with_clarity(
    bars15: Sequence[Bar],
    daily_bars: Sequence[Bar],
    cfg: CtbConfig,
    *,
    start: date,
    end: date,
    skip_verdicts: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Run CTB backtest while evaluating Multi-Horizon Range + AMD Clarity on every CTB ENTER signal."""
    from core.contracts import get_multiplier
    from core.costs import round_trip_cost_inr
    from research.ctb_backtest import SLIP, SYMBOL, summarize

    mult = float(get_multiplier(SYMBOL))
    equity = cfg.capital_inr
    trades: list[dict[str, Any]] = []
    skipped_signals: list[dict[str, Any]] = []
    pos: ctb_dec.OpenTrade | None = None
    pos_opened_at = ""
    pos_meta: dict[str, Any] = {}
    cur_day: date | None = None
    trades_by_side: dict[str, int] = {"LONG": 0, "SHORT": 0}
    last_exit_idx = -999
    flatten_t = ctb_dec._hm(cfg.flatten_at)
    daily_idx = 0
    window_bars: list[Bar] = []

    def close_pos(exit_px: float, when: Any, reason: str) -> None:
        nonlocal pos, equity
        assert pos is not None
        sgn = 1.0 if pos.side == "LONG" else -1.0
        fill = exit_px - sgn * SLIP
        pts = sgn * (fill - pos.entry)
        gross = pts * mult * pos.lots
        cost = round_trip_cost_inr(side=pos.side, entry=pos.entry, exit=fill, multiplier=mult, lots=pos.lots)
        net = gross - cost
        equity += net
        trades.append({
            "opened": pos_opened_at,
            "closed": f"{when:%Y-%m-%d %H:%M}",
            "date": str(when.date()),
            "side": pos.side,
            "pattern": pos.pattern,
            "lots": pos.lots,
            "entry": round(pos.entry, 2),
            "stop": round(pos.stop, 2),
            "target": round(pos.target, 2),
            "exit": round(fill, 2),
            "pts": round(pts, 1),
            "gross_inr": round(gross, 1),
            "cost_inr": round(cost, 1),
            "net_inr": round(net, 1),
            "reason": reason,
            **pos_meta,
        })
        pos = None

    for i, b in enumerate(bars15):
        window_bars.append(b)
        d = b.start.date()
        t = b.end
        if d != cur_day:
            cur_day = d
            trades_by_side = {"LONG": 0, "SHORT": 0}
        while daily_idx < len(daily_bars) and daily_bars[daily_idx].start.date() < d:
            daily_idx += 1
        if d < start or d > end:
            continue

        if pos is not None:
            sgn = 1.0 if pos.side == "LONG" else -1.0
            stop_hit = (sgn > 0 and b.l <= pos.stop) or (sgn < 0 and b.h >= pos.stop)
            tgt_hit = pos.target > 0 and ((sgn > 0 and b.h >= pos.target) or (sgn < 0 and b.l <= pos.target))
            if stop_hit:
                close_pos(min(b.o, pos.stop) if sgn > 0 else max(b.o, pos.stop), t, "STOP")
                last_exit_idx = i
            elif tgt_hit:
                close_pos(max(b.o, pos.target) if sgn > 0 else min(b.o, pos.target), t, "TARGET")
                last_exit_idx = i
            elif t.time() >= flatten_t:
                close_pos(b.c, t, "FLATTEN")
                last_exit_idx = i
            else:
                fav_px = b.h if sgn > 0 else b.l
                _hit, _why, new_stop = ctb_dec.on_price(pos, fav_px, cfg)
                new_peak = max(pos.peak, b.h) if sgn > 0 else min(pos.peak, b.l)
                if new_stop is not None:
                    be_flag = pos.be_moved or abs(new_stop - pos.entry) < 1e-6
                    pos = replace(pos, stop=new_stop, peak=new_peak, be_moved=be_flag)
                else:
                    pos = replace(pos, peak=new_peak)

        slice_bars = window_bars[-180:]
        dec = ctb_dec.on_bar(
            slice_bars, daily_bars[:daily_idx], pos, t, cfg,
            symbol=SYMBOL, capital=max(equity, 1000.0),
            trades_today_by_side=trades_by_side, bars_since_last_exit=i - last_exit_idx,
        )
        if dec.action == "ENTER" and pos is None:
            rctx = build_region_context(slice_bars, daily_bars[:daily_idx])
            cl = evaluate_signal_clarity(dec.side, dec.entry, dec.stop, rctx) if rctx else None
            if cl is not None and cl.verdict in skip_verdicts:
                skipped_signals.append({
                    "time": f"{t:%Y-%m-%d %H:%M}", "side": dec.side, "pattern": dec.pattern,
                    "entry": dec.entry, "stop": dec.stop, "clarity": cl.verdict, "reasons": list(cl.reasons),
                })
                continue
            sgn = 1.0 if dec.side == "LONG" else -1.0
            fill_entry = round(b.c + sgn * SLIP, 2)
            risk_pts = max(1.0, sgn * (fill_entry - dec.stop))
            pos = ctb_dec.OpenTrade(
                side=dec.side, entry=fill_entry, stop=dec.stop, target=dec.target,
                lots=dec.lots, atr=dec.atr, pattern=dec.pattern, risk_points=risk_pts, peak=fill_entry,
            )
            pos_opened_at = f"{t:%Y-%m-%d %H:%M}"
            pos_meta = {
                "regime": dec.regime, "stage": dec.stage, "htf_bias": dec.htf_bias,
                "rr_planned": dec.rr, "confluence": list(dec.confluence),
                "clarity": cl.verdict if cl else "",
                "clarity_reasons": list(cl.reasons) if cl else [],
                "london_state": rctx.london_state if rctx else "",
                "day_atr_mult": rctx.day_atr_mult if rctx else 0.0,
            }
            trades_by_side[dec.side] = trades_by_side.get(dec.side, 0) + 1

    if pos is not None and bars15:
        close_pos(bars15[-1].c, bars15[-1].end, "END_OF_DATA")

    out = summarize(trades, start, end, cfg.capital_inr)
    out["skipped_by_clarity"] = skipped_signals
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


def compare_ctb_clarity(bars15: Sequence[Bar], daily_bars: Sequence[Bar], start: date, end: date) -> dict[str, Any]:
    cfg = CtbConfig()
    base = run_ctb_with_clarity(bars15, daily_bars, cfg, start=start, end=end, skip_verdicts=frozenset())
    variants = {
        "ctb as it is": base,
        "ctb + skip AVOID": run_ctb_with_clarity(bars15, daily_bars, cfg, start=start, end=end, skip_verdicts=frozenset({"AVOID"})),
        "ctb + CLEAR only": run_ctb_with_clarity(bars15, daily_bars, cfg, start=start, end=end, skip_verdicts=frozenset({"AVOID", "CAUTION"})),
    }
    out: dict[str, Any] = {}
    for name, res in variants.items():
        if name == "ctb as it is":
            out[name] = {k: res[k] for k in ("overall", "h1", "h2", "trades")}
            out[name]["verdict"] = "reference"
        else:
            out[name] = {
                **{k: res[k] for k in ("overall", "h1", "h2", "trades", "skipped_by_clarity")},
                "verdict": verdict(base, res),
                "vs_ctb_as_it_is": trade_diff(base["trades"], res["trades"]),
            }
    return out


def _print_report(label: str, trans: dict[str, Any], ctb_cmp: dict[str, Any]) -> None:
    print(f"\n=== {label}: Empirical London State -> New York Outcome ===")
    print(f"{'london_state':18s} {'days':>4s} {'NY up%':>6s} {'NY dn%':>6s} {'avgNet':>7s} {'avgRng':>7s} {'avgUp':>6s} {'avgDn':>6s}")
    for st, s in trans["by_london_state"].items():
        print(f"{st:18s} {s['days']:4d} {s['ny_up_pct']:6.1f} {s['ny_dn_pct']:6.1f} {s['avg_ny_net']:+7.1f} "
              f"{s['avg_ny_rng']:7.1f} {s['avg_ny_up_ext']:6.1f} {s['avg_ny_dn_ext']:6.1f}")
    if len(trans["days"]) <= 10:
        print("\nDay-by-day Multi-Horizon + AMD Readout:")
        for r in trans["days"]:
            print(f"  {r['date']} | PD {r['prev_day']} | WK {r['cur_week']} | Asia {r['asia']} | "
                  f"Lon {r['london_state']} -> exp {r['expected_bias']} | NY net {r['ny_net']:+.0f} (rng {r['ny_rng']:.0f})")
    print(f"\n=== {label}: CTB + Multi-Range / AMD Clarity Check ===")
    print(f"{'variant':18s} {'tr':>3s} {'win%':>5s} {'net Rs':>8s} {'maxDD':>7s} {'H1':>7s} {'H2':>7s}  verdict")
    for name, r in ctb_cmp.items():
        o = r["overall"]
        print(f"{name:18s} {o['trades']:3d} {o['win_rate']:5.1f} {o['net_inr']:+8.0f} {o['max_dd_inr']:7.0f} "
              f"{r['h1']['net_inr']:+7.0f} {r['h2']['net_inr']:+7.0f}  {r['verdict']}")
        for sk in r.get("skipped_by_clarity", []):
            print(f"    skipped {sk['time']} {sk['side']} {sk['pattern']} @{sk['entry']} [{sk['clarity']}]: {'; '.join(sk['reasons'])}")


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser(description="Multi-Horizon Range + Asia/London/NY AMD Region Analysis & CTB Clarity Check")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--hist", help="directory with CRUDEOILM26NOVFUT/DECFUT parquet (+ optional PROXY_WTI_INR_15minute.parquet)")
    g.add_argument("--local", action="store_true", help="the 5 real MCX sessions saved in the repo (13-19 Nov, smoke check only)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    report: dict[str, Any] = {}
    if a.local:
        bars = load_local_15m()
        daily_bars = _daily_from_15m(bars)
        days = sorted({_ist_date(b) for b in bars})
        print(f"LOCAL 15m candles {days[0]}..{days[-1]} ({len(days)} sessions): smoke check only, far too few to judge")
        trans = session_transition_stats(bars, daily_bars, days[0], days[-1])
        ctb_cmp = compare_ctb_clarity(bars, daily_bars, days[0], days[-1])
        report["local"] = {"transitions": trans, "ctb_clarity": ctb_cmp}
        _print_report("LOCAL (13-19 Nov)", trans, ctb_cmp)
    else:
        from research.rule_variants import stitched_rows
        rows = stitched_rows(bt.load5(os.path.join(a.hist, "CRUDEOILM26NOVFUT.parquet")),
                             bt.load5(os.path.join(a.hist, "CRUDEOILM26DECFUT.parquet")))
        bars = resample(rows, 15)
        daily_bars = daily(rows)
        s0, s1 = date(2026, 8, 10), _ist_date(bars[-1])
        trans = session_transition_stats(bars, daily_bars, s0, s1)
        ctb_cmp = compare_ctb_clarity(bars, daily_bars, s0, s1)
        report["mcx_real"] = {"transitions": trans, "ctb_clarity": ctb_cmp}
        _print_report(f"REAL MCX ({s0}..{s1})", trans, ctb_cmp)
        proxy = os.path.join(a.hist, "PROXY_WTI_INR_15minute.parquet")
        if os.path.exists(proxy):
            for label, p0, p1 in (("PROXY_6m", date(2026, 5, 1), date(2026, 11, 16)),
                                  ("PROXY_1y", date(2025, 11, 16), date(2026, 11, 16))):
                pb = _load_proxy_15m(proxy, start=date.fromordinal(p0.toordinal() - 45), end=p1)
                pd_bars = _daily_from_15m(pb)
                pt = session_transition_stats(pb, pd_bars, p0, p1)
                pc = compare_ctb_clarity(pb, pd_bars, p0, p1)
                report[label] = {"transitions": pt, "ctb_clarity": pc}
                _print_report(f"{label} (WTI x USD/INR, NOT MCX)", pt, pc)
    with open(a.out, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
