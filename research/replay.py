"""Replay stored REAL Kite candles through the live decision code and measure the result.

It uses the same functions as live trading: QuantEngine.evaluate_frame (session-aware, closed bars only),
paper_trader.evaluate_entry (gates, event modes, risk limits, sizing), trade_manager.decide (breakeven,
trail, stale, event rules) and core.analysis for the report.

Conservative simplifications, stated so the numbers are not over-read:
- decisions at bar close; entry at that close plus the slippage assumption
- inside one bar the stop is assumed hit before the target; stop exits get one more point of slippage
- management acts on the bar close; stops, managed exits and flatten fill with slippage; costs (core.costs) are deducted
- no news (not stored historically); the clock-based EIA modes DO apply
- only listed contracts have 5-minute history, so a few months, not years
Nothing is tuned here: parameters are the live defaults. Do not change them after looking at results
and then re-read the same period as proof.

Run:  python3 -m research.replay --symbol CRUDEOILM --bucket mcx01-514711-mcx-history
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import sys
from typing import Any

import pandas as pd

from core import analysis
from core.contracts import get_contract_specs
from core.costs import round_trip_cost_inr
from core.freshness import IST_TZ
from core.history_store import HistoryStore, history_key
from core.paper_trader import FEATURE_KEYS, PAPER_EXIT_SLIPPAGE_POINTS, PAPER_SLIPPAGE_POINTS, EntryPlan, evaluate_entry
from core.sessions import InsufficientHistoryError
from core.trade_manager import decide
from quant_engine import QuantEngine
from services.redis_client import INITIAL_PAPER_CAPITAL_INR

INTERVAL_MIN = 5
WINDOW_BARS = 700          # about three sessions: enough for the current + previous session
FLATTEN_AT_MINUTES = 23 * 60 + 15


@dataclass
class SimPos:
    trade_id: str
    side: str
    entry_price: float
    stop_loss: float
    initial_stop: float
    target: float
    peak_price: float
    atr_at_entry: float
    opened_at: str
    lots: int


def _bar_end(ts: pd.Timestamp) -> datetime:
    return ts.to_pydatetime() + timedelta(minutes=INTERVAL_MIN)


def replay(
    df: pd.DataFrame, symbol: str, *, start_equity: float | None = None, max_bars: int | None = None,
    collect: list[dict[str, Any]] | None = None, tid_prefix: str = "replay",
) -> dict[str, Any]:
    df = df.sort_values("timestamp").reset_index(drop=True)
    multiplier = float(get_contract_specs(symbol)["pnl_multiplier"])
    baseline = float(start_equity if start_equity is not None else INITIAL_PAPER_CAPITAL_INR)
    equity = baseline
    closed: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    quant_engine = QuantEngine(symbol=symbol)
    pos: SimPos | None = None
    n = len(df) if max_bars is None else min(len(df), max_bars)
    seq = 0

    def close(p: SimPos, price: float, when: datetime, reason: str, managed: str | None = None) -> None:
        nonlocal equity, pos
        pts = (price - p.entry_price) if p.side == "LONG" else (p.entry_price - price)
        gross = round(pts * multiplier * p.lots, 2)
        costs = round_trip_cost_inr(side=p.side, entry=p.entry_price, exit=price, multiplier=multiplier, lots=p.lots)
        pnl = round(gross - costs, 2)
        risk_inr = abs(p.entry_price - p.initial_stop) * multiplier * p.lots
        equity += pnl
        closed.append({"closed_at": when.isoformat(), "realized_pnl_inr": pnl})
        entries.append({"event": "PAPER_CLOSED", "journal_ts": when.isoformat(), "trade_id": p.trade_id,
                        "realized_r_multiple": round(pnl / risk_inr, 4) if risk_inr else 0.0, "realized_pnl_inr": pnl,
                        "gross_pnl_inr": gross, "costs_inr": costs,
                        "exit_reason": reason, "managed_reason": managed})
        pos = None

    for i in range(n):
        row = df.iloc[i]
        end = _bar_end(row["timestamp"])
        hi, lo, cl = float(row["high"]), float(row["low"]), float(row["close"])
        minutes = end.astimezone(IST_TZ).hour * 60 + end.astimezone(IST_TZ).minute

        if pos is not None:
            p = pos
            stop_hit = lo <= p.stop_loss if p.side == "LONG" else hi >= p.stop_loss
            target_hit = hi >= p.target if p.side == "LONG" else lo <= p.target
            if stop_hit:  # stop first inside a bar (conservative), plus one point of slippage
                slip = PAPER_SLIPPAGE_POINTS if p.side == "LONG" else -PAPER_SLIPPAGE_POINTS
                close(p, p.stop_loss - slip, end, "STOP_LOSS")
            elif target_hit:
                close(p, p.target, end, "TARGET_HIT")
            else:
                p.peak_price = max(p.peak_price, hi) if p.side == "LONG" else min(p.peak_price, lo)
                exit_px = cl - PAPER_EXIT_SLIPPAGE_POINTS if p.side == "LONG" else cl + PAPER_EXIT_SLIPPAGE_POINTS
                if minutes >= FLATTEN_AT_MINUTES:
                    close(p, exit_px, end, "END_OF_DAY_FLATTEN")
                else:
                    act = decide(p, ltp=cl, now=end)
                    if act.action == "EXIT":
                        close(p, exit_px, end, "MANAGED_EXIT", act.reason)
                    elif act.action == "MOVE_STOP" and act.new_stop is not None:
                        tighter = act.new_stop > p.stop_loss if p.side == "LONG" else act.new_stop < p.stop_loss
                        if tighter:
                            p.stop_loss = float(act.new_stop)
            continue

        if i < 120 or minutes >= FLATTEN_AT_MINUTES - 5:  # warm-up; no new entries near the close
            continue
        window = df.iloc[max(0, i - WINDOW_BARS): i + 1]
        try:
            snap = quant_engine.evaluate_frame(window, symbol=symbol, now=end, interval_minutes=INTERVAL_MIN)
        except InsufficientHistoryError:
            continue
        except Exception:
            continue
        q = snap.to_dict()
        if q.get("signal") not in ("LONG", "SHORT"):
            continue
        plan = evaluate_entry(quant=q, ltp=cl, now=end, symbol=symbol, equity=equity, baseline=baseline,
                              closed_trades=closed, open_positions=0)
        if not isinstance(plan, EntryPlan):
            entries.append({"event": "CYCLE_EVALUATED", "journal_ts": end.isoformat(),
                            "quant": {"signal": q["signal"]}, "paper_note": plan.reason, "council": {}})
            continue
        seq += 1
        tid = f"{tid_prefix}_{seq:05d}"
        pos = SimPos(tid, plan.side, plan.entry, plan.stop, plan.stop, plan.target, plan.entry,
                     float(q.get("atr_14") or 0.0), end.isoformat(), plan.lots)
        entries.append({
            "event": "PAPER_OPENED", "journal_ts": end.isoformat(), "trade_id": tid, "symbol": symbol,
            "bar_ts": end.isoformat(), "side": plan.side, "entry": plan.entry, "stop": plan.stop, "target": plan.target,
            "lots": plan.lots, "slippage_points": plan.slippage_points, "event_mode": plan.event_mode,
            "features": {k: q.get(k) for k in FEATURE_KEYS},
            "baseline_plan": {k: q.get(k) for k in ("baseline_stop_loss", "baseline_target_price", "baseline_reward_risk")},
            "council_approved": None, "news_flag": None,
        })

    if pos is not None:  # data ended while a trade was open
        last = df.iloc[n - 1]
        close(pos, float(last["close"]), _bar_end(last["timestamp"]), "END_OF_DATA")

    if collect is not None:
        collect.extend(entries)
    records = df.iloc[:n].to_dict("records")
    bars_for = lambda _sym: records  # noqa: E731
    report = analysis.analyze(entries, bars_for=bars_for)
    trades = analysis.join_trades(entries)
    report["splits"] = _chronological_splits(entries, trades, bars_for)
    report["equity"] = {"start": baseline, "end": round(equity, 2), "return_pct": round((equity / baseline - 1) * 100, 2),
                        "max_drawdown_inr": _max_drawdown(closed, baseline)}
    report["period"] = {"from": str(df.iloc[0]["timestamp"]), "to": str(df.iloc[n - 1]["timestamp"]), "bars": n}
    report["caveats"] = [
        "Decisions at bar close; stop assumed before target inside a bar; brokerage/taxes/fees and exit slippage are ASSUMPTIONS in core.costs and core.paper_trader.",
        "No news in history; EIA clock modes applied. Parameters are the live defaults (not tuned on this data).",
        "A few months of one contract: treat as a sanity check, not proof of edge.",
    ]
    return report


def _max_drawdown(closed: list[dict[str, Any]], baseline: float) -> float:
    peak = eq = baseline
    worst = 0.0
    for t in closed:
        eq += t["realized_pnl_inr"]
        peak = max(peak, eq)
        worst = max(worst, peak - eq)
    return round(worst, 2)


def _chronological_splits(entries: list[dict[str, Any]], trades: list[dict[str, Any]], bars_for: Any) -> dict[str, Any]:
    """First 60% / next 20% / last 20% of trades by time, so a result that only exists in one slice is visible."""
    if len(trades) < 10:
        return {"note": "fewer than 10 trades; no split"}
    ordered = sorted(trades, key=lambda t: str(t["opened_ts"]))
    cut1, cut2 = int(len(ordered) * 0.6), int(len(ordered) * 0.8)
    out: dict[str, Any] = {}
    for name, part in (("first_60pct", ordered[:cut1]), ("next_20pct", ordered[cut1:cut2]), ("last_20pct", ordered[cut2:])):
        ids = {t["trade_id"] for t in part}
        seg = [e for e in entries if e.get("trade_id") in ids]
        s = analysis._bucket_stats(part)
        out[name] = {**s, "from": part[0]["opened_ts"], "to": part[-1]["opened_ts"]}
    return out


def combine(entry_sets: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """Trade statistics over several contracts' replays (no counterfactual: bars differ per contract)."""
    merged = [e for es in entry_sets for e in es]
    rep = analysis.analyze(merged, bars_for=None)
    trades = analysis.join_trades(merged)
    rep["splits"] = _chronological_splits(merged, trades, lambda _s: [])
    return rep


