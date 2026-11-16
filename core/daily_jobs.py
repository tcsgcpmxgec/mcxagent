"""Daily jobs: append today's candles, write the pre-market brief and the post-market analysis.

Reports are stored as JSON next to the history in the same bucket (reports/pre|post/DATE.json).
Nothing here trades or changes parameters.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging
import os
from typing import Any

import pandas as pd

from cmv import report as cmv_report
from cmv.config import CmvConfig
from core.freshness import IST_TZ
from core.history_loader import backfill
from core.history_store import HistoryStore, history_key
from core.risk_limits import MAX_DAILY_LOSS_FRACTION, MAX_OPEN_POSITIONS, MAX_RISK_FRACTION, kill_switch_on

logger = logging.getLogger("mcxagent.daily_jobs")

SYMBOLS = ("CRUDEOIL", "CRUDEOILM")


# ---------- journal and report storage -------------------------------------------------

def parse_jsonl(blobs: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for body in blobs:
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def read_journal(bucket: Any, days: list[date]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for d in days:
        blobs = [b.download_as_text() for b in bucket.list_blobs(prefix=f"journal/{d.isoformat()}/")]
        entries.extend(parse_jsonl(blobs))
    entries.sort(key=lambda e: str(e.get("journal_ts", "")))
    return entries


def write_report(bucket: Any, kind: str, day: date, report: dict[str, Any]) -> str:
    key = f"reports/{kind}/{day.isoformat()}.json"
    bucket.blob(key).upload_from_string(json.dumps(report, indent=2, default=str), content_type="application/json")
    return key


def read_report(bucket: Any, kind: str, day: date) -> dict[str, Any] | None:
    blob = bucket.blob(f"reports/{kind}/{day.isoformat()}.json")
    return json.loads(blob.download_as_text()) if blob.exists() else None


def session_day(now: datetime) -> date:
    """MCX session date = IST calendar date; before 06:00 IST we still mean the previous session."""
    n = now.astimezone(IST_TZ)
    return (n - timedelta(days=1)).date() if n.hour < 6 else n.date()


# ---------- history ------------------------------------------------------------------

def append_daily_history(kite: Any, feed: Any, store: HistoryStore, now: datetime) -> list[dict[str, Any]]:
    """Incremental, idempotent: fetches from the last stored bar (minus 1 day overlap) to now.

    Stores the first three listed futures (M1, M2, M3) so the curve has history on both legs across a roll.
    """
    results = []
    for sym in SYMBOLS:
        contracts = []
        try:
            # The first three listed futures: M1, M2 and the contract that becomes M2 after the next roll, so the
            # curve (M1 - M2) always has stored history on both legs.
            from cmv.contracts import futures_from_dump

            listed = [c for c in futures_from_dump(feed.mcx_instruments(), sym) if c.expiry >= now.astimezone(IST_TZ).date()]
            for role, c in zip(("m1", "m2", "m3"), listed[:3]):
                contracts.append((role, {"symbol": sym, "tradingsymbol": c.tradingsymbol,
                                         "instrument_token": c.instrument_token, "expiry": c.expiry.isoformat()}))
        except Exception as exc:
            results.append({"symbol": sym, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            logger.warning("Contract resolution failed for %s: %s", sym, exc)
            continue
        for role, contract in contracts:
            try:
                r = backfill(kite, store, symbol=sym, contract=contract, continuous=False, now=now, lookback_days=30)
                results.append({k: r[k] for k in ("symbol", "contract", "rows_added", "total_rows", "aborted")}
                               | {"quality": r["quality"], "role": role})
            except Exception as exc:
                results.append({"symbol": sym, "role": role, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
                logger.warning("Daily history append failed for %s (%s): %s", sym, role, exc)
    return results


def prior_session_levels(df: pd.DataFrame | None, today: date) -> dict[str, Any] | None:
    if df is None or df.empty:
        return None
    ts = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert(IST_TZ)
    d = df.assign(_d=ts.dt.date, _ts=ts)
    prior = d[d["_d"] < today]
    if prior.empty:
        return None
    last_day = prior["_d"].max()
    day = prior[prior["_d"] == last_day].sort_values("_ts")
    h, l, c = float(day["high"].max()), float(day["low"].min()), float(day.iloc[-1]["close"])
    ranges = (day["high"] - day["low"]).astype(float)
    return {"session": last_day.isoformat(), "high": h, "low": l, "close": c, "bars": int(len(day)),
            "avg_bar_range": round(float(ranges.mean()), 2)}


def prior_mcx_close(store: HistoryStore, contracts: dict[str, Any]) -> datetime | None:
    """Timestamp of the newest stored MCX bar: the reference for the overnight gap."""
    newest = None
    for sym, c in contracts.items():
        tsym = c.get("tradingsymbol")
        df = store.read(history_key(sym, "contract", tsym)) if tsym else None
        if df is not None and not df.empty:
            t = pd.to_datetime(df["timestamp"], utc=True).max().to_pydatetime()
            newest = t if newest is None or t > newest else newest
    return newest


def overnight_high_impact(headlines: list[Any], since: datetime | None) -> list[dict[str, Any]]:
    """Flagged headlines published since the previous MCX close (the live 30-minute window misses these)."""
    if since is None:
        return []
    out = []
    for h in headlines:
        if h.high_impact_terms and h.published is not None and h.published >= since:
            out.append({"title": h.title, "source": h.source, "published": h.published.isoformat(),
                        "terms": list(h.high_impact_terms), "link": h.link})
    return out


def pre_market_brief(*, now: datetime, session: dict[str, Any], contracts: dict[str, Any],
                     levels: dict[str, Any], news: dict[str, Any], global_view: dict[str, Any] | None = None, redis_backend: str | None = None,
                     overnight_news: list[dict[str, Any]] | None = None,
                     connection: dict[str, Any] | None = None) -> dict[str, Any]:
    today = now.astimezone(IST_TZ)
    cfg = CmvConfig.from_env()
    checklist = {
        "kite_session_active": session.get("session_state") == "ACTIVE",
        "token_expires_at": session.get("token_expires_at"),
        "kill_switch_on": kill_switch_on(),
        "news_feed_ok": news.get("status") == "OK",
    }
    warnings = [k for k, ok in (("Kite session not active: log in before 09:00 IST", checklist["kite_session_active"]),
                                ("News feed unavailable", checklist["news_feed_ok"])) if not ok]
    if checklist["kill_switch_on"]:
        warnings.append("Trading kill switch is ON: no new entries")
    for sym, c in (contracts or {}).items():
        if isinstance(c, dict) and not c.get("next_tradingsymbol") and not c.get("error"):
            warnings.append(f"{sym}: Kite lists no contract after {c.get('tradingsymbol')}: no M2, the curve filter "
                            "cannot run and the engine stays flat")
    if overnight_news:
        warnings.append(
            f"{len(overnight_news)} high-impact headline(s) since the last MCX close; expect the open to react: "
            + " | ".join(f"{h['title'][:90]} ({h['source']})" for h in overnight_news[:3])
        )
    if redis_backend and redis_backend != "MEMORYSTORE":
        warnings.append("Redis is the in-memory fallback, not Memorystore: ledger and risk limits reset on every restart")
    if global_view is not None:
        missing = [k for k in ("WTI", "USDINR") if k in global_view.get("unavailable", [])]
        if missing:
            warnings.append(f"US/overnight data unavailable for {', '.join(missing)}: no gap estimate")
        if global_view.get("reference", {}).get("assumed_24h_ago"):
            warnings.append("No stored MCX bars: gap measured against 24h ago, not the real MCX close")
        stale = [k for k, v in global_view.get("instruments", {}).items() if v.get("status") == "STALE"]
        if stale:
            warnings.append(f"US/overnight quotes are stale (older than 30h): {', '.join(stale)}. Normal on weekends; not on a weekday morning.")
        warnings += [f"Mixed signals: {c}" for c in global_view.get("behaviour", {}).get("conflicts", [])]
    return {
        "generated_at": now.isoformat(), "for_session": today.date().isoformat(),
        "weekday": today.strftime("%A"),
        "checklist": checklist, "warnings": warnings,
        "contracts": contracts, "prior_session": levels, "news": news, "overnight_high_impact_news": overnight_news or [], "global_markets": global_view,
        "events_today": ["EIA petroleum status report ~20:00/21:00 IST (information only; no rule changes for it)"]
        if today.weekday() == 2 else [],
        "settings": {
            "engine": cfg.to_dict(), "max_risk_fraction": MAX_RISK_FRACTION,
            "max_daily_loss_fraction": MAX_DAILY_LOSS_FRACTION, "max_open_positions": MAX_OPEN_POSITIONS,
            "paper_auto_trade": os.getenv("PAPER_AUTO_TRADE", "true"),
        },
    }


# ---------- post-market analysis ------------------------------------------------------------

def post_market_analysis(bucket: Any, store: HistoryStore | None, contracts: dict[str, str], day: date,
                         cumulative_days: int = 60) -> dict[str, Any]:
    """The day's curve series (M1, M2, spread, curve signal per closed bar), the engine's decisions and trades."""
    _ = (store, contracts)
    today_entries = read_journal(bucket, [day])
    closed = [e for e in today_entries if e.get("event") == "PAPER_CLOSED"]
    pts = [float(e.get("realized_points") or 0.0) for e in closed]
    inr = [float(e.get("realized_pnl_inr") or 0.0) for e in closed]
    return {
        "session": day.isoformat(),
        "curve": cmv_report.curve_day(today_entries),
        "trades": cmv_report.trade_stats(pts, inr),
        "journal_entries_today": len(today_entries),
        "days_considered": cumulative_days,
    }
