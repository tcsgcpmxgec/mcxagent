"""Exit-side fixes for the 17 Nov 2026 CMV short (7882, best 7851 = 0.94 ATR, never reached T1 7849, stopped at 7949
after 5 h). Research only; nothing here changes the live engine.

The live short could only end at the stop, the trail, a target, or a 15m trend flip to UP (close > MA20 > MA60),
which needs MA60 (15 hours) to turn, so it held while the market went from DOWN to sideways to UP.
Exit rules tested (checked on each closed 15m bar while a position is open; on top of stop/trail/targets):
  beX        stop to breakeven once the best move reaches X ATR
  givebackX  once the best move reached X ATR, exit all if the 15m close has given back half of it
  candle     a reversal candle (15m close beyond the previous bar's high for a short / low for a long) while T1 is
             not yet taken: book HALF the lots (all when 1 lot) and move the stop to breakeven
  candle_pr  the same, only when the close is still in profit
  ma20       exit all when the 15m close crosses MA20 against the position (the trend has stopped)
Each alone, on the live settings and on the candidate (stretch 4 + MA40 + targets 1/1.5/3), and with the session
reversal entry (research.reversal_variants) to see whether faster exits make faster entries pay.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, timedelta
import json
from typing import Any, Callable

from cmv import decision, momentum as momentum_mod
from cmv.bars import atr
from research import cmv_backtest as bt
from research import reversal_variants as rv
from research.rule_variants import DEC_EXP, LIVE_CMV, NOV_EXP, day_net, stitched_rows


def exit_wrapper(orig: Callable[..., Any], ex: dict[str, Any]) -> Callable[..., Any]:
    def on_bar(**kw):
        cfg, bars, pos = kw["cfg"], kw["bars"], kw["position"]
        if pos is not None and pos.atr > 0 and len(bars) >= 2:
            sg = 1 if pos.side == "LONG" else -1
            c, prev = bars[-1].c, bars[-2]
            mfe = sg * (pos.best - pos.entry)
            if ex.get("be") and mfe >= ex["be"] * pos.atr and sg * (pos.entry - pos.stop) > 0:
                pos.stop = pos.entry
            if ex.get("giveback") and mfe >= ex["giveback"] * pos.atr and sg * (c - pos.entry) <= 0.5 * mfe:
                return decision.Decision("EXIT", pos.side, "giveback: half of the best move returned", context={})
            if ex.get("ma20"):
                f = sum(b.c for b in bars[-cfg.ma_fast:]) / cfg.ma_fast
                if sg * (c - f) < 0:
                    return decision.Decision("EXIT", pos.side, "ma20: close crossed MA20 against the position", context={})
            if ex.get("candle") and pos.targets_hit == 0 and not getattr(pos, "candle_done", False):
                rev = (c < prev.l) if sg > 0 else (c > prev.h)
                if rev and (not ex.get("in_profit") or sg * (c - pos.entry) > 0):
                    pos.candle_done = True
                    if sg * (pos.entry - pos.stop) > 0:
                        pos.stop = pos.entry
                    n = max(1, pos.lots // 2) if pos.lots > 1 else 1
                    return decision.Decision("PARTIAL", pos.side, "candle: reversal candle, book part", lots=n,
                                             context={})
        return orig(**kw)
    return on_bar


EXITS: dict[str, dict[str, Any]] = {
    "none": {},
    "be0.5": {"be": 0.5}, "be0.75": {"be": 0.75}, "be1": {"be": 1.0},
    "giveback0.5": {"giveback": 0.5}, "giveback0.75": {"giveback": 0.75}, "giveback1": {"giveback": 1.0},
    "candle": {"candle": True}, "candle_pr": {"candle": True, "in_profit": True},
    "ma20": {"ma20": True},
    "candle+be0.75": {"candle": True, "be": 0.75},
    "candle_pr+giveback0.75": {"candle": True, "in_profit": True, "giveback": 0.75},
}
BASES: dict[str, dict[str, Any]] = {
    "live": {},
    "cand": {"stretch": 4.0, "set": {"ma_slow": 40, "targets_atr": "1/1.5/3"}},
    "rev2_1lot": {"rev": 2.0, "one_lot": True},
}


def run(base: dict[str, Any], ex: dict[str, Any], m1, m2, start: date, end: date) -> dict[str, Any]:
    cfg = replace(LIVE_CMV, **base.get("set", {}))
    orig_eval, orig_bar = momentum_mod.evaluate, decision.on_bar
    try:
        if base.get("rev"):
            decision.momentum_mod.evaluate = rv.make_evaluate(orig_eval, base["rev"])
        f = orig_bar
        if base.get("stretch") or base.get("one_lot"):
            f = rv.make_on_bar(f, stretch=base.get("stretch", 0.0), one_lot=bool(base.get("one_lot")), flip_k=0.0)
        if ex:
            f = exit_wrapper(f, ex)
        decision.on_bar = f
        return bt.run(cfg, m1, m2, m2, NOV_EXP, DEC_EXP, start, end) if start <= end else {"trades": 0, "net_inr": 0}
    finally:
        decision.momentum_mod.evaluate = orig_eval
        decision.on_bar = orig_bar


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--start", default="2026-08-10")
    ap.add_argument("--capital", type=float, default=40000.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    bt.CAPITAL = a.capital
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    m1, m2 = bt.Series(nov, 15), bt.Series(dec, 15)
    start = date.fromisoformat(a.start)
    end = max(r["timestamp"].date() for r in dec)
    sessions = sorted({r["timestamp"].date() for r in stitched_rows(nov, dec) if start <= r["timestamp"].date() <= end})
    mid = sessions[len(sessions) // 2]
    slim = lambda r: {k: v for k, v in r.items() if k != "trade_list"}  # noqa: E731
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sessions), "split": str(mid), "runs": {}}
    print(f"{start}..{end}: {len(sessions)} sessions, split {mid}; real MCX CRUDEOILM 5m, costs, Rs {a.capital:,.0f}")
    for bn, b in BASES.items():
        ref = None
        for en, e in EXITS.items():
            r = run(b, e, m1, m2, start, end)
            h = [run(b, e, m1, m2, start, mid - timedelta(days=1)), run(b, e, m1, m2, mid, end)]
            if ref is None:
                ref = (r, h)
                verdict = "reference"
            else:
                verdict = bt.verdict(ref[0], r, list(zip(ref[1], h)))
            print(f"  {bn:9s} {en:22s} tr {r.get('trades', 0):3d} win {r.get('win_pct', 0):3d}% PF {str(r.get('profit_factor')):5s} "
                  f"net {r.get('net_inr', 0):+8,.0f} DD {r.get('max_drawdown_inr', 0):+7,.0f} | halves "
                  f"{h[0].get('net_inr', 0):+7,.0f} / {h[1].get('net_inr', 0):+7,.0f} | 11-17 {day_net(r, '2026-11-17'):+6,.0f}"
                  f"  {'CONVINCING' if verdict == 'CONVINCING' else '' if verdict == 'reference' else 'no'}", flush=True)
            out["runs"][f"{bn}/{en}"] = {"full": slim(r), "halves": [slim(x) for x in h], "verdict": verdict,
                                         "trades": r.get("trade_list")}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"Written {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