def _run_all(store: Any, keys: list[str], a: Any) -> int:  # pragma: no cover - needs real history
    sets: list[list[dict[str, Any]]] = []
    per: list[dict[str, Any]] = []
    for i, key in enumerate(keys):
        df = store.read(key)
        if df is None or df.empty:
            continue
        coll: list[dict[str, Any]] = []
        rep = replay(df, a.symbol, max_bars=a.max_bars, collect=coll, tid_prefix=f"c{i}")
        sets.append(coll)
        p = rep["paper"]
        per.append({"key": key, "bars": len(df), "trades": p["n"], "win_rate": p["win_rate"], "avg_r": p["avg_r"], "pnl_inr": p["pnl_inr"]})
        print(f"{key}: bars={len(df)} trades={p['n']} win={p['win_rate']} avgR={p['avg_r']} pnl=Rs {p['pnl_inr']}")
    if not sets:
        print("No usable stored history.")
        return 2
    rep = combine(sets)
    rep["per_contract"] = per
    with open(a.out, "w") as f:
        json.dump(rep, f, indent=2, default=str)
    p = rep["paper"]
    print(f"\nCOMBINED  trades: {p['n']}  win rate: {p['win_rate']}  CI95: {p['win_rate_95ci']}  avg R: {p['avg_r']}  P&L: Rs {p['pnl_inr']}")
    print("Splits (oldest -> newest):", rep.get("splits"))
    print("Tuning:", *rep["tuning"]["notes"], sep="\n  - ")
    print(f"\nFull report: {a.out}")
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs real history
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="CRUDEOILM")
    ap.add_argument("--bucket")
    ap.add_argument("--local-dir")
    ap.add_argument("--project")
    ap.add_argument("--contract", help="tradingsymbol; default: newest stored contract for the symbol")
    ap.add_argument("--max-bars", type=int)
    ap.add_argument("--all", action="store_true", help="replay every stored contract and combine the trades")
    ap.add_argument("--out", default="replay_report.json")
    a = ap.parse_args(argv)
    store = HistoryStore(bucket=a.bucket, project_id=a.project, local_dir=a.local_dir)
    keys = [k for k in store.list_keys() if f"/{a.symbol}/contract/" in k]
    if not keys:
        print("No stored contract history for", a.symbol, "- run the history backfill first.")
        return 2
    if a.all:
        return _run_all(store, sorted(keys), a)
    key = history_key(a.symbol, "contract", a.contract) if a.contract else sorted(keys)[-1]
    df = store.read(key)
    if df is None or df.empty:
        print("Empty history at", key)
        return 2
    print(f"Replaying {len(df)} real Kite bars from {key} ...")
    rep = replay(df, a.symbol, max_bars=a.max_bars)
    rep["source_key"] = key
    with open(a.out, "w") as f:
        json.dump(rep, f, indent=2, default=str)
    p = rep["paper"]
    print(f"\nTrades: {p['n']}  win rate: {p['win_rate']}  CI95: {p['win_rate_95ci']}  avg R: {p['avg_r']}  P&L: Rs {p['pnl_inr']}")
    print("Equity:", rep["equity"])
    print("Counterfactual:", rep.get("counterfactual"))
    print("Tuning:", *rep["tuning"]["notes"], sep="\n  - ")
    print(f"\nFull report: {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
