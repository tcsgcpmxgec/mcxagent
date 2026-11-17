"""Gemini paper book: Gemini's own stance traded in a SEPARATE paper account, next to CMV and VER. CMV never changes.

Intent (owner, 2026-11-17): find profit CMV's rules miss and stops Gemini could have avoided, on the live market.
Gemini sees CMV's decision (the bar check in ai.shadow), so this is not an independent test: each trade is labelled
by what CMV was doing on that bar:
  CMV_MISSED   CMV was flat (no signal, blocked or skipped) and Gemini traded  <- the number that matters
  AGAINST_CMV  CMV was on the other side
  SAME_AS_CMV  both on the same side (shows little)

Where the decisions come from (all through the journal, read on the engine's own 5 s cycle, never from a model thread):
  AI_OPINION (every closed 15m bar)  stance LONG / SHORT / FLAT, confidence, trade_stop, cmv_missing
  AI_TRADE_ADVICE book GEM           HOLD / TIGHTEN_STOP / EXIT_NOW on the Gemini position between bars

What code decides, never the model:
  entry only when: stance LONG/SHORT, confidence >= GEM_MIN_CONFIDENCE, a valid trade_stop on the protective side of the
    LIVE price between GEM_STOP_MIN_ATR and GEM_STOP_MAX_ATR x ATR(15m), the answer arrived within GEM_MAX_SIGNAL_AGE_S
    of the bar close, inside CMV's entry window, no Gemini position open, kill switch off, the Gemini book's daily
    loss limit not hit
  plus four rules from the 17 Nov 2026 live day (4 trades, 4 losses, all flip-flops inside a 7956-8072 range):
    GEM_REQUIRE_DAILY     only in the direction of CMV's daily trend (UP -> LONG, DOWN -> SHORT; none = no entry)
    GEM_CONFIRM_BARS 2    Gemini gave the same stance on the previous bar too (memory starts empty after a restart)
    GEM_NO_CHASE_PCT 0.25 no LONG when the bar closed in its top 25% (SHORT: bottom 25%) and the bar's range was
                          >= GEM_CHASE_RANGE_ATR 1.0 x ATR: Gemini bought the high / sold the low every time on 17 Nov
    GEM_LAST_ENTRY 22:30  no new Gemini entry after this IST time (leaves 45 min before the 23:15 flatten)
  These are from ONE day; they are not backtested.
  size: the same ATR / risk formula as CMV (cmv.sizing) on the Gemini book's equity, capped by GEM_MAX_LOTS
  exits: the stop on every live price (code); Gemini's stance changes (next bar); EXIT_NOW or TIGHTEN_STOP from the
    trade watch; the Gemini book's daily loss limit; the 23:15 flatten. A stop is only ever tightened, never widened.
  a model error, timeout or bad answer = no new trade; an open trade keeps its stop.
Fills: the live price when the engine reads the answer (4-15 s after the bar close; lag_s is journaled), with the same
slippage and costs as CMV (core.paper_trader).

Settings (env): GEM_ENGINE_ENABLED false | GEM_PAPER_CAPITAL_INR 40000 | GEM_MAX_LOTS 1 | GEM_MIN_CONFIDENCE 0.6 |
GEM_STOP_MIN_ATR 0.5 | GEM_STOP_MAX_ATR 3 | GEM_MAX_SIGNAL_AGE_S 180 | GEM_MIN_TRADES_TO_JUDGE 30 |
GEM_REQUIRE_DAILY true | GEM_CONFIRM_BARS 2 | GEM_NO_CHASE_PCT 0.25 (0 = off) | GEM_CHASE_RANGE_ATR 1.0 | GEM_LAST_ENTRY 22:30.
Needs AI_SHADOW_ENABLED=true (the bar check is its signal). Errors here never stop CMV (the caller catches them).
"""

from __future__ import annotations

from datetime import datetime
import logging
import os
import threading
from typing import Any, Final

from cmv import sizing as sizing_mod
from core import paper_trader, risk_limits
from core.freshness import IST_TZ, parse_timestamp

