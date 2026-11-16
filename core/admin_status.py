"""Technical status of the engine, each item with what to do about it. Pure: all inputs are passed in.

Every row is OK, WARN, FAIL or INFO, and any row that is not OK says what action is required and, where the
app itself can do it, which admin call performs it. Nothing is filled in when its source is missing: the row
says it could not be checked.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core.freshness import IST_TZ, parse_timestamp

FRESH_TICK_S = 90


def _row(id_: str, label: str, status: str, detail: str, action: str = "", button: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": id_, "label": label, "status": status, "detail": detail, "action": action if status != "OK" else "", "button": button if status != "OK" else None}


def build_status(
    *,
    now: datetime,
    trading_mode: str,
    kite: dict[str, Any],
    connection: dict[str, Any],
    runner: dict[str, Any],
    redis_backend: str,
    news_status: str,
    contracts: dict[str, Any],
    history: dict[str, Any],
    reports: dict[str, Any],
    journal_enabled: bool,
    kill_switch: bool,
    limits: dict[str, Any],
    costs: dict[str, Any],
    closed_trades: int,
    admin_key_configured: bool,
    plain_env_secrets: list[str],
    market_open: bool,
    engine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    ist = now.astimezone(IST_TZ)

    live = trading_mode.upper() == "LIVE"
    rows.append(_row("mode", "Trading mode", "WARN" if live else "OK",
                     "LIVE: real orders can be placed" if live else "PAPER: no real orders are ever placed",
                     "Confirm LIVE is intended; the engine is designed and tested as paper only." if live else ""))

    state = kite.get("session_state")
    exp = parse_timestamp(kite.get("token_expires_at"))
    if state != "ACTIVE":
        rows.append(_row("kite", "Kite session", "FAIL", f"{state}: no live data, so no signals",
                         "Log in to Kite (token expires about 06:00 IST every day).", {"label": "Connect Kite", "link": "/api/kite/login"}))
    else:
        hrs = (exp - now).total_seconds() / 3600 if exp else None
        soon = hrs is not None and 0 < hrs < 1 and market_open
        rows.append(_row("kite", "Kite session", "WARN" if soon else "OK",
                         f"ACTIVE, token expires {exp.astimezone(IST_TZ):%a %H:%M} IST" if exp else "ACTIVE",
                         "Token expires within the hour; log in again before it does." if soon else "",
                         {"label": "Connect Kite", "link": "/api/kite/login"}))

    ticks = {s: (v or {}).get("tick_age_s") for s, v in (connection.get("symbols") or {}).items()}
    if not market_open:
        rows.append(_row("data", "Live data", "INFO", "Market closed; no live ticks expected"))
    elif state != "ACTIVE":
        rows.append(_row("data", "Live data", "FAIL", "No Kite session", "Connect Kite first."))
    else:
        stale = {s: a for s, a in ticks.items() if a is None or a > FRESH_TICK_S}
        rows.append(_row("data", "Live data", "FAIL" if stale else "OK",
                         ("Stale or missing tick: " + ", ".join(f"{s} ({'none' if a is None else f'{a:.0f}s'})" for s, a in stale.items()))
                         if stale else "Fresh ticks: " + ", ".join(f"{s} {a:.0f}s" for s, a in ticks.items()),
                         "Press Poll now. If it stays stale, check the Cloud Run logs and Kite status.",
                         {"label": "Poll now", "post": "/api/engine/run-cycle"}))

    last = parse_timestamp(runner.get("last_cycle_at"))
    age = round((now - last).total_seconds()) if last else None
    stalled = market_open and state == "ACTIVE" and (age is None or age > max(180.0, 3 * float(runner.get("poll_interval_seconds") or 60.0)))
    rows.append(_row("engine", "Engine loop", "FAIL" if stalled else ("OK" if runner.get("running") else "WARN"),
                     f"{runner.get('cycle_count', 0)} cycles, last {'never' if age is None else f'{age}s ago'}"
                     + (f"; last error: {str(runner['last_error'])[:120]}" if runner.get("last_error") else ""),
                     "The loop has stopped cycling. Read the Cloud Run logs; redeploying restarts it." if stalled else "Engine is not running.",
                     {"label": "Poll now", "post": "/api/engine/run-cycle"}))

    rows.append(_row("redis", "Ledger store (Redis)", "OK" if redis_backend == "MEMORYSTORE" else "FAIL",
                     redis_backend, "In-memory fallback: ledger and daily limits reset on restart. Fix REDIS_HOST and the VPC connection."))
    rows.append(_row("news", "News feed (display only)", "OK" if news_status == "OK" else "INFO",
                     "headlines on the dashboard" if news_status == "OK" else f"{news_status}: no headlines shown",
                     "" if news_status == "OK" else
                     "News is not a trading rule; trading is unaffected. Google News sometimes rate-limits Cloud Run "
                     "(HTTP 429); the Bing fallback and a 30-minute back-off are tried automatically."))

    crow = []
    for sym, c in (contracts or {}).items():
        if "error" in c:
            crow.append(f"{sym}: {c['error']}")
        else:
            crow.append(f"{sym}: {c.get('tradingsymbol')} ({c.get('days_to_expiry')}d)" + (f" then {c['next_tradingsymbol']}" if c.get("next_tradingsymbol") else ""))
    bad = any("error" in c for c in (contracts or {}).values()) or not contracts
    rows.append(_row("contracts", "Contracts and roll", "FAIL" if bad else "OK", "; ".join(crow) or "not resolved",
                     "Contracts could not be resolved from Kite; log in and retry."))

    if not history.get("bucket"):
        rows.append(_row("history", "Stored history", "FAIL", "GCS_HISTORICAL_BUCKET is not set", "Create the bucket and redeploy with the env var."))
    else:
        missing = history.get("missing") or []
        rows.append(_row("history", "Stored history", "WARN" if missing else "OK",
                         f"{history.get('files', 0)} files in {history['bucket']}" + (f"; missing: {', '.join(missing)}" if missing else ""),
                         "Run the backfill (needs a live Kite session).",
                         {"label": "Backfill 30 days", "post": "/api/admin/history-backfill?lookback_days=30&continuous=false"}))

    pre, post = reports.get("pre_today"), reports.get("post_prev")
    pre_due = ist.hour * 60 + ist.minute >= 9 * 60
    rows.append(_row("pre", "Pre-market report (today)", "OK" if pre else ("WARN" if pre_due else "INFO"),
                     "stored" if pre else ("missing" if pre_due else "not due yet (runs 08:45 IST)"),
                     "The scheduler did not produce it. Run it now and check the Cloud Scheduler job.",
                     {"label": "Run now", "post": "/api/admin/pre-market-report"}))
    rows.append(_row("post", "Post-market report (last session)", "OK" if post else "WARN",
                     "stored" if post else "missing", "Run it now and check the 23:58 Cloud Scheduler job.",
                     {"label": "Run now", "post": "/api/admin/daily-close"}))

    rows.append(_row("journal", "Decision journal", "OK" if journal_enabled else "WARN",
                     "writing to the bucket" if journal_enabled else "no bucket: decisions are not stored",
                     "Set GCS_HISTORICAL_BUCKET so every decision is stored for the post-market review."))
    rows.append(_row("kill", "Kill switch", "FAIL" if kill_switch else "OK", "ON: no new entries" if kill_switch else "off",
                     "Unset TRADING_KILL_SWITCH and redeploy to resume trading."))
    rows.append(_row("limits", "Risk limits", "INFO",
                     f"risk per trade {limits['max_risk_pct']:g}% of equity, daily loss stop -{limits['max_loss_pct']:g}% of "
                     f"capital, {limits['max_open']} position at a time"))
    rows.append(_row("costs", "Cost and margin assumptions", "WARN",
                     f"brokerage Rs {costs['brokerage']}/order, CTT {costs['ctt'] * 100:.3f}%, margin {costs['margin'] * 100:.0f}% of value, "
                     f"exit slippage {costs['exit_slip']} pt",
                     "These are assumptions. Check them once against Kite's brokerage and margin calculators; override with env vars."))
    e = engine or {}
    rows.append(_row("settings", "Engine (Curve + Momentum + Volatility)", "INFO",
                     f"{e.get('timeframe_min')}m MA{e.get('ma_fast')}/{e.get('ma_slow')} + {e.get('breakout_n')}-bar breakout, "
                     f"daily {'%s/%s' % (e.get('daily_fast'), e.get('daily_slow')) if e.get('daily_bias') else 'off'}, "
                     f"curve {e.get('spread_method') if e.get('curve_filter') else 'OFF'}, stop {e.get('stop_atr')} ATR, "
                     f"trail {e.get('trail_atr')} ATR, vol sizing {'on' if e.get('vol_sizing') else 'off'}, "
                     f"roll {e.get('roll_trading_days')} trading days"))
    rows.append(_row("adminkey", "Admin key", "OK" if admin_key_configured else "FAIL",
                     "configured" if admin_key_configured else "not configured: admin routes are closed",
                     "Create the ADMIN_API_KEY secret."))
    rows.append(_row("secrets", "Secrets hygiene", "WARN" if plain_env_secrets else "OK",
                     ("plain env vars: " + ", ".join(plain_env_secrets)) if plain_env_secrets else "no plain-text secrets found",
                     "Move these to Secret Manager and rotate them (they have been shown in chat)."))

    counts = {k: sum(1 for r in rows if r["status"] == k) for k in ("FAIL", "WARN", "OK", "INFO")}
    overall = "FAIL" if counts["FAIL"] else ("WARN" if counts["WARN"] else "OK")
    return {"as_of": ist.isoformat(), "overall": overall, "counts": counts, "rows": rows,
            "needs_action": [r["id"] for r in rows if r["status"] in ("FAIL", "WARN")]}
