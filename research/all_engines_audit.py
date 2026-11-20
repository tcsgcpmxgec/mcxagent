"""Cross-engine logic improvement audit across ALL engines on REAL MCX + PROXY history.

Evaluates every engine (CMV, REJ, SES, STR, VER, CTB) with identical 1-lot CRUDEOILM sizing,
1-point slippage per side, and real MCX round-trip costs (`core.costs.round_trip_cost_inr`),
comparing BASELINE vs concrete logic improvements on:
  1. REAL MCX stitched history (2026-08-10 .. 2026-11-20, 74+ sessions)
  2. PROXY 6-month (2026-05-01 .. 2026-11-16, Dukascopy WTI x FRED USDINR — NOT MCX)
  3. PROXY 1-year  (2025-11-16 .. 2026-11-16, Dukascopy WTI x FRED USDINR — NOT MCX)

Verdict bar (from CLAUDE.md / edge_catalog.md):
  PASS   = net_inr > baseline on BOTH Real MCX AND PROXY, positive in BOTH halves, no deeper DD
  MIXED  = improves one dataset or one half only
  REJECT = hurts net_inr or flips positive to negative

Run:
  python3 -m research.all_engines_audit --hist ~/hist --out research/results/all_engines_audit.json
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, time, timedelta
import json
import os
from statistics import median
from typing import Any, Sequence

import pandas as pd

from cmv import decision as cmv_dec, momentum as cmv_mom
from cmv.bars import Bar, atr, daily, from_rows, resample
from cmv.config import CmvConfig
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from ctb import decision as ctb_dec
from ctb.config import CtbConfig
from ctb.levels import build_levels, opposing_cluster_ahead
from ctb.structure import analyze_structure, htf_bias
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from rulebooks import signals as rb_sig
from ver import rules as ver_rules
from ver.rules import VerConfig

MULT = float(get_multiplier("CRUDEOILM"))  # 10
SLIP = 1.0


def _stats(trades: list[dict[str, Any]], start: date, end: date) -> dict[str, Any]:
    def _one(ts: list[dict[str, Any]]) -> dict[str, Any]:
        if not ts:
            return {"n": 0, "win": 0.0, "net": 0.0, "pf": 0.0, "dd": 0.0, "pts": 0.0}
        wins = [t for t in ts if t["net"] > 0]
        losses = [t for t in ts if t["net"] <= 0]
        gp = sum(t["net"] for t in wins)
        gl = abs(sum(t["net"] for t in losses))
        eq = pk = dd = 0.0
        for t in ts:
            eq += t["net"]
            pk = max(pk, eq)
            dd = max(dd, pk - eq)
        return {
            "n": len(ts),
            "win": round(100.0 * len(wins) / len(ts), 1),
            "net": round(sum(t["net"] for t in ts), 0),
            "pf": round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0),
            "dd": round(dd, 0),
            "pts": round(sum(t["pts"] for t in ts), 1),
        }

    mid = str(date.fromordinal((start.toordinal() + end.toordinal()) // 2))
    o = _one(trades)
    h1 = _one([t for t in trades if t["date"] <= mid])
    h2 = _one([t for t in trades if t["date"] > mid])
    return {**o, "h1": h1["net"], "h2": h2["net"]}


def _close_rec(side: str, entry: float, exit_px: float, d: date, t: Any, why: str) -> dict[str, Any]:
    sg = 1.0 if side == "LONG" else -1.0
    fill = exit_px - sg * SLIP
    pts = sg * (fill - entry)
    net = pts * MULT - round_trip_cost_inr(side=side, entry=entry, exit=fill, multiplier=MULT, lots=1)
    return {"date": str(d), "t": str(t), "side": side, "entry": round(entry, 2), "exit": round(fill, 2),
            "pts": round(pts, 1), "net": round(net, 1), "why": why}


def _daily_from_15m(bars15: Sequence[Bar]) -> list[Bar]:
    days: dict[date, list[Bar]] = {}
    for b in bars15:
        days.setdefault(b.start.date(), []).append(b)
    out = []
    for d in sorted(days):
        g = days[d]
        out.append(Bar(g[0].start.replace(hour=9, minute=0, second=0, microsecond=0),
                       g[0].o, max(x.h for x in g), min(x.l for x in g), g[-1].c, 24 * 60))
    return out


def _precompute_ctb_context(bars15: Sequence[Bar], daily_b: Sequence[Bar], start: date, end: date) -> dict[int, dict[str, Any]]:
    """Precompute CTB regime, stage, HTF bias, and key levels for every bar in [start, end]."""
    cfg = CtbConfig()
    atrs = rb_sig.atr_series(bars15)
    ctx: dict[int, dict[str, Any]] = {}
    d_idx = 0
    for i, b in enumerate(bars15):
        d = b.start.date()
        while d_idx < len(daily_b) and daily_b[d_idx].start.date() < d:
            d_idx += 1
        if d < start or d > end or i < 30 or atrs[i] <= 0:
            continue
        sl = bars15[max(0, i - 140): i + 1]
        st = analyze_structure(sl, atrs[i], cfg)
        htf = htf_bias(sl, daily_b[:d_idx], atrs[i])
        lvls = build_levels(sl, atrs[i], htf, st, cfg)
        ctx[i] = {"regime": st.regime, "stage": st.stage, "htf": htf.bias, "levels": lvls, "atr": atrs[i]}
    return ctx


def _ctb_blocks(ctx_i: dict[str, Any] | None, side: str, entry: float, risk: float,
                *, no_chop: bool = False, no_exhaust: bool = False, no_opp_wick: bool = False,
                htf_align: bool = False) -> bool:
    if not ctx_i:
        return False
    if no_chop and ctx_i["regime"] == "CHOP":
        return True
    if no_exhaust and ctx_i["stage"] == "EXHAUSTION":
        if (ctx_i["regime"] == "TREND_UP" and side == "LONG") or (ctx_i["regime"] == "TREND_DOWN" and side == "SHORT"):
            return True
    if no_opp_wick and opposing_cluster_ahead(side, entry, risk, ctx_i["levels"]) is not None:
        return True
    if htf_align:
        if (side == "LONG" and ctx_i["htf"] == "DOWN") or (side == "SHORT" and ctx_i["htf"] == "UP"):
            return True
    return False


# ==============================================================================
# 1. CMV (momentum core, 1 lot, curve off since PROXY/long MCX has no M2 curve)
# ==============================================================================
def eval_cmv(bars15: Sequence[Bar], daily_b: Sequence[Bar], ctb_ctx: dict[int, dict[str, Any]],
             start: date, end: date, *, no_chop_wick: bool = False, be_t1: bool = False,
             htf_align: bool = False, no_daily: bool = False) -> list[dict[str, Any]]:
    cfg = replace(CmvConfig(), curve_filter=False, vol_sizing=False, daily_bias=not no_daily)
    atrs = rb_sig.atr_series(bars15)
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    d_idx = 0

    for i, b in enumerate(bars15):
        d, t = b.start.date(), b.end
        while d_idx < len(daily_b) and daily_b[d_idx].start.date() < d:
            d_idx += 1
        if d < start or d > end:
            continue
        if pos is not None:
            sg = 1.0 if pos["side"] == "LONG" else -1.0
            if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                px = min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])
                trades.append(_close_rec(pos["side"], pos["entry"], px, d, t, "stop"))
                pos = None
            elif t.time() >= time(23, 15):
                trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, "flatten"))
                pos = None
            else:
                pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                if be_t1 and sg * (pos["best"] - pos["entry"]) >= 1.0 * pos["atr"]:
                    pos["stop"] = max(pos["stop"], pos["entry"]) if sg > 0 else min(pos["stop"], pos["entry"])
                ts = pos["best"] - sg * cfg.trail_atr * pos["atr"]
                pos["stop"] = max(pos["stop"], ts) if sg > 0 else min(pos["stop"], ts)

        if i < cfg.ma_slow + 2 or atrs[i] <= 0:
            continue
        m = cmv_mom.evaluate(bars15[max(0, i - 100): i + 1], daily_b[:d_idx], cfg)
        if pos is not None:
            # Exit on trend flip (same as cmv.decision.on_bar)
            if (pos["side"] == "LONG" and m.trend == "DOWN") or (pos["side"] == "SHORT" and m.trend == "UP"):
                trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, "trend_flip"))
                pos = None
            continue
        if not (time(9, 30) <= t.time() <= time(22, 45)):
            continue
        if m.trend in ("UP", "DOWN") and m.breakout:
            side = "LONG" if m.trend == "UP" else "SHORT"
            sg = 1.0 if side == "LONG" else -1.0
            entry = b.c + sg * SLIP
            risk = cfg.stop_atr * atrs[i]
            if _ctb_blocks(ctb_ctx.get(i), side, entry, risk,
                           no_chop=no_chop_wick, no_exhaust=no_chop_wick, no_opp_wick=no_chop_wick,
                           htf_align=htf_align):
                continue
            pos = {"side": side, "entry": entry, "stop": entry - sg * risk, "best": entry, "atr": atrs[i]}
    return trades


# ==============================================================================
# 2. REJ (rejection rule)
# ==============================================================================
def eval_rej(bars15: Sequence[Bar], ctb_ctx: dict[int, dict[str, Any]], start: date, end: date,
             *, rej_filter: bool = False, opp_reverse: bool = False, no_chop: bool = False,
             trail_atr: float = 0.0, buf_atr: float = 0.75) -> list[dict[str, Any]]:
    atrs = rb_sig.atr_series(bars15)
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    cur_d: date | None = None
    day_bars: list[Bar] = []
    day_atrs: list[float] = []
    taken: set[str] = set()

    for i, b in enumerate(bars15):
        d, t = b.start.date(), b.end
        if d != cur_d:
            cur_d, day_bars, day_atrs, taken = d, [], [], set()
        day_bars.append(b)
        day_atrs.append(atrs[i])
        if d < start or d > end:
            continue
        if pos is not None:
            sg = 1.0 if pos["side"] == "LONG" else -1.0
            if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                px = min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])
                trades.append(_close_rec(pos["side"], pos["entry"], px, d, t, "stop"))
                pos = None
            elif t.time() >= time(23, 15):
                trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, "flatten"))
                pos = None
            elif trail_atr > 0:
                pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                if sg * (pos["best"] - pos["entry"]) >= 2.0 * pos["atr"]:
                    ts = pos["best"] - sg * trail_atr * pos["atr"]
                    pos["stop"] = max(pos["stop"], ts) if sg > 0 else min(pos["stop"], ts)

        # Compute rejection signals (temporarily toggling env flags cleanly via helper logic)
        os.environ["REJ_STOP_BUFFER_ATR"] = str(buf_atr)
        os.environ["REJ_FILTER"] = "true" if rej_filter else "false"
        sigs = rb_sig.rejection_signals(day_bars, day_atrs)
        os.environ["REJ_FILTER"] = "false"
        if not sigs:
            continue

        # Bug #2 fix: if opp_reverse=True, allow opposite rejection to close current trade & flip!
        if pos is not None:
            if opp_reverse:
                opp = [s for s in sigs if s.side != pos["side"] and s.side not in taken]
                if opp:
                    trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, "opp_rej"))
                    pos = None
                    sigs = opp
                else:
                    continue
            else:
                continue

        sigs = [s for s in sigs if s.side not in taken]
        if not sigs:
            continue
        s = sigs[0]
        sg = 1.0 if s.side == "LONG" else -1.0
        entry = b.c + sg * SLIP
        risk = sg * (entry - s.stop)
        if risk <= 0:
            continue
        if _ctb_blocks(ctb_ctx.get(i), s.side, entry, risk, no_chop=no_chop):
            continue
        pos = {"side": s.side, "entry": entry, "stop": s.stop, "best": entry, "atr": atrs[i]}
        taken.add(s.side)
    return trades


# ==============================================================================
# 3. SES (India-range session breakout)
# ==============================================================================
def eval_ses(bars15: Sequence[Bar], daily_b: Sequence[Bar], ctb_ctx: dict[int, dict[str, Any]],
             start: date, end: date, *, vol_filter: bool = False, gap_align: bool = False,
             fail_fade: bool = False, no_opp_wick: bool = False) -> list[dict[str, Any]]:
    atrs = rb_sig.atr_series(bars15)
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    cur_d: date | None = None
    day_bars: list[Bar] = []
    day_atrs: list[float] = []
    taken: set[str] = set()
    hist_ranges: list[float] = []
    prior_close: float | None = None
    day_open: float | None = None
    prev_day_bars: list[Bar] = []
    broke_dir: str | None = None
    broke_ext: float = 0.0
    faded_today = False

    for i, b in enumerate(bars15):
        d, t = b.start.date(), b.end
        if d != cur_d:
            if prev_day_bars:
                ir = rb_sig.india_range(prev_day_bars)
                if ir:
                    hist_ranges.append(ir[0] - ir[1])
                prior_close = prev_day_bars[-1].c
            cur_d, day_bars, day_atrs, taken = d, [], [], set()
            prev_day_bars = day_bars
            day_open = b.o
            broke_dir, broke_ext, faded_today = None, 0.0, False
        day_bars.append(b)
        day_atrs.append(atrs[i])
        if d < start or d > end:
            continue

        if pos is not None:
            sg = 1.0 if pos["side"] == "LONG" else -1.0
            if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                px = min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])
                trades.append(_close_rec(pos["side"], pos["entry"], px, d, t, "stop"))
                pos = None
            elif pos.get("tgt") and ((sg > 0 and b.h >= pos["tgt"]) or (sg < 0 and b.l <= pos["tgt"])):
                trades.append(_close_rec(pos["side"], pos["entry"], pos["tgt"], d, t, "target"))
                pos = None
            elif t.time() >= time(23, 15):
                trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, "flatten"))
                pos = None
            elif not pos.get("is_fade"):
                # Normal SES candle exit + ladder stop
                why = rb_sig.candle_exit(day_bars, day_atrs, pos["side"], pos["entry"], pos["entry_bar"])
                if why:
                    trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, "candle_exit"))
                    pos = None
                else:
                    r = rb_sig.india_range(day_bars)
                    if r:
                        hi, lo = r
                        pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                        new_s, _ = rb_sig.ladder_stop(pos["side"], pos["entry"], hi if sg > 0 else lo, hi - lo, pos["best"], pos["stop"])
                        if sg * (new_s - pos["stop"]) > 0:
                            pos["stop"] = new_s

        r = rb_sig.india_range(day_bars)
        if fail_fade and r is not None and time(13, 45) <= t.time() <= time(20, 30):
            hi, lo = r
            if broke_dir is None:
                if b.c > hi:
                    broke_dir, broke_ext = "LONG", b.h
                elif b.c < lo:
                    broke_dir, broke_ext = "SHORT", b.l
            else:
                broke_ext = max(broke_ext, b.h) if broke_dir == "LONG" else min(broke_ext, b.l)
                if not faded_today and pos is None:
                    # Failed breakout: closes back INSIDE the India range -> fade to opposite edge!
                    if broke_dir == "LONG" and b.c < hi:
                        entry = b.c - SLIP
                        stop = broke_ext + 1.0
                        if stop > entry:
                            pos = {"side": "SHORT", "entry": entry, "stop": stop, "tgt": lo, "best": entry, "is_fade": True}
                            faded_today = True
                    elif broke_dir == "SHORT" and b.c > lo:
                        entry = b.c + SLIP
                        stop = broke_ext - 1.0
                        if stop < entry:
                            pos = {"side": "LONG", "entry": entry, "stop": stop, "tgt": hi, "best": entry, "is_fade": True}
                            faded_today = True
            continue

        if pos is not None:
            continue
        sigs = [s for s in rb_sig.session_signals(day_bars) if s.side not in taken]
        if not sigs:
            continue
        s = sigs[0]
        if vol_filter and len(hist_ranges) >= 15:
            med_r = median(hist_ranges[-20:])
            if s.range_h < med_r:
                continue
        if gap_align and prior_close is not None and day_open is not None:
            gap = day_open - prior_close
            if (s.side == "LONG" and gap <= 0) or (s.side == "SHORT" and gap >= 0):
                continue
        sg = 1.0 if s.side == "LONG" else -1.0
        entry = b.c + sg * SLIP
        risk = sg * (entry - s.stop)
        if risk <= 0:
            continue
        if _ctb_blocks(ctb_ctx.get(i), s.side, entry, risk, no_opp_wick=no_opp_wick):
            continue
        pos = {"side": s.side, "entry": entry, "stop": s.stop, "best": entry, "entry_bar": b.end, "is_fade": False}
        taken.add(s.side)
    return trades


# ==============================================================================
# 4. STR (15m structure break)
# ==============================================================================
def eval_str(bars15: Sequence[Bar], ctb_ctx: dict[int, dict[str, Any]], start: date, end: date,
             *, no_exhaust_wick: bool = False, be_t1: bool = False, htf_align: bool = False) -> list[dict[str, Any]]:
    atrs = rb_sig.atr_series(bars15)
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    cur_d: date | None = None
    day_bars: list[Bar] = []
    day_atrs: list[float] = []
    used: set[str] = set()

    for i, b in enumerate(bars15):
        d, t = b.start.date(), b.end
        if d != cur_d:
            cur_d, day_bars, day_atrs, used = d, [], [], set()
        day_bars.append(b)
        day_atrs.append(atrs[i])
        if d < start or d > end:
            continue
        if pos is not None:
            sg = 1.0 if pos["side"] == "LONG" else -1.0
            if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                px = min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])
                trades.append(_close_rec(pos["side"], pos["entry"], px, d, t, "stop"))
                pos = None
            elif t.time() >= time(23, 15):
                trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, "flatten"))
                pos = None
            else:
                pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                if be_t1 and sg * (pos["best"] - pos["entry"]) >= 1.0 * pos["atr"]:
                    pos["stop"] = max(pos["stop"], pos["entry"]) if sg > 0 else min(pos["stop"], pos["entry"])
                ts = pos["best"] - sg * rb_sig.STR_TRAIL_ATR * pos["atr"]
                pos["stop"] = max(pos["stop"], ts) if sg > 0 else min(pos["stop"], ts)

        if pos is not None or atrs[i] <= 0:
            continue
        sigs = [(s, f"{s.key:%H%M}") for s in rb_sig.structure_signals(day_bars, day_atrs)]
        sigs = [(s, k) for s, k in sigs if k not in used]
        if not sigs:
            continue
        trend = rb_sig.structure_trend(bars15[max(0, i - 80): i + 1])
        sigs = [(s, k) for s, k in sigs if trend == ("UP" if s.side == "LONG" else "DOWN")]
        if not sigs:
            continue
        s, key = sigs[0]
        sg = 1.0 if s.side == "LONG" else -1.0
        entry = b.c + sg * SLIP
        risk = rb_sig.STR_STOP_ATR * atrs[i]
        if _ctb_blocks(ctb_ctx.get(i), s.side, entry, risk,
                       no_chop=no_exhaust_wick, no_exhaust=no_exhaust_wick, no_opp_wick=no_exhaust_wick,
                       htf_align=htf_align):
            continue
        pos = {"side": s.side, "entry": entry, "stop": entry - sg * risk, "best": entry, "atr": atrs[i]}
        used.add(key)
    return trades


# ==============================================================================
# 5. VER (5m VWAP + 9 EMA + RSI)
# ==============================================================================
def eval_ver(rows5: Sequence[dict[str, Any]], start: date, end: date,
             *, start_hm: str = "12:30", vwap_slope: float = 0.2, struct_flt: bool = True,
             trail_atr: float = 0.0) -> list[dict[str, Any]]:
    cfg = VerConfig(start=start_hm, vwap_slope_atr=vwap_slope, structure_filter=struct_flt, macd_filter=False)
    bars5 = ver_rules.build(rows5, cfg.ema_n)
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    cur_d: date | None = None
    day_b: list[ver_rules.Bar5] = []

    for b in bars5:
        d, t = b.t.date(), b.end
        if d != cur_d:
            cur_d, day_b = d, []
        day_b.append(b)
        if d < start or d > end:
            continue
        if pos is not None:
            sg = 1.0 if pos["side"] == "LONG" else -1.0
            if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                px = min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])
                trades.append(_close_rec(pos["side"], pos["entry"], px, d, t, "stop"))
                pos = None
            else:
                hit, why = ver_rules.live_exit(pos["side"], b.c, b, t, cfg)
                if hit:
                    trades.append(_close_rec(pos["side"], pos["entry"], b.c, d, t, why))
                    pos = None
                elif trail_atr > 0:
                    pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                    if sg * (pos["best"] - pos["entry"]) >= 1.5 * pos["atr"]:
                        ts = pos["best"] - sg * trail_atr * pos["atr"]
                        pos["stop"] = max(pos["stop"], ts) if sg > 0 else min(pos["stop"], ts)
            continue

        side, _why, _ctx = ver_rules.entry_signal(day_b, cfg)
        if side and b.atr > 0:
            sg = 1.0 if side == "LONG" else -1.0
            entry = b.c + sg * SLIP
            pos = {"side": side, "entry": entry, "stop": entry - sg * cfg.stop_atr * b.atr, "best": entry, "atr": b.atr}
    return trades


# ==============================================================================
# 6. CTB (Candlestick Trading Bible, 1 lot fixed for apples-to-apples)
# ==============================================================================
def eval_ctb(bars15: Sequence[Bar], daily_b: Sequence[Bar], start: date, end: date, cfg: CtbConfig) -> list[dict[str, Any]]:
    from research.ctb_backtest import run_backtest
    cfg1 = replace(cfg, vol_sizing=False, max_lots=1, max_risk_fraction=0.10)
    res = run_backtest(bars15, daily_b, cfg1, start=start, end=end)
    return [{"date": t["date"], "t": t["closed"], "side": t["side"], "entry": t["entry"], "exit": t["exit"],
             "pts": t["pts"], "net": t["net_inr"], "why": t["reason"]} for t in res["trades"]]


def _fmt(st: dict[str, Any]) -> str:
    return f"n={st['n']:3d} win={st['win']:4.1f}% net={st['net']:+7.0f} pf={st['pf']:4.2f} dd={st['dd']:5.0f} (H1={st['h1']:+6.0f} H2={st['h2']:+6.0f})"


def run_suite(label: str, bars15: Sequence[Bar], daily_b: Sequence[Bar], rows5: Sequence[dict[str, Any]] | None,
              start: date, end: date) -> dict[str, dict[str, Any]]:
    print(f"\n==================== {label} ({start} .. {end}) ====================")
    ctb_ctx = _precompute_ctb_context(bars15, daily_b, start, end)
    out: dict[str, dict[str, Any]] = {}

    tests: list[tuple[str, list[dict[str, Any]]]] = [
        ("CMV_BASE",            eval_cmv(bars15, daily_b, ctb_ctx, start, end)),
        ("CMV+NO_CHOP_WICK",    eval_cmv(bars15, daily_b, ctb_ctx, start, end, no_chop_wick=True)),
        ("CMV+BE_T1",           eval_cmv(bars15, daily_b, ctb_ctx, start, end, be_t1=True)),
        ("CMV+HTF_ALIGN",       eval_cmv(bars15, daily_b, ctb_ctx, start, end, htf_align=True)),
        ("CMV+NO_DAILY",        eval_cmv(bars15, daily_b, ctb_ctx, start, end, no_daily=True)),

        ("REJ_BASE",            eval_rej(bars15, ctb_ctx, start, end)),
        ("REJ+REJ_FILTER",      eval_rej(bars15, ctb_ctx, start, end, rej_filter=True)),
        ("REJ+OPP_REVERSE",     eval_rej(bars15, ctb_ctx, start, end, opp_reverse=True)),
        ("REJ+NO_CHOP",         eval_rej(bars15, ctb_ctx, start, end, no_chop=True)),
        ("REJ+TRAIL_2ATR",      eval_rej(bars15, ctb_ctx, start, end, trail_atr=2.0)),

        ("SES_BASE",            eval_ses(bars15, daily_b, ctb_ctx, start, end)),
        ("SES+VOL_MEDIAN",      eval_ses(bars15, daily_b, ctb_ctx, start, end, vol_filter=True)),
        ("SES+GAP_ALIGN",       eval_ses(bars15, daily_b, ctb_ctx, start, end, gap_align=True)),
        ("SES+FAIL_FADE",       eval_ses(bars15, daily_b, ctb_ctx, start, end, fail_fade=True)),
        ("SES+NO_OPP_WICK",     eval_ses(bars15, daily_b, ctb_ctx, start, end, no_opp_wick=True)),

        ("STR_BASE",            eval_str(bars15, ctb_ctx, start, end)),
        ("STR+NO_EXH_WICK",     eval_str(bars15, ctb_ctx, start, end, no_exhaust_wick=True)),
        ("STR+BE_T1",           eval_str(bars15, ctb_ctx, start, end, be_t1=True)),
        ("STR+HTF_ALIGN",       eval_str(bars15, ctb_ctx, start, end, htf_align=True)),

        ("CTB_BASE",            eval_ctb(bars15, daily_b, start, end, CtbConfig())),
        ("CTB+BE_1R",           eval_ctb(bars15, daily_b, start, end, CtbConfig(breakeven_r=1.0))),
        ("CTB+ENGULF_FAKEY",    eval_ctb(bars15, daily_b, start, end, CtbConfig(allow_pin_bar=False, allow_inside_break=False))),
        ("CTB+TRAIL2_NOCAP",    eval_ctb(bars15, daily_b, start, end, CtbConfig(default_rr=5.0, trail_atr=2.0, breakeven_r=1.0))),
    ]

    if rows5 is not None:
        tests.extend([
            ("VER_BASE_1230",   eval_ver(rows5, start, end, start_hm="12:30", vwap_slope=0.0, struct_flt=False)),
            ("VER+SLOPE_STR",   eval_ver(rows5, start, end, start_hm="12:30", vwap_slope=0.2, struct_flt=True)),
            ("VER+US_1800",     eval_ver(rows5, start, end, start_hm="18:00", vwap_slope=0.2, struct_flt=True)),
            ("VER+TRAIL_2ATR",  eval_ver(rows5, start, end, start_hm="12:30", vwap_slope=0.2, struct_flt=True, trail_atr=2.0)),
        ])

    for name, tr in tests:
        st = _stats(tr, start, end)
        out[name] = st
        print(f"  {name:18s} | {_fmt(st)}")
    return out


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    # 1. REAL MCX stitched (Nov + Dec futures)
    nov = os.path.join(args.hist, "CRUDEOILM26NOVFUT.parquet")
    dec = os.path.join(args.hist, "CRUDEOILM26DECFUT.parquet")
    mcx_rows5 = stitched_rows(bt.load5(nov), bt.load5(dec))
    mcx_15 = resample(mcx_rows5, 15)
    mcx_d = daily(mcx_rows5)
    mcx_start, mcx_end = date(2026, 8, 10), mcx_15[-1].start.date()

    res: dict[str, Any] = {}
    res["REAL_MCX"] = run_suite("REAL MCX STITCHED", mcx_15, mcx_d, mcx_rows5, mcx_start, mcx_end)

    # 2. PROXY 6m (May 1 - Nov 16, 2026) and PROXY 1y (Nov 16, 2025 - Nov 16, 2026)
    p15_path = os.path.join(args.hist, "PROXY_WTI_INR_15minute.parquet")
    p5_path = os.path.join(args.hist, "PROXY_WTI_INR_5minute.parquet")
    if os.path.exists(p15_path):
        df15 = pd.read_parquet(p15_path)
        df5 = pd.read_parquet(p5_path) if os.path.exists(p5_path) else None
        for tag, ps, pe in [
            ("PROXY_6m", date(2026, 5, 1), date(2026, 11, 16)),
            ("PROXY_1y", date(2025, 11, 16), date(2026, 11, 16)),
        ]:
            warm = date.fromordinal(ps.toordinal() - 35)
            sub15 = df15[(df15["timestamp"].dt.date >= warm) & (df15["timestamp"].dt.date <= pe)]
            bars15 = from_rows(sub15[["timestamp", "open", "high", "low", "close"]].to_dict(orient="records"), 15)
            d_bars = _daily_from_15m(bars15)
            rows5_sub = None
            if df5 is not None and tag == "PROXY_6m":
                sub5 = df5[(df5["timestamp"].dt.date >= date.fromordinal(ps.toordinal() - 5)) & (df5["timestamp"].dt.date <= pe)]
                rows5_sub = sub5[["timestamp", "open", "high", "low", "close", "volume"]].to_dict(orient="records")
            res[tag] = run_suite(f"{tag} (NOT MCX)", bars15, d_bars, rows5_sub, ps, pe)

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w") as f:
            json.dump(res, f, indent=2)
        print(f"\nSaved audit -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