logger = logging.getLogger("mcxagent.gem")

TAG: Final[str] = "gem"
BOOK: Final[str] = "gem"
CAPITAL_ENV: Final[str] = "GEM_PAPER_CAPITAL_INR"
RELATIONS: Final[tuple[str, ...]] = ("CMV_MISSED", "AGAINST_CMV", "SAME_AS_CMV")


def _on(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def relation(stance: str, cmv_stance: str) -> str:
    if cmv_stance not in ("LONG", "SHORT"):
        return "CMV_MISSED"
    return "SAME_AS_CMV" if cmv_stance == stance else "AGAINST_CMV"


def relation_of(setup: str) -> str:
    parts = str(setup or "").split("|")
    return parts[1] if len(parts) > 1 and parts[1] in RELATIONS else "UNKNOWN"


def book_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """Closed trades (oldest first) -> count, wins, net, win rate, profit factor, max drawdown (all after costs).
    Partial exits (CMV's staged targets) are summed into their trade."""
    by_id: dict[str, float] = {}
    for i, t in enumerate(trades):
        tid = str(t.get("trade_id") or f"_{i}")
        by_id[tid] = by_id.get(tid, 0.0) + float(t.get("realized_pnl_inr") or 0)
    pnl = list(by_id.values())
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x <= 0]
    peak = run = dd = 0.0
    for x in pnl:
        run += x
        peak = max(peak, run)
        dd = min(dd, run - peak)
    gl = -sum(losses)
    return {"trades": len(pnl), "wins": len(wins), "net_inr": round(sum(pnl), 2),
            "win_rate": round(len(wins) / len(pnl), 3) if pnl else None,
            "profit_factor": round(sum(wins) / gl, 2) if gl > 0 else (None if not wins else "inf"),
            "max_drawdown_inr": round(dd, 2)}


