"""Backtest of the Curve + Momentum + Volatility engine on stored 5-minute history. Calls cmv.decision, the same code as
the live engine, so the two cannot drift apart.

Runs on the same data and period:
  A  momentum only                       (curve filter off, 1 lot)
  B  momentum + curve filter             (1 lot)            for each spread method (zscore, carry, carrymom)
  C  momentum + curve filter + vol sizing                   for each spread method
With --long-start, momentum only is also run over the longer M1-only history (no M2 needed).
Each curve-filtered run also tracks every trade the curve filter BLOCKED as a shadow trade (same exits, ignoring the
one-position rule), so the report shows what the blocked trades would have made.

Fills: entries at the working-bar close + 1 pt against us; stops at the stop -/+ 1 pt (the bar open on a gap);
signal exits and the 23:15 flatten at the bar close -/+ 1 pt. Inside a 5-minute bar the stop is checked against the
adverse extreme before the trail moves on the favourable one. Costs: core.costs per round trip.

Run:
  python3 -m research.cmv_backtest --m1 NOV.parquet --m2 DEC.parquet --m1-expiry 2026-11-19 --m2-expiry 2026-12-18 \
      --out cmv_backtest.json
"""

from __future__ import annotations

import argparse
import bisect
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Any, Final

from cmv import decision
from cmv.bars import Bar, daily, resample
from cmv.config import CmvConfig
from cmv.contracts import roll_date
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from core.freshness import IST_TZ
from core.risk_limits import MAX_DAILY_LOSS_FRACTION

CAPITAL: float = 20000.0          # --capital
DAILY_LOSS_FRACTION: float = MAX_DAILY_LOSS_FRACTION  # --daily-loss
SLIP: float = 1.0                 # points per side against us (stress test: 2.0)
NO_COMPOUND: bool = False          # True: size every trade on the starting capital (measures the edge, not the path)
FLATTEN: Final[tuple[int, int]] = (23, 15)
MAX_RISK_FRACTION: Final[float] = 0.05
# bars handed to the rules at each decision: more than any look-back they use (MA60, z-window 40, ATR 14, breakout 8);
# the chart/report code never needs older bars, and capping keeps a 6-year run linear in time
WINDOW: Final[int] = 400


def load5(path: str) -> list[dict[str, Any]]:
    import pandas as pd
    df = pd.read_parquet(path)[["timestamp", "open", "high", "low", "close", "volume"]]
    df["timestamp"] = pd.to_datetime(df["timestamp"]).dt.tz_convert("Asia/Kolkata")
    df = df.sort_values("timestamp")
    return [{"timestamp": t.to_pydatetime(), "open": o, "high": h, "low": l, "close": c, "volume": v}
            for t, o, h, l, c, v in zip(df.timestamp, df.open, df.high, df.low, df.close, df.volume)]


class Series:
    """Closed working bars and daily bars of one contract, looked up by time without lookahead."""

    def __init__(self, rows5: list[dict[str, Any]], minutes: int):
        self.rows5 = rows5
        self.bars = resample(rows5, minutes)
        self.ends = [b.end for b in self.bars]
        self.days = daily(rows5)
        self.by_start = {b.start: b for b in self.bars}

    def closed_bars(self, now: datetime, window: int | None = None) -> list[Bar]:
        i = bisect.bisect_right(self.ends, now)
        return self.bars[max(0, i - window):i] if window else self.bars[:i]

    def days_before(self, d: date) -> list[Bar]:
        if not hasattr(self, "_day_starts"):
            self._day_starts = [x.start.date() for x in self.days]
        return self.days[: bisect.bisect_left(self._day_starts, d)]


def stats(pts: list[float], inr: list[float]) -> dict[str, Any]:
    if not pts:
        return {"trades": 0}
    wins = [p for p in pts if p > 0]
    losses = [p for p in pts if p <= 0]
    eq, peak, dd = 0.0, 0.0, 0.0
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


