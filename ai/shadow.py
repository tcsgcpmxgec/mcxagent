"""Gemini live layer: verdicts, predictions and stop advice on the live market, all scored live. Never trades.

1. Bar check (every closed CMV bar, `submit`): verdict on CMV's decision, its own stance, stop/target view, key levels,
   next-hour prediction and, with a position, the stop it would use. Journal AI_OPINION.
2. Trade watch (between bars, `on_price` every engine cycle): while a CMV position is open, Gemini is asked again when
   the live price has moved AI_WATCH_MOVE_ATR x ATR since the last ask, or comes within AI_WATCH_NEAR_STOP_ATR x ATR of
   the stop: HOLD / TIGHTEN_STOP / EXIT_NOW plus a 30-minute prediction. Journal AI_TRADE_ADVICE (book CMV). The same
   watch runs on the Gemini book's own position (book GEM); ai.gem_engine executes that advice on the Gemini book only.
3. Live scoring (ai.tracker, from the prices the engine sees):
   AI_PREDICTION_CHECK  every prediction at its horizon: direction right? price stayed inside the predicted range?
   AI_TRADE_CHECK       every closed CMV trade: was the entry verdict right (CONFIRM on a winner / REJECT on a loser),
                        and would Gemini's first acting stop/exit advice have exited better or worse than CMV?
   Today's counts are in status() (dashboard Gemini panel).

The model runs on one background worker thread (the engine never waits); at most MAX_PENDING calls are queued and
extra ones are journaled as SKIPPED_BUSY. Every outcome is journaled. Nothing here opens, sizes, moves or closes a trade;
ai.gem_engine reads AI_OPINION / AI_TRADE_ADVICE from the journal and trades the separate Gemini book.

Settings (env):
  AI_SHADOW_ENABLED        false   turn the layer on
  AI_MODEL                 gemini-3.5-flash   (checked 2026-11-17 on Vertex in mcx01-514711; the 2.5 models return 404)
  AI_THINKING              low     Gemini 3 thinking level; low answered in 6-11 s in the test
  AI_TIMEOUT_S             60
  AI_USE_VERTEX            auto    true: Vertex (service account); false: GEMINI_API_KEY; auto: the key when set, else Vertex
  AI_LOCATION              global
  AI_WATCH                 true    the trade watch (needs AI_SHADOW_ENABLED)
  AI_WATCH_MOVE_ATR        0.5     ask again after a move of this many ATR since the last ask
  AI_WATCH_NEAR_STOP_ATR   0.3     ask when the price is this close to the stop (once per stop level)
  AI_WATCH_MIN_S           180     never ask more often than this per position
  AI_WATCH_MAX_PER_TRADE   20      cap per trade (cost)
"""

from __future__ import annotations

from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import logging
import os
import threading
import time
from typing import Any, Callable, Final

from ai import advice as advice_mod
from ai import opinion
from ai.tracker import Predictions, StopAdvice
from core.freshness import IST_TZ

logger = logging.getLogger("mcxagent.ai")

MAX_PENDING: Final[int] = 2
PRICE_SAMPLES: Final[int] = 90   # one live price per minute per symbol for the trade watch facts

try:  # the SDK is in requirements.txt; tests inject a fake client
    from google import genai
    from google.genai import types
except Exception:  # pragma: no cover
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]


