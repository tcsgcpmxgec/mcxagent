"""How the candle is made (owner, 24 Nov 2026): buyers, sellers and the order book, from Kite FULL-mode ticks. VIEW ONLY.

Off unless ORDER_FLOW=true. Nothing here opens, blocks, moves or closes a trade. It never raises into the tick thread.

What Kite really gives: snapshots (not every trade), 5 book levels each side, total traded volume and open interest. Who was the
aggressor is therefore INFERRED: traded at or above the previous ask = buyers, at or below the previous bid = sellers, in
between = the last move's side. Each snapshot's new volume is credited to that side at the last price.

Per forming candle (default 15m): buy / sell volume, delta, where it traded (at the high / at the low), effort against result
(absorption), book imbalance and whether it is being pulled or refilled, open interest change (new money or covering), order of
events (high or low first) and a plain-words read with what is expected and what would prove it wrong."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
import logging
import os
import threading
from typing import Any

from core.freshness import IST_TZ

logger = logging.getLogger("mcxagent.order_flow")
SIGNAL_EVENTS = ("RULEBOOK_DECISION", "CTB_DECISION", "CMV_DECISION", "VER_DECISION", "PAPER_OPENED")
STALE_S = 30.0               # no tick for this long: the flow has no opinion
MAX_GAP_S = 60.0            # volume that appears after a longer silence (reconnect) is not credited to a side
CALL_FIRST_MIN = 9 * 60 + 15   # 09:15 IST: skip opening 15m auction noise
CALL_LAST_MIN = 22 * 60 + 45   # 22:45 IST: no new calls into the close
CALL_FLATTEN_MIN = 23 * 60 + 15  # 23:15 IST: flatten any open shadow call
CALL_STOP_BUF = 3.0            # buffer beyond 15m invalidation extreme
CALL_MIN_RISK = 10.0           # minimum stop distance (pts)
CALL_MAX_RISK = 45.0           # skip wide bars where stop is too far
CALL_MIN_T1 = 15.0             # minimum T1 distance (pts); half off + stop to BE
CALL_MIN_T2 = 30.0             # minimum T2 distance (pts); full exit
CRUDEOILM_PT_INR = 10.0        # Rs 10 per point per 1 CRUDEOILM lot


def enabled() -> bool:
    return os.getenv("ORDER_FLOW", "false").strip().lower() in ("1", "true", "yes", "on")


def bar_start(t: datetime, minutes: int) -> datetime:
    t = t.astimezone(IST_TZ)
    m = (t.hour * 60 + t.minute) // minutes * minutes
    return t.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)


@dataclass
class Candle:
    start: datetime
    o: float
    h: float
    l: float
    c: float
    buy: float = 0.0
    sell: float = 0.0
    unknown: float = 0.0
    first: str = ""                                   # which extreme was made first
    t_high: datetime | None = None
    t_low: datetime | None = None
    max_delta: float = 0.0
    min_delta: float = 0.0
    oi0: float | None = None
    oi1: float | None = None
    imb_sum: float = 0.0
    imb_n: int = 0
    imb_last: float = 0.0
    spread_sum: float = 0.0
    at: dict[float, list[float]] = field(default_factory=lambda: defaultdict(lambda: [0.0, 0.0]))
    ticks: int = 0

    @property
    def delta(self) -> float:
        return self.buy - self.sell


class FlowCallTracker:
    """Shadow / display-only BUY & SELL trade calls from live 15m + 1m order flow agreement.

    Never places real orders or touches any engine book. Tracks Entry, Stop, T1 (half off + stop to BE),
    T2 (full exit), opposite full-flow flip, and 23:15 EOD flatten, journaling every lifecycle event.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.active: dict[str, Any] | None = None
        self.today: list[dict[str, Any]] = []
        self._day: Any = None
        self._seq: int = 0
        self._last_entry_bar: str = ""
        self.status_note: str = "waiting for live FULL-mode ticks"

    def _close_active(self, status: str, exit_px: float, ist: datetime, journal: Any) -> dict[str, Any]:
        c = dict(self.active or {})
        sgn = 1 if c["side"] == "BUY" else -1
        rem_pts = sgn * (exit_px - c["entry"])
        blended = (0.5 * c["t1_pts"] + 0.5 * rem_pts) if c.get("t1_hit") else rem_pts
        c["status"] = status
        c["exit_price"] = round(exit_px, 1)
        c["closed_at"] = ist.isoformat()
        c["closed_t"] = int(ist.timestamp())
        c["realized_pts"] = round(blended, 1)
        c["realized_inr"] = round(blended * CRUDEOILM_PT_INR, 0)
        c["live_pts"] = c["realized_pts"]
        c["live_inr"] = c["realized_inr"]
        self.today.append(c)
        self.active = None
        self.status_note = f"last call {c['side']} {status.lower().replace('_', ' ')} ({c['realized_pts']:+.1f} pts)"
        journal.record({"event": "FLOW_CALL_CLOSED", **c})
        return c

    def step(self, flow: "FlowSet", journal: Any, now: datetime) -> bool:
        """Evaluate live order flow to manage an active call or open a new BUY/SELL call. Returns True if journaled."""
        ist = now.astimezone(IST_TZ)
        day = ist.date()
        mins = ist.hour * 60 + ist.minute
        with self._lock:
            if self._day != day:
                if self.active is not None:
                    self._close_active("SESSION_ROLL", float(self.active["last_price"]), ist, journal)
                self.today = []
                self._day = day
                self._last_entry_bar = ""
            tok = flow.token
            if tok is None:
                self.status_note = "waiting for active contract"
                return False
            f15 = flow.by[15]
            with f15._lock:
                p = f15._prev.get(tok)
                last_t = p["t"] if p else None
            r15 = f15.read(tok, closed=False)
            stale = last_t is None or (ist - last_t).total_seconds() > STALE_S
            px = float(r15["c"]) if r15 and r15.get("c") is not None else None
            if stale or px is None:
                if self.active is not None and mins >= CALL_FLATTEN_MIN:
                    self._close_active("EOD_CLOSE", px or float(self.active["last_price"]), ist, journal)
                    return True
                self.status_note = "feed silent — waiting for fresh FULL ticks"
                return False

            l15, l1 = flow.leans(tok, ist)
            bar_key = str(r15["start"])
            sym, _ = flow.contracts.get(tok, (None, None))

            # 1. Manage active call
            if self.active is not None:
                c = self.active
                sgn = 1 if c["side"] == "BUY" else -1
                pts_now = round(sgn * (px - c["entry"]), 1)
                c["last_price"] = px
                c["live_pts"] = round(0.5 * c["t1_pts"] + 0.5 * pts_now, 1) if c["t1_hit"] else pts_now
                c["live_inr"] = round(c["live_pts"] * CRUDEOILM_PT_INR, 0)
                c["mfe_pts"] = max(c["mfe_pts"], pts_now)
                c["mae_pts"] = min(c["mae_pts"], pts_now)
                changed = False
                if sgn * (px - c["stop"]) <= 0:
                    st = "BREAKEVEN" if c["t1_hit"] else "STOPPED"
                    self._close_active(st, float(c["stop"]), ist, journal)
                    return True
                if not c["t1_hit"] and sgn * (px - c["t1"]) >= 0:
                    c["t1_hit"] = True
                    c["t1_hit_at"] = ist.isoformat()
                    c["stop"] = c["entry"]
                    c["status"] = "T1_HIT"
                    self.status_note = f"{c['side']} T1 hit @ {c['t1']:.0f} — half booked, stop at breakeven {c['entry']:.0f}"
                    journal.record({"event": "FLOW_CALL_UPDATE", "update": "T1_HIT", **c})
                    changed = True
                if sgn * (px - c["t2"]) >= 0:
                    self._close_active("T2_HIT", float(c["t2"]), ist, journal)
                    return True
                if mins >= CALL_FLATTEN_MIN:
                    self._close_active("EOD_CLOSE", px, ist, journal)
                    return True
                if bar_key != c["bar_start"] and l15 == -sgn and l1 == -sgn:
                    self._close_active("FLOW_FLIP", px, ist, journal)
                    return True
                return changed

            # 2. Look for a new BUY / SELL call (15m + 1m must both agree)
            if mins < CALL_FIRST_MIN:
                self.status_note = "waiting until 09:15 IST (opening volatility)"
                return False
            if mins > CALL_LAST_MIN:
                self.status_note = "past 22:45 IST — no new calls today"
                return False
            if self._last_entry_bar == bar_key:
                self.status_note = "already called this 15m candle — waiting for next candle"
                return False
            if l15 == 0:
                self.status_note = f"15m neutral ({r15.get('read', 'waiting')}) — no call"
                return False
            if l1 != l15:
                who = "BUYERS" if l15 > 0 else "SELLERS"
                self.status_note = f"15m leans {who} ({l15:+d}) — waiting for 1m to confirm"
                return False

            side = "BUY" if l15 > 0 else "SELL"
            sgn = l15
            wrong = r15.get("wrong_if") if r15.get("lean") == l15 else None
            if wrong is None:
                cl15 = f15.read(tok, closed=True)
                if cl15 and cl15.get("lean") == l15:
                    wrong = cl15.get("wrong_if")
            if wrong is None:
                wrong = r15["l"] if sgn > 0 else r15["h"]
            raw_stop = round(float(wrong) - sgn * CALL_STOP_BUF, 1)
            risk = round(sgn * (px - raw_stop), 1)
            if risk > CALL_MAX_RISK:
                self.status_note = f"{side} confirmed, skipped: stop too far ({risk:.0f} pts > {CALL_MAX_RISK:.0f} max)"
                return False
            if risk < CALL_MIN_RISK:
                risk = CALL_MIN_RISK
                stop = round(px - sgn * risk, 1)
            else:
                stop = raw_stop

            t1_pts = round(max(risk, CALL_MIN_T1), 1)
            t2_pts = round(max(2.0 * risk, CALL_MIN_T2), 1)
            t1 = round(px + sgn * t1_pts, 1)
            t2 = round(px + sgn * t2_pts, 1)
            self._seq += 1
            call: dict[str, Any] = {
                "id": f"of_{ist.strftime('%H%M%S')}_{self._seq}",
                "side": side,
                "status": "ACTIVE",
                "opened_at": ist.isoformat(),
                "opened_t": int(ist.timestamp()),
                "bar_start": bar_key,
                "bar_t": int(datetime.fromisoformat(bar_key).timestamp()),
                "token": tok,
                "tradingsymbol": sym,
                "entry": round(px, 1),
                "stop": stop,
                "initial_stop": stop,
                "t1": t1,
                "t2": t2,
                "risk_pts": round(risk, 1),
                "t1_pts": t1_pts,
                "t2_pts": t2_pts,
                "t1_hit": False,
                "last_price": round(px, 1),
                "live_pts": 0.0,
                "live_inr": 0.0,
                "mfe_pts": 0.0,
                "mae_pts": 0.0,
                "reason": r15.get("read") or "",
                "delta": r15.get("delta"),
                "delta_ratio": r15.get("delta_ratio"),
                "book_now": r15.get("book_now"),
                "oi_change": r15.get("oi_change"),
                "poc": r15.get("poc"),
            }
            self.active = call
            self._last_entry_bar = bar_key
            self.status_note = f"{side} call active @ {px:.0f} (SL {stop:.0f}, T1 {t1:.0f}, T2 {t2:.0f})"
            journal.record({"event": "FLOW_CALL_OPENED", **call})
            return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            closed = list(reversed(self.today))
            active = dict(self.active) if self.active else None
            wins = sum(1 for x in closed if x["realized_pts"] > 0)
            losses = sum(1 for x in closed if x["realized_pts"] < 0)
            be = sum(1 for x in closed if x["realized_pts"] == 0)
            net_pts = round(sum(x["realized_pts"] for x in closed), 1)
            net_inr = round(sum(x["realized_inr"] for x in closed), 0)
            return {
                "active": active,
                "today": closed,
                "status_note": self.status_note,
                "stats": {"total": len(closed), "wins": wins, "losses": losses, "be": be,
                          "net_pts": net_pts, "net_inr": net_inr},
            }


