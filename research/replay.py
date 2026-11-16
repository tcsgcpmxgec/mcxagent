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
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import random
import sys
from typing import Any

import pandas as pd

from core import analysis, quant_stats
from core.contracts import get_contract_specs
from core.costs import round_trip_cost_inr
from core.freshness import IST_TZ
from core.history_store import HistoryStore, history_key
from core import engine_config
from core.measured_prob import MeasuredRates, apply_measured, setup_key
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
    setup: str = ""


def _bar_end(ts: pd.Timestamp) -> datetime:
    return ts.to_pydatetime() + timedelta(minutes=INTERVAL_MIN)


def variant_plan(plan: EntryPlan, close_px: float, *, direction: str, friction: bool, rng: random.Random | None) -> EntryPlan:
    """Re-express an entry for a diagnostic variant, keeping the same risk and reward distances and the same lots.

    direction: "signal" keeps the engine's side, "flip" takes the opposite side, "random" picks a side by coin flip.
    friction=False removes entry slippage (costs and exit slippage are removed in replay()).
    """
    risk = abs(plan.entry - plan.stop)
    reward = abs(plan.target - plan.entry)
    side = plan.side
    if direction == "flip":
        side = "SHORT" if plan.side == "LONG" else "LONG"
    elif direction == "random":
        side = (rng or random.Random(0)).choice(["LONG", "SHORT"])
    if direction == "signal" and friction:
        return plan
    slip = plan.slippage_points if friction else 0.0
    entry = close_px + slip if side == "LONG" else close_px - slip
    stop = entry - risk if side == "LONG" else entry + risk
    target = entry + reward if side == "LONG" else entry - reward
    return EntryPlan(side, entry, stop, target, plan.lots, slip, plan.event_mode)


def replay(df: pd.DataFrame, symbol: str, *, cfg: engine_config.EngineConfig | None = None, **kw: Any) -> dict[str, Any]:
    """Replay under the live engine settings, or under `cfg` (used by the sweep). See _replay for the options."""
    if cfg is None:
        return _replay(df, symbol, **kw)
    with engine_config.use(cfg):
        return _replay(df, symbol, **kw)


