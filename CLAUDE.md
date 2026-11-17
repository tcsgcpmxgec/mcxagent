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
