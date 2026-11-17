"""Gemini suggestion ledger: every rule change Gemini suggests, kept across days, with its tests and the owner's decision.

Stored as one JSON object in the history bucket (ai/suggestions.json). One entry per distinct change (param=value):
  first_suggested / last_suggested / times_suggested / days   - how often Gemini came back to it
  whys            - Gemini's reasons, newest last (at most MAX_WHYS)
  tests           - backtest results attached by research/cmv_backtest.py --ledger-bucket, newest last:
                    full-period verdict (CONVINCING / NOT YET) AND the result on the live-stored market data AFTER the
                    day Gemini first suggested it ("since_suggested"), which is what ranks the suggestions
  status          - NEW (never tested) / TESTED / APPROVED / REJECTED. Only the owner sets APPROVED or REJECTED
                    (admin endpoint). Approval only records the decision: nothing here changes an engine setting;
                    the owner sets the CMV_* env value and redeploys.
"""

from __future__ import annotations

import json
from typing import Any, Final

KEY: Final[str] = "ai/suggestions.json"
MAX_WHYS: Final[int] = 5
MAX_TESTS: Final[int] = 10
DECISIONS: Final[tuple[str, ...]] = ("APPROVED", "REJECTED", "TESTED")


def empty() -> dict[str, Any]:
    return {"version": 1, "suggestions": {}}


def load(bucket: Any) -> dict[str, Any]:
    blob = bucket.blob(KEY)
    if not blob.exists():
        return empty()
    d = json.loads(blob.download_as_text())
    d.setdefault("suggestions", {})
    return d


def save(bucket: Any, ledger: dict[str, Any]) -> str:
    bucket.blob(KEY).upload_from_string(json.dumps(ledger, indent=1, default=str), content_type="application/json")
    return KEY


def sid(s: dict[str, Any]) -> str:
    return str(s["backtest_flag"]).removeprefix("--set ").strip()


def add_review(ledger: dict[str, Any], review: dict[str, Any]) -> list[str]:
    """Merge the accepted suggestions of one AI_DAY_REVIEW. Returns the ids added or seen again. Same day twice = once."""
    if review.get("status") != "OK":
        return []
    day = str(review.get("day") or "")
    out = []
    for s in review.get("suggestions") or []:
        k = sid(s)
        e = ledger["suggestions"].get(k)
        if e is None:
            e = ledger["suggestions"][k] = {"id": k, "param": s["param"], "from": s.get("from"), "to": s.get("to"),
                                            "backtest_flag": s["backtest_flag"], "first_suggested": day, "last_suggested": day,
                                            "times_suggested": 0, "days": [], "whys": [], "tests": [], "status": "NEW",
                                            "decision": None}
        if day not in e["days"]:
            e["days"].append(day)
            e["times_suggested"] += 1
            e["last_suggested"] = max(e["last_suggested"], day)
            e["whys"] = (e["whys"] + [{"day": day, "why": s.get("why"), "expected_effect": s.get("expected_effect")}])[-MAX_WHYS:]
        out.append(k)
    return out


def attach_test(ledger: dict[str, Any], key: str, test: dict[str, Any]) -> None:
    e = ledger["suggestions"][key]
    e["tests"] = (e["tests"] + [test])[-MAX_TESTS:]
    if e["status"] == "NEW":
        e["status"] = "TESTED"


def decide(ledger: dict[str, Any], key: str, status: str, note: str, at: str) -> dict[str, Any]:
    """Owner's decision. APPROVED needs at least one test on record."""
    status = status.upper()
    if status not in DECISIONS:
        raise ValueError(f"status must be one of {DECISIONS}")
    e = ledger["suggestions"].get(key)
    if e is None:
        raise KeyError(key)
    if status == "APPROVED" and not e["tests"]:
        raise ValueError("backtest it first: research/cmv_backtest.py --ledger-bucket ...")
    e["status"] = status
    e["decision"] = {"status": status, "note": note[:500], "at": at, "by": "owner"}
    return e


def ranked(ledger: dict[str, Any]) -> list[dict[str, Any]]:
    """Suggestions for the dashboard: open ones first, then by the latest test's net Rs gain on the data after the
    suggestion was made (live market since then), then by how often Gemini repeated it."""
    def gain(e: dict[str, Any]) -> float:
        t = (e.get("tests") or [{}])[-1]
        return float(((t.get("since_suggested") or {}).get("net_gain_inr")) or 0)

    rows = list(ledger.get("suggestions", {}).values())
    open_first = {"NEW": 0, "TESTED": 0, "APPROVED": 1, "REJECTED": 2}
    return sorted(rows, key=lambda e: (open_first.get(e.get("status"), 3), -gain(e), -int(e.get("times_suggested") or 0)))
