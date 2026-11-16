"""Backtest report storage, the live-vs-backtest watchdog and the daily curve summary. Pure except load/save."""

from __future__ import annotations

from collections import Counter
import json
from typing import Any, Final

from cmv.config import CmvConfig

BACKTEST_KEY: Final[str] = "reports/backtest/cmv_latest.json"
MIN_LIVE_TRADES: Final[int] = 20   # below this the watchdog says the sample is too small to judge


def run_name_for(cfg: CmvConfig) -> str:
    """The backtest run that matches the live configuration."""
    if not cfg.curve_filter:
        return "A momentum only"
    if cfg.vol_sizing:
        return f"C momentum + curve + vol sizing ({cfg.spread_method})"
    return f"B momentum + curve ({cfg.spread_method})"


def trade_stats(pts: list[float], inr: list[float]) -> dict[str, Any]:
    if not pts:
        return {"trades": 0}
    wins = [p for p in pts if p > 0]
    losses = [p for p in pts if p <= 0]
    eq = peak = dd = 0.0
    for x in inr:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    gl = -sum(losses)
    return {"trades": len(pts), "win_pct": round(100 * len(wins) / len(pts)),
            "avg_win_pts": round(sum(wins) / len(wins), 1) if wins else 0.0,
            "avg_loss_pts": round(sum(losses) / len(losses), 1) if losses else 0.0,
            "profit_factor": round(sum(wins) / gl, 2) if gl > 0 else None,
            "gross_pts": round(sum(pts), 1), "net_inr": round(sum(inr), 0), "max_drawdown_inr": round(dd, 0)}


def live_stats(closed_trades: list[dict[str, Any]]) -> dict[str, Any]:
    cmv = [t for t in closed_trades if str(t.get("setup") or "").startswith("cmv")]
    cmv.sort(key=lambda t: str(t.get("closed_at") or ""))
    pts = [float(t.get("realized_points") or 0.0) for t in cmv]
    inr = [float(t.get("realized_pnl_inr") or 0.0) for t in cmv]
    out = trade_stats(pts, inr)
    out["exit_reasons"] = dict(Counter(str(t.get("exit_reason")) for t in cmv))
    return out


def watchdog(closed_trades: list[dict[str, Any]], backtest: dict[str, Any] | None, cfg: CmvConfig) -> dict[str, Any]:
    live = live_stats(closed_trades)
    name = run_name_for(cfg)
    bt = ((backtest or {}).get("runs") or {}).get(name)
    rows = []
    for key, label in (("win_pct", "Win rate %"), ("avg_win_pts", "Avg win (pts)"), ("avg_loss_pts", "Avg loss (pts)"),
                       ("profit_factor", "Profit factor"), ("max_drawdown_inr", "Max drawdown (Rs)")):
        rows.append({"metric": label, "live": live.get(key), "backtest": (bt or {}).get(key)})
    n = live.get("trades", 0)
    if bt is None:
        verdict = "NO_BACKTEST: run research/cmv_backtest.py with --bucket to store a report for this configuration"
    elif n < MIN_LIVE_TRADES:
        verdict = f"TOO_EARLY: {n} live trades (need {MIN_LIVE_TRADES} before comparing)"
    else:
        worse = (live.get("profit_factor") or 0) < 0.7 * (bt.get("profit_factor") or 0) or (
            (live.get("win_pct") or 0) < (bt.get("win_pct") or 0) - 15)
        verdict = "DRIFT: live is clearly worse than the backtest" if worse else "IN_LINE"
    return {"run": name, "live_trades": n, "backtest_trades": (bt or {}).get("trades"), "rows": rows,
            "verdict": verdict, "backtest_period": (backtest or {}).get("period")}


def curve_day(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Post-market summary of one day's CURVE_BAR and CMV_DECISION journal entries."""
    bars = [e for e in entries if e.get("event") == "CURVE_BAR" and e.get("spread") is not None]
    decs = [e for e in entries if e.get("event") == "CMV_DECISION"]
    spreads = [float(e["spread"]) for e in bars]
    return {
        "bars": len(bars),
        "contracts": sorted({f"{e.get('m1')}/{e.get('m2')}" for e in bars}),
        "spread": {"first": spreads[0], "last": spreads[-1], "min": min(spreads), "max": max(spreads)} if spreads else None,
        "curve_signals": dict(Counter(str(e.get("curve")) for e in bars)),
        "decisions": dict(Counter(str(e.get("action")) for e in decs)),
        "blocked_by_curve": sum(1 for e in decs if e.get("action") == "BLOCK" and "curve" in str(e.get("reason"))),
        "series": [{"t": e.get("bar_start"), "m1": e.get("m1_close"), "m2": e.get("m2_close"), "spread": e.get("spread"),
                    "curve": e.get("curve"), "value": e.get("curve_value")} for e in bars],
    }


def load_backtest(bucket: Any) -> dict[str, Any] | None:
    blob = bucket.blob(BACKTEST_KEY)
    if not blob.exists():
        return None
    return json.loads(blob.download_as_text())


def save_backtest(bucket: Any, report: dict[str, Any]) -> str:
    bucket.blob(BACKTEST_KEY).upload_from_string(json.dumps(report, default=str), content_type="application/json")
    return f"gs://{bucket.name}/{BACKTEST_KEY}"
