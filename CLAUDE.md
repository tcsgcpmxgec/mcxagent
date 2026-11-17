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
- ai/shadow.py: on every closed CMV bar Gemini (Vertex, gemini-3.5-flash, thinking low) gives a verdict CONFIRM/CAUTION/REJECT,
  its own stance, stop/target view and key levels (prices must come from the facts sent). Journal AI_OPINION; when a CMV trade
  closes, AI_TRADE_CHECK scores the verdict. Off unless AI_SHADOW_ENABLED=true. Feed lines read "Gemini ...".
- ai/day_review.py: at /api/admin/daily-close Gemini reviews the live day and suggests <= 3 changes, each ONE CmvConfig setting
  in an allowed range. ai/ledger.py keeps them across days in gs://<bucket>/ai/suggestions.json.
- research/cmv_backtest.py --ledger-bucket / --review / --set: baseline vs candidate, full period + both halves + the market
  since the suggestion. CONVINCING only with more net Rs overall and in each half, no deeper drawdown, >= 20 trades.
- Owner approves on the dashboard Gemini panel (admin key). Approval records only; the owner sets CMV_* and redeploys.
- Tests: in Cloud Shell without an active gcloud account, test_live_only hangs and test_route_security fails on Google auth
  (pre-existing); run `gcloud config set account ...` first.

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
