"""Rule books: the rejection rule and the session breakout (rulebooks.signals), each trading its OWN paper book next
to CMV (owner, 17 Nov 2026). CMV, VER and the Gemini book are unchanged; these books never touch their positions.

Books (Redis keys mcx:paper:<book>:*, capital RULEBOOKS_CAPITAL_INR each, default 40000):
  rej  rejection rule      1 lot, stop at the day extreme, no target, 23:15 flatten
  ses  session breakout    1 lot, stop at the day extreme, extended targets every 1x India range, candle exit after 3 ATR
  eia  EIA follow-through  1 lot, Wednesdays: follow the first half-hour after the EIA release, stop at that half-hour's
                           opposite extreme, no target, 23:15 flatten (NOT backtested on MCX; from published crude research)
Every engine cycle (~5 s) with the M1 live price the CMV loop already has:
  * open position -> stop on the live price, 23:15 flatten, the book's daily loss limit
  * a 15-minute bar has closed -> Kite 15minute candles for M1 -> manage (extended targets, candle exit) -> entry signal
    -> paper trade at the live price (the book's slippage and costs, core.paper_trader) -> journal RULEBOOK_DECISION
One position per book, one entry per side per day per book. The kill switch blocks new entries. Errors here never stop
CMV (the caller catches them).
Settings (env): RULEBOOKS_ENABLED false | RULEBOOKS_CAPITAL_INR 40000 | RULEBOOKS_LOTS 1 | RULEBOOKS_BOOKS rej,ses,str,eia |
RULEBOOKS_REENTRY false (true = a book may re-enter a side it already traded today; replay: rej +10,555 -> -8,528)
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import os
import threading
from typing import Any, Final

from cmv.bars import Bar, closed, from_rows
from core import market_state
from core import body_swing, book_exit, d5, paper_trader, risk_limits
from core.freshness import IST_TZ, parse_timestamp
from rulebooks import signals as sg_mod

logger = logging.getLogger("mcxagent.rulebooks")

CAPITAL_ENV: Final[str] = "RULEBOOKS_CAPITAL_INR"
TF: Final[int] = 15
SETTLE_S: Final[float] = 5.0
GIVE_UP_S: Final[float] = 120.0
CANDLE_DAYS: Final[int] = 5
NAMES: Final[dict[str, str]] = {"rej": "Rejection", "ses": "Session breakout", "str": "Structure break",
                                "eia": "EIA follow-through"}


def _on(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def bar_floor(t: datetime) -> datetime:
    ist = t.astimezone(IST_TZ)
    anchor = ist.replace(hour=9, minute=0, second=0, microsecond=0)
    return anchor + timedelta(minutes=TF * int((ist - anchor) // timedelta(minutes=TF)))


def _cmv_or_ver(book: str, tag: str) -> str | None:
    """Chart book name of a trade: the CMV ledger also holds VER's trades (tag 'ver|5m|SIDE|SESSION'); other tags are
    skipped. Trades from the rule books' own ledgers keep their book name."""
    if book != "CMV":
        return book
    if tag.startswith(paper_trader.STRATEGY_TAG):
        return "CMV"
    if tag.startswith("ver"):
        return "VER"
    return None