class GemEngine:
    def __init__(self, owner: Any, *, enabled: bool | None = None) -> None:
        self.o = owner                      # the LiveEngineRunner: journal, redis_client, cfg, ai, _clock
        self.enabled = _on("GEM_ENGINE_ENABLED") if enabled is None else enabled
        self.capital = float(os.getenv(CAPITAL_ENV, "40000"))
        self.max_lots = int(os.getenv("GEM_MAX_LOTS", "1"))
        self.min_conf = float(os.getenv("GEM_MIN_CONFIDENCE", "0.6"))
        self.stop_min_atr = float(os.getenv("GEM_STOP_MIN_ATR", "0.5"))
        self.stop_max_atr = float(os.getenv("GEM_STOP_MAX_ATR", "3"))
        self.max_age_s = float(os.getenv("GEM_MAX_SIGNAL_AGE_S", "180"))
        self.min_trades = int(os.getenv("GEM_MIN_TRADES_TO_JUDGE", "30"))
        self.flatten_min = int(os.getenv("FLATTEN_AT_IST_MINUTES", str(23 * 60 + 15)))
        self.require_daily = _on("GEM_REQUIRE_DAILY", "true")
        self.confirm_bars = max(1, int(os.getenv("GEM_CONFIRM_BARS", "2")))
        self.no_chase_pct = float(os.getenv("GEM_NO_CHASE_PCT", "0.25"))
        self.chase_range_atr = float(os.getenv("GEM_CHASE_RANGE_ATR", "1.0"))
        self.last_entry = os.getenv("GEM_LAST_ENTRY", "22:30")
        self._stances: dict[str, list[str]] = {}          # symbol -> Gemini's stances on the latest bars, newest last
        self._lock = threading.Lock()
        self._signals: dict[str, dict[str, Any]] = {}     # symbol -> latest unread AI_OPINION
        self._advice: dict[str, dict[str, Any]] = {}      # trade_id -> latest unread AI_TRADE_ADVICE (book GEM)
        self.report: dict[str, dict[str, Any]] = {}
        self.rc: Any = None
        if self.enabled:
            self.rc = owner.redis_client.book_client(BOOK, initial_capital_inr=self.capital, capital_env=CAPITAL_ENV)
            self.rc.initialize_paper_ledger(force_reset=False)

    @property
    def ready(self) -> bool:
        return self.enabled and bool(getattr(self.o.ai, "enabled", False))

    # ------------------------------------------------------------------ inputs (journal listener; any thread)
    def on_journal(self, e: dict[str, Any]) -> None:
        if not self.enabled or e.get("status") != "OK":
            return
        ev = e.get("event")
        with self._lock:
            if ev == "AI_OPINION":
                self._signals[str(e.get("symbol"))] = dict(e)
            elif ev == "AI_TRADE_ADVICE" and e.get("book") == "GEM":
                self._advice[str(e.get("trade_id"))] = dict(e)

    def positions(self, sym: str) -> list[Any]:
        return self.rc.list_open_positions(symbol=sym) if self.rc is not None else []

    def position_facts(self, sym: str) -> dict[str, Any] | None:
        """The Gemini book's open position, as Gemini sees it in the bar check and the trade watch."""
        if not self.enabled:
            return None
        pos = self.positions(sym)
        if not pos:
            return None
        p = pos[0]
        return {"trade_id": p.trade_id, "side": p.side, "entry": float(p.entry_price), "stop": float(p.stop_loss),
                "best": float(p.peak_price or p.entry_price), "lots": p.lots, "atr": float(p.atr_at_entry or 0.0),
                "opened_at": str(p.opened_at), "open_pnl_inr": float(p.unrealized_pnl_inr), "targets": []}

    # ------------------------------------------------------------------ every engine cycle (engine thread)
    def on_cycle(self, sym: str, ltp: float, now: datetime) -> dict[str, Any]:
        if not self.enabled:
            return {}
        rep = self.report.setdefault(sym, {})
        self.rc.mark_to_market(sym, ltp)
        with self._lock:
            sig = self._signals.pop(sym, None)
            advice = dict(self._advice)
            self._advice.clear()
        self._manage(sym, ltp, now, rep, advice)
        if sig is not None:
            self._on_signal(sym, sig, ltp, now, rep)
        pos = self.position_facts(sym)
        rep.update({"ltp": ltp, "position": pos, "ready": self.ready})
        return rep

    def _close(self, p: Any, ltp: float, reason: str, detail: str, rep: dict[str, Any], now: datetime) -> None:
        paper_trader.close_position(redis_client=self.rc, journal=self.o.journal, pos=p, ltp=ltp, exit_reason=reason,
                                    detail=detail)
        rep["last_decision"] = {"action": "EXIT", "side": p.side, "reason": detail,
                                "time": now.astimezone(IST_TZ).strftime("%H:%M:%S")}

    def _manage(self, sym: str, ltp: float, now: datetime, rep: dict[str, Any], advice: dict[str, dict[str, Any]]) -> None:
        pos = self.positions(sym)
        if not pos:
            return
        rc = self.rc
        ist = now.astimezone(IST_TZ)
        summary = rc.get_portfolio_summary()
        loss = risk_limits.daily_loss_hit(closed_trades=rc.list_closed_trades(limit=200),
                                          unrealized_inr=sum(float(p.unrealized_pnl_inr) for p in pos),
                                          baseline_capital_inr=float(summary.get("baseline_capital_inr", self.capital)), now=now)
        for p in pos:
            sg = 1.0 if p.side == "LONG" else -1.0
            stop = float(p.stop_loss)
            if loss:
                self._close(p, ltp, "DAILY_LOSS_LIMIT", f"Gemini book: {loss}", rep, now)
                continue
            if ist.hour * 60 + ist.minute >= self.flatten_min:
                self._close(p, ltp, "END_OF_DAY_FLATTEN", "Gemini book: end-of-day flatten", rep, now)
                continue
            if sg * (ltp - stop) <= 0:
                moved = stop != float(p.initial_stop or stop)
                self._close(p, ltp, "TRAILING_STOP" if moved else "STOP_LOSS", f"Gemini book stop {stop:.1f} hit at {ltp:.1f}",
                            rep, now)
                continue
            a = advice.get(str(p.trade_id))
            if not a:
                continue
            if a.get("action") == "EXIT_NOW":
                why = "; ".join(a.get("reasons") or [])[:160]
                self._close(p, ltp, "GEMINI_EXIT_NOW", f"Gemini trade watch: EXIT_NOW ({why})", rep, now)
            elif a.get("action") == "TIGHTEN_STOP" and a.get("new_stop") is not None:
                new = float(a["new_stop"])
                if sg * (new - stop) <= 0:
                    continue  # not tighter than the current stop: never widen
                if sg * (ltp - new) <= 0:  # the price is already through the advised stop
                    self._close(p, ltp, "GEMINI_STOP", f"Gemini trade watch stop {new:.1f} already crossed at {ltp:.1f}", rep, now)
                else:
                    paper_trader.move_stop(redis_client=rc, journal=self.o.journal, pos=p, new_stop=round(new, 2), ltp=ltp,
                                           reason=f"Gemini trade watch: TIGHTEN_STOP {stop:.1f} -> {new:.1f}")

    def _on_signal(self, sym: str, sig: dict[str, Any], ltp: float, now: datetime, rep: dict[str, Any]) -> None:
        stance = str(sig.get("stance") or "FLAT")
        conf = float(sig.get("confidence") or 0)
        atr = float(sig.get("atr") or 0)
        tstop = sig.get("trade_stop")
        cmv_stance = str(sig.get("engine_stance") or "FLAT")
        rel = relation(stance, cmv_stance) if stance in ("LONG", "SHORT") else ""
        bar_end = parse_timestamp(sig.get("bar_end"))
        lag = round((now - bar_end).total_seconds(), 1) if bar_end else None
        ctx = {"relation": rel, "confidence": conf, "trade_stop": tstop, "cmv_action": sig.get("engine_action"),
               "cmv_side": sig.get("engine_side") or None, "cmv_stance": cmv_stance, "cmv_missing": sig.get("cmv_missing"),
               "reasons": sig.get("reasons"), "lag_s": lag, "atr": atr, "engine": "GEM"}
        action, why, lots = "NONE", "", 0
        hist = self._stances.setdefault(sym, [])
        hist.append(stance)
        del hist[:-self.confirm_bars]
        pos = self.positions(sym)
        if pos:
            p = pos[0]
            if stance != p.side:
                self._close(p, ltp, "GEMINI_STANCE", f"Gemini now {stance} ({conf:.2f}) on the {str(sig.get('bar_start'))[11:16]} bar",
                            rep, now)
                action, why, pos = "EXIT", f"stance changed {p.side} -> {stance}", []
            else:
                action, why = "HOLD", f"Gemini still {stance} ({conf:.2f})"
                sg = 1.0 if p.side == "LONG" else -1.0
                if tstop is not None and sg * (float(tstop) - float(p.stop_loss)) > 0 and sg * (ltp - float(tstop)) > 0:
                    paper_trader.move_stop(redis_client=self.rc, journal=self.o.journal, pos=p, new_stop=round(float(tstop), 2),
                                           ltp=ltp, reason=f"Gemini bar check: stop {float(p.stop_loss):.1f} -> {float(tstop):.1f}")
                    why += f"; stop tightened to {float(tstop):.1f}"
        if not pos and stance in ("LONG", "SHORT"):
            prev = action
            action, why, lots, extra = self._entry(sym, sig, stance, conf, tstop, atr, ltp, now, lag, rel, ctx)
            ctx.update(extra)
            if prev == "EXIT":
                why = f"exited, then {action}: {why}"
                action = "REVERSE" if action == "ENTER" else "EXIT"
        elif not pos and not why:
            why = f"Gemini FLAT ({conf:.2f})"
        self.o.journal.record({"event": "GEM_DECISION", "symbol": sym, "bar_start": sig.get("bar_start"), "action": action,
                               "side": stance, "reason": why, "ltp": ltp, "lots": lots, **ctx})
        rep.update({"action": action, "reason": why, "relation": rel, "bar": str(sig.get("bar_start"))[11:16]})

    def _entry(self, sym: str, sig: dict[str, Any], side: str, conf: float, tstop: Any, atr: float, ltp: float,
               now: datetime, lag: float | None, rel: str, ctx: dict[str, Any]) -> tuple[str, str, int, dict[str, Any]]:
        if not self.ready:
            return "SKIP", "AI_SHADOW_ENABLED is off", 0, {}
        if conf < self.min_conf:
            return "SKIP", f"confidence {conf:.2f} < {self.min_conf:g}", 0, {}
        if tstop is None:
            return "SKIP", f"no usable trade_stop ({sig.get('trade_stop_error') or 'missing'})", 0, {}
        if lag is not None and lag > self.max_age_s:
            return "SKIP", f"answer read {lag:.0f}s after the bar close (max {self.max_age_s:g}s)", 0, {}
        cfg = self.o.cfg
        t = now.astimezone(IST_TZ)
        if not (_hm(cfg.first_entry) <= t.hour * 60 + t.minute <= _hm(cfg.last_entry)):
            return "SKIP", f"outside the entry window {cfg.first_entry}-{cfg.last_entry} IST", 0, {}
        if t.hour * 60 + t.minute > _hm(self.last_entry):
            return "SKIP", f"after the Gemini book's last entry {self.last_entry} IST", 0, {}
        if atr <= 0:
            return "SKIP", "ATR unavailable", 0, {}
        rule = self._rules(sym, sig, side, atr)
        if rule:
            return "SKIP", rule, 0, {}
        sg = 1.0 if side == "LONG" else -1.0
        dist = sg * (ltp - float(tstop))
        if dist <= 0:
            return "SKIP", f"live price {ltp:.1f} is already beyond Gemini's stop {float(tstop):.1f}", 0, {}
        k = dist / atr
        if k < self.stop_min_atr or k > self.stop_max_atr:
            return "SKIP", (f"stop {float(tstop):.1f} is {k:.2f} ATR from {ltp:.1f} (allowed {self.stop_min_atr:g}-"
                            f"{self.stop_max_atr:g})"), 0, {}
        rc = self.rc
        summary = rc.get_portfolio_summary()
        baseline = float(summary.get("baseline_capital_inr", self.capital))
        block = risk_limits.entry_block(closed_trades=rc.list_closed_trades(limit=200), open_positions=0,
                                        unrealized_inr=0.0, baseline_capital_inr=baseline, now=now)
        if block:
            return "BLOCK", f"Gemini book: {block}", 0, {}
        equity = float(summary.get("current_equity_inr", baseline))
        sz = sizing_mod.size(symbol=sym, capital=equity, max_risk_fraction=risk_limits.MAX_RISK_FRACTION,
                             atr_points=atr, stop_atr=k, price=ltp)
        lots = min(sz.lots, self.max_lots)
        extra = {"stop_atr": round(k, 2), "atr_lots": sz.lots, "sizing_reason": sz.reason}
        if lots < 1:
            return "SKIP", f"no lot fits: {sz.reason}", 0, extra
        # paper_trader moves the entry by the slippage; widen stop_points by the same so the stop sits at Gemini's level
        p = paper_trader.open_position(
            redis_client=rc, journal=self.o.journal, symbol=sym, side=side, ltp=ltp,
            stop_points=dist + paper_trader.PAPER_SLIPPAGE_POINTS, lots=lots, atr=atr, bar_ts=str(sig.get("bar_start")),
            reason=(f"Gemini {side} ({conf:.2f}), {rel}: " + "; ".join(sig.get("reasons") or [])[:200]
                    + f" | stop {float(tstop):.1f} ({k:.2f} ATR), {lots} lot(s)"),
            context={**ctx, **extra}, strategy_tag=f"{TAG}|{rel}|{side}")
        return "ENTER", f"{side} {lots} lot(s), stop {float(tstop):.1f} ({k:.2f} ATR), {rel}", lots, {**extra, "trade_id": p.trade_id}

    def _rules(self, sym: str, sig: dict[str, Any], side: str, atr: float) -> str:
        """The 17 Nov rules. Returns why the entry is refused, or "" to allow it. Missing facts refuse (fail closed)."""
        if self.require_daily:
            daily = str(sig.get("daily") or "NONE")
            if {"UP": "LONG", "DOWN": "SHORT"}.get(daily) != side:
                return f"daily trend {daily}: {side} not allowed (GEM_REQUIRE_DAILY)"
        hist = self._stances.get(sym, [])
        if len(hist) < self.confirm_bars or any(s != side for s in hist[-self.confirm_bars:]):
            return f"{side} not confirmed on {self.confirm_bars} bars in a row (last stances {hist})"
        if self.no_chase_pct > 0:
            b = sig.get("bar") or {}
            try:
                h, l, c = float(b["h"]), float(b["l"]), float(b["c"])
            except (KeyError, TypeError, ValueError):
                return "closed bar unavailable for the no-chase check"
            rng = h - l
            if rng >= self.chase_range_atr * atr and rng > 0:
                pos_in_bar = (c - l) / rng
                if (side == "LONG" and pos_in_bar >= 1 - self.no_chase_pct) or (side == "SHORT" and pos_in_bar <= self.no_chase_pct):
                    return (f"chasing: bar {l:.0f}-{h:.0f} ({rng / atr:.1f} ATR) closed at {c:.0f}, "
                            f"{'top' if side == 'LONG' else 'bottom'} {self.no_chase_pct:.0%} (GEM_NO_CHASE_PCT)")
        return ""

    # ------------------------------------------------------------------ dashboard
    def status(self, cmv_closed: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False, "note": "GEM_ENGINE_ENABLED is off"}
        rc = self.rc
        summary = rc.get_portfolio_summary()
        closed = sorted(rc.list_closed_trades(limit=2000), key=lambda t: str(t.get("closed_at") or ""))
        today = self.o._clock().astimezone(IST_TZ).date()

        def is_today(t: dict[str, Any]) -> bool:
            ts = parse_timestamp(t.get("closed_at"))
            return ts is not None and ts.astimezone(IST_TZ).date() == today

        by_rel = {r: book_stats([t for t in closed if relation_of(t.get("setup")) == r]) for r in RELATIONS}
        out: dict[str, Any] = {
            "enabled": True, "ready": self.ready, "capital_inr": summary.get("baseline_capital_inr"),
            "equity_inr": summary.get("current_equity_inr"), "open_pnl_inr": summary.get("unrealized_pnl_inr"),
            "all": book_stats(closed), "today": book_stats([t for t in closed if is_today(t)]), "by_relation": by_rel,
            "open": [self.position_facts(s) for s in self.report if self.position_facts(s)],
            "settings": {"max_lots": self.max_lots, "min_confidence": self.min_conf,
                         "stop_atr": [self.stop_min_atr, self.stop_max_atr], "max_signal_age_s": self.max_age_s,
                         "require_daily": self.require_daily, "confirm_bars": self.confirm_bars,
                         "no_chase_pct": self.no_chase_pct, "chase_range_atr": self.chase_range_atr,
                         "last_entry": self.last_entry},
            "last": {s: {k: r.get(k) for k in ("bar", "action", "reason", "relation")} for s, r in self.report.items()},
        }
        if closed and cmv_closed is not None:  # CMV over the same period, for a fair side-by-side
            since = str(closed[0].get("opened_at") or "")
            same = sorted((t for t in cmv_closed if str(t.get("setup") or "").startswith(paper_trader.STRATEGY_TAG)
                           and str(t.get("closed_at") or "") >= since), key=lambda t: str(t.get("closed_at") or ""))
            out["cmv_same_period"] = book_stats(same)
        n = len(closed)
        out["verdict"] = (f"TOO EARLY: {n} of {self.min_trades} trades" if n < self.min_trades
                          else "enough trades to compare: check CMV_MISSED net after costs and the drawdown")
        return out