def _on(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _plain(d: dict[str, Any]) -> dict[str, Any]:
    return {k: (dict(v) if isinstance(v, Counter) else _plain(v) if isinstance(v, dict) else v) for k, v in d.items()}


def _bar_ohlc(bars: list[Any], rec: dict[str, Any]) -> dict[str, float] | None:
    """The closed 15m bar of this decision (o/h/l/c), for the Gemini book's no-chase check."""
    want = str(rec.get("bar_start") or "")
    for b in reversed(list(bars)[-4:]):
        if b.start.isoformat() == want:
            return {"o": float(b.o), "h": float(b.h), "l": float(b.l), "c": float(b.c)}
    return None


class AiShadow:
    def __init__(self, *, journal: Any, client: Any | None = None, enabled: bool | None = None, model: str | None = None,
                 project_id: str | None = None, api_key: str | None = None, executor: Any | None = None,
                 timer: Callable[[], float] = time.monotonic, clock: Callable[[], datetime] | None = None) -> None:
        self.journal = journal
        self.enabled = _on("AI_SHADOW_ENABLED") if enabled is None else enabled
        self.model = model or os.getenv("AI_MODEL", "gemini-3.5-flash").strip()
        self.timeout_s = float(os.getenv("AI_TIMEOUT_S", "60"))
        self.thinking = os.getenv("AI_THINKING", "low").strip().lower()
        self.watch = _on("AI_WATCH", "true")
        self.watch_move_atr = float(os.getenv("AI_WATCH_MOVE_ATR", "0.5"))
        self.watch_near_stop_atr = float(os.getenv("AI_WATCH_NEAR_STOP_ATR", "0.3"))
        self.watch_min_s = float(os.getenv("AI_WATCH_MIN_S", "180"))
        self.watch_max = int(os.getenv("AI_WATCH_MAX_PER_TRADE", "20"))
        self.project_id = project_id
        self.api_key = api_key if api_key is not None else (os.getenv("GEMINI_API_KEY") or "").strip()
        self._client = client
        self._pool = executor
        self._timer = timer
        self._clock = clock or (lambda: datetime.now(IST_TZ))
        self._sleep = time.sleep if client is None else (lambda _s: None)  # tests with a fake client never wait
        self._pending = 0
        self._lock = threading.Lock()
        self.stats = {"ok": 0, "error": 0, "skipped": 0}
        self._verdicts: dict[tuple[str, str], dict[str, Any]] = {}   # (symbol, bar_start) -> AI_OPINION
        self._trades: dict[str, tuple[str, str]] = {}                 # trade_id -> (symbol, entry bar_start)
        self._trade_pnl: Counter[str] = Counter()
        self.predictions = Predictions()
        self.stops = StopAdvice()
        self._prices: dict[str, deque[dict[str, Any]]] = {}
        self._ctx: dict[str, dict[str, Any]] = {}                     # symbol -> last bars / decision sent
        self._watch: dict[str, dict[str, Any]] = {}                   # symbol -> open position being watched
        self._day = ""
        self.today: dict[str, Any] = {}
        self._reset_day(self._clock().date().isoformat())

    def _reset_day(self, day: str) -> None:
        self._day = day
        self.today = {"day": day, "verdicts": Counter(), "trades_checked": 0, "right": 0, "wrong": 0, "caution": 0,
                      "no_opinion": 0, "pnl_by_verdict": Counter(),
                      "predictions": {"bar": Counter(), "trade_watch": Counter()},
                      "advice": Counter(), "advice_points_diff": 0.0, "watch_calls": 0,
                      "head_to_head": Counter()}

    def _roll_day(self) -> None:
        day = self._clock().date().isoformat()
        if day != self._day:
            self._reset_day(day)
            open_syms = {t[0] for t in self._trades.values()}
            self._verdicts = {k: v for k, v in self._verdicts.items() if k[0] in open_syms}

    # ------------------------------------------------------------------ model client
    @property
    def client(self) -> Any:
        if self._client is None:
            if genai is None:
                raise RuntimeError("google-genai SDK is not installed")
            http = types.HttpOptions(timeout=int(self.timeout_s * 1000)) if types is not None else None
            mode = os.getenv("AI_USE_VERTEX", "auto").strip().lower()
            vertex = mode in ("1", "true", "yes", "on") or (mode == "auto" and not self.api_key)
            if vertex:
                self._client = genai.Client(vertexai=True, project=self.project_id,
                                            location=os.getenv("AI_LOCATION", "global"), http_options=http)
            else:
                self._client = genai.Client(api_key=self.api_key, http_options=http)
        return self._client

    def _ask(self, prompt: str, system: str = opinion.SYSTEM, schema: dict[str, Any] = opinion.SCHEMA) -> tuple[str, dict[str, Any]]:
        cfg: Any = {"system_instruction": system, "temperature": 0.0,
                    "response_mime_type": "application/json", "response_schema": schema}
        if types is not None and hasattr(types, "GenerateContentConfig"):
            if self.thinking:
                cfg["thinking_config"] = types.ThinkingConfig(thinking_level=self.thinking)
            cfg = types.GenerateContentConfig(**cfg)
        resp = opinion.with_retry(lambda: self.client.models.generate_content(model=self.model, contents=prompt, config=cfg),
                                  sleep=self._sleep)
        text = getattr(resp, "text", None)
        if not text:
            raise ValueError("empty response")
        um = getattr(resp, "usage_metadata", None)
        usage = {k: getattr(um, k, None) for k in ("prompt_token_count", "candidates_token_count", "thoughts_token_count")} if um else {}
        return text, usage

    def _queue(self, key: dict[str, Any], fn: Callable[..., None], *args: Any) -> bool:
        with self._lock:
            if self._pending >= MAX_PENDING:
                self.stats["skipped"] += 1
                busy = {**key, "status": "SKIPPED_BUSY", "error": f"{self._pending} calls still running"}
            else:
                self._pending += 1
                busy = None
        if busy:
            self.journal.record(busy)
            return False
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ai-shadow")
        self._pool.submit(fn, key, *args)
        return True

    def _finish(self, out: dict[str, Any], t0: float) -> None:
        out["latency_ms"] = round((self._timer() - t0) * 1000)
        with self._lock:
            self._pending -= 1
        try:
            self.journal.record(out)
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s journal failed: %s", out.get("event"), exc)

    # ------------------------------------------------------------------ 1. bar check
    def submit(self, *, rec: dict[str, Any], bars: list[Any], days: list[Any], headlines: Callable[[], list[dict[str, Any]]] | None = None,
               position: dict[str, Any] | None = None, plan: dict[str, Any] | None = None,
               gem_position: dict[str, Any] | None = None) -> bool:
        """Called by the engine right after a CMV_DECISION is journaled. Returns at once; never raises."""
        if not self.enabled:
            return False
        try:
            sym = str(rec.get("symbol"))
            with self._lock:
                self._ctx[sym] = {"bars": list(bars)[-8:], "rec": dict(rec)}
            key = {"event": "AI_OPINION", "symbol": sym, "bar_start": rec.get("bar_start"), "bar_end": rec.get("bar_end"),
                   "model": self.model, "engine_action": rec.get("action"), "engine_side": rec.get("side") or "",
                   "ltp": rec.get("ltp"), "atr": rec.get("atr"), "daily": rec.get("daily"), "bar": _bar_ohlc(bars, rec)}
            return self._queue(key, self._run, rec, list(bars), list(days), headlines, position, plan, self._clock(),
                               gem_position)
        except Exception as exc:  # noqa: BLE001 - the layer must never touch the engine
            logger.warning("Gemini submit failed: %s", exc)
            return False

    def _run(self, key: dict[str, Any], rec: dict[str, Any], bars: list[Any], days: list[Any],
             headlines: Callable[[], list[dict[str, Any]]] | None, position: dict[str, Any] | None,
             plan: dict[str, Any] | None = None, made_at: datetime | None = None,
             gem_position: dict[str, Any] | None = None) -> None:
        t0 = self._timer()
        out: dict[str, Any] = dict(key)
        try:
            news: list[dict[str, Any]] = []
            if headlines is not None:
                try:
                    news = headlines() or []
                except Exception as exc:  # noqa: BLE001 - news is optional context
                    out["news_error"] = f"{type(exc).__name__}: {exc}"[:160]
            facts = opinion.build_facts(rec=rec, bars=bars, days=days, headlines=news, position=position, plan=plan,
                                        gem_position=gem_position)
            prompt = opinion.build_prompt(facts)
            out["prompt_sha"] = opinion.prompt_sha(opinion.SYSTEM, prompt)
            out["n_bars"], out["n_headlines"] = len(facts["bars_15m_oldest_first"]), len(facts["news_headlines"])
            text, usage = self._ask(prompt)
            out.update(opinion.parse(text, facts))
            out.update(status="OK", usage=usage)
            self._after_bar(out, rec, made_at or self._clock())
            self.stats["ok"] += 1
        except Exception as exc:  # noqa: BLE001 - every failure is journaled, none is raised
            out.update(status="ERROR", error=f"{type(exc).__name__}: {exc}"[:300])
            self.stats["error"] += 1
        finally:
            self._finish(out, t0)

    def _after_bar(self, out: dict[str, Any], rec: dict[str, Any], made_at: datetime) -> None:
        sym, px = str(rec.get("symbol")), rec.get("ltp")
        with self._lock:
            if px is not None:
                out["prediction_tracked"] = self.predictions.add(
                    symbol=sym, source="bar", made_at=made_at, minutes=60, price=float(px), atr=float(rec.get("atr") or 0),
                    pred=out.get("next_hour"), ref=str(rec.get("bar_start")), cmv_stance=str(out.get("engine_stance") or ""))
            w = self._watch.get(sym)
            if w and rec.get("action") == "HOLD" and px is not None:
                tid, side, stop = w["trade_id"], w["position"]["side"], float(w["position"]["stop"])
                if out.get("stance") != side:
                    out["advice_tracked"] = self.stops.add(tid, kind="EXIT_NOW", at=made_at, price=float(px), source="bar stance")
                elif out.get("suggested_stop") is not None:
                    s = float(out["suggested_stop"])
                    if (side == "LONG" and s > stop) or (side == "SHORT" and s < stop):
                        out["advice_tracked"] = self.stops.add(tid, kind="TIGHTEN", at=made_at, price=float(px), level=s,
                                                               source="bar suggested_stop")

    # ------------------------------------------------------------------ 2. live prices: scoring + trade watch
    def on_price(self, symbol: str, price: float, positions: list[dict[str, Any]], book: str = "CMV") -> None:
        """Every engine cycle with the live M1 price and the open positions of `symbol` in `book` (CMV, or GEM for the
        Gemini book: watched the same way, but prediction scoring and stop-advice tracking run only on the CMV call).
        Cheap; never raises."""
        if not self.enabled:
            return
        if book != "CMV":
            return self._on_price_book(symbol, price, positions, book)
        try:
            now = self._clock()
            checks: list[dict[str, Any]] = []
            ask: tuple[dict[str, Any], str] | None = None
            with self._lock:
                self._roll_day()
                checks = self.predictions.on_price(symbol, price, now)
                for c in checks:
                    cnt = self.today["predictions"].setdefault(c["source"], Counter())
                    cnt["expired" if c["status"] != "OK" else "checked"] += 1
                    if c["status"] == "OK":
                        cnt["direction_right"] += int(c["direction_right"])
                        cnt["inside_range"] += int(c["inside_range"])
                        cm = c.get("cmv")
                        if cm and cm.get("call"):  # CMV held a position: both made a call on the same bar
                            h = self.today["head_to_head"]
                            h["both_called"] += 1
                            h["gemini_right"] += int(c["direction_right"])
                            h["cmv_right"] += int(bool(cm["right"]))
                            if not cm["agreed_with_gemini"]:
                                h["disagreed"] += 1
                                h["gemini_right_when_disagree"] += int(c["direction_right"])
                                h["cmv_right_when_disagree"] += int(bool(cm["right"]))
                self.stops.on_price(symbol, price, now)
                q = self._prices.setdefault(symbol, deque(maxlen=PRICE_SAMPLES))
                t = now.strftime("%H:%M")
                if not q or q[-1]["t"] != t:
                    q.append({"t": t, "p": round(price, 2)})
                else:
                    q[-1]["p"] = round(price, 2)
                ask = self._watch_step(symbol, price, now, positions)
            for c in checks:
                self.journal.record(c)
            if ask:
                pos, trigger = ask
                key = {"event": "AI_TRADE_ADVICE", "book": "CMV", "symbol": symbol, "trade_id": pos["trade_id"],
                       "model": self.model, "price": round(price, 2), "trigger": trigger, "cmv_stop": pos["stop"],
                       "side": pos["side"]}
                with self._lock:
                    ctx = dict(self._ctx.get(symbol) or {})
                    recent = list(self._prices.get(symbol) or [])
                self._queue(key, self._run_trade, symbol, price, pos, trigger, recent, ctx, now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Gemini on_price failed: %s", exc)

    def _on_price_book(self, symbol: str, price: float, positions: list[dict[str, Any]], book: str) -> None:
        """Trade watch on another book's position (the Gemini book). Its advice is executed by that book's engine."""
        try:
            now = self._clock()
            with self._lock:
                self._roll_day()
                ask = self._watch_step(symbol, price, now, positions, wkey=f"{book}:{symbol}")
            if ask:
                pos, trigger = ask
                key = {"event": "AI_TRADE_ADVICE", "book": book, "symbol": symbol, "trade_id": pos["trade_id"],
                       "model": self.model, "price": round(price, 2), "trigger": trigger, "stop": pos["stop"],
                       "side": pos["side"]}
                with self._lock:
                    ctx = dict(self._ctx.get(symbol) or {})
                    recent = list(self._prices.get(symbol) or [])
                self._queue(key, self._run_trade, symbol, price, pos, trigger, recent, ctx, now, book)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Gemini on_price (%s) failed: %s", book, exc)

    def _watch_step(self, symbol: str, price: float, now: datetime, positions: list[dict[str, Any]],
                    wkey: str | None = None) -> tuple[dict[str, Any], str] | None:
        """Track the open position; return (position, trigger) when Gemini should be asked now. Caller holds the lock.
        wkey None = the CMV position of `symbol` (stop advice is tracked against CMV's exit); else another book."""
        cmv = wkey is None
        wkey = wkey or symbol
        if not positions:
            self._watch.pop(wkey, None)
            return None
        pos = positions[0]
        tid = str(pos["trade_id"])
        if cmv:
            self.stops.open(trade_id=tid, symbol=symbol, side=pos["side"], entry=float(pos["entry"]))
        w = self._watch.get(wkey)
        if w is None or w["trade_id"] != tid:
            w = self._watch[wkey] = {"trade_id": tid, "last_px": float(pos["entry"]), "last_at": now, "asks": 0,
                                     "near_stop_level": None}
        w["position"] = pos
        atr = float(pos.get("atr") or 0)
        if not self.watch or atr <= 0 or w["asks"] >= self.watch_max:
            return None
        if (now - w["last_at"]).total_seconds() < self.watch_min_s:
            return None
        moved = (price - w["last_px"]) / atr
        stop = float(pos["stop"])
        near = abs(price - stop) <= self.watch_near_stop_atr * atr
        trigger = ""
        if abs(moved) >= self.watch_move_atr:
            trigger = f"price moved {moved:+.2f} ATR since the last check ({w['last_px']:.2f} -> {price:.2f})"
        elif near and w["near_stop_level"] != stop:
            trigger = f"price {price:.2f} is within {self.watch_near_stop_atr:g} ATR of the stop {stop:.2f}"
            w["near_stop_level"] = stop
        if not trigger:
            return None
        w.update(last_px=price, last_at=now, asks=w["asks"] + 1)
        self.today["watch_calls"] += 1
        return dict(pos), trigger

    def _run_trade(self, key: dict[str, Any], symbol: str, price: float, pos: dict[str, Any], trigger: str,
                   recent: list[dict[str, Any]], ctx: dict[str, Any], made_at: datetime, book: str = "CMV") -> None:
        t0 = self._timer()
        out: dict[str, Any] = dict(key)
        system = advice_mod.SYSTEM if book == "CMV" else advice_mod.SYSTEM_GEM
        try:
            facts = advice_mod.build_facts(symbol=symbol, now=made_at.strftime("%Y-%m-%d %H:%M:%S"), price=price,
                                           position=pos, trigger=trigger, recent_prices=recent,
                                           bars=ctx.get("bars") or [], last_decision=ctx.get("rec"), owner=book)
            prompt = advice_mod.build_prompt(facts)
            out["prompt_sha"] = opinion.prompt_sha(system, prompt)
            text, usage = self._ask(prompt, system, advice_mod.SCHEMA)
            out.update(advice_mod.parse(text, facts))
            out.update(status="OK", usage=usage)
            with self._lock:
                out["prediction_tracked"] = self.predictions.add(
                    symbol=symbol, source="trade_watch", made_at=made_at, minutes=30, price=price,
                    atr=float(pos.get("atr") or 0), pred=out.get("next_30min"), ref=str(pos["trade_id"]))
                if book != "CMV":
                    pass  # executed by the Gemini book's engine from the journal; not compared with CMV's exit
                elif out["action"] == "EXIT_NOW":
                    self.stops.add(str(pos["trade_id"]), kind="EXIT_NOW", at=made_at, price=price, source="trade watch")
                elif out["action"] == "TIGHTEN_STOP":
                    self.stops.add(str(pos["trade_id"]), kind="TIGHTEN", at=made_at, price=price, level=out["new_stop"],
                                   source="trade watch")
            self.stats["ok"] += 1
        except Exception as exc:  # noqa: BLE001
            out.update(status="ERROR", error=f"{type(exc).__name__}: {exc}"[:300])
            self.stats["error"] += 1
        finally:
            self._finish(out, t0)

    # ------------------------------------------------------------------ 3. trade scorecard (journal listener)
    def on_journal(self, e: dict[str, Any]) -> None:
        """Never raises (the journal also guards listeners)."""
        ev = e.get("event")
        if ev not in ("AI_OPINION", "PAPER_OPENED", "PAPER_CLOSED"):
            return
        with self._lock:
            self._roll_day()
            if ev == "AI_OPINION" and e.get("status") == "OK":
                self._verdicts[(str(e.get("symbol")), str(e.get("bar_start")))] = e
                self.today["verdicts"][e.get("verdict")] += 1
                return
            if ev == "PAPER_OPENED" and e.get("engine") == "CMV" and e.get("trade_id"):
                self._trades[str(e["trade_id"])] = (str(e.get("symbol")), str(e.get("bar_ts")))
                return
            if ev != "PAPER_CLOSED" or str(e.get("trade_id")) not in self._trades:
                return
            tid = str(e["trade_id"])
            self._trade_pnl[tid] += float(e.get("realized_pnl_inr") or 0)
            if e.get("partial"):
                return
            sym, bar = self._trades.pop(tid)
            pnl = round(self._trade_pnl.pop(tid), 2)
            op = self._verdicts.get((sym, bar))
            verdict = op.get("verdict") if op else None
            right = None
            t = self.today
            t["trades_checked"] += 1
            if verdict is None:
                t["no_opinion"] += 1
            elif verdict == "CAUTION":
                t["caution"] += 1
            else:
                right = (verdict == "CONFIRM") == (pnl > 0)
                t["right" if right else "wrong"] += 1
            if verdict:
                t["pnl_by_verdict"][verdict] += pnl
            adv = self.stops.close(tid, float(e.get("exit_price") or 0)) if e.get("exit_price") is not None else None
            if adv:
                t["advice"][adv["result"]] += 1
                t["advice_points_diff"] = round(t["advice_points_diff"] + float(adv.get("points_diff") or 0), 2)
            check = {"event": "AI_TRADE_CHECK", "symbol": sym, "trade_id": tid, "entry_bar": bar, "pnl_inr": pnl,
                     "verdict": verdict, "ai_right": right, "exit_reason": e.get("exit_reason"), "stop_advice": adv,
                     "today": _plain(t)}
        self.journal.record(check)

    def status(self) -> dict[str, Any]:
        with self._lock:
            today = _plain(self.today)
            pending = len(self.predictions.pending)
        return {"enabled": self.enabled, "model": self.model, "pending": self._pending, **self.stats, "today": today,
                "predictions_open": pending, "watching": sorted(self._watch),
                "note": "CMV decides every trade; Gemini's verdicts, predictions and stop advice are shown and scored, never acted on"}
