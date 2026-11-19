"""Exit study for the rule books (owner, 19 Nov 2026: "the entries on the signals are correct, it is only stop and target
that is not properly configured"). Research only: nothing here changes the live books.

Entries are the live rules, unchanged (rulebooks.signals: rejection_signals, session_signals, structure_signals with
STR's 15m trend filter). Only what happens after the entry changes. Every variant is applied to the same signals.

Live exits (reference, per book):
  rej  1 lot, stop at the day extreme + REJ_STOP_BUFFER_ATR, no target, out at the stop or 23:15
  ses  1 lot, stop at the day extreme, ladder: each 1x India range beyond the edge moves the stop (entry, then the
       previous target); out at the stop or 23:15 (the live "candle exit after 3 ATR" is NOT modelled here)
  str  3 lots, stop 1.5 ATR, T1 1 ATR and T2 next swing level (1 lot each), 3 ATR trail on everything, 23:15
Variants (1 lot, same entries): fixed targets 1 / 1.5 / 2 ATR; breakeven at +1 ATR; breakeven + target; PROFIT_LOCK
1/0.5; a 2 ATR trail; the stop 0.5 / 1 ATR further out (against stop sweeps); reversal (close and take the same book's
opposite signal, instead of one position per book); for str also the trend filter off / MA10 vs MA30.

Fills: entry at the signal candle's close +/- 1 pt; inside each price bar the stop is checked on the adverse extreme FIRST,
then targets on the favourable extreme (conservative); stops fill 1 pt worse; 23:15 at that bar's open. Costs core.costs.
Verdict per variant against the book's live exit: more net Rs AND better in each half AND no deeper drawdown AND >= 20
trades. Small samples are flagged; nothing is adopted from one day.

Runs:
  real MCX (stored history, ~72 sessions from 10 Aug 2026):
    python3 -m research.book_exits --hist ~/hist --out research/results/book_exits.json
  6 months or more on the PROXY (WTI x USD/INR, 5m; labelled PROXY, not MCX):
    gsutil cp "gs://mcx01-514711-mcx-history/proxy/WTI_INR/PROXY_WTI_INR_5minute.parquet" ~/hist/
    python3 -m research.book_exits --proxy ~/hist/PROXY_WTI_INR_5minute.parquet --start 2026-05-19 --out research/results/book_exits_proxy6m.json
  one day from 15m candles saved from the dashboard chart (no 5m: exits on 15m extremes, rougher):
    python3 -m research.book_exits --chart-json today.json --out /tmp/x.json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
from typing import Any, Callable, Sequence

from cmv.bars import Bar, resample
from core import book_exit
from core.costs import round_trip_cost_inr
from rulebooks import signals as S

SLIP = 1.0
MULT = 10.0           # CRUDEOILM
FLAT = time(23, 15)

VARIANTS: dict[str, dict[str, Any]] = {
    "live": {},
    "T 1 ATR": {"tgt": 1.0},
    "T 1.5 ATR": {"tgt": 1.5},
    "T 2 ATR": {"tgt": 2.0},
    "BE at +1 ATR (hold)": {"be": 1.0},
    "BE +1, T 2 ATR": {"be": 1.0, "tgt": 2.0},
    "PROFIT_LOCK 1/0.5": {"lock": (1.0, 0.5)},
    "trail 2 ATR": {"trail": 2.0},
    "stop +0.5 ATR": {"buf": 0.5},
    "stop +1 ATR": {"buf": 1.0},
    "stop +0.5 ATR, T 1.5": {"buf": 0.5, "tgt": 1.5},
    "reverse": {"rev": True},
    "reverse, T 1.5": {"rev": True, "tgt": 1.5},
}
STR_ONLY = {"str: no trend filter": {"filter": None}, "str: filter MA10/30": {"filter": (10, 30)}}


@dataclass
class Pos:
    side: str
    entry: float
    stop: float
    atr: float
    lots: int
    t: datetime
    targets: list[float] = field(default_factory=list)
    trail: float = 0.0
    be: float = 0.0
    lock: tuple[float, float] | None = None
    ladder: tuple[float, float] | None = None
    key: Any = None
    best: float = 0.0
    fills: list[tuple[float, int, str]] = field(default_factory=list)

    @property
    def sg(self) -> int:
        return 1 if self.side == "LONG" else -1


def _close(p: Pos, px: float, n: int, why: str) -> None:
    p.fills.append((px, n, why))
    p.lots -= n


def step(p: Pos, o: float, h: float, l: float) -> None:
    """One price bar for an open position: stop on the adverse extreme first, then targets, then stop updates."""
    sg = p.sg
    adv, fav = (l, h) if sg > 0 else (h, l)
    if sg * (o - p.stop) <= 0:
        _close(p, o - sg * SLIP, p.lots, "stop (gap)")
        return
    if sg * (adv - p.stop) <= 0:
        _close(p, p.stop - sg * SLIP, p.lots, "stop" if not p.fills else "stop after target")
        return
    p.best = max(p.best, fav) if sg > 0 else min(p.best, fav)
    while p.targets and p.lots > 0 and sg * (fav - p.targets[0]) >= 0:
        t = p.targets.pop(0)
        _close(p, t - sg * SLIP, p.lots if not p.targets and not p.trail else 1, f"T{len(p.fills) + 1}")
    if p.lots <= 0:
        return
    new = p.stop
    if p.be and sg * (p.best - p.entry) >= p.be * p.atr:
        new = max(new, p.entry) if sg > 0 else min(new, p.entry)
    if p.trail:
        tr = p.best - sg * p.trail * p.atr
        new = max(new, tr) if sg > 0 else min(new, tr)
    if p.lock:
        lk = book_exit.lock_stop(p.side, p.entry, p.best, new, p.atr, p.lock)
        if lk is not None:
            new = lk
    if p.ladder:
        new, _ = S.ladder_stop(p.side, p.entry, p.ladder[0], p.ladder[1], p.best, new)
    p.stop = round(new, 2)


def result(p: Pos, book: str) -> dict[str, Any]:
    n0 = sum(n for _, n, _ in p.fills)
    pts = sum(p.sg * (px - p.entry) * n for px, n, _ in p.fills)
    inr = sum(p.sg * (px - p.entry) * MULT * n - round_trip_cost_inr(side=p.side, entry=p.entry, exit=px, multiplier=MULT,
                                                                       lots=n) for px, n, _ in p.fills)
    return {"book": book, "day": str(p.t.date()), "opened": f"{p.t:%Y-%m-%d %H:%M}", "side": p.side,
            "entry": round(p.entry, 1), "lots": n0, "pts_per_lot": round(pts / max(n0, 1), 1), "net_inr": round(inr, 0),
            "net_inr_per_lot": round(inr / max(n0, 1), 0), "best_pts": round(p.sg * (p.best - p.entry), 1),
            "exits": " + ".join(f"{w} {px:.0f}x{n}" for px, n, w in p.fills)}


def ma_trend(closes: Sequence[float], fast: int, slow: int) -> str | None:
    if len(closes) < slow:
        return None
    f, s = sum(closes[-fast:]) / fast, sum(closes[-slow:]) / slow
    return "UP" if f > s else "DOWN" if f < s else None


def open_pos(book: str, sig: S.Signal, b: Bar, atr: float, day: Sequence[Bar], v: dict[str, Any]) -> Pos:
    sg = 1 if sig.side == "LONG" else -1
    entry = b.c + sg * SLIP
    generic = any(k in v for k in ("tgt", "be", "lock", "trail")) and book == "str"
    if book == "str" and not generic:
        stop = entry - sg * S.STR_STOP_ATR * atr - sg * v.get("buf", 0.0) * atr
        t1, t2 = S.structure_targets(day, sig.side, entry, atr)
        tg = [t1, t2] if not v.get("tgt") else [entry + sg * v["tgt"] * atr]
        return Pos(sig.side, entry, stop, atr, 3 if not v.get("tgt") else 1, b.end, targets=tg,
                   trail=S.STR_TRAIL_ATR, key=sig.key, best=entry)
    stop = (entry - sg * S.STR_STOP_ATR * atr) if book == "str" else sig.stop
    stop -= sg * v.get("buf", 0.0) * atr
    p = Pos(sig.side, entry, stop, atr, 1, b.end, key=sig.key, best=entry, be=v.get("be", 0.0),
            lock=v.get("lock"), trail=v.get("trail", 0.0))
    if v.get("tgt"):
        p.targets = [entry + sg * v["tgt"] * atr]
    if book == "ses" and not v:
        p.ladder = (sig.level, sig.range_h)
    elif book == "ses" and set(v) <= {"buf", "rev"}:
        p.ladder = (sig.level, sig.range_h)
    return p


def run_book(book: str, v: dict[str, Any], days: dict[date, list[Bar]], atr_of: Callable[[Bar], float],
             price_bars: Callable[[Bar], list[tuple[datetime, float, float, float, float]]],
             closes_upto: Callable[[Bar], list[float]], start: date, end: date) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    filt = v.get("filter", (S.STR_TREND_FAST, S.STR_TREND_SLOW))
    for d in sorted(days):
        if not (start <= d <= end):
            continue
        day = days[d]
        atrs = [atr_of(b) for b in day]
        pos: Pos | None = None
        sides_done: set[str] = set()
        keys_done: set[Any] = set()
        for i, b in enumerate(day):
            if pos is not None and pos.t <= b.start:
                for (t, o, h, l, c) in price_bars(b):
                    if t.time() >= FLAT:
                        _close(pos, o - pos.sg * SLIP, pos.lots, "23:15")
                    else:
                        step(pos, o, h, l)
                    if pos.lots <= 0:
                        out.append(result(pos, book))
                        pos = None
                        break
            if b.end.time() > time(22, 45):
                continue
            sub = day[: i + 1]
            if book == "rej":
                sigs = S.rejection_signals(sub, atrs[: i + 1])
            elif book == "ses":
                sigs = [s for s in S.session_signals(sub) if s.side not in sides_done]
            else:
                sigs = [s for s in S.structure_signals(sub, atrs[: i + 1]) if s.key not in keys_done]
                if filt:
                    tr = ma_trend(closes_upto(b), *filt)
                    sigs = [s for s in sigs if tr == ("UP" if s.side == "LONG" else "DOWN")]
            if not sigs:
                continue
            sig = sigs[0]
            if pos is not None:
                if v.get("rev") and sig.side != pos.side:
                    _close(pos, b.c - pos.sg * SLIP, pos.lots, "reverse")
                    out.append(result(pos, book))
                    pos = None
                else:
                    continue
            pos = open_pos(book, sig, b, atrs[i], sub, v)
            sides_done.add(sig.side)
            keys_done.add(sig.key)
        if pos is not None:          # no 23:15 bar stored: close at the day's last price
            _close(pos, day[-1].c, pos.lots, "end of data")
            out.append(result(pos, book))
    return out


def summary(tr: list[dict[str, Any]]) -> dict[str, Any]:
    if not tr:
        return {"trades": 0, "net_inr": 0, "net_inr_per_lot": 0, "max_drawdown_inr": 0}
    inr = [t["net_inr"] for t in tr]
    eq = pk = dd = 0.0
    for x in inr:
        eq += x
        pk = max(pk, eq)
        dd = min(dd, eq - pk)
    w, lo = [x for x in inr if x > 0], [x for x in inr if x <= 0]
    return {"trades": len(tr), "win_pct": round(100 * len(w) / len(tr)), "net_inr": round(sum(inr)),
            "net_inr_per_lot": round(sum(t["net_inr_per_lot"] for t in tr)),
            "profit_factor": round(sum(w) / -sum(lo), 2) if lo and sum(lo) < 0 else None,
            "max_drawdown_inr": round(dd)}


def verdict(base: dict[str, Any], cand: dict[str, Any], halves: list[tuple[dict[str, Any], dict[str, Any]]]) -> str:
    why = []
    if cand["trades"] < 20:
        why.append(f"only {cand['trades']} trades")
    if cand["net_inr_per_lot"] <= base["net_inr_per_lot"]:
        why.append("not more net per lot")
    for i, (b, c) in enumerate(halves, 1):
        if c["net_inr_per_lot"] <= b["net_inr_per_lot"]:
            why.append(f"not better in half {i}")
    if cand["max_drawdown_inr"] < base["max_drawdown_inr"]:
        why.append("deeper drawdown")
    return "CONVINCING" if not why else "NOT YET: " + "; ".join(why)


def from_rows(rows: list[dict[str, Any]]):
    bars = resample(rows, 15)
    atrs = S.atr_series(bars)
    A = {b.start: a for b, a in zip(bars, atrs)}
    idx = {b.start: i for i, b in enumerate(bars)}
    closes = [b.c for b in bars]
    days: dict[date, list[Bar]] = {}
    for b in bars:
        days.setdefault(b.start.date(), []).append(b)
    by15: dict[datetime, list[tuple[datetime, float, float, float, float]]] = {}
    for r in rows:
        t = r["timestamp"]
        k = t.replace(minute=t.minute - (t.minute % 15), second=0, microsecond=0)
        by15.setdefault(k, []).append((t, r["open"], r["high"], r["low"], r["close"]))
    return days, (lambda b: A[b.start]), (lambda b: by15.get(b.start, [])), (lambda b: closes[: idx[b.start] + 1])


def from_chart(path: str):
    """Dashboard chart JSON (GET /api/v1/rulebooks/chart?day=...): 15m candles with atr, ma20, ma60. The STR filter uses
    the chart's MA20 vs MA60 (the live filter); other MA pairs are not available here."""
    d = json.load(open(path))
    bars, A, M = [], {}, {}
    for x in d["bars"]:
        b = Bar(datetime.fromisoformat(x["t"]), x["o"], x["h"], x["l"], x["c"], 15)
        bars.append(b)
        A[b.start], M[b.start] = x["atr"], (x["ma20"], x["ma60"])
    days = {bars[0].start.date(): bars}
    fake = lambda b: [b.c] * 59 + [b.c + (1 if M[b.start][0] > M[b.start][1] else -1)]  # noqa: E731  MA20>MA60 -> UP
    return days, (lambda b: A[b.start]), (lambda b: [(b.start, b.o, b.h, b.l, b.c)]), fake


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs data
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--hist")
    g.add_argument("--proxy")
    g.add_argument("--chart-json")
    ap.add_argument("--start", default="2026-08-10")
    ap.add_argument("--end", default=None)
    ap.add_argument("--books", default="rej,ses,str")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.chart_json:
        days, atr_of, pbars, closes = from_chart(a.chart_json)
        label = "ONE DAY, 15m candles from the dashboard (exits on 15m extremes)"
    else:
        from research import cmv_backtest as bt
        if a.hist:
            from research.rule_variants import stitched_rows
            rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
            label = "real MCX CRUDEOILM 5m"
        else:
            rows = bt.load5(a.proxy)
            label = "PROXY WTI x USD/INR 5m (not MCX)"
        days, atr_of, pbars, closes = from_rows(rows)
    if a.chart_json and a.start == "2026-08-10":
        a.start = str(min(days))
    start = date.fromisoformat(a.start)
    end = date.fromisoformat(a.end) if a.end else max(days)
    sess = sorted(d for d in days if start <= d <= end)
    mid = sess[len(sess) // 2] if sess else start
    print(f"{start}..{end}: {len(sess)} sessions ({label}); halves split at {mid}; costs included, 1 pt slippage a side")
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sess), "data": label, "books": {}}
    for book in a.books.split(","):
        vs = dict(VARIANTS, **(STR_ONLY if book == "str" else {}))
        print(f"\n== {book} ==\n{'variant':24s} {'tr':>3s} {'win%':>4s} {'PF':>5s} {'net Rs/lot':>10s} {'maxDD':>7s} "
              f"{'half1':>7s} {'half2':>7s}  verdict")
        base = None
        out["books"][book] = {}
        for name, v in vs.items():
            tr = run_book(book, v, days, atr_of, pbars, closes, start, end)
            s = summary(tr)
            h = [summary([t for t in tr if t["day"] < str(mid)]), summary([t for t in tr if t["day"] >= str(mid)])]
            vd = "reference" if base is None else verdict(base[0], s, list(zip(base[1], h)))
            if base is None:
                base = (s, h)
            print(f"{name:24s} {s['trades']:3d} {s.get('win_pct', 0):4d} {str(s.get('profit_factor')):>5s} "
                  f"{s.get('net_inr_per_lot', 0):+10,} {s['max_drawdown_inr']:+7,} {h[0].get('net_inr_per_lot', 0):+7,} "
                  f"{h[1].get('net_inr_per_lot', 0):+7,}  {vd}", flush=True)
            out["books"][book][name] = {"variant": {k: list(x) if isinstance(x, tuple) else x for k, x in v.items()},
                                        "summary": s, "halves": h, "verdict": vd, "trades": tr}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
