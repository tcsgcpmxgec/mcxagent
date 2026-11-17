"""Backtest of the 17 Nov 2026 suggestions for CMV and VER (why both missed the 16:00-19:45 rally). Research only.

Each variant changes ONE thing (plus a few combinations) against the live settings, on the same stored real MCX 5-minute
history, with the same fills and costs. Nothing here changes the live engine.

CMV (research.cmv_backtest.run, i.e. cmv.decision as live; live settings: curve veto, targets 1/2/3, Rs 40,000,
risk 5%, daily loss 4%):
  ma40 / ma30      shorter slow MA on 15m (MA60 = 15 hours still holds yesterday's prices)
  session          15m trend from TODAY's session: close > MA20, close > the session's average price (TWAP of the
                   15m typical prices since 09:00; stored bars have no volume per 15m bar here) and MA20 rising over
                   4 bars; DOWN mirrored. Breakout, daily bias and curve unchanged
  nodaily          daily bias off
  dailyhalf        daily bias off for the signal, but HALF the lots (min 1) when the daily trend disagrees
  gap              no entry in the first 60 min when today opened more than 1 ATR away from yesterday's close
  timestop         exit at the bar close when a trade is 8 bars (2 h) old and its best move was < 0.5 ATR
  + combinations
VER (ver.rules as live; live: window 12:30-22:30, 4H MACD/EMA50 filter, 3 ATR stop, 1 lot):
  nomacd, start0930, start0930_nomacd, macd1h, macd1h_0930
  Exits are checked on 5-minute closes (live checks every 5 s), the stop on the bar extremes.

Verdict per variant (research.cmv_backtest.verdict): CONVINCING only with more net Rs overall AND in each half, no
deeper drawdown and >= 20 trades. One or two days never decide.

Run (copy the history first: gsutil -m cp "gs://mcx01-514711-mcx-history/history/CRUDEOILM/contract/*.parquet" DIR):
  python3 -m research.rule_variants --hist DIR --out research/results/rule_variants.json
"""

from __future__ import annotations

import argparse
import bisect
from dataclasses import replace
from datetime import date, datetime, time, timedelta
import json
from typing import Any, Callable

from cmv import decision, momentum as momentum_mod
from cmv.bars import atr
from cmv.config import CmvConfig
from cmv.contracts import roll_date
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from ver import rules as ver_rules
from ver.rules import VerConfig

NOV_EXP, DEC_EXP = date(2026, 11, 19), date(2026, 12, 18)
LIVE_CMV = CmvConfig(curve_mode="veto", targets_atr="1/2/3")
LIVE_VER = VerConfig(start="12:30")


# ---------------------------------------------------------------- CMV variant pieces
def session_evaluate(orig: Callable[..., Any]) -> Callable[..., Any]:
    """momentum.evaluate with the trend taken from today's session (see module doc)."""
    def evaluate(bars, days, cfg):
        base = orig(bars, days, cfg)
        if len(bars) < max(cfg.ma_fast + 4, cfg.breakout_n + 1, cfg.atr_len + 1):
            return base
        closes = [b.c for b in bars]
        f = sum(closes[-cfg.ma_fast:]) / cfg.ma_fast
        f4 = sum(closes[-cfg.ma_fast - 4:-4]) / cfg.ma_fast
        today = [b for b in bars if b.start.date() == bars[-1].start.date()]
        twap = sum((b.h + b.l + b.c) / 3 for b in today) / len(today)
        c = closes[-1]
        st = "UP" if (c > f and c > twap and f > f4) else "DOWN" if (c < f and c < twap and f < f4) else "NONE"
        prev = bars[-cfg.breakout_n - 1:-1]
        hi, lo = max(b.h for b in prev), min(b.l for b in prev)
        brk = (st == "UP" and c > hi) or (st == "DOWN" and c < lo)
        db = momentum_mod.daily_bias(days, cfg)
        why = f"session: close {c:.0f}, MA{cfg.ma_fast} {f:.0f} (4 bars ago {f4:.0f}), session avg {twap:.0f} -> {st}; daily {db}"
        if st != "NONE" and db == "UNAVAILABLE":
            return momentum_mod.Momentum("NONE", brk, base.strength, why + " (no daily history)", f, base.ma_slow, db)
        if st != "NONE" and db not in ("OFF", st):
            return momentum_mod.Momentum("NONE", brk, base.strength, why + " (daily disagrees)", f, base.ma_slow, db)
        return momentum_mod.Momentum(st, brk, base.strength, why, f, base.ma_slow, db)
    return evaluate