class RuleBooks:
    def __init__(self, owner: Any, *, enabled: bool | None = None) -> None:
        self.o = owner                      # the LiveEngineRunner: journal, redis_client, _candles, _clock
        self.enabled = _on("RULEBOOKS_ENABLED") if enabled is None else enabled
        self.capital = float(os.getenv(CAPITAL_ENV, "40000"))
        self.lots = max(1, int(os.getenv("RULEBOOKS_LOTS", "1")))
        self.str_lots = max(1, int(os.getenv("STR_LOTS", "3")))   # T1, T2, runner (1 lot each, like CMV)
        self.flatten_min = int(os.getenv("FLATTEN_AT_IST_MINUTES", str(23 * 60 + 15)))
        names = [s.strip() for s in os.getenv("RULEBOOKS_BOOKS", "rej,ses,str,eia").split(",") if s.strip() in NAMES]
        self.books: dict[str, Any] = {}
        self._last_bar: dict[str, datetime] = {}
        self._entry_bar: dict[str, datetime] = {}          # trade_id -> end of the signal bar (ledger opened_at after a restart)
        self._taken: set[tuple[str, str, Any, str]] = set()  # (book, symbol, date, side) entered this session
        self.report: dict[str, dict[str, Any]] = {}
        self._bars: dict[str, list[Bar]] = {}               # symbol -> the latest closed 15m candles (for the chart)
        self._bars5: dict[str, list[Bar]] = {}              # symbol -> today's closed 5m candles (str 5m add-on, chart)
        self._tf_lock, self._tf_cache = threading.Lock(), {}  # 5m / 1h chart candles (display only)
        self._pat_lock, self._pat_cache = threading.Lock(), {}  # chart patterns / CPR / plans, one per closed candle (display only)
        self._saved_days: tuple[float, list[str]] = (0.0, [])  # daily backups in the bucket (cached 10 minutes)
        if self.enabled:
            for b in names:
                rc = owner.redis_client.book_client(b, initial_capital_inr=self.capital, capital_env=CAPITAL_ENV)
                rc.initialize_paper_ledger(force_reset=False)
                self.books[b] = rc

    # ------------------------------------------------------------------ helpers
    def positions(self, book: str, sym: str) -> list[Any]:
        return self.books[book].list_open_positions(symbol=sym)

    def _sides_today(self, book: str, sym: str, today) -> set[str]:
        rc = self.books[book]
        out = {k[3] for k in self._taken if k[:3] == (book, sym, today)}
        for p in rc.list_open_positions(symbol=sym):
            ts = parse_timestamp(str(p.opened_at))
            if ts and ts.astimezone(IST_TZ).date() == today:
                out.add(p.side)
        for t in rc.list_closed_trades(limit=50):
            ts = parse_timestamp(t.get("opened_at"))
            if ts and ts.astimezone(IST_TZ).date() == today and t.get("symbol") in (sym, None):
                out.add(str(t.get("side")))
        return out

    def _close(self, book: str, p: Any, ltp: float, reason: str, detail: str, now: datetime) -> None:
        paper_trader.close_position(redis_client=self.books[book], journal=self.o.journal, pos=p, ltp=ltp,
                                    exit_reason=reason, detail=f"{NAMES[book]} book: {detail}")
        self.report.setdefault(book, {})["last_decision"] = {"action": "EXIT", "side": p.side, "reason": detail,
                                                             "time": now.astimezone(IST_TZ).strftime("%H:%M:%S")}

    def _decision(self, book: str, sym: str, bar: Bar, action: str, reason: str, **kw: Any) -> None:
        self.o.journal.record({"event": "RULEBOOK_DECISION", "book": book, "rule": NAMES[book], "symbol": sym,
                               "bar_start": bar.start.isoformat(), "action": action, "reason": reason, **kw})
        self.report.setdefault(book, {}).update({"bar": f"{bar.start:%H:%M}", "action": action, "reason": reason})

    # ------------------------------------------------------------------ every engine cycle
    def on_cycle(self, sym: str, pair: Any, ltp: float, now: datetime) -> dict[str, Any]:
        if not self.enabled or not self.books:
            return {}
        self._pair = pair
        for book in self.books:
            self.books[book].mark_to_market(sym, ltp)
            self._manage_price(book, sym, ltp, now)
        bar_end = bar_floor(now)
        ist_end = bar_end.astimezone(IST_TZ)
        if self._last_bar.get(sym) != bar_end and (now - bar_end).total_seconds() >= SETTLE_S \
                and ist_end.hour * 60 + ist_end.minute > 9 * 60:
            rows = self.o._candles(sym, pair.m1.instrument_token, "15minute", CANDLE_DAYS)
            bars = closed(from_rows(rows, TF), now)
            if not bars or bars[-1].end != bar_end:
                if (now - bar_end).total_seconds() >= GIVE_UP_S:
                    self._last_bar[sym] = bar_end
                    self.o.journal.record({"event": "RULEBOOK_DECISION", "symbol": sym, "bar_end": bar_end.isoformat(),
                                           "action": "NONE", "reason": "15m bar not available from Kite"})
                return self._rep(sym, ltp)
            self._last_bar[sym] = bar_end
            self._bars[sym] = bars
            market_state.for_owner(self.o).get(sym, pair, now)   # refresh the shared market read once per 15m bar
            atrs_all = sg_mod.atr_series(bars)
            today = bar_end.astimezone(IST_TZ).date()
            idx = [i for i, b in enumerate(bars) if b.start.astimezone(IST_TZ).date() == today]
            day = [bars[i] for i in idx]
            atrs = [atrs_all[i] for i in idx]
            _priority = {"ses": 0, "str": 1, "rej": 2, "eia": 3}
            for book in sorted(self.books, key=lambda b: _priority.get(b, 99)):
                try:
                    self._on_bar(book, sym, day, atrs, ltp, now)
                except Exception as exc:  # noqa: BLE001 - one book must never stop the other or CMV
                    logger.warning("rule book %s error: %s", book, exc)
                    self.report.setdefault(book, {})["error"] = f"{type(exc).__name__}: {exc}"[:200]
            try:
                self._after_bar(sym, bars, day, atrs, today)
            except Exception as exc:  # noqa: BLE001 - the feed lines must never stop trading
                logger.warning("rule book market lines failed: %s", exc)
        if "str" in self.books:
            try:
                self._cycle_5m(sym, pair, ltp, now)
            except Exception as exc:  # noqa: BLE001 - the 5m add-on must never stop the books
                logger.warning("structure 5m error: %s", exc)
                self.report.setdefault("str", {})["error"] = f"5m: {type(exc).__name__}: {exc}"[:200]
        return self._rep(sym, ltp)

    def _cycle_5m(self, sym: str, pair: Any, ltp: float, now: datetime) -> None:
        """Once per closed 5-minute candle: the structure book's 5m add-on (after the 15m book has run this cycle)."""
        ist = now.astimezone(IST_TZ)
        anchor = ist.replace(hour=9, minute=0, second=0, microsecond=0)
        end5 = anchor + timedelta(minutes=5 * int((ist - anchor) // timedelta(minutes=5)))
        key = f"5m:{sym}"
        if self._last_bar.get(key) == end5 or (now - end5).total_seconds() < SETTLE_S or end5.hour * 60 + end5.minute <= 9 * 60:
            return
        rows = self.o._candles(sym, pair.m1.instrument_token, "5minute", 1)
        bars5 = closed(from_rows(rows, 5), now)
        if not bars5 or bars5[-1].end != end5:
            if (now - end5).total_seconds() >= GIVE_UP_S:
                self._last_bar[key] = end5
            return
        self._last_bar[key] = end5
        today = end5.date()
        day5 = [b for b in bars5 if b.start.astimezone(IST_TZ).date() == today]
        self._bars5[sym] = day5
        self._on_5m_str(sym, day5, ltp, now)

    def _rep(self, sym: str, ltp: float) -> dict[str, Any]:
        out = {}
        for book in self.books:
            pos = self.positions(book, sym)
            r = self.report.setdefault(book, {})
            r.update({"ltp": ltp, "position": ({"side": pos[0].side, "entry": float(pos[0].entry_price),
                                                 "stop": float(pos[0].stop_loss), "lots": pos[0].lots,
                                                 "opened_at": str(pos[0].opened_at)} if pos else None)})
            out[book] = dict(r)
        return out

    def _market_note(self, book: str, sym: str, pos: list[Any]) -> str:
        """' | market filter: ...' when a switch would skip a side right now (flat books only)."""
        if pos or book == "eia" or not any(v for v in market_state.switches().values()):   # EIA has no market switch
            return ""
        ms = market_state.for_owner(self.o)
        snap = (ms._cache.get(sym) or (None, None))[1]
        if not snap:
            return ""
        now = self.o._clock()
        blocked = [f"{sd} skipped ({why.split(':')[0]})" for sd in ("LONG", "SHORT")
                   for ok, why in [market_state.check(book, sd, snap, now)] if not ok]
        return (" | market filter: " + ", ".join(blocked)) if blocked else " | market filter: both sides allowed"

    def _after_bar(self, sym: str, bars: list[Bar], day: list[Bar], atrs: list[float], today) -> None:
        """What each book is waiting for now (dashboard), and the market lines of this candle (market feed)."""
        if not day:
            return
        from rulebooks.chart import day_chart
        b = day[-1]
        end = b.end.astimezone(IST_TZ).strftime("%H:%M")
        r = sg_mod.india_range(day)
        for book in self.books:
            pos = self.positions(book, sym)
            taken = set() if _on("RULEBOOKS_REENTRY") else self._sides_today(book, sym, today)
            if book == "str":
                if pos:
                    p = pos[0]
                    tag = self._str_tag(p)
                    tps = tag[3:5] if len(tag) >= 5 else []
                    nxt = [f"T{k + 1} {float(tps[k]):.0f}" for k in range(int(p.targets_hit or 0), len(tps))] if p.lots > 1 else []
                    look = (f"holding {p.side} {p.lots} lot(s) from {float(p.entry_price):.0f}, stop {float(p.stop_loss):.0f}"
                            + (", next " + " / ".join(nxt) if nxt else "") + f"; runner trails {sg_mod.STR_TRAIL_ATR:g} ATR")
                elif end > "22:30":
                    look = "no new entries after 22:30"
                else:
                    st = sg_mod.structure_setups(day)
                    look = " | ".join(f"{'BUY' if k == 'LONG' else 'SELL'} on a 15m close {'above' if k == 'LONG' else 'below'} "
                                      f"{v['level']:.0f} ({v['why']})" for k, v in st.items()) or \
                        "waiting for a lower low then a lower high to break (or a higher high then a higher low)"
                self.report.setdefault(book, {})["looking"] = look + self._market_note(book, sym, pos)
                continue
            if pos:
                p = pos[0]
                look = f"holding {p.side} from {float(p.entry_price):.0f}, stop {float(p.stop_loss):.0f}"
                if book == "rej":
                    r_be = sg_mod.rej_breakeven_r()
                    look += " (day extreme), no target, flat at 23:15" + (
                        f"; stop to entry once {r_be:g}R in profit" if r_be > 0 and float(p.stop_loss) != float(p.entry_price) else "")
                elif book == "eia":
                    look += " (half-hour extreme), no target, " + (
                        "exit on a 15m close through the body swing or 23:15" if body_swing.mode_on("EIA_EXIT") else "flat at 23:15")
                elif r:
                    hi, lo = r
                    sg = 1 if p.side == "LONG" else -1
                    lvl, step = (hi if sg > 0 else lo), hi - lo
                    best = max([float(p.entry_price)] + [x.h for x in day]) if sg > 0 else min([float(p.entry_price)] + [x.l for x in day])
                    n = max(0, int(sg * (best - lvl) // step)) if step > 0 else 0
                    look += f", next target T{n + 1} {lvl + sg * (n + 1) * step:.0f}; candle exit once up 3 ATR"
            elif book == "eia":
                et = sg_mod.eia_time(today)
                if et is None:
                    look = "EIA days only (Wednesday); no EIA report today"
                else:
                    rel = f"{et:%H:%M}"
                    done = (datetime.combine(today, et) + timedelta(minutes=30)).strftime("%H:%M")
                    look = (f"EIA at {rel} IST: follow the first half-hour's direction at the {done} close "
                            f"(stop at that half-hour's opposite extreme)" if end < done else
                            ("EIA trade done or no move for today" if taken or end > done else
                             "EIA half-hour closed flat: no trade"))
            elif book == "rej":
                if end > "22:30":
                    look = "no new entries after 22:30"
                else:
                    arm = {k: v for k, v in sg_mod.rejection_armed(day, atrs).items() if k not in taken}
                    look = " | ".join(f"{'BUY' if k == 'LONG' else 'SELL'} if a candle closes {'above' if k == 'LONG' else 'below'} "
                                      f"{v['level']:.0f} within {v['candles_left']} candle(s) ({v['why']})" for k, v in arm.items()) or \
                        "waiting for a 2-ATR move, then a long wick (>= 30%) at a new day high or low"
            else:
                if r is None or end <= "13:30":
                    look = f"India range building: {r[1]:.0f}-{r[0]:.0f} so far; breakout window 13:30-18:30" if r else "India range building"
                elif end > "18:30":
                    look = "breakout window closed for today (13:30-18:30)"
                else:
                    hi, lo = r
                    opts = [f"BUY on a 15m close above {hi:.0f}" if "LONG" not in taken else "",
                            f"SELL on a 15m close below {lo:.0f}" if "SHORT" not in taken else ""]
                    look = " / ".join(x for x in opts if x) + " until 18:30" if any(opts) else "both sides already traded today"
            self.report.setdefault(book, {})["looking"] = look + self._market_note(book, sym, pos)
        # market lines for this candle
        d = day_chart(bars, today)
        rows = d.get("bars") or []
        if not rows:
            return
        last = rows[-1]
        lines = []
        for rg in d.get("ranges", []):
            if (rg["name"] == "India" and end == "13:30") or (rg["name"] == "Europe" and end == "18:30"):
                lines.append(f"{rg['name']} range set {rg['l']:.0f}-{rg['h']:.0f} ({rg['h'] - rg['l']:.0f} pts)"
                             + (": session breakout buys a close above, sells a close below, until 18:30" if rg["name"] == "India" else
                                ": the US session's first levels"))
        if r and "13:30" < end <= "18:30":
            hi, lo = r
            prev_c = day[-2].c if len(day) > 1 else b.c
            if b.c > hi >= prev_c:
                lines.append(f"Closed {b.c:.0f} above the India range high {hi:.0f}")
            if b.c < lo <= prev_c:
                lines.append(f"Closed {b.c:.0f} below the India range low {lo:.0f}")
        for side, v in sg_mod.rejection_armed(day, atrs).items():
            if v["candles_left"] == sg_mod.REJ_CONFIRM_BARS:
                lines.append(f"Rejection setup: {v['why']}; confirms on a close {'above' if side == 'LONG' else 'below'} {v['level']:.0f} "
                             f"within 4 candles")
        if "close above 2h high" in last["tags"] or "close below 2h low" in last["tags"]:
            up = "close above 2h high" in last["tags"]
            lines.append(f"Closed {b.c:.0f} {'above' if up else 'below'} the 2-hour range; immediate range now "
                         f"{last['imm_l']:.0f}-{last['imm_h']:.0f}")
        two_back = rows[-3]["t"] if len(rows) >= 3 else None
        for sw in d.get("swings", []):
            if sw["t"] == two_back and sw["label"] not in ("H", "L"):
                name = {"HH": "higher high", "LH": "lower high", "HL": "higher low", "LL": "lower low"}[sw["label"]]
                lines.append(f"Swing {sw['label']} {sw['price']:.0f} ({name}) confirmed at the {sw['t'][11:16]} candle")
        if lines:
            self.o.journal.record({"event": "RULEBOOK_MARKET", "symbol": sym, "bar_start": b.start.isoformat(), "lines": lines})

    def _manage_price(self, book: str, sym: str, ltp: float, now: datetime) -> None:
        pos = self.positions(book, sym)
        if not pos:
            return
        rc = self.books[book]
        ist = now.astimezone(IST_TZ)
        summary = rc.get_portfolio_summary()
        loss = risk_limits.daily_loss_hit(closed_trades=rc.list_closed_trades(limit=200),
                                          unrealized_inr=sum(float(p.unrealized_pnl_inr) for p in pos),
                                          baseline_capital_inr=float(summary.get("baseline_capital_inr", self.capital)), now=now)
        for p in pos:
            sg = 1.0 if p.side == "LONG" else -1.0
            stop = float(p.stop_loss)
            if loss:
                self._close(book, p, ltp, "DAILY_LOSS_LIMIT", loss, now)
            elif ist.hour * 60 + ist.minute >= self.flatten_min:
                self._close(book, p, ltp, "END_OF_DAY_FLATTEN", "end-of-day flatten 23:15", now)
            elif book == "str":
                self._manage_str(p, ltp, now)
            elif book_exit.cmv_exit_on() and book == "rej" or book_exit.profit_lock():
                closed_all, why = book_exit.manage(
                    redis_client=rc, journal=self.o.journal, pos=p, ltp=ltp, cfg=book_exit.cfg_of(self.o), label=f"{NAMES[book]} book",
                    cmv_exit=book_exit.cmv_exit_on() and book == "rej", lock=book_exit.profit_lock())
                if why:
                    self.report.setdefault(book, {})["last_decision"] = {
                        "action": "EXIT" if closed_all else "MANAGE", "side": p.side, "reason": why,
                        "time": ist.strftime("%H:%M:%S")}
            elif sg * (ltp - stop) <= 0:
                moved = stop != float(p.initial_stop or stop)
                self._close(book, p, ltp, "TRAILING_STOP" if moved else "STOP_LOSS",
                            f"stop {stop:.1f} hit at {ltp:.1f}", now)
            elif book == "rej" and sg_mod.rej_breakeven_r() > 0:   # REJ_BREAKEVEN_R: stop to entry once r x R in profit
                entry, r = float(p.entry_price), sg_mod.rej_breakeven_r()
                new = sg_mod.breakeven_stop(p.side, entry, float(p.initial_stop or stop), stop, ltp, r)
                if new is not None:
                    why = (f"Rejection book: {r:g}R reached at {ltp:.1f} (R {abs(entry - float(p.initial_stop or stop)):.1f}) "
                           f"-> stop {stop:.1f} -> entry {new:.1f}")
                    paper_trader.move_stop(redis_client=self.books[book], journal=self.o.journal, pos=p,
                                           new_stop=round(new, 2), ltp=ltp, reason=why)
                    self.report.setdefault(book, {})["last_decision"] = {
                        "action": "MANAGE", "side": p.side, "reason": why, "time": ist.strftime("%H:%M:%S")}
                    lo_mgr = getattr(self.o, "live_orders", None)
                    if lo_mgr is not None:
                        try:
                            lo_mgr.try_auto_modify_stop("REJ", round(new, 2), reason="REJ_BREAKEVEN")
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Live/paper mirror SL modify (REJ) failed: %s", exc)

    # ------------------------------------------------------------------ structure break (book "str")
    @staticmethod
    def _str_tag(p: Any) -> list[str]:
        """strategy tag str|SIDE|setup key|T1|T2"""
        return str(getattr(p, "strategy_tag", "") or "").split("|")

    def _manage_str(self, p: Any, ltp: float, now: datetime) -> None:
        """Stop (1.5 ATR, then trailed) first; T1 / T2 close one lot each while more than one lot is open; the last lot
        is the runner on CMV's 3 ATR trail behind the best price (never loosens)."""
        rc = self.books["str"]
        sg = 1.0 if p.side == "LONG" else -1.0
        stop = float(p.stop_loss)
        if sg * (ltp - stop) <= 0:
            moved = stop != float(p.initial_stop or stop)
            self._close("str", p, ltp, "TRAILING_STOP" if moved else "STOP_LOSS", f"stop {stop:.1f} hit at {ltp:.1f}", now)
            return
        if body_swing.mode_on("STR_EXIT"):   # body-swing exit: only the stop on live prices; exits on 15m closes
            return
        tag = self._str_tag(p)
        try:
            tps = [float(tag[3]), float(tag[4])]
        except (IndexError, ValueError):
            tps = []
        hit = int(p.targets_hit or 0)
        if hit < len(tps) and p.lots > 1 and sg * (ltp - tps[hit]) >= 0:
            paper_trader.take_target(redis_client=rc, journal=self.o.journal, pos=p, ltp=ltp, lots=1, targets_hit=hit + 1,
                                     detail=f"Structure break book: T{hit + 1} {tps[hit]:.1f} reached at {ltp:.1f}: close 1 lot")
            self.report.setdefault("str", {})["last_decision"] = {"action": f"T{hit + 1}", "side": p.side,
                                                                  "reason": f"T{hit + 1} {tps[hit]:.1f} booked 1 lot",
                                                                  "time": now.astimezone(IST_TZ).strftime("%H:%M:%S")}
            p = next((q for q in rc.list_open_positions(symbol=p.symbol) if q.trade_id == p.trade_id), None)
            if p is None:
                return
        atr = float(p.atr_at_entry or 0.0)
        if atr <= 0:
            return
        best = float(p.peak_price or p.entry_price)
        best = max(best, ltp) if sg > 0 else min(best, ltp)
        trail = round(best - sg * sg_mod.STR_TRAIL_ATR * atr, 2)
        if sg * (trail - float(p.stop_loss)) > 0 and sg * (ltp - trail) > 0:
            paper_trader.move_stop(redis_client=rc, journal=self.o.journal, pos=p, new_stop=trail, ltp=ltp,
                                   reason=f"Structure break book: trail {sg_mod.STR_TRAIL_ATR:g} ATR behind best {best:.1f}")
            lo = getattr(self.o, "live_orders", None)
            if lo is not None:
                try:
                    lo.try_auto_modify_stop("STR", trail, reason="STR_TRAIL")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Live/paper mirror SL modify (STR) failed: %s", exc)

    def _str_used(self, sym: str, today) -> set[str]:
        """Setup keys already traded today (one trade per setup)."""
        rc = self.books["str"]
        out = {k[3] for k in self._taken if k[:3] == ("str", sym, today)}
        for t in list(rc.list_closed_trades(limit=50)) + [{"setup": q.strategy_tag, "opened_at": str(q.opened_at)}
                                                           for q in rc.list_open_positions(symbol=sym)]:
            o = parse_timestamp(t.get("opened_at"))
            parts = str(t.get("setup") or "").split("|")
            if o and o.astimezone(IST_TZ).date() == today and len(parts) > 2:
                out.add(parts[2])
        return out

    def _on_bar_str(self, sym: str, day: list[Bar], atrs: list[float], ltp: float, now: datetime) -> None:
        """15m close: the structure break on the 15m chart."""
        if body_swing.mode_on("STR_EXIT"):
            bars15 = self._bars.get(sym) or day
            all_atrs = sg_mod.atr_series(bars15)
            for p in self.positions("str", sym):
                opened = parse_timestamp(str(p.opened_at))
                if opened is None:
                    continue
                out, lvl = body_swing.check(p.side, float(p.entry_price), opened, bars15, all_atrs)
                if out:
                    self._close("str", p, ltp, "BODY_SWING_EXIT",
                                f"15m close {bars15[-1].c:.1f} through the body swing {lvl:.1f}", now)
                    self._decision("str", sym, day[-1], "EXIT", f"body-swing exit: close through {lvl:.1f}", side=p.side, ltp=ltp)
                    lo = getattr(self.o, "live_orders", None)
                    if lo is not None:
                        try:
                            lo.try_auto_close("STR", reason="AUTO_STR_BODY_SWING", ltp_hint=ltp)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Live/paper mirror close (STR body_swing) failed: %s", exc)
        sigs = [(s, f"{s.key:%H%M}") for s in sg_mod.structure_signals(day, atrs)]
        trend = sg_mod.structure_trend(self._bars.get(sym) or day)
        self._str_act(sym, day[-1], day, atrs[-1], sigs, ltp, now, trend=trend)

    def _on_5m_str(self, sym: str, day5: list[Bar], ltp: float, now: datetime) -> None:
        """5m close: the 5-minute structure break, only on a stretched move (see signals.structure_signals_5m)."""
        bars15 = self._bars.get(sym) or []
        if not day5 or not bars15:
            return
        atrs_all = sg_mod.atr_series(bars15)
        today = day5[-1].start.astimezone(IST_TZ).date()
        idx = [i for i, b in enumerate(bars15) if b.start.astimezone(IST_TZ).date() == today]
        if len(idx) < 2:
            return
        day15 = [bars15[i] for i in idx]
        atr = atrs_all[idx[-1]]
        sigs = [(s, f"5m{s.key:%H%M}") for s in sg_mod.structure_signals_5m(day5, day15, atr)]
        self._str_act(sym, day5[-1], day15, atr, sigs, ltp, now, day5=day5)

    def _str_act(self, sym: str, bar: Bar, day15: list[Bar], atr: float, sigs: list[tuple[Any, str]], ltp: float,
                 now: datetime, trend: str | None = "ANY", day5: list[Bar] | None = None) -> None:
        """Shared by the 15m and 5m signals: one trade per setup key; with a position open, an opposite signal closes the
        runner (only after T1 and T2 are booked) and takes the new trade."""
        if not sigs or atr <= 0:
            return
        today = bar.start.astimezone(IST_TZ).date()
        used = self._str_used(sym, today)
        sigs = [(s, k) for s, k in sigs if k not in used]
        pos = self.positions("str", sym)
        if pos:
            # owner 18 Nov: once T1 and T2 are booked, an opposite structure break (a close through the level = the
            # confirmation) closes the runner and takes the new trade; before that the stop and targets manage it
            p = pos[0]
            opp = [(s, k) for s, k in sigs if s.side != p.side]
            if not opp or int(p.targets_hit or 0) < 2 or p.lots > 1:
                return
            self._close("str", p, ltp, "REVERSE", f"runner closed: opposite structure break ({opp[0][0].why})", now)
            self._decision("str", sym, bar, "EXIT", "runner closed on the opposite structure break", side=p.side, ltp=ltp)
            lo = getattr(self.o, "live_orders", None)
            if lo is not None:
                try:
                    lo.try_auto_close("STR", reason="AUTO_STR_REVERSE", ltp_hint=ltp)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Live/paper mirror close (STR reverse) failed: %s", exc)
            sigs = opp
        if trend != "ANY":   # 15m entries only with CMV's 15m trend (the runner may still close on a counter-trend break)
            skipped = [s for s, _ in sigs if trend != ("UP" if s.side == "LONG" else "DOWN")]
            sigs = [(s, k) for s, k in sigs if trend == ("UP" if s.side == "LONG" else "DOWN")]
            if skipped and not sigs:
                self._decision("str", sym, bar, "SKIP", f"{skipped[0].why} | against the 15m trend ({trend or 'none'}: MA20 vs MA60)",
                               side=skipped[0].side)
        if not sigs:
            return
        s, key = sigs[0]
        ok, mwhy = market_state.for_owner(self.o).gate("str", sym, getattr(self, "_pair", None), s.side, now,
                                                       chart="5m" if key.startswith("5m") else "15m")
        if not ok:   # like the backtest: the setup is not used up, a later bar may still take it
            self._decision("str", sym, bar, "MARKET_SKIP", f"{s.why} | {mwhy}", side=s.side, ltp=ltp)
            return
        rc = self.books["str"]
        summary = rc.get_portfolio_summary()
        block = risk_limits.entry_block(closed_trades=rc.list_closed_trades(limit=200), open_positions=0, unrealized_inr=0.0,
                                        baseline_capital_inr=float(summary.get("baseline_capital_inr", self.capital)), now=now)
        if block:
            self._decision("str", sym, bar, "BLOCK", f"{s.why} | blocked: {block}", side=s.side)
            return
        allowed, d5_why = d5.gate("STR", sym, s.side, bar.end, self.o.journal)
        if not allowed:
            self._taken.add(("str", sym, today, key))
            self._decision("str", sym, bar, "D5_SKIP", f"{s.why} | {d5_why}", side=s.side, ltp=ltp)
            return
        sg = 1.0 if s.side == "LONG" else -1.0
        entry = ltp + sg * paper_trader.PAPER_SLIPPAGE_POINTS
        t1, t2 = sg_mod.structure_targets(day15, s.side, entry, atr)
        stop_pts, stop_txt = sg_mod.STR_STOP_ATR * atr, f"{sg_mod.STR_STOP_ATR:g} ATR"
        if day5 and key.startswith("5m"):   # 5m trades book at the immediate level, stop beyond the 5m swing (owner 18 Nov)
            t1, t2, st5 = sg_mod.structure_5m_booking(day5, day15, s.side, entry, s.extreme, atr)
            if sg * (entry - st5) > 0:
                stop_pts, stop_txt = sg * (entry - st5), f"beyond the 5m swing {s.extreme:.0f}"
        p = paper_trader.open_position(
            redis_client=rc, journal=self.o.journal, symbol=sym, side=s.side, ltp=ltp,
            stop_points=stop_pts, lots=self.str_lots, atr=atr, bar_ts=bar.start.isoformat(),
            reason=f"Structure break: {s.why} | stop {stop_txt}, T1 {t1:.0f}, T2 {t2:.0f}, runner on a "
                   f"{sg_mod.STR_TRAIL_ATR:g} ATR trail",
            context={"engine": "STR", "signal_level": s.level, "extreme": s.extreme, "atr": atr, "t1": t1, "t2": t2,
                     "chart": "5m" if key.startswith("5m") else "15m"},
            strategy_tag=f"str|{s.side}|{key}|{t1:.1f}|{t2:.1f}")
        self._entry_bar[str(p.trade_id)] = bar.end
        self._taken.add(("str", sym, today, key))
        self._decision("str", sym, bar, "ENTER", f"{s.why} | {s.side} {self.str_lots} lot(s) at ~{ltp:.1f}, stop "
                       f"{float(p.stop_loss):.1f}, T1 {t1:.0f}, T2 {t2:.0f}, runner trails {sg_mod.STR_TRAIL_ATR:g} ATR",
                       side=s.side, trade_id=p.trade_id, stop=float(p.stop_loss), ltp=ltp)
        lo = getattr(self.o, "live_orders", None)
        if lo is not None:
            try:
                lo.try_auto_entry(
                    "STR", side=s.side, stop_loss=float(p.stop_loss),
                    tag=f"str_{bar.end:%H%M}", ltp_hint=ltp,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Live/paper mirror auto-order (STR) failed: %s", exc)

    def _on_bar(self, book: str, sym: str, day: list[Bar], atrs: list[float], ltp: float, now: datetime) -> None:
        if not day:
            return
        if book == "str":
            self._on_bar_str(sym, day, atrs, ltp, now)
            return
        bar = day[-1]
        pos = self.positions(book, sym)
        if pos and book == "eia" and body_swing.mode_on("EIA_EXIT"):   # owner 22 Nov: EIA exits on the 15m body swing too
            bars15 = self._bars.get(sym) or day
            all_atrs = sg_mod.atr_series(bars15)
            for p in pos:
                opened = parse_timestamp(str(p.opened_at))
                if opened is None:
                    continue
                out, lvl = body_swing.check(p.side, float(p.entry_price), opened, bars15, all_atrs)
                if out:
                    self._close(book, p, ltp, "BODY_SWING_EXIT",
                                f"15m close {bars15[-1].c:.1f} through the body swing {lvl:.1f}", now)
                    self._decision(book, sym, bar, "EXIT", f"body-swing exit: close through {lvl:.1f}", side=p.side, ltp=ltp)
                    lo = getattr(self.o, "live_orders", None)
                    if lo is not None:
                        try:
                            lo.try_auto_close("EIA", reason="AUTO_EIA_BODY_SWING", ltp_hint=ltp)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Live/paper mirror close (EIA body_swing) failed: %s", exc)
            pos = self.positions(book, sym)
        if pos and book == "ses":
            p = pos[0]
            opened = parse_timestamp(str(p.opened_at))
            ob = self._entry_bar.get(str(p.trade_id)) or (bar_floor(opened) if opened else bar.start)
            entry = float(p.entry_price)
            why = sg_mod.candle_exit(day, atrs, p.side, entry, ob)
            if why:
                self._close(book, p, ltp, "CANDLE_EXIT", why, now)
                self._decision(book, sym, bar, "EXIT", why, side=p.side, ltp=ltp)
                lo = getattr(self.o, "live_orders", None)
                if lo is not None:
                    try:
                        lo.try_auto_close("SES", reason="AUTO_SES_CANDLE_EXIT", ltp_hint=ltp)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Live/paper mirror close (SES) failed: %s", exc)
                pos = []
            else:
                r = sg_mod.india_range(day)
                if r:
                    hi, lo_r = r
                    sg = 1 if p.side == "LONG" else -1
                    seg = [b for b in day if b.start >= ob]
                    best = max([entry] + [b.h for b in seg]) if sg > 0 else min([entry] + [b.l for b in seg])
                    new, n = sg_mod.ladder_stop(p.side, entry, hi if sg > 0 else lo_r, hi - lo_r, best, float(p.stop_loss))
                    if sg * (new - float(p.stop_loss)) > 0:
                        if sg * (ltp - new) <= 0:
                            self._close(book, p, ltp, "TRAILING_STOP", f"target T{n} reached; new stop {new:.1f} already "
                                                                       f"crossed at {ltp:.1f}", now)
                            lo_mgr = getattr(self.o, "live_orders", None)
                            if lo_mgr is not None:
                                try:
                                    lo_mgr.try_auto_close("SES", reason="AUTO_SES_TRAIL", ltp_hint=ltp)
                                except Exception as exc:  # noqa: BLE001
                                    logger.warning("Live/paper mirror close (SES trail) failed: %s", exc)
                            pos = []
                        else:
                            step = hi - lo_r
                            lvl = hi if sg > 0 else lo_r
                            paper_trader.move_stop(redis_client=self.books[book], journal=self.o.journal, pos=p,
                                                   new_stop=round(new, 2), ltp=ltp,
                                                   reason=f"Session breakout: target T{n} {lvl + sg * n * step:.0f} reached -> "
                                                          f"stop {float(p.stop_loss):.1f} -> {new:.1f}, next target "
                                                          f"T{n + 1} {lvl + sg * (n + 1) * step:.0f}")
                            self._decision(book, sym, bar, "TARGET", f"T{n} reached, stop -> {new:.1f}", side=p.side)
                            lo_mgr = getattr(self.o, "live_orders", None)
                            if lo_mgr is not None:
                                try:
                                    lo_mgr.try_auto_modify_stop("SES", round(new, 2), reason=f"SES_T{n}")
                                except Exception as exc:  # noqa: BLE001
                                    logger.warning("Live/paper mirror SL modify (SES) failed: %s", exc)
        if pos:
            return
        sigs = (sg_mod.rejection_signals(day, atrs) if book == "rej" else sg_mod.eia_signals(day) if book == "eia"
                else sg_mod.session_signals(day))
        if not sigs:
            return
        taken = set() if _on("RULEBOOKS_REENTRY") else self._sides_today(book, sym, bar.start.astimezone(IST_TZ).date())
        sigs = [s for s in sigs if s.side not in taken]
        if not sigs:
            self._decision(book, sym, bar, "SKIP", "signal side already traded today")
            return
        s = sigs[0]
        if book in ("rej", "ses"):
            ok, mwhy = market_state.for_owner(self.o).gate(book, sym, getattr(self, "_pair", None), s.side, now)
            if not ok:   # like the backtest: the side is not used up for the day
                self._decision(book, sym, bar, "MARKET_SKIP", f"{s.why} | {mwhy}", side=s.side, ltp=ltp)
                return
        rc = self.books[book]
        summary = rc.get_portfolio_summary()
        baseline = float(summary.get("baseline_capital_inr", self.capital))
        block = risk_limits.entry_block(closed_trades=rc.list_closed_trades(limit=200), open_positions=0,
                                        unrealized_inr=0.0, baseline_capital_inr=baseline, now=now)
        if block:
            self._decision(book, sym, bar, "BLOCK", f"{s.why} | blocked: {block}", side=s.side)
            return
        sg = 1.0 if s.side == "LONG" else -1.0
        dist = sg * (ltp - s.stop)
        if dist <= 0:
            self._decision(book, sym, bar, "SKIP", f"{s.why} | live price {ltp:.1f} already beyond the stop {s.stop:.1f}",
                           side=s.side)
            return
        atr = atrs[-1]
        if book == "ses" and _on("SES_NO_OPP_WICK") and atr > 0:
            from ctb.config import CtbConfig
            from ctb.levels import build_levels, opposing_cluster_ahead
            from ctb.structure import analyze_structure, htf_bias

            bars_all = self._bars.get(sym) or day
            if len(bars_all) >= 30:
                ctb_cfg = CtbConfig()
                sl = bars_all[-140:]
                st = analyze_structure(sl, atr, ctb_cfg)
                htf = htf_bias(sl, [], atr)
                lvls = build_levels(sl, atr, htf, st, ctb_cfg)
                wall = opposing_cluster_ahead(s.side, ltp, dist + paper_trader.PAPER_SLIPPAGE_POINTS, lvls)
                if wall is not None:
                    self._taken.add((book, sym, bar.start.astimezone(IST_TZ).date(), s.side))
                    self._decision(book, sym, bar, "SKIP",
                                   f"{s.why} | SES_NO_OPP_WICK: opposing {wall.source} ({wall.touches} touches) at {wall.price:.1f}",
                                   side=s.side, ltp=ltp)
                    return
        allowed, d5_why = d5.gate(book.upper(), sym, s.side, bar.end, self.o.journal)
        if not allowed:   # SES as a D5 shadow: the signal is recorded (it confirms the others), no trade; once per side
            self._taken.add((book, sym, bar.start.astimezone(IST_TZ).date(), s.side))
            self._decision(book, sym, bar, "SHADOW" if book.upper() in d5.SHADOW_BOOKS else "D5_SKIP",
                           f"{s.why} | {d5_why}", side=s.side, ltp=ltp)
            return
        p = paper_trader.open_position(
            redis_client=rc, journal=self.o.journal, symbol=sym, side=s.side, ltp=ltp,
            stop_points=dist + paper_trader.PAPER_SLIPPAGE_POINTS, lots=self.lots, atr=atr, bar_ts=bar.start.isoformat(),
            reason=f"{NAMES[book]}: {s.why} | stop {s.stop:.1f}",
            context={"engine": book.upper(), "signal_level": s.level, "range_h": s.range_h, "atr": atr},
            strategy_tag=f"{book}|{s.side}")
        self._entry_bar[str(p.trade_id)] = bar.end
        self._taken.add((book, sym, bar.start.astimezone(IST_TZ).date(), s.side))
        tgt = (f", target T1 {s.level + sg * s.range_h:.0f}" if book == "ses"
               else f", CMV exit: targets {book_exit.cfg_of(self.o).targets_atr} ATR, trail {book_exit.cfg_of(self.o).trail_atr:g} ATR"
               if book_exit.cmv_exit_on() else ", no target (hold to 23:15)")
        self._decision(book, sym, bar, "ENTER", f"{s.why} | {s.side} {self.lots} lot(s) at ~{ltp:.1f}, stop {s.stop:.1f}{tgt}",
                       side=s.side, trade_id=p.trade_id, stop=s.stop, ltp=ltp)
        lo = getattr(self.o, "live_orders", None)
        if lo is not None:
            try:
                lo.try_auto_entry(
                    book.upper(), side=s.side, stop_loss=s.stop,
                    tag=f"{book}_{bar.end:%H%M}", ltp_hint=ltp,
                )
            except Exception as exc:  # noqa: BLE001 - live/paper mirror error never stops paper book
                logger.warning("Live/paper mirror auto-order (%s) failed: %s", book.upper(), exc)

    # ------------------------------------------------------------------ dashboard / API
    @staticmethod
    def _trade_paths(out: dict[str, Any]) -> None:
        """For each REJ / SES trade: the stop it had on every candle while open (SES steps up at each target), the
        targets, and the candles where a target was reached. CMV trades: entry and exit only."""
        bars = out.get("bars") or []
        for t in out.get("trades", []):
            if t["book"] not in ("REJ", "SES"):
                continue
            o = parse_timestamp(t["opened_at"])
            sig = None
            for s in out.get("signals", []):
                if s["rule"] == t["book"] and s["side"] == t["side"] and abs((parse_timestamp(s["fill_t"]) - o).total_seconds()) <= 600:
                    sig = s
                    break
            if sig is None:
                continue
            sg = 1 if t["side"] == "LONG" else -1
            stop, best, n_hit = float(sig["stop"]), float(t["entry"]), 0
            end = parse_timestamp(t["closed_at"]) - timedelta(seconds=20) if t.get("closed_at") else None
            fill = parse_timestamp(sig["fill_t"])
            r = None
            if t["book"] == "SES" and sig.get("targets"):
                step = abs(sig["targets"][1] - sig["targets"][0])
                r = (sig["targets"][0] - sg * step, step)
            path, events = [], []
            for b in bars:
                bs = parse_timestamp(b["t"])
                if bs < fill or (end is not None and bs >= end):
                    continue
                path.append({"t": b["t"], "stop": round(stop, 1)})
                best = max(best, b["h"]) if sg > 0 else min(best, b["l"])
                if r:
                    new, n = sg_mod.ladder_stop(t["side"], float(t["entry"]), r[0], r[1], best, stop)
                    if n > n_hit:
                        events.append({"t": b["t"], "text": f"T{n} {r[0] + sg * n * r[1]:.0f} hit, stop -> {new:.0f}"})
                        n_hit = n
                    stop = new
            t["path"], t["events"], t["targets"], t["signal_stop"] = path, events, sig.get("targets"), sig["stop"]

    def _signals_5m(self, out: dict[str, Any], sym: str, d: Any, bars15: list[Bar]) -> None:
        """Today's 5-minute structure signals (str add-on), placed on the 15m candle they fall in, labelled chart 5m."""
        day5 = [b for b in self._bars5.get(sym) or [] if b.start.astimezone(IST_TZ).date() == d]
        if not day5:
            return
        atrs_all = sg_mod.atr_series(bars15)
        idx = [i for i, b in enumerate(bars15) if b.start.astimezone(IST_TZ).date() == d]
        seen = {x.get("key") for x in out.get("signals", []) if x.get("rule") == "STR"}
        for n in range(2, len(day5) + 1):
            b5 = day5[n - 1]
            k15 = [i for i in idx if bars15[i].end <= b5.end]
            if len(k15) < 2:
                continue
            day15, atr = [bars15[i] for i in k15], atrs_all[k15[-1]]
            for s in sg_mod.structure_signals_5m(day5[:n], day15, atr):
                key = f"5m{s.key:%H%M}"
                if key in seen:
                    continue
                seen.add(key)
                sg = 1 if s.side == "LONG" else -1
                out.setdefault("signals", []).append({
                    "t": bar_floor(b5.start).isoformat(), "fill_t": b5.end.isoformat(), "rule": "STR", "side": s.side,
                    "price": b5.c, "stop": round(b5.c - sg * sg_mod.STR_STOP_ATR * atr, 1), "key": key, "chart": "5m",
                    "why": s.why})
        out["signals"] = sorted(out.get("signals", []), key=lambda x: x["fill_t"])

    @staticmethod
    def _signal_best(out: dict[str, Any]) -> None:
        """Each signal's best: the furthest price in its favour after it fired, that day (candles + the forming one)."""
        rows = list(out.get("bars") or []) + ([out["forming"]] if out.get("forming") else [])
        for sgl in out.get("signals", []):
            ft = parse_timestamp(sgl["fill_t"])
            after = [r for r in rows if parse_timestamp(r["t"]) >= ft - timedelta(minutes=10)
                     and parse_timestamp(r["t"]) + timedelta(minutes=15) > ft]
            if not after:
                continue
            long_ = sgl["side"] == "LONG"
            pick = max(after, key=lambda r: r["h"]) if long_ else min(after, key=lambda r: r["l"])
            best = pick["h"] if long_ else pick["l"]
            sgl.update({"best": best, "best_pts": round((best - sgl["price"]) * (1 if long_ else -1), 1),
                        "best_t": pick["t"]})

    # ------------------------------------------------------------------ daily backup (reports/rulebooks/<day>.json)
    BACKUP_PREFIX: Final[str] = "reports/rulebooks/"

    @staticmethod
    def _bucket() -> Any:
        name = (os.getenv("GCS_HISTORICAL_BUCKET") or "").strip()
        if not name:
            return None
        from google.cloud import storage
        return storage.Client(project=os.getenv("GCP_PROJECT_ID") or None).bucket(name)

    def save_day(self, sym: str, day: str, bucket: Any = None) -> dict[str, Any]:
        """End of day: the day's full chart data (candles + candle-by-candle tags, levels, ranges, swings, signals,
        every book's trades with stop paths) and each book's summary, so any past day can be checked later."""
        import json
        bucket = bucket or self._bucket()
        data = self.chart(sym, day, use_backup=False)
        if not data.get("bars"):
            return {"saved": False, "reason": data.get("note") or "no candles for the day in memory"}
        data.update({"saved_at": self.o._clock().isoformat(), "books_summary": self.status().get("books", {}),
                     "forming": None, "live": False, "source": "daily backup"})
        key = f"{self.BACKUP_PREFIX}{day}.json"
        bucket.blob(key).upload_from_string(json.dumps(data, default=str), content_type="application/json")
        self._saved_days = (0.0, [])
        return {"saved": True, "key": key, "bars": len(data["bars"]), "trades": len(data.get("trades") or [])}

    def saved_days(self) -> list[str]:
        import time as _time
        at, days = self._saved_days
        if _time.monotonic() - at < 600 and at:
            return days
        try:
            b = self._bucket()
            days = sorted(x.name[len(self.BACKUP_PREFIX):-5] for x in b.client.list_blobs(b.name, prefix=self.BACKUP_PREFIX)
                          if x.name.endswith(".json")) if b is not None else []
        except Exception as exc:  # noqa: BLE001 - the chart shows what it has
            logger.warning("listing rule book backups failed: %s", exc)
            days = []
        self._saved_days = (_time.monotonic(), days)
        return days

    def _load_day(self, day: str) -> dict[str, Any] | None:
        import json
        try:
            b = self._bucket()
            blob = b.blob(f"{self.BACKUP_PREFIX}{day}.json") if b is not None else None
            return json.loads(blob.download_as_text()) if blob is not None and blob.exists() else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("reading the rule book backup for %s failed: %s", day, exc)
            return None

    def chart(self, sym: str, day: str | None = None, use_backup: bool = True) -> dict[str, Any]:
        """The day's candles, levels, ranges, swings, signals and every book's trades (CMV, VER, REJ, SES). Days that are
        no longer in memory come from the daily backup."""
        from datetime import date as _date
        from rulebooks.chart import day_chart
        bars = self._bars.get(sym) or []
        mem_days = sorted({b.start.astimezone(IST_TZ).date().isoformat() for b in bars})
        saved = self.saved_days() if use_backup else []
        if use_backup and day and day not in mem_days and day in saved:
            data = self._load_day(day)
            if data:
                data["days"] = sorted(set(mem_days) | set(saved))
                return data
        if not bars:  # first look after a restart: fetch once if Kite is logged in
            try:
                now = self.o._clock()
                if getattr(getattr(self.o, "data_feed", None), "session", None) and self.o.data_feed.session.is_active:
                    pair = self.o._pair(sym, now.astimezone(IST_TZ).date())
                    bars = closed(from_rows(self.o._candles(sym, pair.m1.instrument_token, "15minute", CANDLE_DAYS), TF), now)
                    self._bars[sym] = bars
            except Exception as exc:  # noqa: BLE001 - the chart shows what it has
                logger.warning("rule book chart fetch failed: %s", exc)
        if not bars:   # no live candles (weekend, before login, just restarted): show the saved days
            pick = day if day in saved else (saved[-1] if saved and not day else None)
            data = self._load_day(pick) if pick else None
            if data:
                data["days"] = sorted(set(saved))
                data["source"] = "daily backup"
                return data
            return {"bars": [], "days": sorted(saved), "note": "no candles yet: they load at the first 15-minute close with Kite logged in"}
        d = _date.fromisoformat(day) if day else bars[-1].start.astimezone(IST_TZ).date()
        out = day_chart(bars, d)
        out["days"] = sorted(set(out.get("days") or []) | set(saved))
        trades = []
        books = [("CMV", self.o.redis_client)] + [(b.upper(), rc) for b, rc in self.books.items()]
        ctb_runner = getattr(self.o, "ctb", None)
        if ctb_runner is not None and getattr(ctb_runner, "enabled", False) and getattr(ctb_runner, "book", None) is not None:
            books.append(("CTB", ctb_runner.book))
        manual = getattr(self.o, "manual", None)
        if manual is not None:
            books.append(("MAN", manual.book))
        for name, rc in books:
            for t in rc.list_closed_trades(limit=200):
                o = parse_timestamp(t.get("opened_at"))
                if not o or o.astimezone(IST_TZ).date() != d:
                    continue
                bk = _cmv_or_ver(name, str(t.get("setup") or ""))
                if bk is None:
                    continue
                c = parse_timestamp(t.get("closed_at"))
                trades.append({"book": bk, "side": t.get("side"), "lots": t.get("lots"), "entry": float(t.get("entry_price") or 0),
                               "exit": float(t.get("exit_price") or 0),
                               "stop": None if bk == "MAN" else float(t.get("stop_loss") or 0),
                               "opened_at": o.isoformat(), "closed_at": c.isoformat() if c else None,
                               "reason": t.get("exit_reason"), "pts": float(t.get("realized_points") or 0),
                               "pnl_inr": float(t.get("realized_pnl_inr") or 0), "open": False})
            for p in rc.list_open_positions(symbol=sym):
                o = parse_timestamp(str(p.opened_at))
                if not o or o.astimezone(IST_TZ).date() != d:
                    continue
                bk = _cmv_or_ver(name, str(p.strategy_tag or ""))
                if bk is None:
                    continue
                trades.append({"book": bk, "side": p.side, "lots": p.lots, "entry": float(p.entry_price),
                               "stop": None if bk == "MAN" else float(p.stop_loss),
                               "initial_stop": None if bk == "MAN" else float(p.initial_stop or p.stop_loss),
                               "opened_at": o.isoformat(), "open": True, "pnl_inr": float(p.unrealized_pnl_inr),
                               "log": str(p.management_log or "")[-300:]})
        # merge partial exits of one CMV trade is not needed for display: each close is shown as its own exit
        out["trades"] = sorted(trades, key=lambda t: t["opened_at"])
        # live: the candle still forming (from the engine's live prices, display only) and the last price
        rep = (getattr(getattr(self.o, "state", None), "last_reports", None) or {}).get(sym, {})
        f = (getattr(self.o, "_forming", None) or {}).get(sym)
        rows = out.get("bars") or []
        if f and rows and d == bars[-1].start.astimezone(IST_TZ).date():
            fs = datetime.fromtimestamp(f["t"], IST_TZ)
            if fs.date() == d and fs > parse_timestamp(rows[-1]["t"]):
                out["forming"] = {"t": fs.isoformat(), "o": f["o"], "h": f["h"], "l": f["l"], "c": f["c"]}
        out["ltp"] = rep.get("ltp")
        out["updated_at"] = rep.get("timestamp")
        out["live"] = d == self.o._clock().astimezone(IST_TZ).date()
        self._signals_5m(out, sym, d, bars)
        self._trade_paths(out)
        for sgl in out.get("signals", []):  # was the signal traded by its book (filled within 10 minutes of the close)?
            ft = parse_timestamp(sgl["fill_t"])
            tt = [t for t in trades if t["book"] == sgl["rule"] and t["side"] == sgl["side"]
                  and abs((parse_timestamp(t["opened_at"]) - ft).total_seconds()) <= 600]
            sgl["taken"] = bool(tt)
            if tt:   # the stop the trade really had (signals are redrawn with today's settings)
                st = tt[0].get("initial_stop") or tt[0].get("signal_stop") or tt[0].get("stop")
                if st:
                    sgl["stop"] = round(float(st), 1)
        ms = market_state.for_owner(self.o)
        out["market_skips"] = [{k: v for k, v in x.items() if k != "_key"} for x in ms.skips if x["day"] == d.isoformat()]
        for sgl in out.get("signals", []):
            if sgl.get("taken"):
                continue
            ft = parse_timestamp(sgl.get("fill_t"))
            for x in out["market_skips"]:
                xt = parse_timestamp(x["t"])
                if ft and xt and x["book"] == sgl.get("rule") and x["side"] == sgl.get("side") and abs((xt - ft).total_seconds()) <= 1200:
                    sgl["market_skip"] = x["reason"]
                    break
        self._signal_best(out)
        out["symbol"] = sym
        return out

    def candles(self, sym: str, day: str, tf: int, earlier: bool = False) -> dict[str, Any]:
        """5m / 15m / 1h candles of one day, or of the days before it, for the chart (one contract; display only: reads Kite, touches no engine state)."""
        import time as _time
        from rulebooks.chart import plain_rows
        interval, back = {5: ("5minute", 8), 15: ("15minute", 20), 60: ("60minute", 45)}[tf]
        now = self.o._clock().astimezone(IST_TZ)
        d = datetime.fromisoformat(day).replace(tzinfo=IST_TZ)
        key, today = (sym, day, tf, earlier), d.date() == now.date()
        with self._tf_lock:
            hit = self._tf_cache.get(key)
            if hit and _time.monotonic() - hit[0] < (10 if today and not earlier else 600):
                return hit[1]
            kite = getattr(getattr(self.o, "data_feed", None), "kite", None)
            if kite is None:
                return {"day": day, "tf": tf, "bars": [], "error": "Kite is not logged in"}
            pair = self.o._pair(sym, now.date())
            rows = kite.historical_data(instrument_token=pair.m1.instrument_token, from_date=d - timedelta(days=back),
                                        to_date=min(now, d - timedelta(minutes=1) if earlier else d + timedelta(hours=23, minutes=59)), interval=interval)
            every = from_rows(rows or [], tf)
            done = [b for b in every if b.end <= now or b.start.astimezone(IST_TZ).date() < now.date()]
            live = [b for b in every if b.start <= now < b.end]
            out: dict[str, Any] = {"day": day, "tf": tf, "bars": plain_rows(done, d.date(), earlier), "forming": None}
            if live and today:
                f = live[-1]
                out["forming"] = {"t": f.start.astimezone(IST_TZ).isoformat(), "o": f.o, "h": f.h, "l": f.l, "c": f.c}
            if len(self._tf_cache) > 40:
                self._tf_cache.clear()
            if out["bars"] or out["forming"]:
                self._tf_cache[key] = (_time.monotonic(), out)
            return out

    def analysis(self, sym: str, day: str) -> dict[str, Any]:
        """Analysis chart for `day`: its closed candles so far (live during the session) or its close (zig zag, BOS / CHoCH, patterns, levels, zones, FVG, volume profile,
        estimated delta / CVD) and the next session's plan. Display only; cached per closed candle."""
        from rulebooks import analysis as an
        e15, d15 = self.candles(sym, day, 15, True), self.candles(sym, day, 15, False)
        e5, d5 = self.candles(sym, day, 5, True), self.candles(sym, day, 5, False)
        err = e15.get("error") or d15.get("error")
        if err:
            return {"day": day, "error": err}
        r15 = (e15.get("bars") or []) + (d15.get("bars") or [])
        r5 = (e5.get("bars") or []) + (d5.get("bars") or [])
        e60, d60 = self.candles(sym, day, 60, True), self.candles(sym, day, 60, False)  # Kite's hours: 45 days, as on the live chart
        r60 = [] if (e60.get("error") or d60.get("error")) else (e60.get("bars") or []) + (d60.get("bars") or [])
        key = (sym, day, r15[-1]["t"] if r15 else None, len(r15), len(r5), len(r60))
        cache = self.__dict__.setdefault("_an_cache", {})
        if key not in cache:
            mk = lambda r, tf: Bar(datetime.fromisoformat(r["t"]), r["o"], r["h"], r["l"], r["c"], tf, r.get("v") or 0)  # noqa: E731
            if len(cache) > 6:
                cache.clear()
            cache[key] = an.build([mk(r, 15) for r in r15], [mk(r, 5) for r in r5], datetime.fromisoformat(day).date(),
                                  [mk(r, 60) for r in r60] or None)
        return cache[key]

    def day_plan(self, sym: str, day: str) -> dict[str, Any]:
        """Today's two plans (from the previous close), each one's state and what to do now (owner 29 Nov; display only)."""
        from rulebooks import day_plan as dp
        earlier, now_day = self.candles(sym, day, 15, True), self.candles(sym, day, 15, False)
        err = earlier.get("error") or now_day.get("error")
        if err:
            return {"day": day, "error": err}
        mk = lambda r: Bar(datetime.fromisoformat(r["t"]), r["o"], r["h"], r["l"], r["c"], 15, r.get("v") or 0)  # noqa: E731
        before, today = [mk(r) for r in earlier.get("bars") or []], [mk(r) for r in now_day.get("bars") or []]
        plan = dp.build_plan(before, datetime.fromisoformat(day).date())
        if plan is None:
            return {"day": day, "error": "no earlier sessions in the candles"}
        out = dp.track(plan, before, today, now_day.get("forming"))
        out.update(day=day, symbol=sym, live=bool(now_day.get("forming")), last_closed=today[-1].start.astimezone(IST_TZ).isoformat() if today else None)
        return out

    def patterns(self, sym: str, day: str, tf: int, basis: str = "PRIOR_DAY") -> dict[str, Any]:
        """Chart patterns, prior vs live CPR and the long / short plans for the chart (research, display only).
        The heavy part (swings, patterns, the day's plan replay) runs once per closed candle; between closes the answer
        is the cached one plus the candle in progress, and the browser moves the live status with each tick."""
        from rulebooks import patterns as pt
        earlier, now_day = self.candles(sym, day, tf, True), self.candles(sym, day, tf, False)
        err = earlier.get("error") or now_day.get("error")
        if err:
            return {"day": day, "tf": tf, "error": err, "patterns": [], "plans": None}
        rows = (earlier.get("bars") or []) + (now_day.get("bars") or [])
        forming = now_day.get("forming")
        key = (sym, day, tf, basis, rows[-1]["t"] if rows else None, len(rows))
        with self._pat_lock:
            heavy = self._pat_cache.get(key)
            if heavy is None:
                bars = [Bar(datetime.fromisoformat(r["t"]), r["o"], r["h"], r["l"], r["c"], tf, r.get("v") or 0) for r in rows]
                heavy = pt.replay(bars, datetime.fromisoformat(day).date(), basis)
                heavy["computed_at"] = self.o._clock().astimezone(IST_TZ).isoformat()
                if len(self._pat_cache) > 20:
                    self._pat_cache.clear()
                self._pat_cache[key] = heavy
        live = bool(forming)
        ltp = forming["c"] if forming else (rows[-1]["c"] if rows else None)
        return {**heavy, "day": day, "tf": tf, "basis": basis, "market": "LIVE" if live else "CLOSED",
                "note": "" if live else "no live ticks: market closed (last stored candles)",
                "ltp": ltp, "forming": forming, "last_closed_t": rows[-1]["t"] if rows else None}

    def status(self) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False, "note": "RULEBOOKS_ENABLED is off"}
        from ai.gem_engine import book_stats
        out: dict[str, Any] = {"enabled": True, "lots": self.lots, "books": {}}
        ms = market_state.for_owner(self.o)
        out["market_switches"] = market_state.switches()
        out["market_state"] = {k: v[1] for k, v in ms._cache.items()}
        snap0 = next(iter(out["market_state"].values()), None)
        out["market_now"] = market_state.now_matrix(snap0, self.o._clock())
        out["market_skips_today"] = [{k: v for k, v in x.items() if k != "_key"} for x in ms.skips
                                     if x["day"] == self.o._clock().astimezone(IST_TZ).date().isoformat()][-20:]
        today = self.o._clock().astimezone(IST_TZ).date()
        for book, rc in self.books.items():
            closed_t = sorted(rc.list_closed_trades(limit=2000), key=lambda t: str(t.get("closed_at") or ""))
            td = [t for t in closed_t if (parse_timestamp(t.get("closed_at")) or datetime.min.replace(tzinfo=IST_TZ))
                  .astimezone(IST_TZ).date() == today]
            s = rc.get_portfolio_summary()
            out["books"][book] = {"rule": NAMES[book], "looking": self.report.get(book, {}).get("looking"), "equity_inr": s.get("current_equity_inr"),
                                  "open_pnl_inr": s.get("unrealized_pnl_inr"), "all": book_stats(closed_t),
                                  "today": book_stats(td), "last": self.report.get(book, {})}
        # CMV and VER share the main ledger: split it by the trade tag, and show what each engine is waiting for
        try:
            sym0 = next(iter(getattr(self.o, "symbols", []) or ["CRUDEOILM"]))
            main_closed = sorted(self.o.redis_client.list_closed_trades(limit=2000), key=lambda t: str(t.get("closed_at") or ""))
            reps = getattr(getattr(self.o, "state", None), "last_reports", None) or {}
            rep0 = reps.get(sym0, {})
            for name in ("CMV", "VER"):
                ct = [t for t in main_closed if _cmv_or_ver("CMV", str(t.get("setup") or "")) == name]
                tdy = [t for t in ct if (parse_timestamp(t.get("closed_at")) or datetime.min.replace(tzinfo=IST_TZ))
                       .astimezone(IST_TZ).date() == today]
                if name == "CMV":
                    look = str(rep0.get("reason") or "waiting for the first 15-minute close")
                    pos = [q for q in self.o.redis_client.list_open_positions(symbol=sym0) if _cmv_or_ver("CMV", str(q.strategy_tag or "")) == "CMV"]
                else:
                    ver = getattr(self.o, "ver", None)
                    vrep = (getattr(ver, "report", None) or {}).get(sym0, {})
                    look = str(vrep.get("reason") or "waiting for the first 5-minute close (VER trades from " + os.getenv("VER_START", "12:30") + ")")
                    if vrep.get("trend_4h"):
                        look += f" | 4H trend {vrep.get('trend_4h')}"
                    pos = ver.positions(sym0) if ver is not None else []
                if pos:
                    p = pos[0]
                    look = f"holding {p.side} {p.lots} lot(s) from {float(p.entry_price):.0f}, stop {float(p.stop_loss):.0f} | " + look
                if name == "VER":
                    look += self._market_note("ver", sym0, pos)
                out["books"][name.lower()] = {"rule": "CMV momentum (15m)" if name == "CMV" else "VER: VWAP + 9 EMA + RSI (5m)",
                                              "looking": look, "all": book_stats(ct), "today": book_stats(tdy), "last": {}}
        except Exception as exc:  # noqa: BLE001 - the panel shows what it has
            logger.warning("CMV/VER status failed: %s", exc)
        ctb_runner = getattr(self.o, "ctb", None)
        if ctb_runner is not None and getattr(ctb_runner, "enabled", False) and getattr(ctb_runner, "book", None) is not None:
            crc = ctb_runner.book
            closed_c = sorted(crc.list_closed_trades(limit=2000), key=lambda t: str(t.get("closed_at") or ""))
            td_c = [t for t in closed_c if (parse_timestamp(t.get("closed_at")) or datetime.min.replace(tzinfo=IST_TZ))
                    .astimezone(IST_TZ).date() == today]
            sc = crc.get_portfolio_summary()
            crep = next(iter(ctb_runner.report.values()), {})
            out["books"]["ctb"] = {
                "rule": "Candlestick Bible (CTB)",
                "looking": f"{crep.get('regime', '')}/{crep.get('stage', '')} ({crep.get('reason', 'watching closed 15m bars')})".strip("/ ")
                           + self._market_note("ctb", next(iter(ctb_runner.report), "CRUDEOILM"), ctb_runner.positions(next(iter(ctb_runner.report), "CRUDEOILM")) if ctb_runner.report else []),
                "equity_inr": sc.get("current_equity_inr"),
                "open_pnl_inr": sc.get("unrealized_pnl_inr"),
                "all": book_stats(closed_c),
                "today": book_stats(td_c),
                "last": crep,
            }
        return out
