"""Read-only pattern check on one day's decision journal (CRUDEOILM, 2026-11-16).

Usage:
    python3 analysis/pattern_check_2026-11-16.py ~/j [--symbol CRUDEOILM]

The folder holds the day's journal files, copied with:
    gsutil -m cp "gs://mcx01-514711-mcx-history/journal/2026-11-16/*.jsonl" ~/j/

What it does (it reads files only; it writes nothing and imports nothing from the engine):
  1. Lists every CYCLE_EVALUATED cycle whose quant.pa_bearish contains "structure shift", "pin bar" or "engulfing",
     with time, ltp, the other patterns shown, trend, and the nearest resistance.
  2. Scores a SHORT for each such 5-minute bar: entry = ltp on the first cycle that showed the pattern,
     stop = entry + 30, target = entry - 50, stop checked first, walked forward over every later ltp sample
     of the same symbol. Trades still open when the journal ends are marked OPEN with the last ltp.
  3. Tests the rule "bearish structure shift + rejection at a resistance zone" in several variants
     (resistance within N points of ltp; with and without a pin bar / engulfing bar on the same bar),
     plus a looser comparison rule that does not need a structure shift.
  4. Prints the 10:55-12:45 bar-by-bar context (patterns, signal, plan rejection) and any paper notes,
     so it is visible whether any shorts were actually taken or stopped.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
from typing import Any

STOP_PTS = 30.0
TARGET_PTS = 50.0
PATTERN_KEYS = ("structure shift", "pin bar", "engulfing")
RES_DISTANCES = (5, 10, 15, 20, 30, None)  # None = any distance
CONTEXT_FROM, CONTEXT_TO = "10:55", "12:45"


def load(folder: str, symbol: str) -> tuple[list[dict[str, Any]], collections.Counter]:
    rows: list[dict[str, Any]] = []
    counts: collections.Counter = collections.Counter()
    for path in sorted(glob.glob(os.path.join(os.path.expanduser(folder), "*.jsonl"))):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    counts["BAD_LINE"] += 1
                    continue
                counts[f"{d.get('event')}/{d.get('symbol')}"] += 1
                if d.get("symbol") == symbol:
                    rows.append(d)
    rows.sort(key=lambda d: d["journal_ts"])
    return rows, counts


def q(d: dict[str, Any], key: str) -> Any:
    return (d.get("quant") or {}).get(key)


def hhmm(ts: Any) -> str:
    return str(ts)[11:16]


def hhmmss(ts: Any) -> str:
    return str(ts)[11:19]


def score_short(path: list[tuple[str, float]], ts: str, entry: float) -> dict[str, Any]:
    """Stop-first: on each later sample, the stop is checked before the target."""
    best = worst = 0.0
    for t, p in path:
        if t <= ts:
            continue
        worst = max(worst, p - entry)
        best = max(best, entry - p)
        if p >= entry + STOP_PTS:
            return {"result": "STOP", "at": hhmmss(t), "pnl": -STOP_PTS, "best": best, "worst": worst}
        if p <= entry - TARGET_PTS:
            return {"result": "TARGET", "at": hhmmss(t), "pnl": TARGET_PTS, "best": best, "worst": worst}
    last_t, last_p = path[-1]
    return {"result": "OPEN", "at": hhmmss(last_t), "pnl": entry - last_p, "best": best, "worst": worst}


def res_distance(d: dict[str, Any]) -> float | None:
    res = q(d, "nearest_resistance")
    return None if res is None else float(res) - float(d["ltp"])


def has(patterns: list[str] | None, *names: str) -> bool:
    return any(any(n in p for n in names) for p in (patterns or []))


def near_res(d: dict[str, Any], max_dist: float | None) -> bool:
    dist = res_distance(d)
    return dist is not None and (max_dist is None or dist <= max_dist)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("journal_dir")
    ap.add_argument("--symbol", default="CRUDEOILM")
    args = ap.parse_args()

    rows, counts = load(args.journal_dir, args.symbol)
    if not rows:
        raise SystemExit(f"No {args.symbol} entries in {args.journal_dir}")
    print("Entries by event/symbol:", dict(counts))
    path = [(d["journal_ts"], float(d["ltp"])) for d in rows if d.get("ltp") and float(d["ltp"]) > 0]
    ev = [d for d in rows if d.get("event") == "CYCLE_EVALUATED"]
    print(f"{args.symbol}: {len(rows)} entries, {len(ev)} CYCLE_EVALUATED, {len(path)} with ltp>0, "
          f"ltp from {hhmmss(path[0][0])} to {hhmmss(path[-1][0])}")

    hits = [d for d in ev if has(q(d, "pa_bearish"), *PATTERN_KEYS)]

    print("\n=== 1. Cycles with bearish structure shift / pin bar / engulfing ===")
    print("time      bar    ltp       bearish | bullish | trend/regime | nearest resistance (kind, pts above ltp)")
    for d in hits:
        dist = res_distance(d)
        print(f"{hhmmss(d['journal_ts'])}  {hhmm(d.get('bar_ts'))}  {d['ltp']:<9} {q(d, 'pa_bearish')} | "
              f"{q(d, 'pa_bullish')} | {q(d, 'trend_bias')}/{q(d, 'regime')} | {q(d, 'nearest_resistance')} "
              f"({q(d, 'nearest_resistance_kind')}, {None if dist is None else round(dist, 1)})")
    n_ss = sum(1 for d in ev if has(q(d, "pa_bearish"), "structure shift"))
    print(f"Cycles with a bearish structure shift (whole day): {n_ss}")

    print(f"\n=== 2. SHORT, {STOP_PTS:.0f} stop / {TARGET_PTS:.0f} target, stop-first, on later ltp (first cycle per bar) ===")
    bars: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[Any] = set()
    for d in hits:
        if d.get("bar_ts") in seen:
            continue
        seen.add(d.get("bar_ts"))
        out = score_short(path, d["journal_ts"], float(d["ltp"]))
        bars.append((d, out))
        print(f"bar {hhmm(d.get('bar_ts'))} entry {hhmmss(d['journal_ts'])} @ {d['ltp']:<9} {q(d, 'pa_bearish')} "
              f"-> {out['result']} at {out['at']} pnl {out['pnl']:+.1f} (best {out['best']:.1f}, worst {out['worst']:.1f})")

    print("\n=== 3. Rule: bearish structure shift + resistance within N pts (+ optional pin/engulfing on same bar) ===")
    for need_rejection in (False, True):
        for dist in RES_DISTANCES:
            taken = [(d, o) for d, o in bars
                     if has(q(d, "pa_bearish"), "structure shift") and near_res(d, dist)
                     and (not need_rejection or has(q(d, "pa_bearish"), "pin bar", "engulfing"))]
            label = "pin/engulf" if need_rejection else "any"
            s = ", ".join(f"{hhmm(d.get('bar_ts'))}:{o['result']}" for d, o in taken) or "none"
            print(f"structure shift, pattern={label:10} res<={'any' if dist is None else dist:>4}: {s}")

    print("\n--- Comparison (no structure shift needed): bearish pin/engulfing with resistance within N pts ---")
    for no_opposing in (False, True):
        for dist in RES_DISTANCES:
            taken = [(d, o) for d, o in bars
                     if has(q(d, "pa_bearish"), "pin bar", "engulfing") and near_res(d, dist)
                     and (not no_opposing or not q(d, "pa_bullish"))]
            label = "no bullish pattern" if no_opposing else "bullish allowed"
            s = ", ".join(f"{hhmm(d.get('bar_ts'))}:{o['result']}({o['pnl']:+.0f})" for d, o in taken) or "none"
            print(f"{label:18} res<={'any' if dist is None else dist:>4}: {s}")

    print(f"\n=== 4. Bar-by-bar context {CONTEXT_FROM}-{CONTEXT_TO} (first cycle after each bar closes) ===")
    print("bar    ltp first, ltp lo-hi while it was the last closed bar | signal trend | bearish | bullish | plan rejection")
    by_bar: dict[Any, list[dict[str, Any]]] = {}
    for d in ev:
        by_bar.setdefault(d.get("bar_ts"), []).append(d)
    for b, ds in by_bar.items():
        if not (CONTEXT_FROM <= hhmm(b) <= CONTEXT_TO):
            continue
        d = ds[0]
        lt = [float(x["ltp"]) for x in ds]
        print(f"{hhmm(b)}  {d['ltp']:<8} {min(lt):.0f}-{max(lt):.0f} | {q(d, 'signal')} {q(d, 'trend_bias')} | "
              f"{q(d, 'pa_bearish')} | {q(d, 'pa_bullish')} | {str(q(d, 'plan_rejection'))[:90]}")

    print("\n--- Distinct paper notes (whole day) ---")
    last = object()
    for d in ev:
        n = d.get("paper_note")
        if n != last:
            print(hhmmss(d["journal_ts"]), d["ltp"], str(n)[:200])
            last = n

    print("\n--- Council decision/direction changes (whole day) ---")
    last_k: Any = None
    for d in ev:
        c = d.get("council") or {}
        k = (c.get("decision"), c.get("direction"))
        if k != last_k:
            print(hhmmss(d["journal_ts"]), d["ltp"], k)
            last_k = k


if __name__ == "__main__":
    main()
