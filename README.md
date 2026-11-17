# mcxagent: Curve + Momentum + Volatility (CMV) engine for MCX crude

Paper-trading engine for MCX CRUDEOILM (CRUDEOIL supported) on GCP Cloud Run, with live data from Kite Connect.
One rule set decides every entry, size and exit. No AI council and no LLM call is on the decision path; Gemini
is used only by the advice-only Gemini layer (`ai/`, off unless `AI_SHADOW_ENABLED=true`): it predicts and comments, it never trades.
With `GEM_ENGINE_ENABLED=true`, Gemini's own stance is paper-traded in a **separate** Gemini book (`ai/gem_engine.py`,
its own Rs 40,000 account) to measure what CMV's rules miss; CMV's account and trades never change.

## The engine (`cmv/`)

| Part | Module | Rule (defaults in `cmv/config.py`, env `CMV_*`) |
|---|---|---|
| A. Dual momentum on M1 | `cmv/momentum.py` | 15m close > MA20 > MA60 = UP (mirrored DOWN), a close beyond the previous 8-bar high/low (breakout), and the daily trend (close vs 5/20-day averages) agreeing. Not enough daily history = no trade (fail closed). |
| B. Term structure M1-M2 | `cmv/curve.py` | spread = LTP(M1) - LTP(M2), per closed bar and live. Relative, never the raw sign: `zscore` (vs rolling mean/std), `carry` (spread + theoretical carry, M1 x rate x days between expiries / 365, in ATR), or `carrymom` (vs the mean of the last 10 daily spreads, in ATR; default). Long only when tight/tightening, short only when loose/loosening, otherwise flat with the reason logged. |
| C. Volatility sizing and exits | `cmv/sizing.py`, `cmv/decision.py` | lots = floor(capital x MAX_RISK_FRACTION / (2 x ATR x multiplier)); CRUDEOIL x100, CRUDEOILM x10; under 1 lot = skip. Stop 2 ATR, trailing stop 3 ATR behind the best price, exit on a trend flip or the curve turning against the trade. Optional staged targets `CMV_TARGETS_ATR` (e.g. `1,2,3`): each target closes a share of the lots, the last closes the rest; off by default. |
| Rollover | `cmv/contracts.py` | M1/M2 from the Kite instruments dump (expiry never hard-coded); 5 trading days before M1 expiry the next contract becomes M1. Rolls are journaled (`CURVE_ROLL`). The same rule resolves the active contract everywhere (`data_feed.py`). |
| One rule set | `cmv/decision.py` | `on_bar` (each closed 15m bar: ENTER / EXIT / HOLD / BLOCK / SKIP / NONE with a reason) and `on_price` (every live price: stop and trail). The live runner and the backtest call these same functions. |

Hard limits (`core/risk_limits.py`): `MAX_RISK_FRACTION` (sizing), `MAX_DAILY_LOSS_FRACTION` (realized + open loss for the
day closes everything and blocks new entries), one position at a time, `TRADING_KILL_SWITCH`. Entries 09:30-22:45 IST,
flat at 23:15 IST.

## Data flow

```
Kite WebSocket (M1, M2 LTP; REST quote fallback, freshness checked)   cmv/ticks.py
  -> every 5 s: MTM, daily-loss stop, 23:15 flatten, stop + ATR trail  engine_runner._manage -> cmv.decision.on_price
  -> each closed 15m bar: Kite candles for M1, M2 (+ daily)            engine_runner._decide_bar
       -> cmv.decision.on_bar (momentum, curve, sizing, limits)
       -> core.paper_trader (fill with slippage, costs on close) -> Redis ledger
       -> journal: CMV_DECISION (reason, trend, spread, curve, ATR, lots), CURVE_BAR (M1, M2, spread, curve signal)
```

Every decision, skip, block and exit is in the GCS journal (`journal/YYYY-MM-DD/*.jsonl`). The daily close job stores
M1, M2 and M3 history and writes the post-market report with the day's curve series (`reports/post/DATE.json`).

## Backtest

```
python3 -m research.cmv_backtest --m1 CRUDEOILM26NOVFUT.parquet --m2 CRUDEOILM26DECFUT.parquet \
    --m1-expiry 2026-11-19 --m2-expiry 2026-12-18 --long-start 2026-08-10 \
    --out cmv_backtest.json --bucket mcx01-514711-mcx-history --project mcx01-514711
```

Runs on the same data and period: A momentum only; B momentum + curve (zscore, carry, carrymom); C B + vol sizing.
Reports trades, win rate, average win/loss in points, profit factor, max drawdown, and the trades the curve filter
blocked with what they would have made. `--bucket` stores the report for the dashboard's backtest panel; the
watchdog panel (`/api/v1/watchdog`) compares live paper results with the backtest run matching the live config.

## Endpoints added/removed

Added: `GET /api/v1/backtest/report`, `GET /api/v1/watchdog`. Removed: `/api/council/*`, `/pubsub/candles`,
`/api/backtest/run` (old engine).

## Tests

`python3 -m unittest discover -s tests -t .`

## Deploy

Manual, by the owner, from Cloud Shell after reviewing the PR and the Kite login (see CLAUDE.md).
