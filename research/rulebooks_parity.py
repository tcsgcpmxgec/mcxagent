"""Parity: replay stored sessions through the LIVE rule books (rulebooks.live, in-memory ledger, fake Kite candles,
prices walked through each 5-minute candle in 2-pt steps) and compare every trade with the research backtest
(research.rejection_rule X2 W0.3 hold; research.session_ranges extended 1x + research.candle_exits lowc after 3 ATR).
Fills differ slightly by design (live: price at the cycle + paper slippage); entries, sides and exit reasons must match."""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from cmv.bars import resample
from core.freshness import IST_TZ
from core.journal import DecisionJournal
from research import cmv_backtest as bt
from research import rejection_rule as rj
from research import session_ranges as sr2
from research.candle_exits import apply as candle_apply
from research.rule_variants import stitched_rows
from research.structure_rule import atr_series
from rulebooks.live import RuleBooks
from services.redis_client import MemorystoreRedisClient, _InMemoryRedisStore


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--start", default="2026-08-10")
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    start, end = date.fromisoformat(a.start), rows[-1]["timestamp"].date()
    bars15 = resample(rows, 15)
    AT = {id(b): v for b, v in zip(bars15, atr_series(bars15))}
    research = {"rej": rj.run(rows, 2.0, 0.3, None, start, end),
                "ses": candle_apply(sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), ladder=1.0), bars15, AT, "lowc", 3)}

    clock = {"now": None}
    j = DecisionJournal()
    main_rc = MemorystoreRedisClient(redis_client=_InMemoryRedisStore())
    main_rc.initialize_paper_ledger(force_reset=True)

    def candles(sym, token, interval, days):
        now = clock["now"]
        return [{"timestamp": b.start, "open": b.o, "high": b.h, "low": b.l, "close": b.c}
                for b in bars15 if b.end <= now and b.start >= now - timedelta(days=days)]

    owner = SimpleNamespace(journal=j, redis_client=main_rc, _candles=candles, _clock=lambda: clock["now"])
    rb = RuleBooks(owner, enabled=True)
    for book in rb.books.values():
        book.initialize_paper_ledger(force_reset=True)
    pair = SimpleNamespace(m1=SimpleNamespace(instrument_token=1))
    opened: dict[str, dict] = {}
    live: dict[str, list] = {"rej": [], "ses": []}

    def on_event(e):
        if e.get("event") == "PAPER_OPENED":
            opened[e["trade_id"]] = {"book": e["context"]["engine"].lower(), "opened": clock["now"], "side": e["side"],
                                     "entry": e["entry"]}
        if e.get("event") == "PAPER_CLOSED" and e.get("trade_id") in opened:
            o = opened.pop(e["trade_id"])
            live[o["book"]].append({"opened": f"{(o['opened'] - timedelta(seconds=6)):%Y-%m-%d %H:%M}",
                                    "closed": f"{clock['now']:%Y-%m-%d %H:%M}", "side": o["side"], "entry": o["entry"],
                                    "exit": e.get("exit_price"), "net_inr": e.get("realized_pnl_inr"),
                                    "why": e.get("exit_reason")})
    j.add_listener(on_event)

    prev_close = None
    for r in rows:
        ts = r["timestamp"].astimezone(IST_TZ)
        if ts.date() < start:
            prev_close = r["close"]
            continue
        if prev_close is not None and ts.minute % 15 == 0 and ts.hour * 60 + ts.minute > 9 * 60:
            clock["now"] = ts + timedelta(seconds=6)
            rb.on_cycle("CRUDEOILM", pair, float(prev_close), clock["now"])  # the bar that just closed, at its close
        # walk open -> low -> high -> close (open -> high -> low -> close on a green candle) in 2-pt steps, like ticks
        o, h, l, c = (float(r[x]) for x in ("open", "high", "low", "close"))
        legs = [o, l, h, c] if c < o else [o, h, l, c]
        path = [o]
        for x, y in zip(legs, legs[1:]):
            n = max(1, int(abs(y - x) // 2))
            path += [x + (y - x) * i / n for i in range(1, n + 1)]
        for i, px in enumerate(path):
            clock["now"] = ts + timedelta(seconds=10 + int(280 * i / max(1, len(path) - 1)))
            rb.on_cycle("CRUDEOILM", pair, px, clock["now"])
        prev_close = r["close"]

    out = {}
    for book in ("rej", "ses"):
        R = {(t["opened"], t["side"]): t for t in research[book]}
        L = {(t["opened"], t["side"]): t for t in live[book]}
        both = sorted(set(R) & set(L))
        only_r, only_l = sorted(set(R) - set(L)), sorted(set(L) - set(R))
        exit_diff = [(k, R[k]["closed"], L[k]["closed"], R[k]["why"], L[k]["why"]) for k in both
                     if abs((datetime.strptime(R[k]["closed"], "%Y-%m-%d %H:%M") - datetime.strptime(L[k]["closed"], "%Y-%m-%d %H:%M")).total_seconds()) > 15 * 60]
        rn, ln = sum(t["net_inr"] for t in research[book]), sum(float(t["net_inr"] or 0) for t in live[book])
        print(f"{book}: research {len(R)} trades {rn:+,.0f} | live {len(L)} trades {ln:+,.0f} | same entries {len(both)} | "
              f"only research {len(only_r)} | only live {len(only_l)} | exit >15 min apart {len(exit_diff)}")
        for k in only_r[:10]:
            print("   only research", k, R[k]["closed"], R[k]["why"])
        for k in only_l[:10]:
            print("   only live    ", k, L[k]["closed"], L[k]["why"])
        for x in exit_diff[:10]:
            print("   exit differs ", x)
        d17 = [L[k] for k in sorted(L) if k[0].startswith("2026-11-17")]
        for t in d17:
            print("   17 Nov live:", t)
        out[book] = {"research": len(R), "live": len(L), "same": len(both), "only_research": only_r, "only_live": only_l,
                     "exit_diff": exit_diff, "research_net": rn, "live_net": ln}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