def bar_wrapper(orig: Callable[..., Any], *, dailyhalf: bool, gap: bool, timestop: bool) -> Callable[..., Any]:
    def on_bar(**kw):
        cfg, now, bars, days, pos = kw["cfg"], kw["now"], kw["bars"], kw["days"], kw["position"]
        if timestop and pos is not None and pos.opened_at is not None and pos.atr > 0:
            sg = 1 if pos.side == "LONG" else -1
            if now - pos.opened_at >= timedelta(minutes=8 * cfg.timeframe_min) and sg * (pos.best - pos.entry) < 0.5 * pos.atr:
                return decision.Decision("EXIT", pos.side, "time stop: 8 bars without 0.5 ATR progress", context={})
        dec = orig(**kw)
        if dec.action != "ENTER":
            return dec
        if gap and days and bars:
            today = [b for b in bars if b.start.date() == bars[-1].start.date()]
            a = atr(bars, cfg.atr_len)
            first_hour = now.hour * 60 + now.minute <= 10 * 60
            if today and first_hour and a > 0 and abs(today[0].o - days[-1].c) > a:
                return decision.Decision("NONE", dec.side, "gap rule: first hour after a gap > 1 ATR", context=dec.context)
        if dailyhalf:
            db = momentum_mod.daily_bias(days, replace(cfg, daily_bias=True))
            if db != ("UP" if dec.side == "LONG" else "DOWN") and dec.lots > 1:
                return replace(dec, lots=max(1, dec.lots // 2), reason=dec.reason + "; half size (daily disagrees)")
        return dec
    return on_bar


CMV_VARIANTS: dict[str, dict[str, Any]] = {
    "ma40": {"set": {"ma_slow": 40}},
    "ma30": {"set": {"ma_slow": 30}},
    "session": {"session": True},
    "nodaily": {"set": {"daily_bias": False}},
    "dailyhalf": {"set": {"daily_bias": False}, "dailyhalf": True},
    "gap": {"gap": True},
    "timestop": {"timestop": True},
    "session+dailyhalf": {"session": True, "set": {"daily_bias": False}, "dailyhalf": True},
    "dailyhalf+timestop": {"set": {"daily_bias": False}, "dailyhalf": True, "timestop": True},
    "gap+timestop": {"gap": True, "timestop": True},
    "session+dailyhalf+gap+timestop": {"session": True, "set": {"daily_bias": False}, "dailyhalf": True, "gap": True,
                                       "timestop": True},
    "ma40+dailyhalf+timestop": {"set": {"ma_slow": 40, "daily_bias": False}, "dailyhalf": True, "timestop": True},
}


def run_cmv(v: dict[str, Any], m1, m2, start: date, end: date) -> dict[str, Any]:
    cfg = replace(LIVE_CMV, **v.get("set", {}))
    orig_eval, orig_bar = momentum_mod.evaluate, decision.on_bar
    try:
        if v.get("session"):
            decision.momentum_mod.evaluate = session_evaluate(orig_eval)
        if v.get("dailyhalf") or v.get("gap") or v.get("timestop"):
            decision.on_bar = bar_wrapper(orig_bar, dailyhalf=bool(v.get("dailyhalf")), gap=bool(v.get("gap")),
                                          timestop=bool(v.get("timestop")))
        return bt.run(cfg, m1, m2, m2, NOV_EXP, DEC_EXP, start, end) if start <= end else {"trades": 0, "net_inr": 0}
    finally:
        decision.momentum_mod.evaluate = orig_eval
        decision.on_bar = orig_bar


# ---------------------------------------------------------------- VER backtest (ver.rules as live)
def stitched_rows(nov: list[dict[str, Any]], dec: list[dict[str, Any]]) -> list[dict[str, Any]]:
    roll = roll_date(NOV_EXP, LIVE_CMV.roll_trading_days)
    return [r for r in nov if r["timestamp"].date() < roll] + [r for r in dec if r["timestamp"].date() >= roll]


def run_ver(cfg: VerConfig, rows: list[dict[str, Any]], start: date, end: date) -> dict[str, Any]:
    bars = ver_rules.build(rows, cfg.ema_n)
    ts = [r["timestamp"] for r in rows]
    mult = float(get_multiplier("CRUDEOILM"))
    slip = bt.SLIP
    pos: dict[str, Any] | None = None
    trades: list[dict[str, Any]] = []
    htf: dict[datetime, str] = {}
    flat = ver_rules._hm(cfg.flatten)

    def close(px: float, t: datetime, why: str) -> None:
        nonlocal pos
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["entry"])
        inr = pts * mult - round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=mult, lots=1)
        trades.append({"opened": f"{pos['t']:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "side": pos["side"],
                       "entry": pos["entry"], "exit": round(px, 2), "pts": round(pts, 1), "net_inr": round(inr, 0),
                       "exit_reason": why})
        pos = None

    for i, b in enumerate(bars):
        d = b.t.date()
        if d < start or d > end or i < 30:
            continue
        end_t = b.end
        if pos is not None:
            sg = 1 if pos["side"] == "LONG" else -1
            if sg * (b.o - pos["stop"]) <= 0:
                close(b.o - sg * slip, end_t, "stop (gap)")
            elif (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                close(pos["stop"] - sg * slip, end_t, "stop")
            else:
                hit, why = ver_rules.live_exit(pos["side"], b.c, bars[i - 1], end_t, cfg)
                if hit:
                    close(b.c - sg * slip, end_t, why)
        if pos is not None or end_t.time() >= flat:
            continue
        side, why, ctx = ver_rules.entry_signal(bars[i - 40:i + 1], cfg)
        if side and cfg.macd_filter:
            anchor = end_t.replace(hour=9, minute=0)
            key = anchor + timedelta(hours=cfg.macd_hours * int((end_t - anchor) // timedelta(hours=cfg.macd_hours)))
            if key not in htf:
                lo = bisect.bisect_left(ts, end_t - timedelta(days=30))
                hi = bisect.bisect_left(ts, end_t)
                htf[key] = ver_rules.trend_htf(rows[lo:hi], end_t, cfg.macd_hours)[0]
            if htf[key] != ("UP" if side == "LONG" else "DOWN"):
                side = None
        if side and b.atr > 0:
            sg = 1 if side == "LONG" else -1
            entry = b.c + sg * slip
            pos = {"side": side, "entry": entry, "stop": entry - sg * cfg.stop_atr * b.atr, "t": end_t}
    out = bt.stats([x["pts"] for x in trades], [x["net_inr"] for x in trades])
    out["trade_list"] = trades
    return out


VER_VARIANTS: dict[str, dict[str, Any]] = {
    "nomacd": {"macd_filter": False},
    "start0930": {"start": "09:30"},
    "start0930_nomacd": {"start": "09:30", "macd_filter": False},
    "macd1h": {"macd_hours": 1},
    "macd1h_0930": {"macd_hours": 1, "start": "09:30"},
}


# ---------------------------------------------------------------- report
def day_net(r: dict[str, Any], day: str) -> float:
    return round(sum(t["net_inr"] for t in r.get("trade_list") or [] if str(t.get("closed", "")).startswith(day)), 0)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True, help="folder with CRUDEOILM26NOVFUT/26DECFUT parquet files")
    ap.add_argument("--start", default="2026-08-10", help="first liquid session of the NOV contract")
    ap.add_argument("--end", default=None)
    ap.add_argument("--capital", type=float, default=40000.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", default="2026-11-16,2026-11-17", help="also show the net of these single days")
    a = ap.parse_args(argv)
    bt.CAPITAL = a.capital
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    m1, m2 = bt.Series(nov, LIVE_CMV.timeframe_min), bt.Series(dec, LIVE_CMV.timeframe_min)
    start = date.fromisoformat(a.start)
    last = max(r["timestamp"].date() for r in dec)
    end = date.fromisoformat(a.end) if a.end else last
    sessions = sorted({r["timestamp"].date() for r in stitched_rows(nov, dec) if start <= r["timestamp"].date() <= end})
    mid = sessions[len(sessions) // 2]
    days = [x for x in a.days.split(",") if x]
    slim = lambda r: {k: v for k, v in r.items() if k != "trade_list"}  # noqa: E731
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sessions), "halves_split": str(mid),
                           "capital": a.capital, "cmv": {}, "ver": {}}

    def line(name: str, r: dict[str, Any], h: list[dict[str, Any]], v: str = "") -> str:
        ds = " ".join(f"{d[5:]} {day_net(r, d):+,.0f}" for d in days)
        return (f"  {name:34s} trades {r.get('trades', 0):3d} win {r.get('win_pct', 0):3d}% PF {str(r.get('profit_factor')):5s} "
                f"net Rs {r.get('net_inr', 0):+9,.0f} maxDD {r.get('max_drawdown_inr', 0):+8,.0f} | halves "
                f"{h[0].get('net_inr', 0):+,.0f} / {h[1].get('net_inr', 0):+,.0f} | {ds}" + (f"\n  {'':34s} -> {v}" if v else ""))

    print(f"period {start}..{end}: {len(sessions)} sessions, halves split at {mid}; real MCX 5m, costs included, "
          f"capital Rs {a.capital:,.0f}")
    print("\nCMV (live: curve veto, targets 1/2/3)")
    base = run_cmv({}, m1, m2, start, end)
    bh = [run_cmv({}, m1, m2, start, mid - timedelta(days=1)), run_cmv({}, m1, m2, mid, end)]
    print(line("LIVE SETTINGS (baseline)", base, bh))
    out["cmv"]["baseline"] = {"full": slim(base), "halves": [slim(x) for x in bh], "days": {d: day_net(base, d) for d in days},
                              "trades": base.get("trade_list")}
    for name, v in CMV_VARIANTS.items():
        r = run_cmv(v, m1, m2, start, end)
        h = [run_cmv(v, m1, m2, start, mid - timedelta(days=1)), run_cmv(v, m1, m2, mid, end)]
        verdict = bt.verdict(base, r, list(zip(bh, h)))
        print(line(name, r, h, verdict))
        out["cmv"][name] = {"full": slim(r), "halves": [slim(x) for x in h], "verdict": verdict,
                            "days": {d: day_net(r, d) for d in days}, "trades": r.get("trade_list")}

    rows = stitched_rows(nov, dec)
    print("\nVER (live: 12:30-22:30, 4H MACD/EMA50 filter, 3 ATR stop, 1 lot; exits on 5m closes)")
    vb = run_ver(LIVE_VER, rows, start, end)
    vbh = [run_ver(LIVE_VER, rows, start, mid - timedelta(days=1)), run_ver(LIVE_VER, rows, mid, end)]
    print(line("LIVE SETTINGS (baseline)", vb, vbh))
    out["ver"]["baseline"] = {"full": slim(vb), "halves": [slim(x) for x in vbh], "days": {d: day_net(vb, d) for d in days},
                              "trades": vb.get("trade_list")}
    for name, kw in VER_VARIANTS.items():
        cfg = replace(LIVE_VER, **kw)
        r = run_ver(cfg, rows, start, end)
        h = [run_ver(cfg, rows, start, mid - timedelta(days=1)), run_ver(cfg, rows, mid, end)]
        verdict = bt.verdict(vb, r, list(zip(vbh, h)))
        print(line(name, r, h, verdict))
        out["ver"][name] = {"full": slim(r), "halves": [slim(x) for x in h], "verdict": verdict,
                            "days": {d: day_net(r, d) for d in days}, "trades": r.get("trade_list")}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
