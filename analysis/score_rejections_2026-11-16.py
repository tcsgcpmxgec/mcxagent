"""Score rejected CRUDEOILM plans from one day's journal against the next 60 min of ltp.

Read-only. Mirrors core/paper_trader.py fills: entry = ltp +/- 1 slip, stop/target absolute plan
levels, stop exits slip 1 point, targets fill exactly. Stop-first: at each later ltp sample the stop
is checked before the target. No exit in 60 min -> marked at the last ltp inside the window.
Plans whose window runs past the last journal sample are flagged INCOMPLETE.
Rejections with no recorded geometry ("no room: ...") are scored with a PROXY 30-point stop and
50-point target from the cycle's ltp (the geometry the live plans used on 2026-11-16).

Usage:
    python3 -I analysis/score_rejections_2026-11-16.py ~/j [--json scored.json]
where ~/j holds the day's journal files (gsutil cp gs://<bucket>/journal/YYYY-MM-DD/*.jsonl ~/j/).
It only reads the journal; it changes no code, settings or remote state.
"""
import glob, json, re, collections
from datetime import datetime, timedelta

import argparse
_ap = argparse.ArgumentParser(description="Score rejected CRUDEOILM plans against the next 60 min of ltp.")
_ap.add_argument("journal_dir")
_ap.add_argument("--json", dest="out", help="optional path for the per-plan results")
_args = _ap.parse_args()
JDIR, OUT = _args.journal_dir, _args.out
SLIP, COST = 1.0, 7.5          # cost: CLAUDE.md estimate 7-8 pts round trip, unverified
PROXY_STOP, PROXY_TGT = 30.0, 50.0   # geometry the live plans used today (for 'no room' rows only)
WINDOW = timedelta(minutes=60)

recs = []
for f in sorted(glob.glob(f"{JDIR}/*.jsonl")):
    for line in open(f):
        d = json.loads(line)
        if d.get("symbol") == "CRUDEOILM" and d.get("event") == "CYCLE_EVALUATED":
            recs.append(d)
recs.sort(key=lambda d: d["journal_ts"])
prices = [(datetime.fromisoformat(d["journal_ts"]), float(d["ltp"])) for d in recs if d.get("ltp")]
last_t = prices[-1][0]


def score(side, t0, ltp, stop, target):
    sgn = 1 if side == "LONG" else -1
    entry = ltp + sgn * SLIP
    if not ((stop < entry < target) if side == "LONG" else (target < entry < stop)):
        return None
    path = [(t, p) for t, p in prices if t0 < t <= t0 + WINDOW]
    mfe = mae = 0.0
    for t, p in path:
        mfe = max(mfe, sgn * (p - entry)); mae = min(mae, sgn * (p - entry))
        if (p <= stop) if side == "LONG" else (p >= stop):
            return dict(outcome="STOP", exit=stop - sgn * SLIP, exit_t=t, entry=entry, mfe=mfe, mae=mae)
        if (p >= target) if side == "LONG" else (p <= target):
            return dict(outcome="TARGET", exit=target, exit_t=t, entry=entry, mfe=mfe, mae=mae)
    if not path:
        return "NO_LATER_PRICES"
    return dict(outcome="TIME" if t0 + WINDOW <= last_t else "INCOMPLETE",
                exit=path[-1][1], exit_t=path[-1][0], entry=entry, mfe=mfe, mae=mae)


rows = []
for d in recs:
    q = d.get("quant") or {}
    t0, ltp = datetime.fromisoformat(d["journal_ts"]), float(d["ltp"])
    for side, p in (q.get("candidate_plans") or {}).items():
        if side not in ("LONG", "SHORT") or not p.get("blocked"):
            continue
        reason = re.sub(r"[-+]?\d+(\.\d+)?", "#", p["blocked"])
        proxy = "entry" not in p
        if proxy:
            sgn = 1 if side == "LONG" else -1
            stop, tgt = ltp - sgn * PROXY_STOP, ltp + sgn * PROXY_TGT
        else:
            stop, tgt = float(p["stop"]), float(p["target"])
        r = score(side, t0, ltp, stop, tgt)
        row = dict(t=d["journal_ts"][11:19], bar=d.get("bar_ts", "")[11:16], side=side, reason=reason,
                   raw_reason=p["blocked"], proxy=proxy, ltp=ltp, plan_entry=p.get("entry"),
                   stop=stop, target=tgt, trend=q.get("trend_bias"))
        if r is None or isinstance(r, str):
            row.update(outcome=r or "INVALID_GEOMETRY")
        else:
            gross = (1 if side == "LONG" else -1) * (r["exit"] - r["entry"])
            row.update(outcome=r["outcome"], entry=r["entry"], exit=r["exit"], exit_t=r["exit_t"].strftime("%H:%M:%S"),
                       gross=round(gross, 1), net=round(gross - COST, 1), mfe=r["mfe"], mae=r["mae"])
        rows.append(row)

if OUT:
    with open(OUT, "w") as fh:
        json.dump(rows, fh, indent=1, default=str)


def summarise(rs, label):
    print(f"\n=== {label} ===")
    g = collections.defaultdict(list)
    for r in rs:
        g[(r["side"], r["reason"], r["proxy"])].append(r)
    print(f"{'side':5} {'reason':58} {'n':>4} {'tgt':>4} {'stp':>4} {'time':>4} {'inc':>4} {'nodata':>6} {'grossSum':>9} {'netSum':>8} {'net/tr':>7}")
    for k in sorted(g, key=lambda k: (k[0], -len(g[k]))):
        v = g[k]; sc = [r for r in v if "net" in r]
        c = collections.Counter(r["outcome"] for r in v)
        gs = sum(r["gross"] for r in sc); ns = sum(r["net"] for r in sc)
        print(f"{k[0]:5} {(k[1] + (' [PROXY 30/50]' if k[2] else ''))[:58]:58} {len(v):4} {c['TARGET']:4} {c['STOP']:4} {c['TIME']:4} "
              f"{c['INCOMPLETE']:4} {c['INVALID_GEOMETRY'] + c['NO_LATER_PRICES']:6} {gs:9.1f} {ns:8.1f} {(ns / len(sc) if sc else 0):7.1f}")


summarise(rows, "EVERY CYCLE (cycles run ~every 20 s, so each 5-min bar repeats many times; trades overlap)")
uniq = {}
for r in rows:
    uniq.setdefault((r["bar"], r["side"], r["reason"]), r)   # first cycle that saw each bar's plan
summarise(list(uniq.values()), "ONE PER BAR+SIDE+REASON (first cycle on each bar)")

for side in ("LONG", "SHORT"):
    sc = [r for r in rows if r["side"] == side and "net" in r]
    sc.sort(key=lambda r: -r["gross"])
    print(f"\nBest missed {side} (top 5 by gross points):")
    for r in sc[:5]:
        print(f"  {r['t']} bar {r['bar']} ltp {r['ltp']} fill {r['entry']} stop {r['stop']} tgt {r['target']} -> {r['outcome']} "
              f"{r['exit']} at {r['exit_t']} gross {r['gross']} net {r['net']} MFE {r['mfe']:.0f} MAE {r['mae']:.0f}"
              f"{' PROXY' if r['proxy'] else ''} | {r['raw_reason']}")
    best_mfe = max(sc, key=lambda r: r["mfe"]) if sc else None
    if best_mfe:
        print(f"  biggest favourable move: {best_mfe['t']} ltp {best_mfe['ltp']} MFE {best_mfe['mfe']:.0f} ({best_mfe['outcome']})")
