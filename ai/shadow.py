"""AI live check: asks Gemini to review every closed CMV bar's decision and journals it as AI_OPINION. Never trades.

Live scorecard: the runner listens to the journal. When a CMV paper trade closes it looks up the AI's verdict on that
trade's entry bar and journals AI_TRADE_CHECK (verdict, P&L, whether the AI was right). Counts for today are in status():
  right = CONFIRM on a winner or REJECT on a loser; wrong = the opposite; CAUTION is counted apart (not right or wrong).

Off unless AI_SHADOW_ENABLED=true. The call runs on its own single worker thread, so the engine loop never waits
for the model; at most MAX_PENDING calls are queued, extra bars are journaled as SKIPPED_BUSY. Every outcome is
journaled (OK, ERROR, SKIPPED_BUSY) so the post-market score (research/ai_score.py) can count coverage honestly.

Settings (env):
  AI_SHADOW_ENABLED  false   turn the shadow on
  AI_MODEL           gemini-3.5-flash   (checked 2026-11-17: answers on Vertex in mcx01-514711; the 2.5 models return 404)
  AI_THINKING        low     Gemini 3 thinking level (low | medium | high); low answered in ~10 s in the test
  AI_TIMEOUT_S       60      HTTP timeout per call (a 15-minute bar leaves plenty of room)
  AI_USE_VERTEX      auto    true: Vertex AI (project credentials); false: Gemini API key (GEMINI_API_KEY);
                             auto: the API key when one is set, else Vertex
  AI_LOCATION        global  Vertex location
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import logging
import os
import threading
import time
from typing import Any, Callable, Final

from ai import opinion
from core.freshness import IST_TZ

logger = logging.getLogger("mcxagent.ai")

MAX_PENDING: Final[int] = 2

try:  # the SDK is in requirements.txt; tests inject a fake client
    from google import genai
    from google.genai import types
except Exception:  # pragma: no cover
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]


def _on(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


class AiShadow:
    def __init__(self, *, journal: Any, client: Any | None = None, enabled: bool | None = None, model: str | None = None,
                 project_id: str | None = None, api_key: str | None = None,
                 executor: ThreadPoolExecutor | None = None, timer: Callable[[], float] = time.monotonic) -> None:
        self.journal = journal
        self.enabled = _on("AI_SHADOW_ENABLED") if enabled is None else enabled
        self.model = model or os.getenv("AI_MODEL", "gemini-3.5-flash").strip()
        self.timeout_s = float(os.getenv("AI_TIMEOUT_S", "60"))
        self.thinking = os.getenv("AI_THINKING", "low").strip().lower()
        self.project_id = project_id
        self.api_key = api_key if api_key is not None else (os.getenv("GEMINI_API_KEY") or "").strip()
        self._client = client
        self._pool = executor
        self._timer = timer
        self._pending = 0
        self._lock = threading.Lock()
        self.stats = {"ok": 0, "error": 0, "skipped": 0}
        self._verdicts: dict[tuple[str, str], dict[str, Any]] = {}   # (symbol, bar_start) -> AI_OPINION
        self._trades: dict[str, tuple[str, str]] = {}                 # trade_id -> (symbol, entry bar_start)
        self._trade_pnl: Counter[str] = Counter()
        self._day = ""
        self.today: dict[str, Any] = {}
        self._reset_day(datetime.now(IST_TZ).date().isoformat())

    def _reset_day(self, day: str) -> None:
        self._day = day
        self.today = {"day": day, "verdicts": Counter(), "trades_checked": 0, "right": 0, "wrong": 0, "caution": 0,
                      "no_opinion": 0, "pnl_by_verdict": Counter()}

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

    def _ask(self, prompt: str) -> tuple[str, dict[str, Any]]:
        cfg: Any = {"system_instruction": opinion.SYSTEM, "temperature": 0.0,
                    "response_mime_type": "application/json", "response_schema": opinion.SCHEMA}
        if types is not None and hasattr(types, "GenerateContentConfig"):
            if self.thinking:
                cfg["thinking_config"] = types.ThinkingConfig(thinking_level=self.thinking)
            cfg = types.GenerateContentConfig(**cfg)
        resp = self.client.models.generate_content(model=self.model, contents=prompt, config=cfg)
        text = getattr(resp, "text", None)
        if not text:
            raise ValueError("empty response")
        um = getattr(resp, "usage_metadata", None)
        usage = {k: getattr(um, k, None) for k in ("prompt_token_count", "candidates_token_count", "thoughts_token_count")} if um else {}
        return text, usage

    # ------------------------------------------------------------------ engine hook
    def submit(self, *, rec: dict[str, Any], bars: list[Any], days: list[Any], headlines: Callable[[], list[dict[str, Any]]] | None = None,
               position: dict[str, Any] | None = None, plan: dict[str, Any] | None = None) -> bool:
        """Called by the engine right after a CMV_DECISION is journaled. Returns at once; never raises."""
        if not self.enabled:
            return False
        try:
            key = {"event": "AI_OPINION", "symbol": rec.get("symbol"), "bar_start": rec.get("bar_start"),
                   "bar_end": rec.get("bar_end"), "model": self.model, "engine_action": rec.get("action"),
                   "engine_side": rec.get("side") or ""}
            with self._lock:
                if self._pending >= MAX_PENDING:
                    self.stats["skipped"] += 1
                    self.journal.record({**key, "status": "SKIPPED_BUSY", "error": f"{self._pending} calls still running"})
                    return False
                self._pending += 1
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ai-shadow")
            self._pool.submit(self._run, key, rec, list(bars), list(days), headlines, position, plan)
            return True
        except Exception as exc:  # noqa: BLE001 - the shadow must never touch the engine
            logger.warning("AI shadow submit failed: %s", exc)
            return False

    def _run(self, key: dict[str, Any], rec: dict[str, Any], bars: list[Any], days: list[Any],
             headlines: Callable[[], list[dict[str, Any]]] | None, position: dict[str, Any] | None,
             plan: dict[str, Any] | None = None) -> None:
        t0 = self._timer()
        out: dict[str, Any] = dict(key)
        try:
            news: list[dict[str, Any]] = []
            if headlines is not None:
                try:
                    news = headlines() or []
                except Exception as exc:  # noqa: BLE001 - news is optional context
                    out["news_error"] = f"{type(exc).__name__}: {exc}"[:160]
            facts = opinion.build_facts(rec=rec, bars=bars, days=days, headlines=news, position=position, plan=plan)
            prompt = opinion.build_prompt(facts)
            out["prompt_sha"] = opinion.prompt_sha(opinion.SYSTEM, prompt)
            out["n_bars"], out["n_headlines"] = len(facts["bars_15m_oldest_first"]), len(facts["news_headlines"])
            text, usage = self._ask(prompt)
            out.update(opinion.parse(text, facts))
            out.update(status="OK", usage=usage)
            self.stats["ok"] += 1
        except Exception as exc:  # noqa: BLE001 - every failure is journaled, none is raised
            out.update(status="ERROR", error=f"{type(exc).__name__}: {exc}"[:300])
            self.stats["error"] += 1
        finally:
            out["latency_ms"] = round((self._timer() - t0) * 1000)
            with self._lock:
                self._pending -= 1
            try:
                self.journal.record(out)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AI_OPINION journal failed: %s", exc)

    # ------------------------------------------------------------------ live scorecard (journal listener)
    def on_journal(self, e: dict[str, Any]) -> None:
        """Never raises (the journal also guards listeners)."""
        ev = e.get("event")
        if ev not in ("AI_OPINION", "PAPER_OPENED", "PAPER_CLOSED"):
            return
        with self._lock:
            day = datetime.now(IST_TZ).date().isoformat()
            if day != self._day:
                self._reset_day(day)
                self._verdicts = {k: v for k, v in self._verdicts.items() if k[0] in {t[0] for t in self._trades.values()}}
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
            check = {"event": "AI_TRADE_CHECK", "symbol": sym, "trade_id": tid, "entry_bar": bar, "pnl_inr": pnl,
                     "verdict": verdict, "ai_right": right, "exit_reason": e.get("exit_reason"),
                     "today": {k: (dict(v) if isinstance(v, Counter) else v) for k, v in t.items()}}
        self.journal.record(check)

    def status(self) -> dict[str, Any]:
        with self._lock:
            today = {k: (dict(v) if isinstance(v, Counter) else v) for k, v in self.today.items()}
        return {"enabled": self.enabled, "model": self.model, "pending": self._pending, **self.stats, "today": today,
                "note": "CMV decides every trade; the AI verdict is shown and scored, never acted on"}
