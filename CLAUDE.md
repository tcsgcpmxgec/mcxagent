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

## Engine order today (see quant_engine.py, engine_runner.py, core/paper_trader.py)
closed 5-minute bars -> fast trend (core/trend.py) -> levels (core/levels.py), merged into zones when ENGINE_LEVEL_MODE=zones
-> plan (stop/target by ENGINE_PLAN_MODE: levels | points | atr) or range bounce when trend is NEUTRAL (core/range_mode.py,
ENGINE_RANGE_MODE=on) -> candle filter (core/candles.py, includes a VWAP "stretched" rule, ENGINE_MAX_EXTENSION_ATR)
-> price-action patterns (core/price_action.py, gate off unless ENGINE_PRICE_ACTION=confirm) -> paper trader sizing and limits
-> council runs (agents/council_orchestrator.py) but does NOT gate paper entries; it tags and controls alerts.
Open trades are managed every 5 s (core/trade_manager.py; TRAIL_MODE=points: breakeven +8, trail 12 pts after +20, give-back exit).

## Known problems (2026-11-16)
- VWAP "stretched" rule blocked every long entry in a 70-point trend day; it repeats what the plan geometry already protects.
- The trend read stayed BULLISH through a 30-point reversal; nothing takes a short on a structure shift against a lagging trend.
- Council Quant Analyst rejects any NEUTRAL/chop trade, so range trades are never council-approved.
- Rules are repeated in several places (trend not neutral, expectancy, reward:risk, risk cap). Plan: one clean order, each rule once.
- CRUDEOIL and CRUDEOILM are analysed twice with identical results; one is enough.
- News feed (Google News RSS) fails intermittently; core/news.py now keeps headlines for 30 min after a failed fetch.
- Stored history is 5-minute only, about 6 months. Costs are about 7-8 points per round trip and are unverified against Kite calculators.

## Useful commands
Tests: `python3 -m pytest -q`
Backtest sets (slow; run in the background): `nohup python3 -m research.replay --symbol CRUDEOILM --bucket mcx01-514711-mcx-history --project mcx01-514711 --sweep --sweep-set live --out live.json > live.out 2>&1 &`
(sets: main, scalp, pa, range, live). Add `TRAIL_MODE=points` in front to include the points trail.
Deploy: `gcloud builds submit --config cloudbuild.yaml --project mcx01-514711 --region asia-south1 .` then
`gcloud run services update mcxagent-quant-council --project mcx01-514711 --region asia-south1 --update-env-vars KEY=VALUE`
Journal: `gsutil -m cp "gs://mcx01-514711-mcx-history/journal/YYYY-MM-DD/*.jsonl" ~/j/` (CYCLE_EVALUATED has quant, agents, council, paper_note).

## Open work, in the owner's priority order
1. Score every rejected plan in the day's journal against later prices; decide stretch-rule and entry changes from that.
2. Replace the VWAP stretch rule; add a reversal (structure shift) setup; unify duplicated rules; make the council an active, fast, deterministic gate that understands range trades.
3. Faster entries: armed setups checked every 2-5 s; later 1-minute bars (needs daily storage first).
4. Dashboard: backtest report panel and a watchdog (live vs backtest). 5. Proxy history from open-source WTI x USDINR (kept separate from real MCX data).
