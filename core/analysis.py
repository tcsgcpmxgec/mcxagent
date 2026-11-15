"""Post-session analysis: turn the decision journal and stored candles into measured evidence.

Pure functions (no I/O). Nothing here changes the engine; it produces numbers and, once there are
enough trades, suggestions a human accepts or rejects. With too few trades it says so and
recommends nothing: tuning on a handful of trades is curve fitting.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
import math
from typing import Any, Callable, Final

from core.freshness import IST_TZ, parse_timestamp

# ASSUMPTIONS (named, fixed in advance)
MIN_TRADES_FOR_TUNING: Final[int] = 30   # below this: observe only
MIN_BUCKET_TRADES: Final[int] = 10       # a bucket needs this many trades before it is called out
BASELINE_EDGE_R: Final[float] = 0.10     # an alternative plan must beat the live one by this much R


def wilson(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson interval for a win rate."""
    if n == 0:
        return (0.0, 1.0)
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4))


def simulate_exit(
    side: str, entry: float, stop: float, target: float, bars: list[dict[str, Any]]
) -> tuple[float, str]:
    """Replay bars after entry: R at exit. If stop and target are both inside one bar, the stop wins
    (conservative). A trade that hits neither is closed at the last bar's close ("OPEN_AT_END")."""
    risk = abs(entry - stop)
    if risk <= 0 or not bars:
        return 0.0, "NO_BARS"
    sign = 1.0 if side == "LONG" else -1.0
    for b in bars:
        hi, lo = float(b["high"]), float(b["low"])
        stop_hit = lo <= stop if side == "LONG" else hi >= stop
        target_hit = hi >= target if side == "LONG" else lo <= target
        if stop_hit:
            return round(sign * (stop - entry) / risk, 4), "STOP_LOSS"
        if target_hit:
            return round(sign * (target - entry) / risk, 4), "TARGET_HIT"
    return round(sign * (float(bars[-1]["close"]) - entry) / risk, 4), "OPEN_AT_END"


def _bucket_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    wins = sum(1 for r in rows if r["r"] > 0)
    lo, hi = wilson(wins, n)
    return {
        "n": n,
        "win_rate": round(wins / n, 4) if n else None,
        "win_rate_95ci": [lo, hi],
        "avg_r": round(sum(r["r"] for r in rows) / n, 4) if n else None,
        "pnl_inr": round(sum(r["pnl"] for r in rows), 2),
    }