def run(cfg: CmvConfig, m1: Series, m2: Series | None, next_m1: Series | None, m1_expiry: date,
        m2_expiry: date | None, start: date, end: date) -> dict[str, Any]:
    roll = roll_date(m1_expiry, cfg.roll_trading_days)
    mult = float(get_multiplier(cfg.symbol))
    equity = CAPITAL
    pos: decision.OpenTrade | None = None
    trades: list[dict[str, Any]] = []
    shadows: list[tuple[decision.OpenTrade, dict[str, Any]]] = []
    shadow_done: list[dict[str, Any]] = []
    log_counts: dict[str, int] = {}
    day_pnl: dict[date, float] = {}

    parts: dict[int, dict[str, Any]] = {}  # staged-target closes so far, per open trade (id)

    def take_slice(p: decision.OpenTrade, px: float, lots: int, why: str) -> float:
        """Close `lots` of p at px (a staged target); the trade record is written when the last lot closes."""
        pts = (px - p.entry) if p.side == "LONG" else (p.entry - px)
        inr = pts * mult * lots - round_trip_cost_inr(side=p.side, entry=p.entry, exit=px, multiplier=mult, lots=lots)
        acc = parts.setdefault(id(p), {"inr": 0.0, "pts_lots": 0.0, "why": []})
        acc["inr"] += inr
        acc["pts_lots"] += pts * lots
        acc["why"].append(why)
        p.lots -= lots
        return inr

    def close_trade(p: decision.OpenTrade, px: float, t: datetime, why: str, rec: list[dict[str, Any]]) -> float:
        """Close the remaining lots and record the whole trade once (pts = average per lot over the lots at entry)."""
        n0 = p.initial_lots or p.lots
        inr = take_slice(p, px, p.lots, why) if p.lots > 0 else 0.0
        acc = parts.pop(id(p))
        rec.append({"opened": f"{p.opened_at:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "side": p.side,
                    "entry": p.entry, "exit": round(px, 2), "lots": n0, "pts": round(acc["pts_lots"] / n0, 1),
                    "net_inr": round(acc["inr"], 0), "exit_reason": " + ".join(acc["why"]),
                    "risk_pts": round(abs(p.entry - getattr(p, "initial_stop", p.stop)), 1)})
        return inr

    for r in m1.rows5:  # the clock: every stored 5-minute bar of the original M1
        t0 = r["timestamp"]
        d = t0.date()
        if d < start or d > end:
            continue
        # after the roll date, M1 is the next contract and M2 is unknown (not stored) -> curve unavailable
        rolled = d >= roll
        cur_m1 = next_m1 if rolled else m1
        cur_m2 = None if rolled else m2
        if cur_m1 is None:
            break
        row = r if not rolled else _row_at(cur_m1, t0)
        if row is None:
            continue
        t_end = t0 + timedelta(minutes=5)
        o, h, l, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
        flatten = (t_end.hour, t_end.minute) >= FLATTEN

        # 1) open position and shadows: stop on the adverse extreme, then trail on the favourable extreme
        for p, meta in [(pos, None)] + [(s, m) for s, m in shadows]:
            if p is None:
                continue
            sgn = 1 if p.side == "LONG" else -1
            exit_px, why = None, ""
            if sgn * (o - p.stop) <= 0:
                exit_px, why = o - sgn * SLIP, "stop (gap)"
            else:
                hit, _, _ = decision.on_price(p, l if sgn > 0 else h, cfg)
                if hit:
                    exit_px, why = p.stop - sgn * SLIP, "stop/trail"
                else:
                    fav = h if sgn > 0 else l
                    decision.on_price(p, fav, cfg)
                    th0 = p.targets_hit
                    n, _ = decision.on_target(p, fav, cfg)
                    if n:  # fill each target reached at its own price (the open on a gap through it)
                        tp = decision.target_prices(p, cfg)
                        plan = decision.target_lots(p.initial_lots or p.lots, len(tp))
                        left = n
                        for i in range(th0, p.targets_hit):
                            k = left if i == p.targets_hit - 1 else min(plan[i], left)
                            left -= k
                            fill = (max(tp[i], o) if sgn > 0 else min(tp[i], o)) - sgn * SLIP
                            if p.lots - k <= 0:
                                exit_px, why = fill, f"T{i + 1}"
                                break
                            if k:
                                got = take_slice(p, fill, k, f"T{i + 1}")
                                if meta is None:
                                    equity += got
                                    day_pnl[d] = day_pnl.get(d, 0.0) + got
            if exit_px is None and flatten:
                exit_px, why = c - sgn * SLIP, "23:15 flatten"
            if exit_px is not None:
                if meta is None:
                    inr = close_trade(p, exit_px, t_end, why, trades)
                    equity += inr
                    day_pnl[d] = day_pnl.get(d, 0.0) + inr
                    pos = None
                else:
                    close_trade(p, exit_px, t_end, why, shadow_done)
                    meta["done"] = True
        shadows = [(s, m) for s, m in shadows if not m.get("done")]
        if flatten:
            continue

        # 2) a working bar closed at t_end -> one decision
        if (t_end - t_end.replace(hour=9, minute=0)).total_seconds() % (cfg.timeframe_min * 60) != 0:
            continue
        bars = cur_m1.closed_bars(t_end, window=WINDOW)
        if not bars or bars[-1].end != t_end:
            continue
        days_ = (m1.days_before(d) if not rolled else _stitched_days(m1, cur_m1, roll, d))
        spreads, m1c = [], []
        if cur_m2 is not None:
            for b in bars:
                b2 = cur_m2.by_start.get(b.start)
                if b2 is not None:
                    spreads.append(b.c - b2.c)
                    m1c.append(b.c)
        days_between = (m2_expiry - m1_expiry).days if (cur_m2 is not None and m2_expiry) else None
        dsp: list[float] = []
        if cur_m2 is not None:
            d2 = {x.start.date(): x.c for x in cur_m2.days_before(d)}
            dsp = [x.c - d2[x.start.date()] for x in cur_m1.days_before(d) if x.start.date() in d2]
        limits = ""
        if day_pnl.get(d, 0.0) <= -DAILY_LOSS_FRACTION * CAPITAL:
            limits = "daily loss limit reached"
        dec = decision.on_bar(now=t_end, bars=bars, days=days_, spreads=spreads, m1_closes=m1c,
                              days_between=days_between, position=pos, daily_spreads=dsp,
                              capital=CAPITAL if NO_COMPOUND else equity,
                              max_risk_fraction=MAX_RISK_FRACTION, blocked_by_limits=limits, cfg=cfg)
        key = dec.action + ("" if dec.action != "BLOCK" else (": curve" if "curve" in dec.reason else ": limits"))
        log_counts[key] = log_counts.get(key, 0) + 1
        for s, m in shadows:  # shadows exit on a trend flip too
            if dec.context.get("trend") == ("DOWN" if s.side == "LONG" else "UP"):
                sgn = 1 if s.side == "LONG" else -1
                close_trade(s, c - sgn * SLIP, t_end, "trend flip", shadow_done)
                m["done"] = True
        shadows = [(s, m) for s, m in shadows if not m.get("done")]
        if dec.action == "EXIT" and pos is not None:
            sgn = 1 if pos.side == "LONG" else -1
            inr = close_trade(pos, c - sgn * SLIP, t_end, dec.reason.split(":")[0], trades)
            equity += inr
            day_pnl[d] = day_pnl.get(d, 0.0) + inr
            pos = None
        elif dec.action == "PARTIAL" and pos is not None:  # research only: book dec.lots now, keep the rest
            sgn = 1 if pos.side == "LONG" else -1
            if dec.lots >= pos.lots:
                inr = close_trade(pos, c - sgn * SLIP, t_end, dec.reason.split(":")[0], trades)
                pos = None
            else:
                inr = take_slice(pos, c - sgn * SLIP, dec.lots, dec.reason.split(":")[0])
            equity += inr
            day_pnl[d] = day_pnl.get(d, 0.0) + inr
        elif dec.action == "HOLD" and pos is not None and dec.stop > 0 and dec.context.get("liq_tighten_stop"):
            sgn = 1 if pos.side == "LONG" else -1
            if sgn * (dec.stop - pos.stop) > 0:
                pos.stop = dec.stop
        elif dec.action == "ENTER":
            sgn = 1 if dec.side == "LONG" else -1
            entry = c + sgn * SLIP
            stop = entry - sgn * (abs(c - dec.stop))
            pos = decision.OpenTrade(dec.side, entry, stop, entry, dec.lots, float(dec.context["atr"]), t_end,
                                     initial_lots=dec.lots)
            pos.initial_stop = stop  # the stop may trail later; R is measured against this one
        elif dec.action == "BLOCK" and "curve" in dec.reason and pos is None:
            sgn = 1 if dec.side == "LONG" else -1
            a = float(dec.context["atr"])
            entry = c + sgn * SLIP
            shadows.append((decision.OpenTrade(dec.side, entry, entry - sgn * cfg.stop_atr * a, entry, 1, a, t_end,
                                               initial_lots=1), {}))

    out = stats([x["pts"] for x in trades], [x["net_inr"] for x in trades])
    out["decisions"] = log_counts
    out["blocked_by_curve"] = {**stats([x["pts"] for x in shadow_done], [x["net_inr"] for x in shadow_done]),
                               "note": "what the trades the curve filter blocked would have made (1 lot, same exits)"}
    out["trade_list"] = trades
    return out