def _replay(
    df: pd.DataFrame, symbol: str, *, start_equity: float | None = None, max_bars: int | None = None,
    collect: list[dict[str, Any]] | None = None, tid_prefix: str = "replay",
    friction: bool = True, direction: str = "signal", seed: int = 7,
    snap_cache: dict[int, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    cfg = engine_config.get()
    rates = MeasuredRates(cfg.min_trades_for_prob)
    df = df.sort_values("timestamp").reset_index(drop=True)
    multiplier = float(get_contract_specs(symbol)["pnl_multiplier"])
    baseline = float(start_equity if start_equity is not None else INITIAL_PAPER_CAPITAL_INR)
    equity = baseline
    closed: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    quant_engine = QuantEngine(symbol=symbol)
    rng = random.Random(seed)
    exit_slip = PAPER_EXIT_SLIPPAGE_POINTS if friction else 0.0
    stop_slip = PAPER_SLIPPAGE_POINTS if friction else 0.0
    pos: SimPos | None = None
    n = len(df) if max_bars is None else min(len(df), max_bars)
    seq = 0

    def close(p: SimPos, price: float, when: datetime, reason: str, managed: str | None = None) -> None:
        nonlocal equity, pos
        pts = (price - p.entry_price) if p.side == "LONG" else (p.entry_price - price)
        gross = round(pts * multiplier * p.lots, 2)
        costs = round_trip_cost_inr(side=p.side, entry=p.entry_price, exit=price, multiplier=multiplier, lots=p.lots) if friction else 0.0
        pnl = round(gross - costs, 2)
        risk_inr = abs(p.entry_price - p.initial_stop) * multiplier * p.lots
        equity += pnl
        closed.append({"closed_at": when.isoformat(), "realized_pnl_inr": pnl, "side": p.side})
        if p.setup:
            rates.add(p.setup, pnl / risk_inr if risk_inr else 0.0)
        entries.append({"event": "PAPER_CLOSED", "journal_ts": when.isoformat(), "trade_id": p.trade_id,
                        "realized_r_multiple": round(pnl / risk_inr, 4) if risk_inr else 0.0, "realized_pnl_inr": pnl,
                        "gross_pnl_inr": gross, "costs_inr": costs,
                        "exit_reason": reason, "managed_reason": managed})
        pos = None

    def snapshot(i: int, end: datetime) -> dict[str, Any] | None:
        if snap_cache is not None and i in snap_cache:
            return snap_cache[i]
        window = df.iloc[max(0, i - WINDOW_BARS): i + 1]
        try:
            q = quant_engine.evaluate_frame(window, symbol=symbol, now=end, interval_minutes=INTERVAL_MIN).to_dict()
        except Exception:  # includes InsufficientHistoryError
            q = None
        if snap_cache is not None:
            snap_cache[i] = q
        return q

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
                slip = stop_slip if p.side == "LONG" else -stop_slip
                close(p, p.stop_loss - slip, end, "STOP_LOSS")
            elif target_hit:
                close(p, p.target, end, "TARGET_HIT")
            else:
                p.peak_price = max(p.peak_price, hi) if p.side == "LONG" else min(p.peak_price, lo)
                exit_px = cl - exit_slip if p.side == "LONG" else cl + exit_slip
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
            if pos is None or not cfg.flip_on_signal or i < 120 or minutes >= FLATTEN_AT_MINUTES - 5:
                continue
            # ENGINE_FLIP_ON_SIGNAL: a valid opposite signal closes the open trade at the close, then may open the new side.
            q_flip = snapshot(i, end)
            if (q_flip is None or q_flip.get("signal") not in ("LONG", "SHORT") or q_flip.get("signal") == pos.side
                    or q_flip.get("plan_rejection") or not q_flip.get("passes_expectancy_gate")):
                continue
            close(pos, cl - exit_slip if pos.side == "LONG" else cl + exit_slip, end, "MANAGED_EXIT",
                  f"opposite {q_flip.get('signal')} signal")

        if i < 120 or minutes >= FLATTEN_AT_MINUTES - 5:  # warm-up; no new entries near the close
            continue
        q = snapshot(i, end)
        if q is None:
            continue
        if q.get("signal") not in ("LONG", "SHORT"):
            continue
        if cfg.prob_mode == "measured":
            q = apply_measured(q, rates, quant_engine.min_expectancy_r)
        plan = evaluate_entry(quant=q, ltp=cl, now=end, symbol=symbol, equity=equity, baseline=baseline,
                              closed_trades=closed, open_positions=0)
        if isinstance(plan, EntryPlan):
            plan = variant_plan(plan, cl, direction=direction, friction=friction, rng=rng)
        if not isinstance(plan, EntryPlan):
            entries.append({"event": "CYCLE_EVALUATED", "journal_ts": end.isoformat(),
                            "quant": {"signal": q["signal"]}, "paper_note": plan.reason, "council": {}})
            continue
        seq += 1
        tid = f"{tid_prefix}_{seq:05d}"
        pos = SimPos(tid, plan.side, plan.entry, plan.stop, plan.stop, plan.target, plan.entry,
                     float(q.get("atr_14") or 0.0), end.isoformat(), plan.lots, setup_key(q.get("regime"), plan.side))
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


DIAG_SEEDS: tuple[int, ...] = (1, 2, 3, 4, 5)


def diagnose_variants() -> list[tuple[str, dict[str, Any]]]:
    """Same signals, same stop/target distances; only side and friction change."""
    v: list[tuple[str, dict[str, Any]]] = [
        ("signal, with friction (as live)", {"direction": "signal", "friction": True}),
        ("signal, NO friction", {"direction": "signal", "friction": False}),
        ("flipped side, with friction", {"direction": "flip", "friction": True}),
        ("flipped side, NO friction", {"direction": "flip", "friction": False}),
    ]
    for sd in DIAG_SEEDS:
        v.append((f"random side seed {sd}, with friction", {"direction": "random", "friction": True, "seed": sd}))
    for sd in DIAG_SEEDS:
        v.append((f"random side seed {sd}, NO friction", {"direction": "random", "friction": False, "seed": sd}))
    return v


def run_diagnose(frames: list[tuple[str, Any]], symbol: str, max_bars: int | None = None) -> list[dict[str, Any]]:
    """Run every variant over the same frames. Signals are computed once per bar and reused."""
    caches = [dict() for _ in frames]
    rows: list[dict[str, Any]] = []
    for label, kw in diagnose_variants():
        sets: list[list[dict[str, Any]]] = []
        for idx, (_key, df) in enumerate(frames):
            coll: list[dict[str, Any]] = []
            replay(df, symbol, max_bars=max_bars, collect=coll, tid_prefix=f"d{idx}", snap_cache=caches[idx], **kw)
            sets.append(coll)
        p = combine(sets)["paper"]
        rows.append({"variant": label, "n": p["n"], "win_rate": p["win_rate"], "win_rate_95ci": p["win_rate_95ci"],
                     "avg_r": p["avg_r"], "pnl_inr": p["pnl_inr"]})
    return rows


def summarize_random(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for tag in ("with friction", "NO friction"):
        sel = [r for r in rows if r["variant"].startswith("random") and r["variant"].endswith(tag)]
        if sel:
            out[tag] = {"avg_r_min": min(r["avg_r"] for r in sel), "avg_r_max": max(r["avg_r"] for r in sel),
                        "avg_r_mean": round(sum(r["avg_r"] for r in sel) / len(sel), 4)}
    return out


RULE_ONLY = 10**9  # min_trades_for_prob so large that the measured gate never switches on (isolates the signal and plan)


def scalp_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Second fixed list: follow the candle and structure, take about 20 points. Fixed before looking at any result."""
    base = replace(engine_config.EngineConfig(), min_trades_for_prob=RULE_ONLY, plan_mode="points", min_rr=0.5)
    return [
        ("S1 20-point target, 20 stop", replace(base, stop_points=20, target_points=20)),
        ("S2 20-point target, 15 stop", replace(base, stop_points=15, target_points=20)),
        ("S3 20-point target, 10 stop", replace(base, stop_points=10, target_points=20)),
        ("S4 20-point target, 30 stop (hard to hit)", replace(base, stop_points=30, target_points=20)),
        ("S5 = S1 without the candle filter", replace(base, stop_points=20, target_points=20, candle_filter=False, max_extension_atr=0.0)),
        ("S6 = S1 with the old half-window trend", replace(base, stop_points=20, target_points=20, trend_mode="half")),
    ]


def pa_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Third fixed list: does requiring price-action confirmation help? Fixed before looking at any result."""
    base = replace(engine_config.EngineConfig(), min_trades_for_prob=RULE_ONLY)
    pts = replace(base, plan_mode="points", min_rr=0.5, stop_points=15, target_points=20)
    return [
        ("P1 reference: upgraded engine, no pattern rule", base),
        ("P2 + needs 1 confirming pattern", replace(base, price_action="confirm", pa_min_confirmations=1)),
        ("P3 + needs 2 confirming patterns", replace(base, price_action="confirm", pa_min_confirmations=2)),
        ("P4 reference: 15 stop / 20 target points", pts),
        ("P5 = P4 + needs 1 confirming pattern", replace(pts, price_action="confirm", pa_min_confirmations=1)),
        ("P6 volatility 1.5 ATR / 1.5R + needs 1 pattern", replace(base, plan_mode="atr", atr_stop_mult=1.5, atr_target_rr=1.5, price_action="confirm")),
    ]


def range_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Fourth fixed list: do merged level zones and the range bounce help? Fixed before looking at any result."""
    base = replace(engine_config.EngineConfig(), min_trades_for_prob=RULE_ONLY)
    zones = replace(base, level_mode="zones")
    rng = replace(zones, range_mode="on")
    return [
        ("R1 reference: upgraded engine (raw swing levels)", base),
        ("R2 + merged level zones (trend trades only)", zones),
        ("R3 = R2 + range bounce when trend is neutral", rng),
        ("R4 = R3, 15 pt target", replace(rng, range_target_points=15)),
        ("R4b = R3, 10 pt target", replace(rng, range_target_points=10)),
        ("R5 = R3, 20 pt target", replace(rng, range_target_points=20)),
        ("R6 = R3, needs a candle pattern too", replace(rng, price_action="confirm")),
    ]


def live_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Fifth fixed list: which CONCEPT wins, without point limits (fixed before any result).
    Stops and targets come from the market (zones, ATR), not from a number of points; the fixed-points concept
    is row L5 for comparison only. Risk per trade is 3% as deployed. The replay uses each plan's stop and target;
    the live points trail (breakeven +8, trail 12, give-back) is not simulated."""
    base = replace(engine_config.EngineConfig(), min_trades_for_prob=RULE_ONLY, level_mode="zones", max_risk_fraction=0.03)
    levels = replace(base, plan_mode="levels")
    free_range = dict(range_mode="on", range_target_points=100.0, range_max_stop_points=0.0, range_min_rr=1.0)
    atr = replace(base, plan_mode="atr", atr_stop_mult=1.5, atr_target_rr=1.5)
    return [
        ("L1 zones: stop beyond zone, target next zone (trend only)", levels),
        ("L2 = L1 + range bounce when trend is neutral (market-sized)", replace(levels, **free_range)),
        ("L3 volatility: 1.5 ATR stop, 1.5R target (trend only)", atr),
        ("L4 = L3 + range bounce when trend is neutral", replace(atr, **free_range)),
        ("L5 fixed points 30 stop / 50 target (point-limit concept)", replace(base, plan_mode="points", stop_points=30, target_points=50, min_rr=1.5)),
        ("L6 reference: raw swing levels, upgraded engine", replace(base, level_mode="raw", plan_mode="levels")),
    ]


def reversal_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Sixth fixed list (2026-11-16): does the structure-shift reversal setup (core.reversal) help?
    Fixed before looking at any result. V1 is the engine as deployed on Cloud Run that day (run with
    TRAIL_MODE=points to include the live points trail)."""
    live = replace(engine_config.EngineConfig(), min_trades_for_prob=RULE_ONLY, level_mode="zones", max_risk_fraction=0.03,
                   plan_mode="points", stop_points=30, target_points=50, min_rr=1.5, max_extension_atr=4.0,
                   range_mode="on", range_target_points=50, range_max_stop_points=30)
    atr = replace(live, plan_mode="atr", atr_stop_mult=1.5, atr_target_rr=1.5)
    return [
        ("V1 as deployed 2026-11-16 (points 30/50, zones, range on)", live),
        ("V2 = V1 + reversal setup", replace(live, reversal_mode="on")),
        ("V3 = V2 without range bounce", replace(live, reversal_mode="on", range_mode="off")),
        ("V4 volatility 1.5 ATR / 1.5R, range on", atr),
        ("V5 = V4 + reversal setup", replace(atr, reversal_mode="on")),
    ]


def structure_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Seventh fixed list (2026-11-16, owner's rule): stop beyond the nearest resistance/support zone (never tighter
    than 20 points, rejected over 35), target at the immediate opposing zone, no fixed 50-point target.
    Fixed before looking at any result. Run once per trade-management setting (BE_AT_POINTS is read from env)."""
    live = replace(engine_config.EngineConfig(), min_trades_for_prob=RULE_ONLY, level_mode="zones", max_risk_fraction=0.03,
                   plan_mode="points", stop_points=30, target_points=50, min_rr=1.5, max_extension_atr=4.0,
                   range_mode="on", range_target_points=50, range_max_stop_points=30, reversal_mode="on")
    struct = replace(live, plan_mode="levels", min_stop_points=20.0, max_stop_points=35.0, min_rr=1.0)
    return [
        ("X1 live now: points 30/50 + reversal", live),
        ("X2 structure stop 20-35, target next zone, min 1.0R, + reversal", struct),
        ("X3 = X2 with min 1.5R", replace(struct, min_rr=1.5)),
        ("X4 = X2 without reversal", replace(struct, reversal_mode="off")),
    ]


def reward_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Eighth fixed list (2026-11-16, owner's rule): take the trade when the immediate support (sell) or resistance
    (buy) is at least 20 points away; stop beyond the opposite zone, 20-35 points. No reward:risk minimum."""
    x2 = dict(structure_configs())["X2 structure stop 20-35, target next zone, min 1.0R, + reversal"]
    return [("X5 structure stop 20-35, target next zone if >= 20 pts, + reversal", replace(x2, min_rr=0.0, min_reward_points=20.0))]


def location_configs() -> list[tuple[str, engine_config.EngineConfig]]:
    """Ninth fixed list (2026-11-16, owner's rules after the live session), fixed before looking at any result:
    C  no sell within 20 pts of a support zone / no buy within 20 pts of a resistance zone; instead trade the bounce
       at the level in any trend (confirming candle, stop beyond the zone 20-35 pts, target the next zone >= 20 pts)
    A  a valid opposite signal closes the open trade (managed exit) and opens the new side
    B  the cooldown after a loss blocks only the side that lost
    The bounce settings are shared with the NEUTRAL range bounce, so Z3/Z4 change that too."""
    live = dict(structure_configs())["X1 live now: points 30/50 + reversal"]
    room = replace(live, min_room_points=20.0)
    bounce = replace(room, bounce_mode="any", range_min_stop_points=20.0, range_max_stop_points=35.0,
                     range_target_points=100.0, range_min_reward_points=20.0, range_min_rr=0.5)
    ab = dict(flip_on_signal=True, cooldown_same_side=True)
    return [
        ("Z1 live now: points 30/50 + reversal", live),
        ("Z2 = Z1 + 20-pt room check (skip only)", room),
        ("Z3 = Z2 + bounce at the level in any trend (C)", bounce),
        ("Z4 = Z3 + exit on opposite signal + same-side cooldown (A+B+C)", replace(bounce, **ab)),
        ("Z5 = Z1 + exit on opposite signal + same-side cooldown (A+B)", replace(live, **ab)),
    ]


def sweep_configs(which: str = "main") -> list[tuple[str, engine_config.EngineConfig]]:
    """Fixed in advance, before looking at any result. Rule-only gate so plan and trend are compared like for like."""
    if which == "scalp":
        return scalp_configs()
    if which == "pa":
        return pa_configs()
    if which == "range":
        return range_configs()
    if which == "live":
        return live_configs()
    if which == "reversal":
        return reversal_configs()
    if which == "structure":
        return structure_configs()
    if which == "reward":
        return reward_configs()
    if which == "location":
        return location_configs()
    base = replace(engine_config.EngineConfig(), min_trades_for_prob=RULE_ONLY)
    legacy = replace(engine_config.legacy(), prob_mode="measured", min_trades_for_prob=RULE_ONLY)
    return [
        ("A legacy engine (before upgrade)", legacy),
        ("B upgraded: levels, fast trend, candle filter", base),
        ("C = B with the old half-window trend", replace(base, trend_mode="half")),
        ("D = B without the candle filter", replace(base, candle_filter=False, max_extension_atr=0.0)),
        ("E volatility stop 1.5 ATR, target 1.5R", replace(base, plan_mode="atr", atr_stop_mult=1.5, atr_target_rr=1.5)),
        ("F volatility stop 2.0 ATR, target 1.5R", replace(base, plan_mode="atr", atr_stop_mult=2.0, atr_target_rr=1.5)),
        ("G fixed points 50 stop / 75 target", replace(base, plan_mode="points", stop_points=50, target_points=75)),
        ("H fixed points 50 / 50", replace(base, plan_mode="points", stop_points=50, target_points=50, min_rr=1.0)),
        ("I fixed points 75 / 100", replace(base, plan_mode="points", stop_points=75, target_points=100, min_rr=1.3)),
    ]


def _avg(rs: list[float]) -> float:
    return round(sum(rs) / len(rs), 4) if rs else 0.0


def sweep_one(frames: list[tuple[str, Any]], symbol: str, cfg: engine_config.EngineConfig, max_bars: int | None = None,
              seeds: tuple[int, ...] = (1, 2, 3)) -> dict[str, Any]:
    caches = [dict() for _ in frames]

    def run(**kw: Any) -> list[dict[str, Any]]:
        sets: list[list[dict[str, Any]]] = []
        for idx, (_k, df) in enumerate(frames):
            coll: list[dict[str, Any]] = []
            replay(df, symbol, cfg=cfg, max_bars=max_bars, collect=coll, tid_prefix=f"s{idx}", snap_cache=caches[idx], **kw)
            sets.append(coll)
        return analysis.join_trades([e for es in sets for e in es])

    sig = sorted(run(), key=lambda t: str(t["opened_ts"]))
    rand = [_avg([t["r"] for t in run(direction="random", seed=sd)]) for sd in seeds]
    cut = int(len(sig) * 0.6)
    fit, check = [t["r"] for t in sig[:cut]], [t["r"] for t in sig[cut:]]
    wins = [t["r"] for t in sig if t["r"] > 0]
    base_r = _avg(rand)
    all_r = [t["r"] for t in sig]
    folds = quant_stats.walk_forward(all_r)
    ci_lo, ci_hi = quant_stats.bootstrap_ci(all_r)
    verdict = quant_stats.verdict(len(sig), _avg(all_r), folds, ci_lo, base_r)
    return {"folds": folds, "ci90_low": ci_lo, "ci90_high": ci_hi, "verdict": verdict, "n": len(sig), "win_rate": round(len(wins) / len(sig), 4) if sig else 0.0, "avg_r": _avg([t["r"] for t in sig]),
            "fit_avg_r": _avg(fit), "check_avg_r": _avg(check), "n_check": len(check),
            "random_side_avg_r": base_r, "edge_vs_random": round(_avg([t["r"] for t in sig]) - base_r, 4),
            "holds": bool(len(check) >= 15 and _avg(fit) > 0 and _avg(check) > 0 and _avg(check) > base_r)}


def run_sweep(frames: list[tuple[str, Any]], symbol: str, max_bars: int | None = None, which: str = "main") -> list[dict[str, Any]]:
    rows = []
    for label, cfg in sweep_configs(which) if which != "main" else sweep_configs():
        row = {"config": label, **sweep_one(frames, symbol, cfg, max_bars)}
        rows.append(row)
        print(f"{label:48s} n={row['n']:4d} win={row['win_rate']:.2f} avgR={row['avg_r']:+.3f} "
              f"fit={row['fit_avg_r']:+.3f} check={row['check_avg_r']:+.3f} random={row['random_side_avg_r']:+.3f} "
              f"edge={row['edge_vs_random']:+.3f} {'HOLDS' if row['holds'] else 'no'}", flush=True)
        print(f"    folds avgR: {[f['avg_r'] for f in row['folds']]}  90% interval for avgR: [{row['ci90_low']:+.3f}, {row['ci90_high']:+.3f}]  => {row['verdict']}", flush=True)
    return rows


def _sweep(store: Any, keys: list[str], a: Any) -> int:  # pragma: no cover - needs real history
    frames = []
    for key in keys:
        df = store.read(key)
        if df is not None and not df.empty:
            frames.append((key, df))
    if not frames:
        print("No usable stored history.")
        return 2
    print("Sweep: fixed list; trades fit on the first 60%, checked on the last 40%; baseline = random side (3 seeds). Costs included.\n")
    rows = run_sweep(frames, a.symbol, a.max_bars, getattr(a, "sweep_set", "main"))
    with open(a.out, "w") as f:
        json.dump({"rows": rows, "keys": [k for k, _ in frames], "set": getattr(a, "sweep_set", "main"),
                   "symbol": a.symbol, "run_at": datetime.now(timezone.utc).isoformat(),
                   "protocol": "fixed config list; 3 time-ordered folds; bootstrap 90% interval; random-side baseline; costs included; "
                               f"ADOPT needs >= {quant_stats.MIN_TRADES} trades"}, f, indent=2, default=str)
    print(f"\nWritten: {a.out}")
    return 0


def _diagnose(store: Any, keys: list[str], a: Any) -> int:  # pragma: no cover - needs real history
    frames = []
    for key in keys:
        df = store.read(key)
        if df is not None and not df.empty:
            frames.append((key, df))
    if not frames:
        print("No usable stored history.")
        return 2
    rows = run_diagnose(frames, a.symbol, a.max_bars)
    print(f"{'variant':44s} {'n':>4s} {'win':>7s} {'avgR':>8s} {'pnl Rs':>10s}")
    for r in rows:
        print(f"{r['variant']:44s} {r['n']:4d} {r['win_rate']:7.4f} {r['avg_r']:8.4f} {r['pnl_inr']:10.2f}")
    summ = summarize_random(rows)
    print("\nRandom-side baseline:", summ)
    with open(a.out, "w") as f:
        json.dump({"rows": rows, "random_summary": summ, "keys": [k for k, _ in frames]}, f, indent=2, default=str)
    print(f"\nWritten: {a.out}")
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
    ap.add_argument("--diagnose", action="store_true", help="same signals with friction off, flipped side and random side")
    ap.add_argument("--sweep", action="store_true", help="compare the legacy engine and the upgraded settings (fixed list)")
    ap.add_argument("--sweep-set", default="main", choices=("main", "scalp", "pa", "range", "live", "reversal", "structure", "reward", "location"), help="which fixed list --sweep runs")
    ap.add_argument("--continuous", action="store_true", help="use the stored continuous series instead of per-contract files")
    ap.add_argument("--out", default="replay_report.json")
    a = ap.parse_args(argv)
    store = HistoryStore(bucket=a.bucket, project_id=a.project, local_dir=a.local_dir)
    kind = "continuous" if a.continuous else "contract"
    keys = [k for k in store.list_keys() if f"/{a.symbol}/{kind}/" in k]
    if a.sweep and keys:
        return _sweep(store, sorted(keys), a)
    if a.diagnose and keys:
        return _diagnose(store, sorted(keys), a)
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
