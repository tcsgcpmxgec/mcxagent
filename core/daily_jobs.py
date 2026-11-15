"""Daily jobs: append today's candles, write the pre-market brief and the post-market analysis.

Reports are stored as JSON next to the history in the same bucket (reports/pre|post/DATE.json).
Nothing here trades or changes parameters.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging
import os
from typing import Any, Callable

import pandas as pd

from core import analysis, features
from core.events import event_state
from core.freshness import IST_TZ
from core.history_loader import backfill
from core.history_store import HistoryStore, history_key
from core.levels import pivot_levels
from core.risk_limits import (
    COOLDOWN_MINUTES_AFTER_LOSS, MAX_CONSECUTIVE_LOSSES, MAX_DAILY_LOSS_FRACTION, MAX_TRADES_PER_DAY, kill_switch_on,
)
from core.sessions import session_date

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

    Stores the active contract AND the next one, so on the first session after a roll the next
    contract already has history (levels, volatility) instead of starting empty.
    """
    results = []
    for sym in SYMBOLS:
        contracts = []
        try:
            contracts.append(("active", feed.resolve_active_mcx_contract(sym)))
            nxt = feed.next_mcx_contract(sym) if hasattr(feed, "next_mcx_contract") else None
            if nxt:
                contracts.append(("next", nxt))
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


def bars_loader(store: HistoryStore, contracts: dict[str, str]) -> Callable[[str], list[dict[str, Any]]]:
    cache: dict[str, list[dict[str, Any]]] = {}

    def load(symbol: str) -> list[dict[str, Any]]:
        if symbol not in cache:
            tsym = contracts.get(symbol)
            df = store.read(history_key(symbol, "contract", tsym)) if tsym else None
            cache[symbol] = [] if df is None else df.to_dict("records")
        return cache[symbol]

    return load


# ---------- pre-market brief -----------------------------------------------------------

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
            "avg_bar_range": round(float(ranges.mean()), 2), "levels": {k: round(v, 2) for k, v in pivot_levels(h, l, c).items()}}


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
    ev = event_state(now)
    today = now.astimezone(IST_TZ)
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
    roll_days = int(os.getenv("ROLL_DAYS_BEFORE_EXPIRY", "3"))
    for sym, c in (contracts or {}).items():
        dte = c.get("days_to_expiry") if isinstance(c, dict) else None
        if dte is None:
            continue
        if dte < roll_days and not c.get("next_tradingsymbol"):
            warnings.append(f"{sym}: {c.get('tradingsymbol')} expires in {dte} day(s) and Kite lists no later contract; liquidity will be thin")
        elif dte == roll_days and c.get("next_tradingsymbol"):
            warnings.append(f"{sym}: rolls to {c['next_tradingsymbol']} tomorrow (today is the last session on {c.get('tradingsymbol')})")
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
        "events_today": ["EIA petroleum status report ~20:00/21:00 IST (event-scalp mode after the print)"]
        if today.weekday() == 2 else [],
        "current_event_mode": ev.mode,
        "settings": {
            "structure_plan": features.structure_plan(), "max_trades_per_day": MAX_TRADES_PER_DAY,
            "max_daily_loss_fraction": MAX_DAILY_LOSS_FRACTION, "max_consecutive_losses": MAX_CONSECUTIVE_LOSSES,
            "cooldown_minutes_after_loss": COOLDOWN_MINUTES_AFTER_LOSS,
            "paper_auto_trade": os.getenv("PAPER_AUTO_TRADE", "true"),
        },
    }


# ---------- post-market analysis ------------------------------------------------------------

def post_market_analysis(bucket: Any, store: HistoryStore | None, contracts: dict[str, str], day: date,
                         cumulative_days: int = 60) -> dict[str, Any]:
    bars_for = bars_loader(store, contracts) if store is not None else None
    today_entries = read_journal(bucket, [day])
    days = [day - timedelta(days=i) for i in range(cumulative_days)]
    cumulative_entries = read_journal(bucket, days)
    return {
        "session": day.isoformat(),
        "today": analysis.analyze(today_entries, bars_for=bars_for),
        "cumulative": {"days_scanned": cumulative_days, **analysis.analyze(cumulative_entries, bars_for=bars_for)},
        "journal_entries_today": len(today_entries),
    }