_ROW_INDEX: dict[int, dict[datetime, dict[str, Any]]] = {}


def _row_at(s: Series, t: datetime) -> dict[str, Any] | None:
    idx = _ROW_INDEX.setdefault(id(s), {r["timestamp"]: r for r in s.rows5})
    return idx.get(t)


def _stitched_days(old: Series, new: Series, roll: date, d: date) -> list[Bar]:
    """Daily bars of the traded M1: the old contract before the roll, the new one from the roll date (no adjustment)."""
    return [x for x in old.days if x.start.date() < roll] + [x for x in new.days if roll <= x.start.date() < d]


# ---------- testing a suggested rule change (--set / --review) ------------------------------------------
MIN_TRADES_TO_ADOPT = 20  # ASSUMPTION: fewer trades than this in the full period never convinces


def parse_set(items: list[str], base: CmvConfig) -> CmvConfig:
    """['stop_atr=2.5', ...] -> base with those fields, typed like the defaults. Raises ValueError on a bad key or value."""
    from dataclasses import fields as _fields

    names = {f.name for f in _fields(CmvConfig)}
    kw: dict[str, Any] = {}
    for it in items:
        k, _, v = it.partition("=")
        k, v = k.strip(), v.strip()
        if k not in names:
            raise ValueError(f"unknown CMV setting {k!r}")
        cur = getattr(base, k)
        kw[k] = (v.lower() in ("1", "true", "yes", "on")) if isinstance(cur, bool) else type(cur)(v)
    cfg = replace(base, **kw)
    cfg.target_levels()
    return cfg