class FlowSet:
    """The same ticks read as 1-minute and 15-minute candles: how the big candle is built, minute by minute."""

    def __init__(self) -> None:
        self.by = {1: OrderFlow(1), 15: OrderFlow(15)}
        self.token: int | None = None                 # the traded contract (M1)
        self.contracts: dict[int, tuple[str, str]] = {}  # instrument_token -> (tradingsymbol, leg: "M1"/"M2")
        self.clock = lambda: datetime.now(IST_TZ)
        self._journal: Any = None
        self._said: Any = None
        self._said_at: datetime | None = None
        self._log_lock = threading.Lock()
        self._signals: deque[dict[str, Any]] = deque(maxlen=30)
        self._calls: deque[dict[str, Any]] = deque(maxlen=30)
        self.tracker = FlowCallTracker()

    def set_contracts(
        self, m1_token: int, m1_symbol: str, m2_token: int | None = None, m2_symbol: str | None = None
    ) -> None:
        self.token = int(m1_token)
        self.contracts[int(m1_token)] = (m1_symbol, "M1")
        if m2_token is not None and m2_symbol:
            self.contracts[int(m2_token)] = (m2_symbol, "M2")

    def on_ticks(self, ticks: list[dict[str, Any]], now: datetime) -> None:
        for f in self.by.values():
            f.on_ticks(ticks, now)

    # -------------------------------------------------------------- stage 2: what the flow said when an engine spoke
    def attach(self, journal: Any) -> None:
        self._journal = journal
        journal.add_listener(self._on_entry)

    def now_read(self, tok: int) -> dict[str, Any]:
        """The candle still forming (15m and 1m) and the last closed 1m: no waiting for the close."""
        keep = ("read", "lean", "expect", "wrong_if", "delta", "delta_ratio", "book_now", "oi_change", "known_share", "ticks", "c")
        out = {}
        for name, m, closed in (("m15_forming", 15, False), ("m15_closed", 15, True), ("m1_forming", 1, False), ("m1_closed", 1, True)):
            r = self.by[m].read(tok, closed=closed)
            out[name] = {k: r[k] for k in keep if k in r} if r else None
        return out

    def leans(self, tok: int, now: datetime | None = None) -> tuple[int, int]:
        """(15m, 1m) lean now: the forming 15m candle once it is 3 minutes old, else the one that just closed; last closed 1m."""
        f = self.by[15]
        with f._lock:
            c, p = f.cur.get(tok), f._prev.get(tok)
            young = c is None or p is None or (p["t"] - c.start).total_seconds() < 180
        if p is None or ((now or self.clock()) - p["t"]).total_seconds() > STALE_S:
            return 0, 0                                # the feed is silent: no opinion, the engine decides
        a = f.read(tok, closed=young)
        b = self.by[1].read(tok, closed=True)
        now = p["t"]
        if b and (now - datetime.fromisoformat(b["start"])).total_seconds() > 180:
            b = None                                   # an old minute is not "now"
        if a and (now - datetime.fromisoformat(a["start"])).total_seconds() > 2400:
            a = None
        return (a or {}).get("lean", 0), (b or {}).get("lean", 0)

    def _on_entry(self, e: dict[str, Any]) -> None:
        if e.get("event") not in SIGNAL_EVENTS or self.token is None:
            return
        side = e.get("side")
        if side not in ("LONG", "SHORT") or e.get("action") in ("NONE", "HOLD"):
            return
        rd = self.now_read(self.token)
        lean = [x for x in self.leans(self.token) if x]
        sg = 1 if side == "LONG" else -1
        verdict = ("UNCLEAR" if not lean or len(set(lean)) > 1 else "SUPPORTS" if lean[0] == sg else "WARNS")
        sym, _ = self.contracts.get(self.token, (None, None))
        entry: dict[str, Any] = {
            "event": "FLOW_AT_SIGNAL", "engine": e.get("engine") or e.get("book") or e["event"].split("_")[0],
            "source": e["event"], "action": e.get("action"), "side": side, "reason": str(e.get("reason", ""))[:160],
            "verdict": verdict, "token": self.token, "flow": rd,
        }
        if sym is not None:
            entry["tradingsymbol"] = sym
        with self._log_lock:
            self._signals.append({"ts": self.clock().isoformat(), **{k: entry[k] for k in ("engine", "source", "action", "side", "verdict", "tradingsymbol") if k in entry},
                                  "m15_read": ((rd.get("m15_forming") or {}).get("read") or "")})
        self._journal.record(entry)

    def speak(self, journal: Any, now: datetime) -> bool:
        """Journal the moment the FORMING 15m candle's lean changes (at most once a minute)."""
        if self.token is None:
            return False
        r = self.by[15].read(self.token)
        if not r or (self._said_at and (now - self._said_at).total_seconds() < 60):
            return False
        key = (r["start"], r["lean"])
        if r["lean"] and key != self._said:
            self._said, self._said_at = key, now
            sym, leg = self.contracts.get(self.token, (None, None))
            entry: dict[str, Any] = {"event": "FLOW_NOW", "token": self.token}
            if sym is not None:
                entry["tradingsymbol"] = sym
            if leg is not None:
                entry["leg"] = leg
            full = {**entry, **{k: r.get(k) for k in ("start", "c", "read", "lean", "expect", "wrong_if", "delta",
                                                      "delta_ratio", "book_now", "oi_change", "known_share")}}
            with self._log_lock:
                self._calls.append({"ts": now.isoformat(), **full})
            journal.record(full)
            return True
        return False

    def record(self, journal: Any) -> int:
        n = 0
        for m, f in self.by.items():
            for tok, r in f.drain():
                sym, leg = self.contracts.get(tok, (None, None))
                entry: dict[str, Any] = {"event": "ORDER_FLOW", "minutes": m, "token": tok}
                if sym is not None:
                    entry["tradingsymbol"] = sym
                if leg is not None:
                    entry["leg"] = leg
                journal.record({**entry, **r})
                n += 1
        return n

    def step_calls(self, journal: Any, now: datetime) -> bool:
        """Update shadow BUY/SELL order flow trade calls from live FULL ticks."""
        return self.tracker.step(self, journal, now)

    def snapshot(self, tok: int | None = None, *, limit_1m: int = 45, limit_15m: int = 64) -> dict[str, Any]:
        """In-memory view-only snapshot for the live dashboard & chart (no Kite or GCS calls)."""
        tok = self.token if tok is None else int(tok)
        with self._log_lock:
            sigs = list(reversed(self._signals))[:15]
            calls = list(reversed(self._calls))[:15]
        tcalls = self.tracker.snapshot()
        if tok is None:
            return {"enabled": True, "ready": False, "reason": "waiting for active contract",
                    "recent_signals": sigs, "recent_calls": calls, "trade_calls": tcalls,
                    "series_15m": [], "series_1m": [],
                    "errors": sum(f.errors for f in self.by.values())}
        now = self.clock()
        f15 = self.by[15]
        with f15._lock:
            p = f15._prev.get(tok)
            last_t = p["t"] if p else None
        stale_s = (now - last_t).total_seconds() if last_t is not None else None
        stale = stale_s is None or stale_s > STALE_S
        l15, l1 = self.leans(tok, now)
        s15 = f15.series(tok, limit=limit_15m)
        s1 = self.by[1].series(tok, limit=limit_1m)
        sym, leg = self.contracts.get(tok, (None, None))
        return {
            "enabled": True,
            "ready": bool(s15 or s1),
            "reason": "" if (s15 or s1) else "waiting for FULL-mode ticks",
            "token": tok,
            "tradingsymbol": sym,
            "leg": leg,
            "stale": stale,
            "stale_s": round(stale_s, 1) if stale_s is not None else None,
            "leans": {"m15": l15, "m1": l1},
            "m15_forming": f15.read(tok, closed=False),
            "m15_closed": f15.read(tok, closed=True),
            "m1_forming": self.by[1].read(tok, closed=False),
            "m1_closed": self.by[1].read(tok, closed=True),
            "series_15m": s15,
            "series_1m": s1,
            "recent_signals": sigs,
            "recent_calls": calls,
            "trade_calls": tcalls,
            "errors": sum(f.errors for f in self.by.values()),
        }


