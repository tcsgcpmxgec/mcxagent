"""Equal highs / equal lows ("liquidity pools") study (owner, 21 Nov 2026: where can equal liquidity fit our engines, and
backtest it). Research only: nothing here changes the live books, settings or env vars.

Pool: two or more touch points at about the same price, where stops are expected to rest just beyond.
  touch points   today's confirmed 15m swing highs (lows), k = 2 as STR, plus the previous session's high (low)
  equal          within POOL_TOL_ATR x ATR (default 0.2) of each other, at least POOL_GAP candles apart (default 3),
                 with no candle in between trading beyond them (the pool was intact when the second touch formed)
  level          the outer touch (the higher of equal highs / the lower of equal lows)
  known from     the candle that confirmed the second swing (swing index + k): no look-ahead
  swept          the first later candle trading beyond the level

Where it can fit (each tested against the book's live rules on the same data; entries/exits as research/book_exits.py):
  rej  "pool sweeps only": take the rejection only when its new day extreme swept a pool known before that candle
       (quality filter: a rejection that took liquidity, not just a new extreme)
  ses  "stop past pool": when the stop (day extreme -/+ 1) sits less than POOL_STOP_NEAR_ATR inside a same-side pool, move
       it to the pool level -/+ (1 + POOL_STOP_BUF_ATR x ATR): the stop no longer sits on the obvious sweep point
  str  "stop past pool" (same rule on the 1.5 ATR stop) and "T2 at pool": T2 just in front of the nearest opposite pool
       beyond T1 (pools as magnets), else the live T2
  liq  NEW book (not live): sweep and reclaim. A candle trades beyond an unswept pool and that candle or one of the next
       LIQ_RECLAIM_BARS closes back inside the level -> trade back into the range at the close. Stop beyond the sweep
       extreme -/+ (1 + LIQ_STOP_BUF_ATR x ATR). One trade per pool, one position, entries 09:30-22:30, 23:15 flatten.
       Exit variants: hold (as REJ), T 1.5 ATR, trail 2 ATR, T at the opposite pool / day extreme.
  liq exit (combines the books): when a sweep-and-reclaim fires against an open rej/ses/str position, that position
       closes at the close (the breakout it bought was a liquidity grab). "combined" runs all books on one account.
  CMV is not simulated here (its own backtest, research/cmv_backtest.py); see the notes in docs/analysis.

Verdict for a change to a live book: as book_exits (more net per lot overall and in each half, no deeper drawdown,
>= 20 trades). For the new liq book: >= 20 trades, net > 0 in each half. Small samples are flagged.

Runs (Cloud Shell; stored history as research/book_exits.py):
  python3 -m research.equal_liquidity --hist ~/hist --out research/results/equal_liquidity.json
  python3 -m research.equal_liquidity --proxy ~/hist/PROXY_WTI_INR_5minute.parquet --start 2026-05-19 \
      --out research/results/equal_liquidity_proxy6m.json
  local smoke check (15m candles only, exits on 15m extremes):
    python3 -m research.equal_liquidity --rows15 tests/data_crude_15m_2026-11-13_17.json --out /tmp/eq.json
    python3 -m research.equal_liquidity --chart-json tests/data_chart_2026-11-19_15m.json --out /tmp/eq.json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time
import json
from typing import Any, Callable, Sequence

from cmv.bars import Bar, from_rows as bars_from_rows
from research import book_exits as bx
from rulebooks import signals as S

POOL_TOL_ATR = 0.2
POOL_GAP = 3
POOL_STOP_NEAR_ATR = 0.5
POOL_STOP_BUF_ATR = 0.5
LIQ_RECLAIM_BARS = 2
LIQ_STOP_BUF_ATR = 0.25
LIQ_FIRST, LIQ_LAST = time(9, 30), time(22, 30)


@dataclass(frozen=True, slots=True)
class Pool:
    kind: str            # HIGH (equal highs, buy stops above) / LOW (equal lows, sell stops below)
    level: float
    touches: int
    known: int           # index of the candle from which the pool is known (-1: before today's first candle)
    swept: int | None    # index of the first candle that traded beyond the level (None: intact)
    key: tuple[str, float]


def pools(day: Sequence[Bar], atr: float, prev: tuple[float, float] | None = None, tol_atr: float = POOL_TOL_ATR,
          gap: int = POOL_GAP, k: int = S.STR_K) -> list[Pool]:
    """Pools known at the close of the LAST candle of `day` (today's closed candles). `prev` = previous session (high, low)."""
    if not day or atr <= 0:
        return []
    tol = tol_atr * atr
    hs, ls = S.swings_k(day, k)
    out: list[Pool] = []
    for kind, pts, prev_px in (("HIGH", hs, prev[0] if prev else None), ("LOW", ls, prev[1] if prev else None)):
        sg = 1 if kind == "HIGH" else -1
        touch = ([(-10**6, prev_px)] if prev_px is not None else []) + list(pts)
        used: set[int] = set()
        for bi in range(len(touch) - 1, 0, -1):          # newest second touch first
            jb, pb = touch[bi]
            if bi in used:
                continue
            grp = [(jb, pb)]
            for ai in range(bi - 1, -1, -1):
                ja, pa = touch[ai]
                if ai in used or abs(pa - pb) > tol or jb - ja < gap:
                    continue
                lvl = max(pa, pb) if sg > 0 else min(pa, pb)
                between = day[max(ja + 1, 0):jb]
                if any(sg * ((x.h if sg > 0 else x.l) - lvl) > 0 for x in between):
                    continue
                grp.append((ja, pa))
                used.add(ai)
            if len(grp) < 2:
                continue
            used.add(bi)
            lvl = max(p for _, p in grp) if sg > 0 else min(p for _, p in grp)
            known = jb + k
            swept = next((m for m in range(jb + 1, len(day)) if sg * ((day[m].h if sg > 0 else day[m].l) - lvl) > 0), None)
            out.append(Pool(kind, round(lvl, 1), len(grp), known, swept, (kind, round(lvl, 1))))
    return out


def pool_stop(side: str, stop: float, pl: Sequence[Pool], atr: float, upto: int) -> float:
    """Move a stop that sits just past a same-side pool (LOW pool for a LONG) to beyond the pool + buffer."""
    sg = 1 if side == "LONG" else -1
    kind = "LOW" if sg > 0 else "HIGH"
    best = stop
    for p in pl:
        if p.kind != kind or p.known > upto:
            continue
        if 0 <= sg * (p.level - stop) <= POOL_STOP_NEAR_ATR * atr:
            new = p.level - sg * (1 + POOL_STOP_BUF_ATR * atr)
            best = min(best, new) if sg > 0 else max(best, new)
    return round(best, 2)


def pool_target(side: str, t1: float, pl: Sequence[Pool], upto: int) -> float | None:
    """Nearest opposite pool beyond T1 (HIGH pool for a LONG), 1 point in front of it."""
    sg = 1 if side == "LONG" else -1
    kind = "HIGH" if sg > 0 else "LOW"
    lv = [p.level for p in pl if p.kind == kind and p.known <= upto and p.swept is None and sg * (p.level - 1 - t1) > 0]
    if not lv:
        return None
    return round((min(lv) - 1) if sg > 0 else (max(lv) + 1), 1)


def rej_swept_pool(day: Sequence[Bar], sig: S.Signal, pl: Sequence[Pool]) -> bool:
    """The rejection's day extreme (the latest candle making it) swept a pool known before that candle."""
    if sig.side == "SHORT":
        ext = max(x.h for x in day)
        m = max(i for i, x in enumerate(day) if x.h == ext)
        kind = "HIGH"
    else:
        ext = min(x.l for x in day)
        m = max(i for i, x in enumerate(day) if x.l == ext)
        kind = "LOW"
    return any(p.kind == kind and p.known < m and p.swept is not None and p.swept <= m for p in pl)


def liq_signals(day: Sequence[Bar], atrs: Sequence[float], prev: tuple[float, float] | None,
                done: set[Any]) -> list[S.Signal]:
    """Sweep-and-reclaim signals on the LAST candle of `day`."""
    i = len(day) - 1
    if i < 1 or not (LIQ_FIRST <= day[i].end.time() <= LIQ_LAST):
        return []
    b, a = day[i], atrs[i]
    out = []
    for p in pools(day, a, prev):
        if p.swept is None or p.key in done or not (i - LIQ_RECLAIM_BARS <= p.swept <= i) or p.known >= p.swept:
            continue
        sg = -1 if p.kind == "HIGH" else 1                     # equal highs swept -> SHORT back into the range
        if sg * (b.c - p.level) <= 0:
            continue
        if any(sg * (day[m].c - p.level) > 0 for m in range(p.swept, i)):   # reclaimed earlier: that was the signal
            continue
        ext = max(x.h for x in day[p.swept:]) if sg < 0 else min(x.l for x in day[p.swept:])
        stop = ext - sg * (1 + LIQ_STOP_BUF_ATR * a)
        side = "LONG" if sg > 0 else "SHORT"
        out.append(S.Signal(side, round(stop, 2), p.level,
                            f"sweep and reclaim: {p.touches} equal {'lows' if sg > 0 else 'highs'} {p.level:.0f}, swept "
                            f"{day[p.swept].start:%H:%M} to {ext:.0f}, {b.start:%H:%M} closed {b.c:.0f}", key=p.key))
    return out


VARIANTS: dict[str, dict[str, dict[str, Any]]] = {
    "rej": {"live": {}, "rej: pool sweeps only": {"pool_filter": True}},
    "ses": {"live": {}, "ses: stop past pool": {"pool_stop": True}, "ses: stop +0.5 ATR (any)": {"buf": 0.5}},
    "str": {"live": {}, "str: stop past pool": {"pool_stop": True}, "str: T2 at pool": {"pool_t2": True},
            "str: both": {"pool_stop": True, "pool_t2": True}},
    "liq": {"liq: hold": {}, "liq: T 1.5 ATR": {"tgt": 1.5}, "liq: trail 2 ATR": {"trail": 2.0},
            "liq: T opposite pool": {"pool_tgt": True}},
}


def prev_hl(days: dict[date, list[Bar]]) -> dict[date, tuple[float, float]]:
    ds = sorted(days)
    return {d: (max(x.h for x in days[p]), min(x.l for x in days[p])) for p, d in zip(ds, ds[1:])}


def run_book(book: str, v: dict[str, Any], days: dict[date, list[Bar]], atr_of: Callable[[Bar], float],
             price_bars: Callable[[Bar], list], closes_upto: Callable[[Bar], list[float]], start: date, end: date,
             prev: dict[date, tuple[float, float]]) -> list[dict[str, Any]]:
    """book_exits.run_book with the pool hooks; the live entries and exits are unchanged when v has no pool key."""
    out: list[dict[str, Any]] = []
    filt = (S.STR_TREND_FAST, S.STR_TREND_SLOW)
    for d in sorted(days):
        if not (start <= d <= end):
            continue
        day, pv = days[d], prev.get(d)
        atrs = [atr_of(b) for b in day]
        pos: bx.Pos | None = None
        sides_done: set[str] = set()
        keys_done: set[Any] = set()
        for i, b in enumerate(day):
            if pos is not None and pos.t <= b.start:
                for (t, o, h, l, c) in price_bars(b):
                    if t.time() >= bx.FLAT:
                        bx._close(pos, o - pos.sg * bx.SLIP, pos.lots, "23:15")
                    else:
                        bx.step(pos, o, h, l)
                    if pos.lots <= 0:
                        out.append(bx.result(pos, book))
                        pos = None
                        break
            sub = day[: i + 1]
            if (v.get("liq_exit") and pos is not None and pos.t <= b.start and b.end.time() < bx.FLAT
                    and any(s.side != pos.side for s in liq_signals(sub, atrs[: i + 1], pv, set()))):
                bx._close(pos, b.c - pos.sg * bx.SLIP, pos.lots, "liq reclaim")
                out.append(bx.result(pos, book))
                pos = None
            if b.end.time() > time(22, 45):
                continue
            pl = pools(sub, atrs[i], pv) if (v or book == "liq") else []
            if book == "rej":
                sigs = S.rejection_signals(sub, atrs[: i + 1])
                if v.get("pool_filter"):
                    sigs = [s for s in sigs if rej_swept_pool(sub, s, pl)]
            elif book == "ses":
                sigs = [s for s in S.session_signals(sub) if s.side not in sides_done]
            elif book == "str":
                sigs = [s for s in S.structure_signals(sub, atrs[: i + 1]) if s.key not in keys_done]
                tr = bx.ma_trend(closes_upto(b), *filt)
                sigs = [s for s in sigs if tr == ("UP" if s.side == "LONG" else "DOWN")]
            else:
                sigs = liq_signals(sub, atrs[: i + 1], pv, keys_done)
            if not sigs or pos is not None:
                continue
            sig = sigs[0]
            if book == "liq":
                sg = 1 if sig.side == "LONG" else -1
                entry = b.c + sg * bx.SLIP
                pos = bx.Pos(sig.side, entry, sig.stop, atrs[i], 1, b.end, key=sig.key, best=entry,
                             trail=v.get("trail", 0.0))
                if v.get("tgt"):
                    pos.targets = [entry + sg * v["tgt"] * atrs[i]]
                elif v.get("pool_tgt"):
                    t = pool_target(sig.side, entry, pl, i)
                    dx = max(x.h for x in sub) - 1 if sg > 0 else min(x.l for x in sub) + 1
                    t = t if t is not None else (dx if sg * (dx - entry) > 0 else entry + sg * 2 * atrs[i])
                    pos.targets = [t]
            else:
                base = {k: x for k, x in v.items() if k == "buf"}
                pos = bx.open_pos(book, sig, b, atrs[i], sub, base)
                if v.get("pool_stop"):
                    pos.stop = pool_stop(sig.side, pos.stop, pl, atrs[i], i)
                if v.get("pool_t2") and len(pos.targets) == 2:
                    t2 = pool_target(sig.side, pos.targets[0], pl, i)
                    if t2 is not None:
                        pos.targets[1] = t2
            sides_done.add(sig.side)
            keys_done.add(sig.key)
        if pos is not None:
            bx._close(pos, day[-1].c, pos.lots, "end of data")
            out.append(bx.result(pos, book))
    return out


COMBINED: dict[str, dict[str, dict[str, Any]]] = {
    "all live": {"rej": {}, "ses": {}, "str": {}},
    "pool rules": {"rej": {"pool_filter": True}, "ses": {"pool_stop": True}, "str": {"pool_stop": True, "pool_t2": True}},
    "pool rules + liq exit": {"rej": {"pool_filter": True, "liq_exit": True}, "ses": {"pool_stop": True, "liq_exit": True},
                              "str": {"pool_stop": True, "pool_t2": True, "liq_exit": True}},
    "liq exit only": {"rej": {"liq_exit": True}, "ses": {"liq_exit": True}, "str": {"liq_exit": True}},
    "pool rules + liq exit + liq book": {"rej": {"pool_filter": True, "liq_exit": True},
                                         "ses": {"pool_stop": True, "liq_exit": True},
                                         "str": {"pool_stop": True, "pool_t2": True, "liq_exit": True},
                                         "liq": {"pool_tgt": True}},
}


def combined(trades: list[dict[str, Any]], sess: Sequence[date], mid: date) -> dict[str, Any]:
    """All books together on one account: daily net Rs, drawdown on the daily equity, halves, per-book split."""
    daily = {str(d): 0.0 for d in sess}
    for t in trades:
        daily[t["day"]] = daily.get(t["day"], 0.0) + t["net_inr"]
    eq = pk = dd = 0.0
    for d in sorted(daily):
        eq += daily[d]
        pk = max(pk, eq)
        dd = min(dd, eq - pk)
    books: dict[str, float] = {}
    for t in trades:
        books[t["book"]] = books.get(t["book"], 0.0) + t["net_inr"]
    h1 = sum(x for d, x in daily.items() if d < str(mid))
    return {"trades": len(trades), "net_inr": round(eq), "net_inr_per_lot": round(eq), "max_drawdown_inr": round(dd),
            "halves": [{"net_inr_per_lot": round(h1)}, {"net_inr_per_lot": round(eq - h1)}],
            "losing_days": sum(1 for x in daily.values() if x < 0), "by_book": {k: round(x) for k, x in books.items()},
            "daily": {d: round(x) for d, x in daily.items()}}


def verdict_new(s: dict[str, Any], halves: list[dict[str, Any]]) -> str:
    why = []
    if s["trades"] < 20:
        why.append(f"only {s['trades']} trades")
    for i, h in enumerate(halves, 1):
        if h.get("net_inr_per_lot", 0) <= 0:
            why.append(f"not positive in half {i}")
    return "PASSES THE BAR" if not why else "NOT YET: " + "; ".join(why)


def from_rows15(paths: Sequence[str]):
    """15m candle rows (timestamp/open/high/low/close; a list, or a dict with a '15m' list) from several files."""
    rows: dict[str, dict[str, Any]] = {}
    for p in paths:
        d = json.load(open(p))
        for r in (d["15m"] if isinstance(d, dict) else d):
            rows[str(r["timestamp"])] = r
    bars = bars_from_rows([rows[k] for k in sorted(rows)], 15)
    atrs = S.atr_series(bars)
    A = {b.start: a for b, a in zip(bars, atrs)}
    idx = {b.start: i for i, b in enumerate(bars)}
    closes = [b.c for b in bars]
    days: dict[date, list[Bar]] = {}
    for b in bars:
        days.setdefault(b.start.date(), []).append(b)
    return days, (lambda b: A[b.start]), (lambda b: [(b.start, b.o, b.h, b.l, b.c)]), \
        (lambda b: closes[: idx[b.start] + 1])


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs data
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--hist")
    g.add_argument("--proxy")
    g.add_argument("--chart-json")
    g.add_argument("--rows15", nargs="+")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--books", default="rej,ses,str,liq")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.chart_json:
        days, atr_of, pbars, closes = bx.from_chart(a.chart_json)
        label = "ONE DAY, 15m candles from the dashboard (exits on 15m extremes; no previous-day pool)"
    elif a.rows15:
        days, atr_of, pbars, closes = from_rows15(a.rows15)
        label = "15m candles only (exits on 15m extremes)"
    else:
        from research import cmv_backtest as bt
        if a.hist:
            from research.rule_variants import stitched_rows
            rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
            label = "real MCX CRUDEOILM 5m"
        else:
            rows = bt.load5(a.proxy)
            label = "PROXY WTI x USD/INR 5m (not MCX)"
        days, atr_of, pbars, closes = bx.from_rows(rows)
        a.start = a.start or ("2026-08-10" if a.hist else None)
    start = date.fromisoformat(a.start) if a.start else min(days)
    end = date.fromisoformat(a.end) if a.end else max(days)
    prev = prev_hl(days)
    sess = sorted(d for d in days if start <= d <= end)
    mid = sess[len(sess) // 2] if sess else start
    print(f"{start}..{end}: {len(sess)} sessions ({label}); halves split at {mid}; costs included, 1 pt slippage a side")
    if len(sess) < 20:
        print(f"WARNING: {len(sess)} sessions is far too few to judge anything; this is a smoke check only")
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sess), "data": label,
                           "settings": {"POOL_TOL_ATR": POOL_TOL_ATR, "POOL_GAP": POOL_GAP,
                                        "POOL_STOP_NEAR_ATR": POOL_STOP_NEAR_ATR, "POOL_STOP_BUF_ATR": POOL_STOP_BUF_ATR,
                                        "LIQ_RECLAIM_BARS": LIQ_RECLAIM_BARS, "LIQ_STOP_BUF_ATR": LIQ_STOP_BUF_ATR},
                           "books": {}}
    for book in a.books.split(","):
        print(f"\n== {book} ==\n{'variant':26s} {'tr':>3s} {'win%':>4s} {'PF':>5s} {'net Rs/lot':>10s} {'maxDD':>7s} "
              f"{'half1':>7s} {'half2':>7s}  verdict")
        base = None
        out["books"][book] = {}
        for name, v in VARIANTS[book].items():
            tr = run_book(book, v, days, atr_of, pbars, closes, start, end, prev)
            s = bx.summary(tr)
            h = [bx.summary([t for t in tr if t["day"] < str(mid)]), bx.summary([t for t in tr if t["day"] >= str(mid)])]
            if book == "liq":
                vd = verdict_new(s, h)
            else:
                vd = "reference" if base is None else bx.verdict(base[0], s, list(zip(base[1], h)))
                if base is None:
                    base = (s, h)
            print(f"{name:26s} {s['trades']:3d} {s.get('win_pct', 0):4d} {str(s.get('profit_factor')):>5s} "
                  f"{s.get('net_inr_per_lot', 0):+10,} {s['max_drawdown_inr']:+7,} {h[0].get('net_inr_per_lot', 0):+7,} "
                  f"{h[1].get('net_inr_per_lot', 0):+7,}  {vd}", flush=True)
            out["books"][book][name] = {"variant": v, "summary": s, "halves": h, "verdict": vd, "trades": tr}
    print(f"\n== combined (all books on one account, 1 lot each, one position per book) ==\n"
          f"{'set':34s} {'tr':>3s} {'net Rs':>8s} {'maxDD':>7s} {'half1':>7s} {'half2':>7s} {'loss days':>9s}  verdict")
    out["combined"] = {}
    ref = None
    for name, cfg in COMBINED.items():
        tr = [t for bk, v in cfg.items() for t in run_book(bk, v, days, atr_of, pbars, closes, start, end, prev)]
        c = combined(tr, sess, mid)
        vd = "reference" if ref is None else bx.verdict(ref, c, list(zip(ref["halves"], c["halves"])))
        ref = ref or c
        print(f"{name:34s} {c['trades']:3d} {c['net_inr']:+8,} {c['max_drawdown_inr']:+7,} "
              f"{c['halves'][0]['net_inr_per_lot']:+7,} {c['halves'][1]['net_inr_per_lot']:+7,} {c['losing_days']:9d}  {vd}")
        out["combined"][name] = {"books": cfg, **c, "verdict": vd, "trades": tr}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
