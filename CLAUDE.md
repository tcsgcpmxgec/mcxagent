# mcxagent: notes for Claude Code

Owner: Navaneeth (Coimbatore, India). Works from a browser and Cloud Shell only. Deploys manually.
This file is a hand-off from a long chat session. Read it first, then the code.

## What this is
MCX crude oil (CRUDEOIL / CRUDEOILM) quant engine plus a rule-based "council", running on GCP Cloud Run
(service `mcxagent-quant-council`, project `mcx01-514711`, region `asia-south1`). Kite Connect for data.
PAPER trading only (no real money, Rs 20,000 paper account). Runtime LLM is Gemini on Vertex; it is a non-binding audit.
History + decision journal live in GCS bucket `mcx01-514711-mcx-history` (`journal/YYYY-MM-DD/*.jsonl`).

## Rules the owner set
- Live Kite data only. No invented numbers. Fail closed.
- No rule changes during a live session unless he asks. Merge to `main` only when he says so; deploy is his, from Cloud Shell.
- Evidence before changes: backtest on stored history, then live paper results and the daily shadow report.
- Do not put secrets in chat or files. The admin key and Kite API secret were exposed earlier; rotation is pending.
- Honest reporting: say plainly when something is untested or a result is too small to trust.

## Engine today (2026-11-17, branch cmv-engine): Curve + Momentum + Volatility, see README.md
One rule set in cmv/decision.py, used by engine_runner.py (live) and research/cmv_backtest.py (backtest).
The old quant engine, trend/levels/range/candle/price-action/mtf rules, trade manager and the AI council were deleted
(git history keeps them). No LLM call on the decision path. Risk limits: MAX_RISK_FRACTION, MAX_DAILY_LOSS_FRACTION,
one position, kill switch (cooldown, max trades/day and consecutive-loss limits were removed on the owner's instruction).

## Rule books (branch research, live since 2026-11-18, RULEBOOKS_ENABLED=true)
rulebooks/signals.py (pure rules), rulebooks/live.py (runner, own paper books mcx:paper:rej:* and mcx:paper:ses:*, 1 lot,
Rs 40,000 each), rulebooks/chart.py (dashboard 'Rule books chart': ranges, levels, HH/HL/LH/LL swings, signals, trades).
- rej: rejection rule (2 ATR move, >= 30% wick at a new day extreme, close past it within 4 candles), stop day extreme, hold to 23:15.
- ses: Europe breaks the India range (09:00-13:30) 13:30-18:30, stop day extreme, extended targets every 1x range,
  candle exit after 3 ATR. No filters between the rules (owner's choice). Parity: research/rulebooks_parity.py.
- eia (added 2026-11-18, paper, NOT backtested on MCX): Wednesdays, follow the first half-hour after the EIA release
  (21:00 IST winter / 20:00 US summer time) at its close; stop at that half-hour's opposite extreme, no target, 23:15.
  Own book mcx:paper:eia:*. Default RULEBOOKS_BOOKS is now rej,ses,eia.
- API: GET /api/rulebooks/status, GET /api/v1/rulebooks/chart?day=YYYY-MM-DD.
- Next books and filters, with research evidence and build order: docs/edge_catalog.md (read it before adding a book).

## Gemini: DISABLED 2026-11-18 (owner: not useful). AI_SHADOW_ENABLED=false, GEM_ENGINE_ENABLED=false, panel removed
from the dashboard. The code below is dormant; the notes are kept for history.

## Gemini layer (branch research, 2026-11-17): advice only, never trades
Main job: predict and advise on CMV's live decisions and stops; rule changes only when really required.
- ai/shadow.py (AI_SHADOW_ENABLED, default off; Vertex gemini-3.5-flash, thinking low, retries on 429/503/504):
  bar check on every closed CMV bar (verdict CONFIRM/CAUTION/REJECT, stance, next-hour direction + high/low, suggested stop,
  key levels from the facts) -> AI_OPINION; trade watch between bars while a CMV position is open (asks again after a
  0.5 ATR move or near the stop: HOLD/TIGHTEN_STOP/EXIT_NOW + 30-minute prediction) -> AI_TRADE_ADVICE.
- ai/tracker.py scores live: AI_PREDICTION_CHECK (direction right, inside range) and, in AI_TRADE_CHECK, the entry verdict
  plus "exit where Gemini's first acting stop/exit advice said vs CMV's exit" (fills at the level, partials not modelled).
- ai/day_review.py at /api/admin/daily-close: feedback on the day, CMV's stops, Gemini's own calls; change_required defaults
  false, a suggestion needs evidence on >= 2 of the day's bars and must be ONE CmvConfig setting in range.
  ai/ledger.py keeps suggestions in gs://<bucket>/ai/suggestions.json.
- research/cmv_backtest.py --ledger-bucket / --review / --set: CONVINCING only with more net Rs overall and in each half,
  no deeper drawdown, >= 20 trades; plus the result on the market since the suggestion. research/ai_score.py: multi-day score.
- Owner approves on the dashboard Gemini panel (admin key). Approval records only; the owner sets CMV_* and redeploys.
- GCP (done 2026-11-17): mcx-quant-runner has roles/aiplatform.user; aiplatform + generativelanguage APIs enabled.
- Tests: Cloud Shell needs an active gcloud account, else test_live_only hangs and test_route_security fails on auth.

## Gemini paper book (branch research, 2026-11-17): Gemini trades its own SEPARATE paper account
Owner's intent: catch profit CMV's rules miss and stops Gemini could avoid. Not an independent test (Gemini sees CMV).
- ai/gem_engine.py (GEM_ENGINE_ENABLED, default off; needs AI_SHADOW_ENABLED): reads AI_OPINION (stance, confidence,
  trade_stop, cmv_missing) and AI_TRADE_ADVICE book=GEM from the journal on the engine's 5 s cycle. Code checks and sizes:
  confidence >= GEM_MIN_CONFIDENCE 0.6, stop 0.5-3 ATR on the protective side of the LIVE price, answer <= 180 s after the
  bar, CMV's entry window, one position, kill switch, daily loss of the Gemini book; lots by cmv.sizing capped by GEM_MAX_LOTS 1.
  Exits: stop (code), stance change/FLAT on the next bar, trade-watch EXIT_NOW / TIGHTEN_STOP (never widened), 23:15 flatten.
- Entry rules added after 17 Nov (4 trades, 4 losses, flip-flops in a range; from one day, NOT backtested): with the
  daily trend only (GEM_REQUIRE_DAILY), same stance 2 bars in a row (GEM_CONFIRM_BARS), no buying a big bar's top 25% /
  selling its bottom 25% (GEM_NO_CHASE_PCT, GEM_CHASE_RANGE_ATR), no entry after GEM_LAST_ENTRY 22:30.
- Own ledger: MemorystoreRedisClient(book="gem") -> mcx:paper:gem:* with GEM_PAPER_CAPITAL_INR (40000). CMV's mcx:paper:*
  keys, limits and trades are untouched. Trades tagged gem|CMV_MISSED|AGAINST_CMV|SAME_AS_CMV|side; GEM_DECISION journaled.
- Dashboard Gemini panel: Gemini paper book table by relation + CMV over the same period; TOO EARLY under 30 trades.

## Known limits (2026-11-17)
- Curve evidence is thin: stored M1+M2 overlap only 19 Oct - 11 Nov 2026 (about 17 sessions). The daily job now stores
  M1, M2 and M3 so the curve history grows every day. Momentum alone: 62 liquid sessions.
- Paper capital is PAPER_CAPITAL_INR (default Rs 20,000). At Rs 40,000 the margin assumption (core/costs.py) allows up
  to 3 CRUDEOILM lots. CRUDEOIL (x100) still rarely fits the risk cap.
- MAX_RISK_FRACTION defaults to 0.02 in code; with 2 ATR stops that is usually under 1 lot. Live env sets 0.05.
- KiteTicker cannot restart inside one process: after a new daily login the engine runs on REST quotes until a restart.
- Costs are about 7-8 points per round trip and are unverified against Kite calculators.

## Useful commands
Tests: `python3 -m unittest discover -s tests -t .` (pytest is not installed in Cloud Shell)
Backtest: see README.md (research/cmv_backtest.py; --variants for the fine-tuning runs).
Deploy: `gcloud builds submit --config cloudbuild.yaml --project mcx01-514711 --region asia-south1 .` then
`gcloud run services update mcxagent-quant-council --project mcx01-514711 --region asia-south1 --update-env-vars KEY=VALUE`
Journal: `gsutil -m cp "gs://mcx01-514711-mcx-history/journal/YYYY-MM-DD/*.jsonl" ~/j/` (CMV_DECISION, CURVE_BAR, PAPER_*).

## Open work, in the owner's priority order
1. Live paper test of the CMV engine; compare with the backtest on the watchdog panel; daily post-market curve report.
2. Re-run research/cmv_backtest.py as M1/M2/M3 history accumulates; choose the spread method on that evidence.
3. Backfill continuous daily history from Kite for a longer daily-bias test.