class OrderFlow:
    def __init__(self, minutes: int = 15) -> None:
        self.minutes = minutes
        self._lock = threading.Lock()
        self._prev: dict[int, dict[str, Any]] = {}
        self.cur: dict[int, Candle] = {}
        self.done: dict[int, list[Candle]] = defaultdict(list)
        self._sent: dict[int, datetime] = {}
        self.errors = 0

    # -------------------------------------------------------------- feed
    def on_ticks(self, ticks: list[dict[str, Any]], now: datetime) -> None:
        """Called from the ticker thread. Must never raise."""
        for t in ticks:
            try:
                with self._lock:
                    self._one(t, now)
            except Exception as exc:  # noqa: BLE001 - a bad tick must never hurt the price feed
                self.errors += 1
                if self.errors in (1, 100, 10000):
                    logger.warning("order flow tick skipped: %s", exc)

    def _one(self, t: dict[str, Any], now: datetime) -> None:
        tok, px = int(t["instrument_token"]), float(t.get("last_price") or 0.0)
        if px <= 0:
            return
        d = t.get("depth") or {}
        b = [x for x in (d.get("buy") or []) if x.get("price")]
        s = [x for x in (d.get("sell") or []) if x.get("price")]
        bid, ask = (float(b[0]["price"]) if b else None), (float(s[0]["price"]) if s else None)
        bq, sq = sum(float(x["quantity"]) for x in b), sum(float(x["quantity"]) for x in s)
        vol = t.get("volume_traded")
        p = self._prev.get(tok)
        st = bar_start(now, self.minutes)
        c = self.cur.get(tok)
        if c is None or c.start != st:
            if c is not None:
                self.done[tok] = (self.done[tok] + [c])[-200:]
            c = self.cur[tok] = Candle(st, px, px, px, px, t_high=now, t_low=now)
        dv = 0.0
        if p and vol is not None and p["vol"] is not None:
            dv = float(vol) - p["vol"]
            if dv < 0 or p["day"] != now.astimezone(IST_TZ).date():   # new session: the counter restarted
                dv = 0.0
        side = 0
        if p and dv > 0 and (now - p["t"]).total_seconds() <= MAX_GAP_S:
            if p["ask"] is not None and px >= p["ask"]:
                side = 1
            elif p["bid"] is not None and px <= p["bid"]:
                side = -1
            elif px != p["px"]:
                side = 1 if px > p["px"] else -1
            else:
                side = p["side"]
        if side > 0:
            c.buy += dv
            c.at[px][0] += dv
        elif side < 0:
            c.sell += dv
            c.at[px][1] += dv
        else:
            c.unknown += dv
        if px > c.h:
            c.h, c.t_high = px, now
        if px < c.l:
            c.l, c.t_low = px, now
        c.c = px
        c.ticks += 1
        c.max_delta, c.min_delta = max(c.max_delta, c.delta), min(c.min_delta, c.delta)
        if bq + sq > 0:
            c.imb_last = (bq - sq) / (bq + sq)
            c.imb_sum += c.imb_last
            c.imb_n += 1
        if bid is not None and ask is not None:
            c.spread_sum += ask - bid
        oi = t.get("oi")
        if oi:
            c.oi0 = float(oi) if c.oi0 is None else c.oi0
            c.oi1 = float(oi)
        self._prev[tok] = {"px": px, "bid": bid, "ask": ask, "vol": float(vol) if vol is not None else None, "t": now,
                           "side": side or (p["side"] if p else 0), "day": now.astimezone(IST_TZ).date()}

    # -------------------------------------------------------------- record
    def drain(self) -> list[tuple[int, dict[str, Any]]]:
        """Closed candles not handed out yet, described against the ones before them (for the journal)."""
        out = []
        with self._lock:
            for tok, hist in self.done.items():
                last = self._sent.get(tok)
                for i, c in enumerate(hist):
                    if last is None or c.start > last:
                        out.append((tok, describe(c, hist[max(0, i - 20):i])))
                        self._sent[tok] = c.start
        return out

    # -------------------------------------------------------------- read
    def read(self, tok: int, *, closed: bool = False) -> dict[str, Any] | None:
        with self._lock:
            hist = list(self.done.get(tok, []))
            c = (hist[-1] if hist else None) if closed else self.cur.get(tok)
            if c is None:
                return None
            prior = [x for x in hist if x is not c][-20:]
            return describe(c, prior)

    def series(self, tok: int, *, limit: int = 64) -> list[dict[str, Any]]:
        """Closed candles plus the forming candle with session-day CVD, for the live delta sub-chart."""
        with self._lock:
            hist = list(self.done.get(tok, []))
            cur = self.cur.get(tok)
            items: list[tuple[Candle, list[Candle], bool]] = []
            start_idx = max(0, len(hist) - limit)
            for i in range(start_idx, len(hist)):
                items.append((hist[i], hist[max(0, i - 20):i], False))
            if cur is not None:
                items.append((cur, hist[-20:], True))
            out: list[dict[str, Any]] = []
            cvd = 0.0
            day = None
            for c, prior, forming in items:
                d_cur = c.start.astimezone(IST_TZ).date()
                if day != d_cur:
                    cvd = 0.0
                    day = d_cur
                cvd += c.delta
                r = describe(c, prior)
                out.append({**r, "t": int(c.start.timestamp()), "cvd": round(cvd, 2), "forming": forming})
            return out