def verdict(base: dict[str, Any], cand: dict[str, Any], halves: list[tuple[dict[str, Any], dict[str, Any]]]) -> str:
    """CONVINCING only if the candidate makes more net Rs over the whole period AND in each half, with no deeper max
    drawdown and at least MIN_TRADES_TO_ADOPT trades. Otherwise NOT YET with the reason."""
    why = []
    if cand.get("trades", 0) < MIN_TRADES_TO_ADOPT:
        why.append(f"only {cand.get('trades', 0)} trades (< {MIN_TRADES_TO_ADOPT})")
    if cand.get("net_inr", 0) <= base.get("net_inr", 0):
        why.append("not more net Rs over the full period")
    for i, (b, c) in enumerate(halves, 1):
        if c.get("net_inr", 0) <= b.get("net_inr", 0):
            why.append(f"not better in half {i}")
    if cand.get("max_drawdown_inr", 0) > base.get("max_drawdown_inr", 0):
        why.append("deeper max drawdown")
    return "CONVINCING" if not why else "NOT YET: " + "; ".join(why)


def compare_main(a: Any) -> int:  # pragma: no cover - needs stored history
    base = CmvConfig.from_env()  # the live settings (CMV_* env) are the baseline
    m1, m2 = Series(load5(a.m1), base.timeframe_min), Series(load5(a.m2), base.timeframe_min)
    e1, e2 = date.fromisoformat(a.m1_expiry), date.fromisoformat(a.m2_expiry)
    start = date.fromisoformat(a.start) if a.start else max(m1.days[0].start.date(), m2.days[0].start.date())
    end = date.fromisoformat(a.end) if a.end else m1.days[-1].start.date()
    sessions = sorted({d.start.date() for d in m1.days if start <= d.start.date() <= end})
    mid = sessions[len(sessions) // 2] if sessions else start
    cands: dict[str, tuple[CmvConfig, date | None]] = {}  # name -> (config, day Gemini first suggested it)
    if a.set:
        cands["set: " + " ".join(a.set)] = (parse_set(a.set, base), None)
    if a.review:
        rv = json.loads(Path(a.review).read_text())
        rv = rv.get("gemini_review", rv)
        flags = []
        for s in rv.get("suggestions") or []:
            f = s["backtest_flag"].removeprefix("--set ").strip()
            flags.append(f)
            cands[f] = (parse_set([f], base), date.fromisoformat(rv["day"]) if rv.get("day") else None)
        if len(flags) > 1:
            cands["all together: " + " ".join(flags)] = (parse_set(flags, base), None)
    led, bucket = None, None
    if a.ledger_bucket:
        from google.cloud import storage

        from ai import ledger as ledger_mod

        bucket = storage.Client(project=a.project).bucket(a.ledger_bucket)
        led = ledger_mod.load(bucket)
        for k, e in led["suggestions"].items():
            if e["status"] in ("NEW", "TESTED"):
                try:
                    cands[k] = (parse_set([k], base), date.fromisoformat(e["first_suggested"]))
                except ValueError as exc:
                    print(f"skip {k}: {exc}")

    def go(cfg: CmvConfig, s: date, e: date) -> dict[str, Any]:
        return run(cfg, m1, m2, m2, e1, e2, s, e) if s <= e else {"trades": 0, "net_inr": 0}

    slim = lambda r: {k: v for k, v in r.items() if k != "trade_list"}  # noqa: E731
    b_full, b_h = go(base, start, end), [go(base, start, mid - timedelta(days=1)), go(base, mid, end)]
    line = lambda n, r: (f"{n[:48]:48s} trades {r.get('trades', 0):3d} win {r.get('win_pct', 0):3d}% PF {r.get('profit_factor')} "  # noqa: E731
                         f"net Rs {r.get('net_inr', 0):+9,.0f} maxDD Rs {r.get('max_drawdown_inr', 0):,.0f}")
    print(f"period {start}..{end} ({len(sessions)} sessions, halves split at {mid}); costs included")
    print(line("baseline (current CMV_* settings)", b_full))
    out: dict[str, Any] = {"period": [str(start), str(end)], "baseline": slim(b_full), "candidates": {}}
    for name, (cfg, since) in cands.items():
        full, h = go(cfg, start, end), [go(cfg, start, mid - timedelta(days=1)), go(cfg, mid, end)]
        v = verdict(b_full, full, list(zip(b_h, h)))
        res: dict[str, Any] = {"at": datetime.now(IST_TZ).isoformat(), "period": [str(start), str(end)], "verdict": v,
                               "full": slim(full), "baseline_full": slim(b_full),
                               "halves_net_inr": [h[0].get("net_inr", 0), h[1].get("net_inr", 0)],
                               "baseline_halves_net_inr": [b_h[0].get("net_inr", 0), b_h[1].get("net_inr", 0)]}
        print(line(name, full))
        print(f"{'':48s} halves net Rs {h[0].get('net_inr', 0):+,.0f} / {h[1].get('net_inr', 0):+,.0f} "
              f"(baseline {b_h[0].get('net_inr', 0):+,.0f} / {b_h[1].get('net_inr', 0):+,.0f}) -> {v}")
        if since is not None:  # the live market AFTER Gemini suggested it: data it could not have seen
            s0 = since + timedelta(days=1)
            bs, cs = go(base, s0, end), go(cfg, s0, end)
            res["since_suggested"] = {"from": str(s0), "sessions": len([d for d in sessions if d >= s0]),
                                      "trades": cs.get("trades", 0), "baseline_trades": bs.get("trades", 0),
                                      "net_inr": cs.get("net_inr", 0), "baseline_net_inr": bs.get("net_inr", 0),
                                      "net_gain_inr": round(cs.get("net_inr", 0) - bs.get("net_inr", 0), 0)}
            ss = res["since_suggested"]
            print(f"{'':48s} since suggested ({ss['from']}, {ss['sessions']} sessions): net Rs {ss['net_inr']:+,.0f} vs "
                  f"baseline {ss['baseline_net_inr']:+,.0f} (gain {ss['net_gain_inr']:+,.0f})")
        out["candidates"][name] = res
        if led is not None and name in led["suggestions"]:
            ledger_mod.attach_test(led, name, res)
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"Written {a.out}")
    if led is not None:
        print("Ledger updated:", ledger_mod.save(bucket, led))
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--m1", help="5m parquet of the near contract (M1)")
    ap.add_argument("--m2", help="5m parquet of the next contract (M2)")
    ap.add_argument("--m1-expiry")
    ap.add_argument("--m2-expiry")
    ap.add_argument("--proxy", help="PROXY 5m parquet (research/proxy_data.py): momentum + volatility only, labelled PROXY")
    ap.add_argument("--capital", type=float, default=None)
    ap.add_argument("--daily-loss", type=float, default=None)
    ap.add_argument("--start", default=None, help="first session (default: first day both contracts trade)")
    ap.add_argument("--end", default=None)
    ap.add_argument("--long-start", default=None, help="also run momentum-only from this date (M1 history only)")
    ap.add_argument("--out", default="cmv_backtest.json")
    ap.add_argument("--bucket", default=None, help="also store the report in gs://<bucket>/reports/backtest/ for the dashboard")
    ap.add_argument("--project", default=None)
    ap.add_argument("--variants", action="store_true", help="fine-tuning variants (daily bias horizon, carrymom)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="test a rule change against the current settings (repeatable; e.g. a Gemini suggestion)")
    ap.add_argument("--review", default=None, help="a Gemini day-review JSON (or post-market report): test each suggestion")
    ap.add_argument("--ledger-bucket", default=None, help="test every open suggestion in gs://<bucket>/ai/suggestions.json "
                                                          "and write the results back (shown on the dashboard)")
    a = ap.parse_args(argv)
    if a.set or a.review or a.ledger_bucket:
        return compare_main(a)
    global CAPITAL, DAILY_LOSS_FRACTION
    if a.capital:
        CAPITAL = a.capital
    if a.daily_loss:
        DAILY_LOSS_FRACTION = a.daily_loss
    if a.proxy:
        return proxy_main(a)
    base = CmvConfig()
    m1, m2 = Series(load5(a.m1), base.timeframe_min), Series(load5(a.m2), base.timeframe_min)
    e1, e2 = date.fromisoformat(a.m1_expiry), date.fromisoformat(a.m2_expiry)
    first_both = max(m1.days[0].start.date(), m2.days[0].start.date())
    start = date.fromisoformat(a.start) if a.start else first_both
    end = date.fromisoformat(a.end) if a.end else m1.days[-1].start.date()
    rd = roll_date(e1, base.roll_trading_days)
    runs = {"A momentum only": replace(base, curve_filter=False, vol_sizing=False)}
    for method in ("zscore", "carry", "carrymom"):
        runs[f"B momentum + curve ({method})"] = replace(base, spread_method=method, vol_sizing=False)
    for method in ("zscore", "carry", "carrymom"):
        runs[f"C momentum + curve + vol sizing ({method})"] = replace(base, spread_method=method, vol_sizing=True)
    for method in ("zscore", "carry", "carrymom"):
        runs[f"D momentum + curve veto ({method})"] = replace(base, spread_method=method, curve_mode="veto")
    if a.variants:
        runs = {
            "A momentum only (daily 20/60)": replace(base, curve_filter=False, vol_sizing=False),
            "A momentum only, daily bias off": replace(base, curve_filter=False, vol_sizing=False, daily_bias=False),
            "A momentum only, daily 5/20": replace(base, curve_filter=False, vol_sizing=False, daily_fast=5, daily_slow=20),
            "B curve zscore, daily 5/20": replace(base, spread_method="zscore", vol_sizing=False, daily_fast=5, daily_slow=20),
            "B curve carry, daily 5/20": replace(base, spread_method="carry", vol_sizing=False, daily_fast=5, daily_slow=20),
            "B curve carrymom, daily 5/20": replace(base, spread_method="carrymom", vol_sizing=False, daily_fast=5, daily_slow=20),
            "B curve carrymom, daily off": replace(base, spread_method="carrymom", vol_sizing=False, daily_bias=False),
            "C curve carrymom + vol sizing, daily 5/20": replace(base, spread_method="carrymom", daily_fast=5, daily_slow=20),
        }
    report: dict[str, Any] = {
        "generated_at": datetime.now(IST_TZ).isoformat(), "period": [str(start), str(end)],
        "m1_expiry": str(e1), "m2_expiry": str(e2), "roll_date": str(rd),
        "note": (f"Curve data exists only while both stored contracts trade ({first_both} on). From the roll date {rd} "
                 "M1 is the next contract and its M2 is not stored, so curve-filtered runs stay flat after it."),
        "config": base.to_dict(), "runs": {}}
    print(f"period {start}..{end}; roll {rd}; costs included; capital Rs {CAPITAL:,.0f}; risk {MAX_RISK_FRACTION:.0%}")
    for name, cfg in runs.items():
        res = run(cfg, m1, m2, m2, e1, e2, start, end)
        report["runs"][name] = res
        bc = res["blocked_by_curve"]
        print(f"{name:42s} trades {res.get('trades', 0):3d} win {res.get('win_pct', 0):3d}% "
              f"avgW {res.get('avg_win_pts', 0):+6.1f} avgL {res.get('avg_loss_pts', 0):+6.1f} PF {res.get('profit_factor')} "
              f"gross {res.get('gross_pts', 0):+7.1f} pts net Rs {res.get('net_inr', 0):+8,.0f} maxDD Rs {res.get('max_drawdown_inr', 0):,.0f}"
              + (f" | blocked {bc.get('trades', 0)} would have made {bc.get('gross_pts', 0):+.0f} pts" if bc.get("trades") else ""),
              flush=True)
    if a.long_start:
        ls = date.fromisoformat(a.long_start)
        res = run(runs["A momentum only"], m1, None, m2, e1, e2, ls, end)
        report["runs"][f"A momentum only, long period from {ls}"] = res
        print(f"{'A momentum only, from ' + str(ls):42s} trades {res.get('trades', 0):3d} win {res.get('win_pct', 0):3d}% "
              f"PF {res.get('profit_factor')} gross {res.get('gross_pts', 0):+7.1f} pts net Rs {res.get('net_inr', 0):+8,.0f} "
              f"maxDD Rs {res.get('max_drawdown_inr', 0):,.0f}")
    with open(a.out, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"Written {a.out}")
    if a.bucket:
        from google.cloud import storage

        from cmv import report as cmv_report

        print("Stored", cmv_report.save_backtest(storage.Client(project=a.project).bucket(a.bucket), report))
    return 0


def proxy_main(a: argparse.Namespace) -> int:  # pragma: no cover - needs proxy data
    """PROXY backtest: one continuous rupee series (Dukascopy WTI x FRED USD/INR), no roll, no M2, so no curve.
    Every number printed or stored here is labelled PROXY and must not be compared as if it were MCX."""
    base = CmvConfig()
    s = Series(load5(a.proxy), base.timeframe_min)
    days = sorted({x.start.date() for x in s.days})
    start = date.fromisoformat(a.start) if a.start else days[60]   # first 60 sessions warm up the daily bias
    end = date.fromisoformat(a.end) if a.end else days[-1]
    test_days = [d for d in days if start <= d <= end]
    cut = test_days[int(len(test_days) * 0.6)]
    far = date(2099, 12, 31)
    runs = {
        "PROXY A momentum only, 1 lot": replace(base, curve_filter=False, vol_sizing=False),
        "PROXY C momentum + vol sizing": replace(base, curve_filter=False, vol_sizing=True),
        "PROXY momentum only, daily bias off, 1 lot": replace(base, curve_filter=False, vol_sizing=False, daily_bias=False),
        "PROXY momentum only, daily 20/60, 1 lot": replace(base, curve_filter=False, vol_sizing=False, daily_fast=20, daily_slow=60),
    }
    report: dict[str, Any] = {"label": "PROXY RESULTS (Dukascopy WTI x FRED USD/INR, not MCX)",
                              "generated_at": datetime.now(IST_TZ).isoformat(), "period": [str(start), str(end)],
                              "fit_check_cut": str(cut), "capital": CAPITAL, "daily_loss_fraction": DAILY_LOSS_FRACTION,
                              "max_risk_fraction": MAX_RISK_FRACTION, "config": base.to_dict(), "runs": {},
                              "not_tested": "the curve filter (C): the proxy is one continuous series with no M1/M2"}
    print(f"{report['label']}\nperiod {start}..{end} ({len(test_days)} sessions); fit/check cut {cut}; capital Rs {CAPITAL:,.0f}; "
          f"risk {MAX_RISK_FRACTION:.0%}; daily loss {DAILY_LOSS_FRACTION:.0%}; costs included")
    for name, cfg in runs.items():
        res = run(cfg, s, None, None, far, None, start, end)
        tl = res["trade_list"]
        by_year: dict[str, list[dict[str, Any]]] = {}
        for t in tl:
            by_year.setdefault(t["opened"][:4], []).append(t)
        res["by_year"] = {y: stats([t["pts"] for t in v], [t["net_inr"] for t in v]) for y, v in sorted(by_year.items())}
        res["fit"] = stats([t["pts"] for t in tl if t["opened"][:10] < str(cut)], [t["net_inr"] for t in tl if t["opened"][:10] < str(cut)])
        res["check"] = stats([t["pts"] for t in tl if t["opened"][:10] >= str(cut)], [t["net_inr"] for t in tl if t["opened"][:10] >= str(cut)])
        report["runs"][name] = res
        print(f"\n{name}: trades {res.get('trades', 0)} win {res.get('win_pct', 0)}% avgW {res.get('avg_win_pts', 0):+.1f} "
              f"avgL {res.get('avg_loss_pts', 0):+.1f} PF {res.get('profit_factor')} net Rs {res.get('net_inr', 0):+,.0f} "
              f"maxDD Rs {res.get('max_drawdown_inr', 0):,.0f} | fit Rs {res['fit'].get('net_inr', 0):+,.0f} "
              f"(PF {res['fit'].get('profit_factor')}) check Rs {res['check'].get('net_inr', 0):+,.0f} (PF {res['check'].get('profit_factor')})")
        for y, v in res["by_year"].items():
            print(f"   {y}: trades {v.get('trades', 0):3d} win {v.get('win_pct', 0):3d}% PF {v.get('profit_factor')} "
                  f"net Rs {v.get('net_inr', 0):+9,.0f} maxDD Rs {v.get('max_drawdown_inr', 0):,.0f}")
    with open(a.out, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"Written {a.out}")
    if a.bucket:
        from google.cloud import storage

        blob = storage.Client(project=a.project).bucket(a.bucket).blob("proxy/WTI_INR/PROXY_backtest.json")
        blob.upload_from_string(json.dumps(report, default=str), content_type="application/json")
        print(f"Stored gs://{a.bucket}/proxy/WTI_INR/PROXY_backtest.json (separate from the MCX backtest report)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