def _group(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[str(r.get(key))].append(r)
    return {k: _bucket_stats(v) for k, v in sorted(groups.items())}


def join_trades(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """PAPER_OPENED + PAPER_CLOSED joined on trade_id. Open trades are left out."""
    opened = {e["trade_id"]: e for e in entries if e.get("event") == "PAPER_OPENED"}
    trades: list[dict[str, Any]] = []
    for c in (e for e in entries if e.get("event") == "PAPER_CLOSED"):
        o = opened.get(c.get("trade_id"))
        if o is None:
            continue
        f = o.get("features") or {}
        trades.append({
            "trade_id": c["trade_id"], "symbol": o.get("symbol"), "side": o.get("side"),
            "opened_ts": o.get("journal_ts"), "bar_ts": o.get("bar_ts"),
            "entry": o.get("entry"), "stop": o.get("stop"), "target": o.get("target"),
            "r": float(c.get("realized_r_multiple", 0.0)), "pnl": float(c.get("realized_pnl_inr", 0.0)),
            "exit_reason": c.get("exit_reason"), "managed_reason": c.get("managed_reason"),
            "regime": f.get("regime"), "volatility_state": f.get("volatility_state"),
            "plan_source": f.get("plan_source"), "event_mode": o.get("event_mode"),
            "cpr_compressed": f.get("cpr_is_compressed"),
            "council_approved": o.get("council_approved"),
            "news_flag": bool(o.get("news_flag")),
            "baseline": o.get("baseline_plan") or {},
        })
    return trades


def counterfactuals(
    trades: list[dict[str, Any]], bars_for: Callable[[str], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """For each trade: R if the structure plan had run unmanaged, and R under the old fixed-ATR plan."""
    out: list[dict[str, Any]] = []
    for t in trades:
        opened = parse_timestamp(t["opened_ts"])
        if opened is None:
            continue
        bars = []
        for b in bars_for(t["symbol"]):
            ts = parse_timestamp(b.get("timestamp"))
            # first bar that starts after entry, so nothing before the entry is used
            if ts is not None and ts >= opened and ts.date() == opened.astimezone(IST_TZ).date():
                bars.append(b)
        if not bars:
            continue
        s_r, s_why = simulate_exit(t["side"], float(t["entry"]), float(t["stop"]), float(t["target"]), bars)
        row = {"trade_id": t["trade_id"], "actual_r": t["r"], "structure_unmanaged_r": s_r, "structure_exit": s_why}
        bp = t["baseline"]
        if bp.get("baseline_stop_loss") and bp.get("baseline_target_price"):
            b_r, b_why = simulate_exit(
                t["side"], float(t["entry"]), float(bp["baseline_stop_loss"]), float(bp["baseline_target_price"]), bars
            )
            row.update({"baseline_plan_r": b_r, "baseline_exit": b_why})
        out.append(row)
    return out


def block_kind(reason: str) -> str:
    """Short label for why a possible plan was not taken, so outcomes can be grouped."""
    r = (reason or "").strip()
    if not r:
        return "qualified"
    low = r.lower()
    for prefix, label in (("candle filter", "candle filter"), ("trend is", "against trend"), ("no room", "no room"),
                          ("structural stop", "stop too far"), ("fixed plan", "reward too small")):
        if low.startswith(prefix):
            return label
    return low[:24]


def shadow_outcomes(
    cycles: list[dict[str, Any]], bars_for: Callable[[str], list[dict[str, Any]]]
) -> dict[str, Any]:
    """What WOULD have happened to every possible plan the engine showed, taken or not.

    Each (symbol, bar, side) is counted once. The plan is replayed on the bars after that bar's close, same
    session day, stop first inside a bar, unmanaged, gross (no costs). Plans from neighbouring bars overlap in
    time, so n overstates independent evidence; use this to compare filters, not to claim an edge.
    """
    seen: set[tuple[str, str, str]] = set()
    rows: list[dict[str, Any]] = []
    cache: dict[str, list[tuple[Any, dict[str, Any]]]] = {}
    for e in cycles:
        plans = (e.get("quant") or {}).get("candidate_plans") or {}
        bar_ts, sym = str(e.get("bar_ts") or ""), str(e.get("symbol") or "")
        start = parse_timestamp(bar_ts)
        if not plans or start is None:
            continue
        if sym not in cache:
            cache[sym] = [(parse_timestamp(b.get("timestamp")), b) for b in bars_for(sym)]
        day = start.astimezone(IST_TZ).date()
        after = [b for ts, b in cache[sym] if ts is not None and ts > start and ts.astimezone(IST_TZ).date() == day]
        for side in ("LONG", "SHORT"):
            p = plans.get(side) or {}
            key = (sym, bar_ts, side)
            if key in seen or p.get("stop") is None or not after:
                continue
            seen.add(key)
            r, why = simulate_exit(side, float(p["entry"]), float(p["stop"]), float(p["target"]), after)
            rows.append({"kind": block_kind(str(p.get("blocked") or "")), "side": side, "r": r, "pnl": 0.0, "exit": why,
                         "patterns": list(p.get("patterns") or [])})
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[r["kind"]].append(r)
    by_pattern: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        for name in r["patterns"] or ["(no pattern)"]:
            by_pattern[name.split(" of ")[0] if name.startswith("break & retest") else name].append(r)
    return {
        "n_plans": len(rows),
        "by_block_reason": {k: _bucket_stats(v) for k, v in sorted(groups.items())},
        "by_pattern": {k: _bucket_stats(v) for k, v in sorted(by_pattern.items())},
        "note": "Gross, unmanaged, stop-first, overlapping plans. Compare 'qualified' with each blocked reason: "
                "a filter that blocks plans which would have lost (negative avg_r) is helping. by_pattern: plans on a side "
                "that had that pattern at the signal bar (a plan with two patterns counts in both).",
    }


def analyze(
    entries: list[dict[str, Any]],
    *,
    bars_for: Callable[[str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    cycles = [e for e in entries if e.get("event") == "CYCLE_EVALUATED"]
    blocked = [e for e in entries if e.get("event") == "CYCLE_BLOCKED"]
    status_counts = Counter(str(e.get("status")) for e in blocked)

    signals = [e for e in cycles if (e.get("quant") or {}).get("signal") in ("LONG", "SHORT")]
    not_taken = Counter(
        str(e.get("paper_note") or "taken") for e in signals if e.get("paper_note") not in (None, "opened")
    )
    council_yes = sum(1 for e in cycles if (e.get("council") or {}).get("approved"))

    trades = join_trades(entries)
    stats = _bucket_stats(trades)
    report: dict[str, Any] = {
        "cycles": {"evaluated": len(cycles), "blocked": len(blocked), "blocked_by_status": dict(status_counts)},
        "signals": {
            "count": len(signals),
            "not_opened_reasons": dict(not_taken.most_common(8)),
            "council_approved_cycles": council_yes,
        },
        "paper": {
            **stats,
            "by_exit": _group(trades, "exit_reason"),
            "by_regime": _group(trades, "regime"),
            "by_volatility": _group(trades, "volatility_state"),
            "by_plan_source": _group(trades, "plan_source"),
            "by_event_mode": _group(trades, "event_mode"),
            "by_council_approved": _group(trades, "council_approved"),
            "by_news_flag": _group(trades, "news_flag"),
            "by_side": _group(trades, "side"),
        },
        "management_actions": dict(Counter(
            str(e.get("action")) for e in entries if e.get("event") == "TRADE_MANAGED"
        )),
        "news": {
            "cycles_with_unavailable_feed": sum(1 for e in cycles if (e.get("news") or {}).get("status") == "UNAVAILABLE"),
            "cycles_with_high_impact": sum(1 for e in cycles if (e.get("news") or {}).get("recent_high_impact")),
        },
    }

    if bars_for is not None and trades:
        cf = counterfactuals(trades, bars_for)
        if cf:
            def mean(key: str) -> float | None:
                vals = [c[key] for c in cf if key in c]
                return round(sum(vals) / len(vals), 4) if vals else None
            report["counterfactual"] = {
                "n": len(cf),
                "avg_r_actual_managed": mean("actual_r"),
                "avg_r_structure_unmanaged": mean("structure_unmanaged_r"),
                "avg_r_old_fixed_atr_plan": mean("baseline_plan_r"),
                "note": "Same entries and bars; stop-first inside a bar; no costs beyond entry slippage.",
            }
    if bars_for is not None and cycles:
        try:
            shadow = shadow_outcomes(cycles, bars_for)
            if shadow["n_plans"]:
                report["shadow"] = shadow
        except Exception as exc:  # noqa: BLE001 - analysis must not fail the daily report
            report["shadow"] = {"error": f"{type(exc).__name__}: {exc}"}
    report["tuning"] = tuning_notes(report, trades)
    return report


def tuning_notes(report: dict[str, Any], trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    if n < MIN_TRADES_FOR_TUNING:
        return {
            "sufficient_sample": False,
            "trades": n,
            "required": MIN_TRADES_FOR_TUNING,
            "notes": [f"Only {n} closed paper trades (need {MIN_TRADES_FOR_TUNING}). Observe only: change nothing."],
        }
    notes: list[str] = []
    for name in ("by_regime", "by_volatility", "by_plan_source", "by_event_mode", "by_exit", "by_side"):
        for label, s in report["paper"].get(name, {}).items():
            if s["n"] >= MIN_BUCKET_TRADES and s["avg_r"] is not None and s["avg_r"] < 0:
                notes.append(
                    f"{name[3:]} = {label}: avg {s['avg_r']:+.2f}R over {s['n']} trades "
                    f"(win rate {s['win_rate']:.0%}, 95% CI {s['win_rate_95ci'][0]:.0%}-{s['win_rate_95ci'][1]:.0%}). "
                    "Candidate to restrict; confirm on more days before changing."
                )
    cf = report.get("counterfactual")
    if cf and cf.get("avg_r_old_fixed_atr_plan") is not None and cf["avg_r_structure_unmanaged"] is not None:
        diff = cf["avg_r_old_fixed_atr_plan"] - cf["avg_r_structure_unmanaged"]
        if diff > BASELINE_EDGE_R:
            notes.append(f"Old fixed-ATR plan beat the structure plan by {diff:.2f}R per trade on the same entries.")
        elif -diff > BASELINE_EDGE_R:
            notes.append(f"Structure plan beat the old fixed-ATR plan by {-diff:.2f}R per trade on the same entries.")
        if cf["avg_r_actual_managed"] is not None:
            m = cf["avg_r_actual_managed"] - cf["avg_r_structure_unmanaged"]
            notes.append(f"Trade management changed average R by {m:+.2f} versus holding the plan unmanaged.")
    if not notes:
        notes.append("No bucket is clearly negative and no plan clearly better. Keep collecting.")
    return {"sufficient_sample": True, "trades": n, "required": MIN_TRADES_FOR_TUNING, "notes": notes}