def describe(c: Candle, prior: list[Candle]) -> dict[str, Any]:
    vol = c.buy + c.sell
    rng = c.h - c.l
    ratio = c.delta / vol if vol > 0 else 0.0
    third = rng / 3 if rng > 0 else 0.0
    hi_b = sum(v[0] for p, v in c.at.items() if p >= c.h - third)
    hi_s = sum(v[1] for p, v in c.at.items() if p >= c.h - third)
    lo_b = sum(v[0] for p, v in c.at.items() if p <= c.l + third)
    lo_s = sum(v[1] for p, v in c.at.items() if p <= c.l + third)
    body = c.c - c.o
    avg_v = sum(x.buy + x.sell for x in prior) / len(prior) if prior else 0.0
    avg_r = sum(x.h - x.l for x in prior) / len(prior) if prior else 0.0
    oi = (c.oi1 - c.oi0) if c.oi0 is not None and c.oi1 is not None else None
    out: dict[str, Any] = {
        "start": c.start.isoformat(), "o": c.o, "h": c.h, "l": c.l, "c": c.c, "buy": c.buy, "sell": c.sell, "unknown": c.unknown,
        "delta": c.delta, "delta_ratio": round(ratio, 3), "max_delta": c.max_delta, "min_delta": c.min_delta,
        "made_first": "HIGH" if c.t_high and c.t_low and c.t_high < c.t_low else "LOW" if c.t_high != c.t_low else "NONE",
        "book_imbalance": round(c.imb_sum / c.imb_n, 3) if c.imb_n else None, "book_now": round(c.imb_last, 3) if c.imb_n else None,
        "oi_change": oi, "ticks": c.ticks, "poc": max(c.at, key=lambda p: sum(c.at[p])) if c.at else None,
        "vol_vs_avg": round(vol / avg_v, 2) if avg_v > 0 else None, "range_vs_avg": round(rng / avg_r, 2) if avg_r > 0 else None}
    who, why, lean = "nobody clearly", [], 0
    if c.ticks < 20 or vol <= 0:
        out.update(read="too little traded to read", lean=0, expect="wait", wrong_if=None)
        return out
    known = vol / (vol + c.unknown)
    # who pushed, and did price obey? pushing hard without result = the other side is absorbing
    if ratio >= 0.15:
        if body > 0.3 * rng:
            who, lean = "buyers pushed and price obeyed", 1
        elif body <= 0 or c.c < c.l + 0.5 * rng:
            who, lean = "buyers pushed but price did not obey: sellers are absorbing", -1
        else:
            who = "buyers pushed, weak result"
    elif ratio <= -0.15:
        if body < -0.3 * rng:
            who, lean = "sellers pushed and price obeyed", -1
        elif body >= 0 or c.c > c.l + 0.5 * rng:
            who, lean = "sellers pushed but price did not obey: buyers are absorbing", 1
        else:
            who = "sellers pushed, weak result"
    if hi_b > 1.5 * max(hi_s, 1e-9) and c.c < c.h - 0.5 * rng:
        why.append("buyers trapped at the top")
    if lo_s > 1.5 * max(lo_b, 1e-9) and c.c > c.l + 0.5 * rng:
        why.append("sellers trapped at the bottom")
    if oi is not None and oi != 0 and body != 0:
        why.append(("new buying" if body > 0 else "new selling") if oi > 0 else ("short covering" if body > 0 else "long unwinding"))
    if c.imb_n and abs(c.imb_last) >= 0.3:
        why.append(f"book heavier on the {'buy' if c.imb_last > 0 else 'sell'} side (resting orders can be pulled)")
    out["known_share"] = round(known, 2)
    out["read"] = who + (": " + ", ".join(why) if why else "")
    out["lean"] = lean if known >= 0.6 else 0
    out["expect"] = {1: "higher while the low holds", -1: "lower while the high holds", 0: "no edge, wait"}[out["lean"]]
    out["wrong_if"] = c.l if out["lean"] > 0 else c.h if out["lean"] < 0 else None
    return out
