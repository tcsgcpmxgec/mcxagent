"""Layered test of break & retest, built up one idea at a time (owner's order, 2026-11-16):
  L0 all levels            -> baseline (already tested: no edge)
  L1 immediate S/R only    -> the retested level is the nearest level behind price (nothing between it and price)
  L2 + room ahead          -> the next level in the trade direction is at least ROOM points away
  L3 + volatility          -> the last hour's range is at least VOL_RANGE points
  L4 + POC                 -> trade only with price on the "right" side of the POC (long above, short below)
  plus a by-level-kind table, so we see WHICH levels carry information.
Every row: no-stop/no-target forward move (View A) next to random side on the same signals, and the managed trade (View B).
Variants are fixed in advance and counted in the report; with this many rows one lucky row proves nothing.

Run: python3 -m research.retest_layers --symbol CRUDEOILM --bucket BUCKET --project PROJECT --out layers_report.json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from research.breakout_backtest import _load, summarise
from research.retest_backtest import configs, forward_moves, manage, signals

ROOM_PTS = 25.0
VOL_RANGE_PTS = 40.0
KIND_GROUPS = {
    "swing high/low": ("SWING_HIGH", "SWING_LOW"),
    "pivot/CPR": ("PIVOT", "R1", "S1", "CPR_TC", "CPR_BC"),
    "prior day": ("PRIOR_HIGH", "PRIOR_LOW", "PRIOR_CLOSE"),
    "VWAP": ("VWAP",),
    "POC/VAH/VAL": ("POC", "VAH", "VAL"),
}


def layers(sigs: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    l1 = [s for s in sigs if s["immediate"]]
    l2 = [s for s in l1 if s["room"] >= ROOM_PTS]
    l3 = [s for s in l2 if s["range12"] >= VOL_RANGE_PTS]
    l4 = [s for s in l3 if (s["poc_side"] == "above" and s["side"] == "LONG") or (s["poc_side"] == "below" and s["side"] == "SHORT")]
    rows = [("L0 all levels", sigs), ("L1 immediate S/R only", l1), (f"L2 = L1 + room ahead >= {ROOM_PTS:.0f} pts", l2),
            (f"L3 = L2 + last-hour range >= {VOL_RANGE_PTS:.0f} pts", l3), ("L4 = L3 + with the POC (long above, short below)", l4)]
    for name, kinds in KIND_GROUPS.items():
        rows.append((f"kind: {name} (immediate only)", [s for s in l1 if s["kind"] in kinds]))
    return rows


def evaluate(df: Any, name: str, sigs: list[dict[str, Any]], symbol: str) -> dict[str, Any]:
    a = forward_moves(df, sigs)
    rnd = [forward_moves(df, sigs, "random", s) for s in (1, 2, 3)]
    rnd_avg = {h: round(sum(r[h]["avg_net_pts"] for r in rnd) / 3, 2) for h in a}
    cfg = replace(configs()[0], name=name)
    rand_r = []
    for sd in (1, 2, 3):
        t = manage(df, sigs, replace(cfg, direction="random", seed=sd), symbol)
        if t:
            rand_r.append(sum(x["r"] for x in t) / len(t))
    rand_avg = sum(rand_r) / len(rand_r) if rand_r else 0.0
    tr = manage(df, sigs, cfg, symbol)
    return {"layer": name, "signals": len(sigs), "view_a": a, "view_a_random_avg_pts": rnd_avg,
            "view_b": {k: v for k, v in summarise(tr, rand_avg).items()}, "random_side_avg_r": round(rand_avg, 4)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="CRUDEOILM")
    ap.add_argument("--bucket")
    ap.add_argument("--project")
    ap.add_argument("--local-dir")
    ap.add_argument("--out", default="layers_report.json")
    a = ap.parse_args(argv)
    df = _load(a)
    print(f"Bars: {len(df)}  days: {df['day'].nunique()}  {df['timestamp'].min()} -> {df['timestamp'].max()}")
    sigs = signals(df, with_profile=True)
    rows = [evaluate(df, n, s, a.symbol) for n, s in layers(sigs)]
    for r in rows:
        va, vb = r["view_a"], r["view_b"]
        print(f"\n{r['layer']}\n   signals={r['signals']}")
        print("   A (no stop/target, net pts): " + " | ".join(f"{h}: {v['avg_net_pts']:+.1f} vs random {r['view_a_random_avg_pts'][h]:+.1f} ({v['pct_positive']:.0%}+, n={v['n']})" for h, v in va.items()))
        print(f"   B (managed): n={vb['n']} win={vb['win_rate']} avgR={vb['avg_r']} (random {r['random_side_avg_r']}) folds={vb['folds_avg_r']} ci90={vb['ci90_avg_r']}\n   => {vb['verdict']}")
    with open(a.out, "w") as f:
        json.dump({"symbol": a.symbol, "run_at": datetime.now(timezone.utc).isoformat(), "bars": len(df), "variants_tested": len(rows),
                   "protocol": "layers fixed in advance; engine break&retest; POC/VAH/VAL from trailing 700 bars (24 bins) as in the engine; costs included; "
                               "3 folds; bootstrap 90%; random-side baseline; headline news NOT tested; many rows = beware lucky ones", "rows": rows},
                  f, indent=2, default=str)
    print(f"\nWritten: {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
