"""Score the AI live check against CMV from the LIVE decision journal (not a backtest). Read-only; prints a report and can write JSON.

    gsutil -m cp "gs://mcx01-514711-mcx-history/journal/2026-11-*/*.jsonl" ~/j/
    python3 research/ai_score.py ~/j [--json ai_score.json] [--horizons 4 8]

What it measures (all from the journal, nothing invented):
  coverage    AI_OPINION status counts per closed CMV bar (OK / ERROR / SKIPPED_BUSY / missing)
  stance edge for each OK opinion, the forward move of M1 over h bars (CURVE_BAR m1_close), in ATR at that bar:
              LONG scores +move, SHORT -move, FLAT 0. Same for the CMV stance. Mean, 95% CI and hit rate of
              directional calls, for the AI, for CMV, and for the bars where they DISAGREE (the only bars that matter).
              A horizon that crosses a contract roll or runs past the data is skipped. No costs are applied here.
  veto book   CMV paper trades (PAPER_OPENED engine CMV, matched to the bar) with their realised P&L (PAPER_CLOSED,
              partial target exits summed). Compares all CMV trades with "CMV minus the trades the AI would have vetoed".
  honesty     reasons that quoted numbers not in the facts sent (unsupported_numbers).
Small samples are labelled: under MIN_N the line says TOO FEW TO TRUST.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any, Iterable

MIN_N = 30  # ASSUMPTION: below this many observations a mean is not reported as evidence


def load(paths: Iterable[str]) -> list[dict[str, Any]]:
    files: list[Path] = []
    for p in paths:
        q = Path(p).expanduser()
        files += sorted(q.rglob("*.jsonl")) if q.is_dir() else [q]
    out = []
    for f in files:
        for line in f.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _stat(xs: list[float]) -> dict[str, Any]:
    n = len(xs)
    if n == 0:
        return {"n": 0}
    m = statistics.fmean(xs)
    half = 1.96 * statistics.stdev(xs) / math.sqrt(n) if n > 1 else None
    directional = [x for x in xs if x != 0]
    return {"n": n, "mean_atr": round(m, 3), "ci95": [round(m - half, 3), round(m + half, 3)] if half is not None else None,
            "hit_rate": round(sum(x > 0 for x in directional) / len(directional), 3) if directional else None,
            "n_directional": len(directional), "trust": n >= MIN_N}


def _score(stance: str, move_atr: float) -> float:
    return move_atr if stance == "LONG" else -move_atr if stance == "SHORT" else 0.0


def score(entries: list[dict[str, Any]], horizons: tuple[int, ...] = (4, 8)) -> dict[str, Any]:
    decisions: dict[tuple[str, str], dict[str, Any]] = {}
    opinions: dict[tuple[str, str], dict[str, Any]] = {}
    bars: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    opened: dict[tuple[str, str], str] = {}
    pnl: dict[str, float] = defaultdict(float)
    r_mult: dict[str, float] = defaultdict(float)
    for e in entries:
        ev, sym = e.get("event"), str(e.get("symbol") or "")
        if ev == "CMV_DECISION" and e.get("bar_start"):
            decisions[(sym, e["bar_start"])] = e
        elif ev == "AI_OPINION" and e.get("bar_start"):
            opinions[(sym, e["bar_start"])] = e
        elif ev == "CURVE_BAR" and e.get("bar_start") and e.get("m1_close") is not None:
            bars[sym][e["bar_start"]] = e
        elif ev == "PAPER_OPENED" and e.get("engine") == "CMV" and e.get("bar_ts"):
            opened[(sym, e["bar_ts"])] = str(e.get("trade_id"))
        elif ev == "PAPER_CLOSED" and e.get("trade_id"):
            pnl[str(e["trade_id"])] += float(e.get("realized_pnl_inr") or 0)
            r_mult[str(e["trade_id"])] += float(e.get("realized_r_multiple") or 0)

    order = {s: sorted(b) for s, b in bars.items()}
    index = {s: {t: i for i, t in enumerate(ts)} for s, ts in order.items()}

    def move(sym: str, t: str, h: int, atr: float) -> float | None:
        i = index.get(sym, {}).get(t)
        if i is None or i + h >= len(order[sym]) or not atr:
            return None
        a, b = bars[sym][order[sym][i]], bars[sym][order[sym][i + h]]
        if a.get("m1") != b.get("m1"):  # crosses a contract roll
            return None
        return (float(b["m1_close"]) - float(a["m1_close"])) / atr

    coverage = Counter(opinions[k].get("status") if k in opinions else "MISSING" for k in decisions)
    ok = {k: o for k, o in opinions.items() if o.get("status") == "OK" and k in decisions}
    out: dict[str, Any] = {"bars": len(decisions), "coverage": dict(coverage),
                           "agreement": dict(Counter("agree" if o.get("agrees") else "disagree" for o in ok.values())),
                           "ai_stances": dict(Counter(o.get("stance") for o in ok.values())),
                           "unsupported_number_rate": round(sum(bool(o.get("unsupported_numbers")) for o in ok.values()) / len(ok), 3)
                           if ok else None, "horizons": {}}
    for h in horizons:
        ai, cmv, ai_d, cmv_d = [], [], [], []
        for k, o in ok.items():
            d = decisions[k]
            m = move(k[0], k[1], h, float(d.get("atr") or 0))
            if m is None:
                continue
            a, c = _score(o["stance"], m), _score(o.get("engine_stance", "FLAT"), m)
            ai.append(a)
            cmv.append(c)
            if not o.get("agrees"):
                ai_d.append(a)
                cmv_d.append(c)
        out["horizons"][f"{h}_bars"] = {"ai": _stat(ai), "cmv": _stat(cmv), "disagree_ai": _stat(ai_d),
                                        "disagree_cmv": _stat(cmv_d)}

    trades = []
    for k, d in decisions.items():
        if d.get("action") != "ENTER" or k not in opened:
            continue
        tid = opened[k]
        o = opinions.get(k) or {}
        trades.append({"trade_id": tid, "bar_start": k[1], "side": d.get("side"), "pnl_inr": round(pnl.get(tid, 0.0), 2),
                       "r": round(r_mult.get(tid, 0.0), 3), "ai_status": o.get("status", "MISSING"),
                       "ai_stance": o.get("stance"), "verdict": o.get("verdict"), "would_veto": bool(o.get("would_veto"))})
    scored = [t for t in trades if t["ai_status"] == "OK"]
    kept = [t for t in scored if not t["would_veto"]]
    vetoed = [t for t in scored if t["would_veto"]]
    out["veto_book"] = {
        "cmv_trades": len(trades), "with_ai_opinion": len(scored),
        "cmv_pnl_inr": round(sum(t["pnl_inr"] for t in scored), 2),
        "cmv_minus_vetoed_pnl_inr": round(sum(t["pnl_inr"] for t in kept), 2),
        "vetoed": len(vetoed), "vetoed_pnl_inr": round(sum(t["pnl_inr"] for t in vetoed), 2),
        "vetoed_losers": sum(t["pnl_inr"] < 0 for t in vetoed),
        "trust": len(vetoed) >= MIN_N, "trades": trades,
        "by_verdict": {v: {"n": len(g), "pnl_inr": round(sum(t["pnl_inr"] for t in g), 2), "winners": sum(t["pnl_inr"] > 0 for t in g)}
                       for v in ("CONFIRM", "CAUTION", "REJECT") for g in [[t for t in scored if t["verdict"] == v]]},
    }
    out["verdicts"] = dict(Counter(o.get("verdict") for o in ok.values()))
    preds: dict[str, Any] = {}
    for src in ("bar", "trade_watch"):
        cs = [e for e in entries if e.get("event") == "AI_PREDICTION_CHECK" and e.get("source") == src]
        okc = [c for c in cs if c.get("status") == "OK"]
        n = len(okc)
        preds[src] = {"checked": n, "expired": len(cs) - n,
                      "direction_hit_rate": round(sum(bool(c.get("direction_right")) for c in okc) / n, 3) if n else None,
                      "inside_range_rate": round(sum(bool(c.get("inside_range")) for c in okc) / n, 3) if n else None,
                      "by_predicted": {d: sum(1 for c in okc if (c.get("predicted") or {}).get("direction") == d) for d in ("UP", "DOWN", "SIDEWAYS")},
                      "actual_mix": dict(Counter(c.get("actual_direction") for c in okc)), "trust": n >= MIN_N}
    out["predictions"] = preds
    both = [e for e in entries if e.get("event") == "AI_PREDICTION_CHECK" and e.get("status") == "OK"
            and (e.get("cmv") or {}).get("call")]
    dis = [e for e in both if not e["cmv"].get("agreed_with_gemini")]
    out["head_to_head"] = {"both_called": len(both),
                           "gemini_right": sum(bool(e.get("direction_right")) for e in both),
                           "cmv_right": sum(bool(e["cmv"].get("right")) for e in both),
                           "disagreed": len(dis),
                           "gemini_right_when_disagree": sum(bool(e.get("direction_right")) for e in dis),
                           "cmv_right_when_disagree": sum(bool(e["cmv"].get("right")) for e in dis),
                           "trust": len(dis) >= MIN_N}
    adv = [e.get("stop_advice") for e in entries if e.get("event") == "AI_TRADE_CHECK" and e.get("stop_advice")]
    diffs = [float(a.get("points_diff") or 0) for a in adv if a.get("result") in ("BETTER", "WORSE", "SAME")]
    out["stop_advice"] = {"trades": len(adv), "results": dict(Counter(a.get("result") for a in adv)),
                          "acted": _stat(diffs) if diffs else {"n": 0},
                          "total_points_diff": round(sum(diffs), 1),
                          "watch_calls": sum(1 for e in entries if e.get("event") == "AI_TRADE_ADVICE")}
    return out


def _fmt(s: dict[str, Any]) -> str:
    if not s.get("n"):
        return "n=0"
    tag = "" if s["trust"] else "  TOO FEW TO TRUST"
    return f"n={s['n']} mean {s['mean_atr']:+.3f} ATR ci95 {s['ci95']} hit {s['hit_rate']} ({s['n_directional']} directional){tag}"


def render(r: dict[str, Any]) -> str:
    lines = [f"AI shadow score: {r['bars']} CMV bars", f"coverage   {r['coverage']}", f"agreement  {r['agreement']}",
             f"AI stances {r['ai_stances']}", f"verdicts   {r.get('verdicts')}", f"reasons with unverified numbers: {r['unsupported_number_rate']}"]
    for h, v in r["horizons"].items():
        lines += [f"-- forward {h} (no costs)", f"  AI   {_fmt(v['ai'])}", f"  CMV  {_fmt(v['cmv'])}",
                  f"  where they disagree: AI {_fmt(v['disagree_ai'])}", f"                       CMV {_fmt(v['disagree_cmv'])}"]
    vb = r["veto_book"]
    lines += ["-- veto book (CMV paper trades, realised P&L incl. costs)",
              f"  CMV trades {vb['cmv_trades']} ({vb['with_ai_opinion']} with an AI opinion): Rs {vb['cmv_pnl_inr']:,.2f}",
              f"  AI would veto {vb['vetoed']} (losers {vb['vetoed_losers']}), their P&L Rs {vb['vetoed_pnl_inr']:,.2f}",
              f"  CMV minus vetoed: Rs {vb['cmv_minus_vetoed_pnl_inr']:,.2f}" + ("" if vb["trust"] else "  TOO FEW TO TRUST")]
    lines += [f"  AI said {v}: {g['n']} trades, {g['winners']} winners, Rs {g['pnl_inr']:,.2f}" for v, g in vb["by_verdict"].items()]
    for src, p in (r.get("predictions") or {}).items():
        lines.append(f"-- predictions ({src}): {p['checked']} checked, {p['expired']} expired, direction hit {p['direction_hit_rate']}, "
                     f"inside range {p['inside_range_rate']}, said {p['by_predicted']}, went {p['actual_mix']}"
                     + ("" if p["trust"] else "  TOO FEW TO TRUST"))
    h = r.get("head_to_head") or {}
    if h:
        lines.append(f"-- Gemini prediction vs CMV rules (next hour, CMV holding): {h['both_called']} bars, Gemini right "
                     f"{h['gemini_right']}, CMV right {h['cmv_right']}; disagreed {h['disagreed']}: Gemini "
                     f"{h['gemini_right_when_disagree']} vs CMV {h['cmv_right_when_disagree']}" + ("" if h["trust"] else "  TOO FEW TO TRUST"))
    sa = r.get("stop_advice") or {}
    if sa:
        a = sa["acted"]
        lines.append(f"-- stop advice: {sa['trades']} trades {sa['results']}, total {sa['total_points_diff']:+.1f} pts vs CMV exits "
                     f"(per acted trade: {_fmt(a) if a.get('n') else 'n=0'} -- in POINTS here, not ATR), {sa['watch_calls']} watch calls")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("paths", nargs="+", help="journal .jsonl files or directories")
    ap.add_argument("--horizons", type=int, nargs="+", default=[4, 8], help="forward bars (15m each)")
    ap.add_argument("--json", help="also write the full report here")
    a = ap.parse_args(argv)
    r = score(load(a.paths), tuple(a.horizons))
    print(render(r))
    if a.json:
        Path(a.json).write_text(json.dumps(r, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
