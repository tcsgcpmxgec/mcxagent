"""Replay the Candlestick Trading Bible (`ctb`) engine against the live Cloud Run rulebooks chart data.

Fetches all available live MCX days from ``GET /api/v1/rulebooks/chart?day=YYYY-MM-DD`` on the
deployed service, replays the exact live 15-minute MCX candles through ``ctb.decision`` (with
identical slippage & MCX costs), and compares CTB side-by-side against every live paper book
recorded on the server (CMV, VER, REJ, SES, STR, EIA).

Run:
  python3 -m research.ctb_live_replay \
      --url https://mcxagent-quant-council-yxknk7qqaq-el.a.run.app \
      --out research/results/ctb_live_replay.json
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date
import json
import os
from typing import Any
import urllib.request

from cmv.bars import Bar, from_rows
from ctb.config import CtbConfig
from research.ctb_backtest import _daily_from_15m, run_backtest

DEFAULT_URL = "https://mcxagent-quant-council-yxknk7qqaq-el.a.run.app"


def fetch_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_live_chart_days(base_url: str) -> tuple[list[str], list[Bar], list[dict[str, Any]]]:
    base = base_url.rstrip("/")
    index = fetch_json(f"{base}/api/v1/rulebooks/chart")
    days = sorted(index.get("days") or ([index["day"]] if index.get("day") else []))
    raw_rows: list[dict[str, Any]] = []
    live_trades: list[dict[str, Any]] = []
    seen_t: set[str] = set()
    for d in days:
        payload = fetch_json(f"{base}/api/v1/rulebooks/chart?day={d}")
        for b in payload.get("bars", []):
            ts = b["t"]
            if ts not in seen_t:
                seen_t.add(ts)
                raw_rows.append({"timestamp": ts, "open": b["o"], "high": b["h"], "low": b["l"], "close": b["c"]})
        for tr in payload.get("trades", []):
            live_trades.append({**tr, "day": d})
    bars = sorted(from_rows(raw_rows, 15), key=lambda x: x.start)
    return days, bars, live_trades


def summarize_live_books(live_trades: list[dict[str, Any]], days: list[str]) -> dict[str, Any]:
    by_book: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in live_trades:
        if t.get("day") in days:
            grouped[str(t.get("book") or "UNKNOWN")].append(t)
    for book, ts in sorted(grouped.items()):
        net = sum(float(t.get("pnl_inr") or 0.0) for t in ts)
        pts = sum(float(t.get("pts") or 0.0) for t in ts)
        wins = sum(1 for t in ts if float(t.get("pnl_inr") or 0.0) > 0)
        by_book[book] = {
            "fills": len(ts),
            "wins": wins,
            "win_rate": round(100.0 * wins / len(ts), 1) if ts else 0.0,
            "pts_sum": round(pts, 1),
            "net_inr": round(net, 1),
        }
    return by_book


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser(description="Replay CTB engine on live Cloud Run rulebooks chart data")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    days, bars, live_trades = load_live_chart_days(args.url)
    if not bars:
        raise SystemExit("No live bars returned from service")
    daily_bars = _daily_from_15m(bars)
    # Day 1 (2026-11-16) warms up ATR/EMA21/swings/1H structure; evaluate from day 2 onwards (17-20 Nov)
    eval_days = days[1:] if len(days) > 1 else days
    start_d = date.fromisoformat(eval_days[0])
    end_d = date.fromisoformat(eval_days[-1])

    print(f"Fetched {len(bars)} live 15m MCX bars across {days} from {args.url}")
    print(f"Evaluation window: {start_d} .. {end_d} (warmup day: {days[0]})")

    live_summary = summarize_live_books(live_trades, eval_days)
    print("\n=== LIVE SERVER BOOKS (actual recorded fills on Cloud Run) ===")
    total_live = 0.0
    for bk, st in live_summary.items():
        total_live += st["net_inr"]
        print(f"  {bk:6s} | fills={st['fills']:2d} wins={st['wins']:2d} ({st['win_rate']:4.1f}%) pts={st['pts_sum']:+7.1f} net=Rs {st['net_inr']:+8.1f}")
    print(f"  {'ALL':6s} | net=Rs {total_live:+8.1f}")

    configs = {
        "ctb_default": CtbConfig(),
        "ctb_engulf_fakey": CtbConfig(allow_pin_bar=False, allow_inside_break=False),
        "ctb_unconfirmed_pin": CtbConfig(pin_confirm=False),
        "ctb_be_1R": CtbConfig(breakeven_r=1.0),
    }

    print("\n=== CTB ENGINE ON THE SAME LIVE MCX CANDLES ===")
    ctb_results: dict[str, Any] = {}
    for name, cfg in configs.items():
        res = run_backtest(bars, daily_bars, cfg, start=start_d, end=end_d)
        o = res["overall"]
        print(
            f"  {name:20s} | trades={o['trades']:2d} wins={o['wins']:2d} ({o['win_rate']:4.1f}%) "
            f"pts={o['pts_sum']:+7.1f} net=Rs {o['net_inr']:+8.1f} pf={o['pf']:4.2f}"
        )
        for tr in res["trades"]:
            print(
                f"      {tr['opened']} {tr['side']:5s} {tr['pattern']:12s} {tr['lots']}L @{tr['entry']} "
                f"sl={tr['stop']} tgt={tr['target']} -> {tr['exit']} ({tr['reason']}) "
                f"pts={tr['pts']:+.1f} net=Rs {tr['net_inr']:+.0f} [{tr['regime']}/{tr['stage']} {','.join(tr['confluence'])}]"
            )
        ctb_results[name] = res

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w") as f:
            json.dump({"url": args.url, "days": days, "eval_days": eval_days,
                       "live_books": live_summary, "ctb": ctb_results}, f, indent=2)
        print(f"\nSaved live replay report -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
