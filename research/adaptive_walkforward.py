"""Owner's 17 Nov 2026 question: can the indicator settings be adjusted to the current market? Research only.

Each setting (15m MA fast/slow, breakout bars; stretch 4 ATR, targets 1/1.5/3 as the candidate) is run once over the
whole period. Then:
  fit_today    the setting with the best 17 Nov result, and what it made over the whole period
  walkforward  every Monday, pick the setting with the best net over the previous 20 sessions (>= 3 trades) and take
               its trades that week (trades are attributed by entry date; sizing path is the setting's own)
Run: python3 -m research.adaptive_walkforward --hist DIR --out research/results/adaptive_walkforward.json
"""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date

from research import cmv_backtest as bt
from research import exit_variants as ev
from research.rule_variants import stitched_rows


def main(argv=None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--lookback", type=int, default=20)
    a = ap.parse_args(argv)
    bt.CAPITAL = 40000.0
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    m1, m2 = bt.Series(nov, 15), bt.Series(dec, 15)
    start, end = date(2026, 8, 10), max(r["timestamp"].date() for r in dec)
    sessions = sorted({r["timestamp"].date() for r in stitched_rows(nov, dec) if start <= r["timestamp"].date() <= end})
    grid = [(f, s, b) for f, s, b in itertools.product((5, 10, 15, 20), (20, 30, 40, 60), (4, 8)) if f < s]
    trades: dict[str, list[dict]] = {}
    for f, s, b in grid:
        name = f"ma{f}/{s} brk{b}"
        r = ev.run({"stretch": 4.0, "set": {"ma_fast": f, "ma_slow": s, "breakout_n": b, "targets_atr": "1/1.5/3"}},
                   {}, m1, m2, start, end)
        trades[name] = r.get("trade_list") or []
        print(f"  {name:16s} tr {r.get('trades', 0):3d} net {r.get('net_inr', 0):+8,.0f}  17 Nov "
              f"{sum(t['net_inr'] for t in trades[name] if t['opened'].startswith('2026-11-17')):+6,.0f}", flush=True)

    def net(name: str, d0: date, d1: date) -> tuple[float, int]:
        ts = [t for t in trades[name] if d0 <= date.fromisoformat(t["opened"][:10]) <= d1]
        return sum(t["net_inr"] for t in ts), len(ts)

    day17 = date(2026, 11, 17)
    best17 = max(trades, key=lambda n: net(n, day17, day17)[0])
    print(f"\nfit_today: best setting on 17 Nov = {best17}: 17 Nov {net(best17, day17, day17)[0]:+,.0f}, "
          f"whole period {net(best17, start, end)[0]:+,.0f}")
    # weekly walk-forward
    weeks: list[list[date]] = []
    for d in sessions:
        if not weeks or d.isocalendar()[1] != weeks[-1][0].isocalendar()[1]:
            weeks.append([])
        weeks[-1].append(d)
    total, log = 0.0, []
    for w in weeks:
        i = sessions.index(w[0])
        if i < a.lookback:
            continue
        past = sessions[i - a.lookback], sessions[i - 1]
        ok = [n for n in trades if net(n, *past)[1] >= 3]
        if not ok:
            continue
        pick = max(ok, key=lambda n: net(n, *past)[0])
        got = net(pick, w[0], w[-1])[0]
        cand = net("ma20/40 brk8", w[0], w[-1])[0]
        total += got
        log.append({"week": str(w[0]), "pick": pick, "past_net": net(pick, *past)[0], "week_net": got, "candidate": cand})
        print(f"  week {w[0]}: picked {pick:16s} (past {net(pick, *past)[0]:+7,.0f}) -> {got:+7,.0f}   candidate {cand:+7,.0f}")
    first = date.fromisoformat(log[0]["week"]) if log else start
    print(f"\nwalk-forward total {total:+,.0f} vs candidate (ma20/40 brk8) {net('ma20/40 brk8', first, end)[0]:+,.0f} "
          f"over the same weeks ({first}..{end})")
    with open(a.out, "w") as fh:
        json.dump({"grid": list(trades), "fit_today": best17, "walkforward": log, "total": total}, fh, indent=1)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
