# Rejected plans scored against later prices: 2026-11-16 (CRUDEOILM)

Read-only analysis of the decision journal `gs://mcx01-514711-mcx-history/journal/2026-11-16/`.
No code or settings were changed. Reproduce with:

```
gsutil -m cp "gs://mcx01-514711-mcx-history/journal/2026-11-16/*.jsonl" ~/j/
python3 -I analysis/score_rejections_2026-11-16.py ~/j --json scored.json
```

**Headline:** on this one morning (an up-move, then a reversal), the "no room" rule and the
candle filters blocked longs that mostly would have paid, the short-side blocks saved money until
about 11:55, and "trend is bullish" then blocked the reversal short. One half-day on one trending
move is far too little to justify a rule change.

## Data

- 386 journal files, 337 CRUDEOILM `CYCLE_EVALUATED` cycles with a live `ltp`.
- The Kite session was expired from 09:00 to 09:48 (`CYCLE_BLOCKED`, `SESSION_EXPIRED`), so prices run
  only from **09:49:34 to 12:44:57**. `ltp` range 8315 to 8421. Median gap between samples 21 s, longest 65 s.
- Cycles run about every 20 s, so the same 5-minute bar's plan repeats many times. 674 side-plans were
  scored in all (76 distinct bar + side + rule combinations).

## Assumptions (stop, target, fills, costs)

- **Fill:** the same rule as `core/paper_trader.py`: entry = cycle `ltp` + 1 point (long) or − 1 point (short).
  The plan's own `entry` field is the bar close, which can differ from `ltp` at the time of the cycle.
- **Stop and target:** the plan's own absolute `stop` and `target` from `candidate_plans`.
  Today's plans used a 30-point stop and a 50-point target from the bar close.
- **"No room" rejections** record no entry, stop or target. They are scored with an **estimate**:
  stop 30 points and target 50 points from the cycle `ltp` (the geometry the other plans used today).
  These rows are labelled "(estimate)" and are not a measurement of the real plan.
- **Path:** each later `ltp` sample within 60 minutes, in order. **Stop-first:** at each sample the
  stop is checked before the target. Stop exits lose another 1 point of slippage; targets fill exactly.
- **No exit within 60 minutes:** marked at the last `ltp` in the window (`TIME`).
- **Window cut short by the end of the journal (12:44:57):** marked at the last price and flagged
  `INCOMPLETE`. That covers every plan after about 11:45. These are left out of the "complete" net totals.
- **No later prices** (the final cycle, 12:44:57): `NO_LATER_PRICES`, not scored (2 rows). A fill already beyond the stop or target would be `INVALID_GEOMETRY`; there were none today.
- **Costs:** net = gross − 7.5 points, the CLAUDE.md estimate of 7-8 points per round trip. Unverified against Kite.
- Each plan is scored on its own. In reality the paper trader holds one position at a time, so
  overlapping plans could not all have been taken.

## Results by rule, one plan per bar (main table)

The first cycle that saw each bar + side + rule. "Gross" includes incomplete windows;
"Net (complete)" uses only plans with a full 60-minute window.

| Side | Rule | Plans | Target | Stop | Timed out | Incomplete | Gross pts | Net pts (complete) | Net pts (all) |
|---|---|--:|--:|--:|--:|--:|--:|--:|--:|
| LONG | no room: nearest SWING_HIGH gives nR (min n) (estimate, 30/50) | 13 | 5 | 0 | 8 | 0 | +369.0 | +271.5 | +271.5 |
| LONG | candle filter: stretched n ATR above VWAP (chasing) | 8 | 3 | 2 | 0 | 3 | +41.0 | +44.5 | -19.0 |
| LONG | no room: nearest SWING_LOW gives nR (min n) (estimate, 30/50) | 7 | 1 | 0 | 6 | 0 | +214.0 | +161.5 | +161.5 |
| LONG | candle filter: signal bar closed in the lower half of its range (n) | 7 | 2 | 1 | 0 | 4 | +32.0 | +47.5 | -20.5 |
| LONG | candle filter: rejected at resistance n (upper wick n% of the bar) | 2 | 1 | 0 | 0 | 1 | +47.0 | +41.5 | +32.0 |
| LONG | no room: nearest CPR_BC gives nR (min n) (estimate, 30/50) | 1 | 1 | 0 | 0 | 0 | +49.0 | +41.5 | +41.5 |
| SHORT | trend is bullish | 17 | 0 | 8 | 0 | 9 | -86.0 | -323.0 | -213.5 |
| SHORT | no room: nearest SWING_HIGH gives nR (min n) (estimate, 30/50) | 11 | 0 | 7 | 4 | 0 | -239.0 | -321.5 | -321.5 |
| SHORT | no room: nearest SWING_LOW gives nR (min n) (estimate, 30/50) | 10 | 0 | 7 | 3 | 0 | -258.0 | -333.0 | -333.0 |

## What it says

| Rule | Verdict today | Why |
|---|---|---|
| LONG "no room" (min 1.5 R to nearest level) | **Cost profit** (estimate) | Blocked longs on every bar 09:40-11:20 while reporting 0.05-0.37 R; the "nearest level" was usually a few points away. No estimated long was stopped. |
| LONG VWAP stretched | **Mixed, about flat** | 11:15-11:40 it blocked three longs that hit target (+58, +46, +45 gross). At 12:00 and 12:05 (5.3-5.6 ATR stretched) it blocked two that would have been stopped (−35, −32). |
| LONG lower-half close | Cost a little | 3 complete: 2 targets, 1 stop (12:10). |
| LONG rejected at resistance | Cost a little | 1 complete: target. |
| SHORT "trend is bullish" | **Saved money until 11:55, then cost** | All 8 complete shorts (11:15-11:50) were stopped. From 11:55 it blocked every reversal short; each of those incomplete windows was in profit at 12:44. |
| SHORT "no room" | Saved money (estimate) | 14 of 21 estimated shorts stopped, the rest timed out at a loss. |

## Best missed trades

**Best missed long:** cycle 11:23:01 (11:15 bar). ltp 8348, fill 8349, stop 8335, target 8415.
Hit target at **12:03:10**: +66 gross, **+58.5 net**. Worst move against it −5.
Blocked by: candle filter, stretched 3.4 ATR above VWAP. (The plan's own entry was 8365, the bar close;
price had pulled back to 8348 by this cycle.)

**Best missed short:** cycle 12:10:42 (12:05 bar). ltp 8421, fill 8420, stop 8450, target 8370.
Neither hit by 12:44:57 (window incomplete): marked at 8377, +43 gross, **+35.5 net**.
Best move +45, never against the entry. Blocked by: "trend is bullish". This is the reversal the
lagging trend read missed.

## Limits

- One morning (09:49-12:44) on one market move. Longs were bound to look good and shorts bad.
- "No room" rows use an estimated 30/50 geometry, not the real plan.
- Every plan after about 11:45 has a cut-short window (`INCOMPLETE`), including the best short.
- `ltp` is sampled every ~20-65 s, not every tick, so brief touches of a stop or target can be missed.
- Overlapping plans are scored independently; the paper trader would hold only one position.
- Costs are an unverified estimate.
- Next step: rerun on more days, and on a full session once the afternoon is journaled, before changing any rule.

## Results by rule, every cycle

The same plan is counted once per cycle (many times per bar), so sizes are inflated. Shown for completeness.

| Side | Rule | Plans | Target | Stop | Timed out | Incomplete | Gross pts | Net pts (complete) | Net pts (all) |
|---|---|--:|--:|--:|--:|--:|--:|--:|--:|
| LONG | candle filter: stretched n ATR above VWAP (chasing) | 109 | 39 | 27 | 0 | 43 | +388.0 | +604.0 | -429.5 |
| LONG | candle filter: signal bar closed in the lower half of its range (n) | 97 | 27 | 14 | 0 | 56 | +538.0 | +768.5 | -189.5 |
| LONG | no room: nearest SWING_HIGH gives nR (min n) (estimate, 30/50) | 61 | 29 | 0 | 32 | 0 | +1872.0 | +1414.5 | +1414.5 |
| LONG | no room: nearest SWING_LOW gives nR (min n) (estimate, 30/50) | 33 | 6 | 0 | 27 | 0 | +1008.0 | +760.5 | +760.5 |
| LONG | candle filter: rejected at resistance n (upper wick n% of the bar) | 28 | 14 | 0 | 0 | 13 | +664.0 | +592.0 | +461.5 |
| LONG | no room: nearest CPR_BC gives nR (min n) (estimate, 30/50) | 9 | 9 | 0 | 0 | 0 | +441.0 | +373.5 | +373.5 |
| SHORT | trend is bullish | 234 | 0 | 109 | 0 | 124 | -1207.0 | -3986.5 | -2954.5 |
| SHORT | no room: nearest SWING_HIGH gives nR (min n) (estimate, 30/50) | 57 | 0 | 40 | 17 | 0 | -1385.0 | -1812.5 | -1812.5 |
| SHORT | no room: nearest SWING_LOW gives nR (min n) (estimate, 30/50) | 46 | 0 | 32 | 14 | 0 | -1205.0 | -1550.0 | -1550.0 |

## All scored plans (674 rows, by time)

"(estimate)" marks a "no room" row scored with the 30/50 estimate. Net is blank when the plan could not be scored.

| Time | Bar | Side | Rule | ltp | Entry (fill) | Stop | Target | Outcome | Exit | Exit time | Net pts |
|---|---|---|---|--:|--:|--:|--:|---|--:|---|--:|
| 09:49:34 | 09:40 | LONG | no room: nearest SWING_HIGH gives 0.10R (min 1.5) (estimate) | 8335 | 8336 | 8305 | 8385 | TIME | 8321 | 10:49:02 | -22.5 |
| 09:49:34 | 09:40 | SHORT | no room: nearest SWING_HIGH gives 0.15R (min 1.5) (estimate) | 8335 | 8334 | 8365 | 8285 | TIME | 8321 | 10:49:02 | +5.5 |
| 09:49:46 | 09:40 | LONG | no room: nearest SWING_HIGH gives 0.10R (min 1.5) (estimate) | 8333 | 8334 | 8303 | 8383 | TIME | 8321 | 10:49:02 | -20.5 |
| 09:49:46 | 09:40 | SHORT | no room: nearest SWING_HIGH gives 0.15R (min 1.5) (estimate) | 8333 | 8332 | 8363 | 8283 | TIME | 8321 | 10:49:02 | +3.5 |
| 09:50:47 | 09:45 | LONG | no room: nearest SWING_HIGH gives 0.20R (min 1.5) (estimate) | 8335 | 8336 | 8305 | 8385 | TIME | 8333 | 10:50:03 | -10.5 |
| 09:50:47 | 09:45 | SHORT | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8335 | 8334 | 8365 | 8285 | TIME | 8333 | 10:50:03 | -6.5 |
| 09:51:49 | 09:45 | LONG | no room: nearest SWING_HIGH gives 0.20R (min 1.5) (estimate) | 8334 | 8335 | 8304 | 8384 | TIME | 8329 | 10:51:05 | -13.5 |
| 09:51:49 | 09:45 | SHORT | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8334 | 8333 | 8364 | 8284 | TIME | 8329 | 10:51:05 | -3.5 |
| 09:52:50 | 09:45 | LONG | no room: nearest SWING_HIGH gives 0.20R (min 1.5) (estimate) | 8332 | 8333 | 8302 | 8382 | TIME | 8324 | 10:52:06 | -16.5 |
| 09:52:50 | 09:45 | SHORT | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8332 | 8331 | 8362 | 8282 | TIME | 8324 | 10:52:06 | -0.5 |
| 09:53:51 | 09:45 | LONG | no room: nearest SWING_HIGH gives 0.20R (min 1.5) (estimate) | 8336 | 8337 | 8306 | 8386 | TIME | 8324 | 10:53:07 | -20.5 |
| 09:53:51 | 09:45 | SHORT | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8336 | 8335 | 8366 | 8286 | TIME | 8324 | 10:53:07 | +3.5 |
| 09:54:52 | 09:45 | LONG | no room: nearest SWING_HIGH gives 0.20R (min 1.5) (estimate) | 8330 | 8331 | 8300 | 8380 | TIME | 8330 | 10:54:08 | -8.5 |
| 09:54:52 | 09:45 | SHORT | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8330 | 8329 | 8360 | 8280 | TIME | 8330 | 10:54:08 | -8.5 |
| 09:55:53 | 09:50 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8329 | 8330 | 8299 | 8379 | TIME | 8332 | 10:55:10 | -5.5 |
| 09:55:53 | 09:50 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8329 | 8328 | 8359 | 8279 | TIME | 8332 | 10:55:10 | -11.5 |
| 09:56:55 | 09:50 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8332 | 10:56:11 | -0.5 |
| 09:56:55 | 09:50 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8332 | 10:56:11 | -16.5 |
| 09:57:56 | 09:50 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8323 | 8324 | 8293 | 8373 | TIME | 8331 | 10:57:13 | -0.5 |
| 09:57:56 | 09:50 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8323 | 8322 | 8353 | 8273 | TIME | 8331 | 10:57:13 | -16.5 |
| 09:58:57 | 09:50 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8332 | 10:58:14 | -0.5 |
| 09:58:57 | 09:50 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8332 | 10:58:14 | -16.5 |
| 09:59:58 | 09:50 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8317 | 8318 | 8287 | 8367 | TIME | 8333 | 10:59:15 | +7.5 |
| 09:59:58 | 09:50 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8317 | 8316 | 8347 | 8267 | TIME | 8333 | 10:59:15 | -24.5 |
| 10:01:00 | 09:55 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8321 | 8322 | 8291 | 8371 | TIME | 8338 | 11:00:16 | +8.5 |
| 10:01:00 | 09:55 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8321 | 8320 | 8351 | 8271 | TIME | 8338 | 11:00:16 | -25.5 |
| 10:02:01 | 09:55 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8317 | 8318 | 8287 | 8367 | TIME | 8338 | 11:01:18 | +12.5 |
| 10:02:01 | 09:55 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8317 | 8316 | 8347 | 8267 | TIME | 8338 | 11:01:18 | -29.5 |
| 10:03:02 | 09:55 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8331 | 11:02:19 | -1.5 |
| 10:03:02 | 09:55 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8331 | 11:02:19 | -15.5 |
| 10:04:03 | 09:55 | LONG | no room: nearest SWING_HIGH gives 0.05R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8333 | 11:03:20 | +0.5 |
| 10:04:03 | 09:55 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8333 | 11:03:20 | -17.5 |
| 10:05:04 | 10:00 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8319 | 8320 | 8289 | 8369 | TIME | 8330 | 11:04:21 | +2.5 |
| 10:05:04 | 10:00 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8319 | 8318 | 8349 | 8269 | TIME | 8330 | 11:04:21 | -19.5 |
| 10:06:06 | 10:00 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8333 | 11:05:23 | +0.5 |
| 10:06:06 | 10:00 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8333 | 11:05:23 | -17.5 |
| 10:07:07 | 10:00 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8315 | 8316 | 8285 | 8365 | TIME | 8330 | 11:06:25 | +6.5 |
| 10:07:07 | 10:00 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8315 | 8314 | 8345 | 8265 | TIME | 8330 | 11:06:25 | -23.5 |
| 10:08:08 | 10:00 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8318 | 8319 | 8288 | 8368 | TIME | 8338 | 11:07:26 | +11.5 |
| 10:08:08 | 10:00 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8318 | 8317 | 8348 | 8268 | TIME | 8338 | 11:07:26 | -28.5 |
| 10:09:10 | 10:00 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8339 | 11:08:27 | +6.5 |
| 10:09:10 | 10:00 | SHORT | no room: nearest SWING_LOW gives 0.11R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8339 | 11:08:27 | -23.5 |
| 10:10:11 | 10:05 | LONG | no room: nearest SWING_LOW gives 0.17R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8336 | 11:09:28 | +3.5 |
| 10:10:11 | 10:05 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8336 | 11:09:28 | -20.5 |
| 10:11:12 | 10:05 | LONG | no room: nearest SWING_LOW gives 0.17R (min 1.5) (estimate) | 8321 | 8322 | 8291 | 8371 | TIME | 8329 | 11:10:30 | -0.5 |
| 10:11:12 | 10:05 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8321 | 8320 | 8351 | 8271 | TIME | 8329 | 11:10:30 | -16.5 |
| 10:12:13 | 10:05 | LONG | no room: nearest SWING_LOW gives 0.17R (min 1.5) (estimate) | 8318 | 8319 | 8288 | 8368 | TIME | 8324 | 11:11:31 | -2.5 |
| 10:12:13 | 10:05 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8318 | 8317 | 8348 | 8268 | TIME | 8324 | 11:11:31 | -14.5 |
| 10:13:14 | 10:05 | LONG | no room: nearest SWING_LOW gives 0.17R (min 1.5) (estimate) | 8320 | 8321 | 8290 | 8370 | TIME | 8329 | 11:12:33 | +0.5 |
| 10:13:14 | 10:05 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8320 | 8319 | 8350 | 8270 | TIME | 8329 | 11:12:33 | -17.5 |
| 10:14:16 | 10:05 | LONG | no room: nearest SWING_LOW gives 0.17R (min 1.5) (estimate) | 8323 | 8324 | 8293 | 8373 | TIME | 8332 | 11:13:34 | +0.5 |
| 10:14:16 | 10:05 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8323 | 8322 | 8353 | 8273 | TIME | 8332 | 11:13:34 | -17.5 |
| 10:15:17 | 10:10 | LONG | no room: nearest SWING_LOW gives 0.12R (min 1.5) (estimate) | 8325 | 8326 | 8295 | 8375 | TIME | 8340 | 11:14:35 | +6.5 |
| 10:15:17 | 10:10 | SHORT | no room: nearest SWING_HIGH gives 0.12R (min 1.5) (estimate) | 8325 | 8324 | 8355 | 8275 | TIME | 8340 | 11:14:35 | -23.5 |
| 10:16:18 | 10:10 | LONG | no room: nearest SWING_LOW gives 0.12R (min 1.5) (estimate) | 8325 | 8326 | 8295 | 8375 | TIME | 8339 | 11:15:36 | +5.5 |
| 10:16:18 | 10:10 | SHORT | no room: nearest SWING_HIGH gives 0.12R (min 1.5) (estimate) | 8325 | 8324 | 8355 | 8275 | TIME | 8339 | 11:15:36 | -22.5 |
| 10:17:19 | 10:10 | LONG | no room: nearest SWING_LOW gives 0.12R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8337 | 11:16:37 | +4.5 |
| 10:17:19 | 10:10 | SHORT | no room: nearest SWING_HIGH gives 0.12R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8337 | 11:16:37 | -21.5 |
| 10:18:21 | 10:10 | LONG | no room: nearest SWING_LOW gives 0.12R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8352 | 11:17:39 | +19.5 |
| 10:18:21 | 10:10 | SHORT | no room: nearest SWING_HIGH gives 0.12R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8352 | 11:17:39 | -36.5 |
| 10:19:22 | 10:10 | LONG | no room: nearest SWING_LOW gives 0.12R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8351 | 11:18:40 | +18.5 |
| 10:19:22 | 10:10 | SHORT | no room: nearest SWING_HIGH gives 0.12R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | TIME | 8351 | 11:18:40 | -35.5 |
| 10:20:24 | 10:15 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8320 | 8321 | 8290 | 8370 | TIME | 8364 | 11:19:41 | +35.5 |
| 10:20:24 | 10:15 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8320 | 8319 | 8350 | 8270 | STOP | 8351 | 11:17:39 | -39.5 |
| 10:21:25 | 10:15 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8327 | 8328 | 8297 | 8377 | TIME | 8356 | 11:21:08 | +20.5 |
| 10:21:25 | 10:15 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8327 | 8326 | 8357 | 8277 | STOP | 8358 | 11:19:41 | -39.5 |
| 10:22:26 | 10:15 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8323 | 8324 | 8293 | 8373 | TIME | 8350 | 11:22:19 | +18.5 |
| 10:22:26 | 10:15 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8323 | 8322 | 8353 | 8273 | STOP | 8354 | 11:19:41 | -39.5 |
| 10:23:28 | 10:15 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8323 | 8324 | 8293 | 8373 | TIME | 8353 | 11:23:23 | +21.5 |
| 10:23:28 | 10:15 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8323 | 8322 | 8353 | 8273 | STOP | 8354 | 11:19:41 | -39.5 |
| 10:24:29 | 10:15 | LONG | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8320 | 8321 | 8290 | 8370 | TIME | 8353 | 11:24:26 | +24.5 |
| 10:24:29 | 10:15 | SHORT | no room: nearest SWING_HIGH gives 0.06R (min 1.5) (estimate) | 8320 | 8319 | 8350 | 8270 | STOP | 8351 | 11:17:39 | -39.5 |
| 10:25:30 | 10:20 | LONG | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8320 | 8321 | 8290 | 8370 | TIME | 8352 | 11:25:30 | +23.5 |
| 10:25:30 | 10:20 | SHORT | no room: nearest SWING_LOW gives 0.19R (min 1.5) (estimate) | 8320 | 8319 | 8350 | 8270 | STOP | 8351 | 11:17:39 | -39.5 |
| 10:26:31 | 10:20 | LONG | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8320 | 8321 | 8290 | 8370 | TIME | 8353 | 11:26:19 | +24.5 |
| 10:26:31 | 10:20 | SHORT | no room: nearest SWING_LOW gives 0.19R (min 1.5) (estimate) | 8320 | 8319 | 8350 | 8270 | STOP | 8351 | 11:17:39 | -39.5 |
| 10:27:32 | 10:20 | LONG | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8318 | 8319 | 8288 | 8368 | TIME | 8353 | 11:27:21 | +26.5 |
| 10:27:32 | 10:20 | SHORT | no room: nearest SWING_LOW gives 0.19R (min 1.5) (estimate) | 8318 | 8317 | 8348 | 8268 | STOP | 8349 | 11:17:39 | -39.5 |
| 10:28:34 | 10:20 | LONG | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8318 | 8319 | 8288 | 8368 | TIME | 8358 | 11:28:25 | +31.5 |
| 10:28:34 | 10:20 | SHORT | no room: nearest SWING_LOW gives 0.19R (min 1.5) (estimate) | 8318 | 8317 | 8348 | 8268 | STOP | 8349 | 11:17:39 | -39.5 |
| 10:29:35 | 10:20 | LONG | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8349 | 11:29:29 | +16.5 |
| 10:29:35 | 10:20 | SHORT | no room: nearest SWING_LOW gives 0.19R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | STOP | 8355 | 11:19:41 | -39.5 |
| 10:30:36 | 10:25 | LONG | no room: nearest SWING_LOW gives 0.13R (min 1.5) (estimate) | 8322 | 8323 | 8292 | 8372 | TIME | 8348 | 11:30:33 | +17.5 |
| 10:30:36 | 10:25 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8322 | 8321 | 8352 | 8272 | STOP | 8353 | 11:17:39 | -39.5 |
| 10:31:37 | 10:25 | LONG | no room: nearest SWING_LOW gives 0.13R (min 1.5) (estimate) | 8327 | 8328 | 8297 | 8377 | TIME | 8353 | 11:31:15 | +17.5 |
| 10:31:37 | 10:25 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8327 | 8326 | 8357 | 8277 | STOP | 8358 | 11:19:41 | -39.5 |
| 10:32:38 | 10:25 | LONG | no room: nearest SWING_LOW gives 0.13R (min 1.5) (estimate) | 8328 | 8329 | 8298 | 8378 | TIME | 8350 | 11:32:24 | +13.5 |
| 10:32:38 | 10:25 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8328 | 8327 | 8358 | 8278 | STOP | 8359 | 11:19:41 | -39.5 |
| 10:33:40 | 10:25 | LONG | no room: nearest SWING_LOW gives 0.13R (min 1.5) (estimate) | 8325 | 8326 | 8295 | 8375 | TIME | 8359 | 11:33:28 | +25.5 |
| 10:33:40 | 10:25 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8325 | 8324 | 8355 | 8275 | STOP | 8356 | 11:19:41 | -39.5 |
| 10:34:41 | 10:25 | LONG | no room: nearest SWING_LOW gives 0.13R (min 1.5) (estimate) | 8322 | 8323 | 8292 | 8372 | TIME | 8351 | 11:34:31 | +20.5 |
| 10:34:41 | 10:25 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8322 | 8321 | 8352 | 8272 | STOP | 8353 | 11:17:39 | -39.5 |
| 10:35:42 | 10:30 | LONG | no room: nearest SWING_LOW gives 0.27R (min 1.5) (estimate) | 8319 | 8320 | 8289 | 8369 | TIME | 8359 | 11:35:35 | +31.5 |
| 10:35:42 | 10:30 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8319 | 8318 | 8349 | 8269 | STOP | 8350 | 11:17:39 | -39.5 |
| 10:36:43 | 10:30 | LONG | no room: nearest SWING_LOW gives 0.27R (min 1.5) (estimate) | 8323 | 8324 | 8293 | 8373 | TIME | 8356 | 11:36:17 | +24.5 |
| 10:36:43 | 10:30 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8323 | 8322 | 8353 | 8273 | STOP | 8354 | 11:19:41 | -39.5 |
| 10:37:45 | 10:30 | LONG | no room: nearest SWING_LOW gives 0.27R (min 1.5) (estimate) | 8325 | 8326 | 8295 | 8375 | TIME | 8355 | 11:37:27 | +21.5 |
| 10:37:45 | 10:30 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8325 | 8324 | 8355 | 8275 | STOP | 8356 | 11:19:41 | -39.5 |
| 10:38:46 | 10:30 | LONG | no room: nearest SWING_LOW gives 0.27R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TIME | 8360 | 11:38:30 | +27.5 |
| 10:38:46 | 10:30 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | STOP | 8355 | 11:19:41 | -39.5 |
| 10:39:47 | 10:30 | LONG | no room: nearest SWING_LOW gives 0.27R (min 1.5) (estimate) | 8326 | 8327 | 8296 | 8376 | TIME | 8362 | 11:39:34 | +27.5 |
| 10:39:47 | 10:30 | SHORT | no room: nearest SWING_HIGH gives 0.13R (min 1.5) (estimate) | 8326 | 8325 | 8356 | 8276 | STOP | 8357 | 11:19:41 | -39.5 |
| 10:40:48 | 10:35 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8328 | 8329 | 8298 | 8378 | TIME | 8368 | 11:40:38 | +31.5 |
| 10:40:48 | 10:35 | SHORT | no room: nearest SWING_HIGH gives 0.28R (min 1.5) (estimate) | 8328 | 8327 | 8358 | 8278 | STOP | 8359 | 11:19:41 | -39.5 |
| 10:41:49 | 10:35 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8328 | 8329 | 8298 | 8378 | TIME | 8373 | 11:41:47 | +36.5 |
| 10:41:49 | 10:35 | SHORT | no room: nearest SWING_HIGH gives 0.28R (min 1.5) (estimate) | 8328 | 8327 | 8358 | 8278 | STOP | 8359 | 11:19:41 | -39.5 |
| 10:42:51 | 10:35 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8330 | 8331 | 8300 | 8380 | TIME | 8372 | 11:42:50 | +33.5 |
| 10:42:51 | 10:35 | SHORT | no room: nearest SWING_HIGH gives 0.28R (min 1.5) (estimate) | 8330 | 8329 | 8360 | 8280 | STOP | 8361 | 11:19:41 | -39.5 |
| 10:43:52 | 10:35 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8329 | 8330 | 8299 | 8379 | TIME | 8371 | 11:43:32 | +33.5 |
| 10:43:52 | 10:35 | SHORT | no room: nearest SWING_HIGH gives 0.28R (min 1.5) (estimate) | 8329 | 8328 | 8359 | 8279 | STOP | 8360 | 11:19:41 | -39.5 |
| 10:44:05 | 10:35 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8327 | 8328 | 8297 | 8377 | TIME | 8367 | 11:43:54 | +31.5 |
| 10:44:05 | 10:35 | SHORT | no room: nearest SWING_HIGH gives 0.28R (min 1.5) (estimate) | 8327 | 8326 | 8357 | 8277 | STOP | 8358 | 11:19:41 | -39.5 |
| 10:44:53 | 10:35 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8327 | 8328 | 8297 | 8377 | TIME | 8368 | 11:44:36 | +32.5 |
| 10:44:53 | 10:35 | SHORT | no room: nearest SWING_HIGH gives 0.28R (min 1.5) (estimate) | 8327 | 8326 | 8357 | 8277 | STOP | 8358 | 11:19:41 | -39.5 |
| 10:45:58 | 10:40 | LONG | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8325 | 8326 | 8295 | 8375 | TIME | 8363 | 11:45:40 | +29.5 |
| 10:45:58 | 10:40 | SHORT | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8325 | 8324 | 8355 | 8275 | STOP | 8356 | 11:19:41 | -39.5 |
| 10:46:59 | 10:40 | LONG | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8323 | 8324 | 8293 | 8373 | TARGET | 8373 | 11:40:59 | +41.5 |
| 10:46:59 | 10:40 | SHORT | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8323 | 8322 | 8353 | 8273 | STOP | 8354 | 11:19:41 | -39.5 |
| 10:48:01 | 10:40 | LONG | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8321 | 8322 | 8291 | 8371 | TARGET | 8371 | 11:40:59 | +41.5 |
| 10:48:01 | 10:40 | SHORT | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8321 | 8320 | 8351 | 8271 | STOP | 8352 | 11:17:39 | -39.5 |
| 10:49:02 | 10:40 | LONG | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8321 | 8322 | 8291 | 8371 | TARGET | 8371 | 11:40:59 | +41.5 |
| 10:49:02 | 10:40 | SHORT | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8321 | 8320 | 8351 | 8271 | STOP | 8352 | 11:17:39 | -39.5 |
| 10:50:03 | 10:45 | LONG | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8333 | 8334 | 8303 | 8383 | TIME | 8374 | 11:50:00 | +32.5 |
| 10:50:03 | 10:45 | SHORT | no room: nearest SWING_LOW gives 0.15R (min 1.5) (estimate) | 8333 | 8332 | 8363 | 8283 | STOP | 8364 | 11:19:41 | -39.5 |
| 10:51:05 | 10:45 | LONG | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8329 | 8330 | 8299 | 8379 | TARGET | 8379 | 11:51:04 | +41.5 |
| 10:51:05 | 10:45 | SHORT | no room: nearest SWING_LOW gives 0.15R (min 1.5) (estimate) | 8329 | 8328 | 8359 | 8279 | STOP | 8360 | 11:19:41 | -39.5 |
| 10:52:06 | 10:45 | LONG | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TARGET | 8374 | 11:42:29 | +41.5 |
| 10:52:06 | 10:45 | SHORT | no room: nearest SWING_LOW gives 0.15R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | STOP | 8355 | 11:19:41 | -39.5 |
| 10:53:07 | 10:45 | LONG | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TARGET | 8374 | 11:42:29 | +41.5 |
| 10:53:07 | 10:45 | SHORT | no room: nearest SWING_LOW gives 0.15R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | STOP | 8355 | 11:19:41 | -39.5 |
| 10:54:08 | 10:45 | LONG | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8330 | 8331 | 8300 | 8380 | TARGET | 8380 | 11:51:04 | +41.5 |
| 10:54:08 | 10:45 | SHORT | no room: nearest SWING_LOW gives 0.15R (min 1.5) (estimate) | 8330 | 8329 | 8360 | 8280 | STOP | 8361 | 11:19:41 | -39.5 |
| 10:55:10 | 10:50 | LONG | no room: nearest SWING_HIGH gives 0.37R (min 1.5) (estimate) | 8332 | 8333 | 8302 | 8382 | TARGET | 8382 | 11:51:25 | +41.5 |
| 10:55:10 | 10:50 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8332 | 8331 | 8362 | 8282 | STOP | 8363 | 11:19:41 | -39.5 |
| 10:56:11 | 10:50 | LONG | no room: nearest SWING_HIGH gives 0.37R (min 1.5) (estimate) | 8332 | 8333 | 8302 | 8382 | TARGET | 8382 | 11:51:25 | +41.5 |
| 10:56:11 | 10:50 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8332 | 8331 | 8362 | 8282 | STOP | 8363 | 11:19:41 | -39.5 |
| 10:57:13 | 10:50 | LONG | no room: nearest SWING_HIGH gives 0.37R (min 1.5) (estimate) | 8331 | 8332 | 8301 | 8381 | TARGET | 8381 | 11:51:04 | +41.5 |
| 10:57:13 | 10:50 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8331 | 8330 | 8361 | 8281 | STOP | 8362 | 11:19:41 | -39.5 |
| 10:58:14 | 10:50 | LONG | no room: nearest SWING_HIGH gives 0.37R (min 1.5) (estimate) | 8332 | 8333 | 8302 | 8382 | TARGET | 8382 | 11:51:25 | +41.5 |
| 10:58:14 | 10:50 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8332 | 8331 | 8362 | 8282 | STOP | 8363 | 11:19:41 | -39.5 |
| 10:59:15 | 10:50 | LONG | no room: nearest SWING_HIGH gives 0.37R (min 1.5) (estimate) | 8333 | 8334 | 8303 | 8383 | TARGET | 8383 | 11:51:25 | +41.5 |
| 10:59:15 | 10:50 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8333 | 8332 | 8363 | 8283 | STOP | 8364 | 11:19:41 | -39.5 |
| 11:00:16 | 10:55 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8338 | 8339 | 8308 | 8388 | TARGET | 8388 | 11:51:46 | +41.5 |
| 11:00:16 | 10:55 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8338 | 8337 | 8368 | 8288 | STOP | 8369 | 11:40:16 | -39.5 |
| 11:01:18 | 10:55 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8338 | 8339 | 8308 | 8388 | TARGET | 8388 | 11:51:46 | +41.5 |
| 11:01:18 | 10:55 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8338 | 8337 | 8368 | 8288 | STOP | 8369 | 11:40:16 | -39.5 |
| 11:02:19 | 10:55 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8331 | 8332 | 8301 | 8381 | TARGET | 8381 | 11:51:04 | +41.5 |
| 11:02:19 | 10:55 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8331 | 8330 | 8361 | 8281 | STOP | 8362 | 11:19:41 | -39.5 |
| 11:03:20 | 10:55 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8333 | 8334 | 8303 | 8383 | TARGET | 8383 | 11:51:25 | +41.5 |
| 11:03:20 | 10:55 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8333 | 8332 | 8363 | 8283 | STOP | 8364 | 11:19:41 | -39.5 |
| 11:04:21 | 10:55 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8330 | 8331 | 8300 | 8380 | TARGET | 8380 | 11:51:04 | +41.5 |
| 11:04:21 | 10:55 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8330 | 8329 | 8360 | 8280 | STOP | 8361 | 11:19:41 | -39.5 |
| 11:05:23 | 11:00 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8333 | 8334 | 8303 | 8383 | TARGET | 8383 | 11:51:25 | +41.5 |
| 11:05:23 | 11:00 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8333 | 8332 | 8363 | 8283 | STOP | 8364 | 11:19:41 | -39.5 |
| 11:06:25 | 11:00 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8330 | 8331 | 8300 | 8380 | TARGET | 8380 | 11:51:04 | +41.5 |
| 11:06:25 | 11:00 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8330 | 8329 | 8360 | 8280 | STOP | 8361 | 11:19:41 | -39.5 |
| 11:07:26 | 11:00 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8338 | 8339 | 8308 | 8388 | TARGET | 8388 | 11:51:46 | +41.5 |
| 11:07:26 | 11:00 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8338 | 8337 | 8368 | 8288 | STOP | 8369 | 11:40:16 | -39.5 |
| 11:08:27 | 11:00 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8339 | 8340 | 8309 | 8389 | TARGET | 8389 | 11:51:46 | +41.5 |
| 11:08:27 | 11:00 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8339 | 8338 | 8369 | 8289 | STOP | 8370 | 11:40:59 | -39.5 |
| 11:09:28 | 11:00 | LONG | no room: nearest SWING_HIGH gives 0.08R (min 1.5) (estimate) | 8336 | 8337 | 8306 | 8386 | TARGET | 8386 | 11:51:25 | +41.5 |
| 11:09:28 | 11:00 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8336 | 8335 | 8366 | 8286 | STOP | 8367 | 11:40:16 | -39.5 |
| 11:10:30 | 11:05 | LONG | no room: nearest SWING_HIGH gives 0.16R (min 1.5) (estimate) | 8329 | 8330 | 8299 | 8379 | TARGET | 8379 | 11:51:04 | +41.5 |
| 11:10:30 | 11:05 | SHORT | no room: nearest SWING_HIGH gives 0.23R (min 1.5) (estimate) | 8329 | 8328 | 8359 | 8279 | STOP | 8360 | 11:19:41 | -39.5 |
| 11:11:31 | 11:05 | LONG | no room: nearest SWING_HIGH gives 0.16R (min 1.5) (estimate) | 8324 | 8325 | 8294 | 8374 | TARGET | 8374 | 11:42:29 | +41.5 |
| 11:11:31 | 11:05 | SHORT | no room: nearest SWING_HIGH gives 0.23R (min 1.5) (estimate) | 8324 | 8323 | 8354 | 8274 | STOP | 8355 | 11:19:41 | -39.5 |
| 11:12:33 | 11:05 | LONG | no room: nearest SWING_HIGH gives 0.16R (min 1.5) (estimate) | 8329 | 8330 | 8299 | 8379 | TARGET | 8379 | 11:51:04 | +41.5 |
| 11:12:33 | 11:05 | SHORT | no room: nearest SWING_HIGH gives 0.23R (min 1.5) (estimate) | 8329 | 8328 | 8359 | 8279 | STOP | 8360 | 11:19:41 | -39.5 |
| 11:13:34 | 11:05 | LONG | no room: nearest SWING_HIGH gives 0.16R (min 1.5) (estimate) | 8332 | 8333 | 8302 | 8382 | TARGET | 8382 | 11:51:25 | +41.5 |
| 11:13:34 | 11:05 | SHORT | no room: nearest SWING_HIGH gives 0.23R (min 1.5) (estimate) | 8332 | 8331 | 8362 | 8282 | STOP | 8363 | 11:19:41 | -39.5 |
| 11:14:35 | 11:05 | LONG | no room: nearest SWING_HIGH gives 0.16R (min 1.5) (estimate) | 8340 | 8341 | 8310 | 8390 | TARGET | 8390 | 11:51:46 | +41.5 |
| 11:14:35 | 11:05 | SHORT | no room: nearest SWING_HIGH gives 0.23R (min 1.5) (estimate) | 8340 | 8339 | 8370 | 8290 | STOP | 8371 | 11:40:59 | -39.5 |
| 11:15:36 | 11:10 | LONG | no room: nearest SWING_HIGH gives 0.15R (min 1.5) (estimate) | 8339 | 8340 | 8309 | 8389 | TARGET | 8389 | 11:51:46 | +41.5 |
| 11:15:36 | 11:10 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8339 | 8338 | 8369 | 8289 | STOP | 8370 | 11:40:59 | -39.5 |
| 11:16:37 | 11:10 | LONG | no room: nearest SWING_HIGH gives 0.15R (min 1.5) (estimate) | 8337 | 8338 | 8307 | 8387 | TARGET | 8387 | 11:51:25 | +41.5 |
| 11:16:37 | 11:10 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8337 | 8336 | 8367 | 8287 | STOP | 8368 | 11:40:16 | -39.5 |
| 11:17:39 | 11:10 | LONG | no room: nearest SWING_HIGH gives 0.15R (min 1.5) (estimate) | 8352 | 8353 | 8322 | 8402 | TARGET | 8402 | 12:00:15 | +41.5 |
| 11:17:39 | 11:10 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8352 | 8351 | 8382 | 8302 | STOP | 8383 | 11:51:25 | -39.5 |
| 11:18:40 | 11:10 | LONG | no room: nearest SWING_HIGH gives 0.15R (min 1.5) (estimate) | 8351 | 8352 | 8321 | 8401 | TARGET | 8401 | 12:00:15 | +41.5 |
| 11:18:40 | 11:10 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8351 | 8350 | 8381 | 8301 | STOP | 8382 | 11:51:04 | -39.5 |
| 11:19:41 | 11:10 | LONG | no room: nearest SWING_HIGH gives 0.15R (min 1.5) (estimate) | 8364 | 8365 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +41.5 |
| 11:19:41 | 11:10 | SHORT | no room: nearest SWING_LOW gives 0.08R (min 1.5) (estimate) | 8364 | 8363 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -39.5 |
| 11:20:42 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8364 | 8365 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +41.5 |
| 11:20:42 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8364 | 8363 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -39.5 |
| 11:21:08 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8356 | 8357 | 8326 | 8406 | TARGET | 8406 | 12:00:15 | +41.5 |
| 11:21:08 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8356 | 8355 | 8386 | 8306 | STOP | 8387 | 11:51:25 | -39.5 |
| 11:21:37 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8356 | 8357 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +50.5 |
| 11:21:37 | 11:15 | SHORT | trend is bullish | 8356 | 8355 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -48.5 |
| 11:21:44 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8355 | 8356 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +41.5 |
| 11:21:44 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8355 | 8354 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -39.5 |
| 11:21:58 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8355 | 8356 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +51.5 |
| 11:21:58 | 11:15 | SHORT | trend is bullish | 8355 | 8354 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -49.5 |
| 11:22:10 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8348 | 8349 | 8318 | 8398 | TARGET | 8398 | 11:57:47 | +41.5 |
| 11:22:10 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8348 | 8347 | 8378 | 8298 | STOP | 8379 | 11:51:04 | -39.5 |
| 11:22:19 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8350 | 8351 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +56.5 |
| 11:22:19 | 11:15 | SHORT | trend is bullish | 8350 | 8349 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -54.5 |
| 11:22:40 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8350 | 8351 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +56.5 |
| 11:22:40 | 11:15 | SHORT | trend is bullish | 8350 | 8349 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -54.5 |
| 11:22:45 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8348 | 8349 | 8318 | 8398 | TARGET | 8398 | 11:57:47 | +41.5 |
| 11:22:45 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8348 | 8347 | 8378 | 8298 | STOP | 8379 | 11:51:04 | -39.5 |
| 11:23:01 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8348 | 8349 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +58.5 |
| 11:23:01 | 11:15 | SHORT | trend is bullish | 8348 | 8347 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -56.5 |
| 11:23:11 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8352 | 8353 | 8322 | 8402 | TARGET | 8402 | 12:00:15 | +41.5 |
| 11:23:11 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8352 | 8351 | 8382 | 8302 | STOP | 8383 | 11:51:25 | -39.5 |
| 11:23:23 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8353 | 8354 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +53.5 |
| 11:23:23 | 11:15 | SHORT | trend is bullish | 8353 | 8352 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -51.5 |
| 11:23:37 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8353 | 8354 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +53.5 |
| 11:23:37 | 11:15 | SHORT | trend is bullish | 8353 | 8352 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -51.5 |
| 11:23:44 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8355 | 8356 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +51.5 |
| 11:23:44 | 11:15 | SHORT | trend is bullish | 8355 | 8354 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -49.5 |
| 11:23:46 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8355 | 8356 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +41.5 |
| 11:23:46 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8355 | 8354 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -39.5 |
| 11:24:05 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8353 | 8354 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +53.5 |
| 11:24:05 | 11:15 | SHORT | trend is bullish | 8353 | 8352 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -51.5 |
| 11:24:12 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8354 | 8355 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +41.5 |
| 11:24:12 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8354 | 8353 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -39.5 |
| 11:24:26 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8353 | 8354 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +53.5 |
| 11:24:26 | 11:15 | SHORT | trend is bullish | 8353 | 8352 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -51.5 |
| 11:24:47 | 11:15 | LONG | candle filter: stretched 3.4 ATR above VWAP (chasing) | 8349 | 8350 | 8335 | 8415 | TARGET | 8415 | 12:03:10 | +57.5 |
| 11:24:47 | 11:15 | SHORT | trend is bullish | 8349 | 8348 | 8395 | 8315 | STOP | 8396 | 11:53:11 | -55.5 |
| 11:24:48 | 11:15 | LONG | no room: nearest CPR_BC gives 0.14R (min 1.5) (estimate) | 8350 | 8351 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +41.5 |
| 11:24:48 | 11:15 | SHORT | no room: nearest SWING_HIGH gives 0.07R (min 1.5) (estimate) | 8350 | 8349 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -39.5 |
| 11:25:09 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8350 | 8351 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +41.5 |
| 11:25:09 | 11:20 | SHORT | trend is bullish | 8350 | 8349 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -39.5 |
| 11:25:13 | 11:20 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8350 | 8351 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +41.5 |
| 11:25:13 | 11:20 | SHORT | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8350 | 8349 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -39.5 |
| 11:25:30 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8352 | 8353 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +39.5 |
| 11:25:30 | 11:20 | SHORT | trend is bullish | 8352 | 8351 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -37.5 |
| 11:25:49 | 11:20 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8357 | 8358 | 8327 | 8407 | TARGET | 8407 | 12:00:36 | +41.5 |
| 11:25:49 | 11:20 | SHORT | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8357 | 8356 | 8387 | 8307 | STOP | 8388 | 11:51:25 | -39.5 |
| 11:25:51 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8355 | 8356 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +36.5 |
| 11:25:51 | 11:20 | SHORT | trend is bullish | 8355 | 8354 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -34.5 |
| 11:26:12 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8353 | 8354 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +38.5 |
| 11:26:12 | 11:20 | SHORT | trend is bullish | 8353 | 8352 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -36.5 |
| 11:26:19 | 11:20 | LONG | no room: nearest SWING_LOW gives 0.14R (min 1.5) (estimate) | 8353 | 8354 | 8323 | 8403 | TARGET | 8403 | 12:00:15 | +41.5 |
| 11:26:19 | 11:20 | SHORT | no room: nearest SWING_LOW gives 0.07R (min 1.5) (estimate) | 8353 | 8352 | 8383 | 8303 | STOP | 8384 | 11:51:25 | -39.5 |
| 11:26:39 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8356 | 8357 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +35.5 |
| 11:26:39 | 11:20 | SHORT | trend is bullish | 8356 | 8355 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -33.5 |
| 11:27:00 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8353 | 8354 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +38.5 |
| 11:27:00 | 11:20 | SHORT | trend is bullish | 8353 | 8352 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -36.5 |
| 11:27:21 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8353 | 8354 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +38.5 |
| 11:27:21 | 11:20 | SHORT | trend is bullish | 8353 | 8352 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -36.5 |
| 11:27:43 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8359 | 8360 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +32.5 |
| 11:27:43 | 11:20 | SHORT | trend is bullish | 8359 | 8358 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -30.5 |
| 11:28:04 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8360 | 8361 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +31.5 |
| 11:28:04 | 11:20 | SHORT | trend is bullish | 8360 | 8359 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -29.5 |
| 11:28:25 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8358 | 8359 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +33.5 |
| 11:28:25 | 11:20 | SHORT | trend is bullish | 8358 | 8357 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -31.5 |
| 11:28:46 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8347 | 8348 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +44.5 |
| 11:28:46 | 11:20 | SHORT | trend is bullish | 8347 | 8346 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -42.5 |
| 11:29:07 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8344 | 8345 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +47.5 |
| 11:29:07 | 11:20 | SHORT | trend is bullish | 8344 | 8343 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -45.5 |
| 11:29:29 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8349 | 8350 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +42.5 |
| 11:29:29 | 11:20 | SHORT | trend is bullish | 8349 | 8348 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -40.5 |
| 11:29:50 | 11:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.12) | 8357 | 8358 | 8320 | 8400 | TARGET | 8400 | 12:00:15 | +34.5 |
| 11:29:50 | 11:20 | SHORT | trend is bullish | 8357 | 8356 | 8380 | 8300 | STOP | 8381 | 11:51:04 | -32.5 |
| 11:30:11 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8354 | 8355 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +41.5 |
| 11:30:11 | 11:25 | SHORT | trend is bullish | 8354 | 8353 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -39.5 |
| 11:30:33 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8348 | 8349 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +47.5 |
| 11:30:33 | 11:25 | SHORT | trend is bullish | 8348 | 8347 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -45.5 |
| 11:30:54 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8349 | 8350 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +46.5 |
| 11:30:54 | 11:25 | SHORT | trend is bullish | 8349 | 8348 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -44.5 |
| 11:31:15 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8353 | 8354 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +42.5 |
| 11:31:15 | 11:25 | SHORT | trend is bullish | 8353 | 8352 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -40.5 |
| 11:31:42 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8351 | 8352 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +44.5 |
| 11:31:42 | 11:25 | SHORT | trend is bullish | 8351 | 8350 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -42.5 |
| 11:32:03 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8352 | 8353 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +43.5 |
| 11:32:03 | 11:25 | SHORT | trend is bullish | 8352 | 8351 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -41.5 |
| 11:32:24 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8350 | 8351 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +45.5 |
| 11:32:24 | 11:25 | SHORT | trend is bullish | 8350 | 8349 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -43.5 |
| 11:32:46 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8355 | 8356 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +40.5 |
| 11:32:46 | 11:25 | SHORT | trend is bullish | 8355 | 8354 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -38.5 |
| 11:33:07 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8356 | 8357 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +39.5 |
| 11:33:07 | 11:25 | SHORT | trend is bullish | 8356 | 8355 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -37.5 |
| 11:33:28 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8359 | 8360 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +36.5 |
| 11:33:28 | 11:25 | SHORT | trend is bullish | 8359 | 8358 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -34.5 |
| 11:33:49 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8356 | 8357 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +39.5 |
| 11:33:49 | 11:25 | SHORT | trend is bullish | 8356 | 8355 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -37.5 |
| 11:34:10 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8356 | 8357 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +39.5 |
| 11:34:10 | 11:25 | SHORT | trend is bullish | 8356 | 8355 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -37.5 |
| 11:34:31 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8351 | 8352 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +44.5 |
| 11:34:31 | 11:25 | SHORT | trend is bullish | 8351 | 8350 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -42.5 |
| 11:34:53 | 11:25 | LONG | candle filter: rejected at resistance 8357.00 (upper wick 38% of the bar) | 8355 | 8356 | 8324 | 8404 | TARGET | 8404 | 12:00:15 | +40.5 |
| 11:34:53 | 11:25 | SHORT | trend is bullish | 8355 | 8354 | 8384 | 8304 | STOP | 8385 | 11:51:25 | -38.5 |
| 11:35:14 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8358 | 8359 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +38.5 |
| 11:35:14 | 11:30 | SHORT | trend is bullish | 8358 | 8357 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -36.5 |
| 11:35:35 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8359 | 8360 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +37.5 |
| 11:35:35 | 11:30 | SHORT | trend is bullish | 8359 | 8358 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -35.5 |
| 11:35:56 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8361 | 8362 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +35.5 |
| 11:35:56 | 11:30 | SHORT | trend is bullish | 8361 | 8360 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -33.5 |
| 11:36:17 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8356 | 8357 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +40.5 |
| 11:36:17 | 11:30 | SHORT | trend is bullish | 8356 | 8355 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -38.5 |
| 11:36:44 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8355 | 8356 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +41.5 |
| 11:36:44 | 11:30 | SHORT | trend is bullish | 8355 | 8354 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -39.5 |
| 11:37:06 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8355 | 8356 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +41.5 |
| 11:37:06 | 11:30 | SHORT | trend is bullish | 8355 | 8354 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -39.5 |
| 11:37:27 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8355 | 8356 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +41.5 |
| 11:37:27 | 11:30 | SHORT | trend is bullish | 8355 | 8354 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -39.5 |
| 11:37:48 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8354 | 8355 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +42.5 |
| 11:37:48 | 11:30 | SHORT | trend is bullish | 8354 | 8353 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -40.5 |
| 11:38:09 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8354 | 8355 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +42.5 |
| 11:38:09 | 11:30 | SHORT | trend is bullish | 8354 | 8353 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -40.5 |
| 11:38:30 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8360 | 8361 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +36.5 |
| 11:38:30 | 11:30 | SHORT | trend is bullish | 8360 | 8359 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -34.5 |
| 11:38:52 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8361 | 8362 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +35.5 |
| 11:38:52 | 11:30 | SHORT | trend is bullish | 8361 | 8360 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -33.5 |
| 11:39:13 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8361 | 8362 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +35.5 |
| 11:39:13 | 11:30 | SHORT | trend is bullish | 8361 | 8360 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -33.5 |
| 11:39:34 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8362 | 8363 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +34.5 |
| 11:39:34 | 11:30 | SHORT | trend is bullish | 8362 | 8361 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -32.5 |
| 11:39:55 | 11:30 | LONG | candle filter: stretched 2.5 ATR above VWAP (chasing) | 8363 | 8364 | 8325 | 8405 | TARGET | 8405 | 12:00:15 | +33.5 |
| 11:39:55 | 11:30 | SHORT | trend is bullish | 8363 | 8362 | 8385 | 8305 | STOP | 8386 | 11:51:25 | -31.5 |
| 11:40:16 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8368 | 8369 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +37.5 |
| 11:40:16 | 11:35 | SHORT | trend is bullish | 8368 | 8367 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -35.5 |
| 11:40:38 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8368 | 8369 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +37.5 |
| 11:40:38 | 11:35 | SHORT | trend is bullish | 8368 | 8367 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -35.5 |
| 11:40:59 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8373 | 8374 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +32.5 |
| 11:40:59 | 11:35 | SHORT | trend is bullish | 8373 | 8372 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -30.5 |
| 11:41:20 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8372 | 8373 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +33.5 |
| 11:41:20 | 11:35 | SHORT | trend is bullish | 8372 | 8371 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -31.5 |
| 11:41:47 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8373 | 8374 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +32.5 |
| 11:41:47 | 11:35 | SHORT | trend is bullish | 8373 | 8372 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -30.5 |
| 11:42:08 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8373 | 8374 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +32.5 |
| 11:42:08 | 11:35 | SHORT | trend is bullish | 8373 | 8372 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -30.5 |
| 11:42:29 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8374 | 8375 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +31.5 |
| 11:42:29 | 11:35 | SHORT | trend is bullish | 8374 | 8373 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -29.5 |
| 11:42:50 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8372 | 8373 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +33.5 |
| 11:42:50 | 11:35 | SHORT | trend is bullish | 8372 | 8371 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -31.5 |
| 11:43:11 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8374 | 8375 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +31.5 |
| 11:43:11 | 11:35 | SHORT | trend is bullish | 8374 | 8373 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -29.5 |
| 11:43:32 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8371 | 8372 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +34.5 |
| 11:43:32 | 11:35 | SHORT | trend is bullish | 8371 | 8370 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -32.5 |
| 11:43:54 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8367 | 8368 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +38.5 |
| 11:43:54 | 11:35 | SHORT | trend is bullish | 8367 | 8366 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -36.5 |
| 11:44:15 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8367 | 8368 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +38.5 |
| 11:44:15 | 11:35 | SHORT | trend is bullish | 8367 | 8366 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -36.5 |
| 11:44:36 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8368 | 8369 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +37.5 |
| 11:44:36 | 11:35 | SHORT | trend is bullish | 8368 | 8367 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -35.5 |
| 11:44:57 | 11:35 | LONG | candle filter: stretched 3.1 ATR above VWAP (chasing) | 8366 | 8367 | 8334 | 8414 | TARGET | 8414 | 12:03:10 | +39.5 |
| 11:44:57 | 11:35 | SHORT | trend is bullish | 8366 | 8365 | 8394 | 8314 | STOP | 8395 | 11:53:11 | -37.5 |
| 11:45:18 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8366 | 8367 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +45.5 |
| 11:45:18 | 11:40 | SHORT | trend is bullish | 8366 | 8365 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -43.5 |
| 11:45:40 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8363 | 8364 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +48.5 |
| 11:45:40 | 11:40 | SHORT | trend is bullish | 8363 | 8362 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -46.5 |
| 11:46:01 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8362 | 8363 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +49.5 |
| 11:46:01 | 11:40 | SHORT | trend is bullish | 8362 | 8361 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -47.5 |
| 11:46:22 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8364 | 8365 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +47.5 |
| 11:46:22 | 11:40 | SHORT | trend is bullish | 8364 | 8363 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -45.5 |
| 11:46:49 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8365 | 8366 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +46.5 |
| 11:46:49 | 11:40 | SHORT | trend is bullish | 8365 | 8364 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -44.5 |
| 11:47:10 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8371 | 8372 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +40.5 |
| 11:47:10 | 11:40 | SHORT | trend is bullish | 8371 | 8370 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -38.5 |
| 11:47:31 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8373 | 8374 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +38.5 |
| 11:47:31 | 11:40 | SHORT | trend is bullish | 8373 | 8372 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -36.5 |
| 11:47:53 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8367 | 8368 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +44.5 |
| 11:47:53 | 11:40 | SHORT | trend is bullish | 8367 | 8366 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -42.5 |
| 11:48:14 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8370 | 8371 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +41.5 |
| 11:48:14 | 11:40 | SHORT | trend is bullish | 8370 | 8369 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -39.5 |
| 11:48:35 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8370 | 8371 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +41.5 |
| 11:48:35 | 11:40 | SHORT | trend is bullish | 8370 | 8369 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -39.5 |
| 11:48:56 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8370 | 8371 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +41.5 |
| 11:48:56 | 11:40 | SHORT | trend is bullish | 8370 | 8369 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -39.5 |
| 11:49:17 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8368 | 8369 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +43.5 |
| 11:49:17 | 11:40 | SHORT | trend is bullish | 8368 | 8367 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -41.5 |
| 11:49:39 | 11:40 | LONG | candle filter: signal bar closed in the lower half of its range (0.46) | 8370 | 8371 | 8340 | 8420 | TARGET | 8420 | 12:09:59 | +41.5 |
| 11:49:39 | 11:40 | SHORT | trend is bullish | 8370 | 8369 | 8400 | 8320 | STOP | 8401 | 12:00:15 | -39.5 |
| 11:50:00 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8374 | 8375 | 8345 | 8425 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 11:50:00 | 11:45 | SHORT | trend is bullish | 8374 | 8373 | 8405 | 8325 | STOP | 8406 | 12:00:15 | -40.5 |
| 11:50:21 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8375 | 8376 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 11:50:21 | 11:45 | SHORT | trend is bullish | 8375 | 8374 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -38.5 |
| 11:50:42 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8373 | 8374 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 11:50:42 | 11:45 | SHORT | trend is bullish | 8373 | 8372 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -40.5 |
| 11:51:04 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8381 | 8382 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 11:51:04 | 11:45 | SHORT | trend is bullish | 8381 | 8380 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -32.5 |
| 11:51:25 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8387 | 8388 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -18.5 |
| 11:51:25 | 11:45 | SHORT | trend is bullish | 8387 | 8386 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -26.5 |
| 11:51:46 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8391 | 8392 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -22.5 |
| 11:51:46 | 11:45 | SHORT | trend is bullish | 8391 | 8390 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -22.5 |
| 11:52:07 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8386 | 8387 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -17.5 |
| 11:52:07 | 11:45 | SHORT | trend is bullish | 8386 | 8385 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -27.5 |
| 11:52:29 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8391 | 8392 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -22.5 |
| 11:52:29 | 11:45 | SHORT | trend is bullish | 8391 | 8390 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -22.5 |
| 11:52:50 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8390 | 8391 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -21.5 |
| 11:52:50 | 11:45 | SHORT | trend is bullish | 8390 | 8389 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -23.5 |
| 11:53:11 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8395 | 8396 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -26.5 |
| 11:53:11 | 11:45 | SHORT | trend is bullish | 8395 | 8394 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -18.5 |
| 11:53:32 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8391 | 8392 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -22.5 |
| 11:53:32 | 11:45 | SHORT | trend is bullish | 8391 | 8390 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -22.5 |
| 11:53:53 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8392 | 8393 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -23.5 |
| 11:53:53 | 11:45 | SHORT | trend is bullish | 8392 | 8391 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -21.5 |
| 11:54:15 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8388 | 8389 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -19.5 |
| 11:54:15 | 11:45 | SHORT | trend is bullish | 8388 | 8387 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -25.5 |
| 11:54:36 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8387 | 8388 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -18.5 |
| 11:54:36 | 11:45 | SHORT | trend is bullish | 8387 | 8386 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -26.5 |
| 11:54:57 | 11:45 | LONG | candle filter: stretched 3.6 ATR above VWAP (chasing) | 8385 | 8386 | 8344 | 8424 | INCOMPLETE | 8377 | 12:44:57 | -16.5 |
| 11:54:57 | 11:45 | SHORT | trend is bullish | 8385 | 8384 | 8404 | 8324 | STOP | 8405 | 12:00:15 | -28.5 |
| 11:55:18 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8383 | 8384 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -14.5 |
| 11:55:18 | 11:50 | SHORT | trend is bullish | 8383 | 8382 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -39.5 |
| 11:55:39 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8389 | 8390 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -20.5 |
| 11:55:39 | 11:50 | SHORT | trend is bullish | 8389 | 8388 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -33.5 |
| 11:56:01 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8389 | 8390 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -20.5 |
| 11:56:01 | 11:50 | SHORT | trend is bullish | 8389 | 8388 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -33.5 |
| 11:56:22 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8391 | 8392 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -22.5 |
| 11:56:22 | 11:50 | SHORT | trend is bullish | 8391 | 8390 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -31.5 |
| 11:56:43 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8390 | 8391 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -21.5 |
| 11:56:43 | 11:50 | SHORT | trend is bullish | 8390 | 8389 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -32.5 |
| 11:57:04 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8396 | 8397 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -27.5 |
| 11:57:04 | 11:50 | SHORT | trend is bullish | 8396 | 8395 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -26.5 |
| 11:57:25 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8394 | 8395 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -25.5 |
| 11:57:25 | 11:50 | SHORT | trend is bullish | 8394 | 8393 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -28.5 |
| 11:57:47 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8398 | 8399 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -29.5 |
| 11:57:47 | 11:50 | SHORT | trend is bullish | 8398 | 8397 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -24.5 |
| 11:58:08 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8394 | 8395 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -25.5 |
| 11:58:08 | 11:50 | SHORT | trend is bullish | 8394 | 8393 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -28.5 |
| 11:58:29 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8396 | 8397 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -27.5 |
| 11:58:29 | 11:50 | SHORT | trend is bullish | 8396 | 8395 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -26.5 |
| 11:58:50 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8396 | 8397 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -27.5 |
| 11:58:50 | 11:50 | SHORT | trend is bullish | 8396 | 8395 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -26.5 |
| 11:59:11 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8396 | 8397 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -27.5 |
| 11:59:11 | 11:50 | SHORT | trend is bullish | 8396 | 8395 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -26.5 |
| 11:59:33 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8398 | 8399 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -29.5 |
| 11:59:33 | 11:50 | SHORT | trend is bullish | 8398 | 8397 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -24.5 |
| 11:59:54 | 11:50 | LONG | candle filter: signal bar closed in the lower half of its range (0.40) | 8398 | 8399 | 8353 | 8433 | INCOMPLETE | 8377 | 12:44:57 | -29.5 |
| 11:59:54 | 11:50 | SHORT | trend is bullish | 8398 | 8397 | 8413 | 8333 | STOP | 8414 | 12:03:10 | -24.5 |
| 12:00:15 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8406 | 8407 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -37.5 |
| 12:00:15 | 11:55 | SHORT | trend is bullish | 8406 | 8405 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +20.5 |
| 12:00:36 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8407 | 8408 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -38.5 |
| 12:00:36 | 11:55 | SHORT | trend is bullish | 8407 | 8406 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +21.5 |
| 12:00:57 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8408 | 8409 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -39.5 |
| 12:00:57 | 11:55 | SHORT | trend is bullish | 8408 | 8407 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +22.5 |
| 12:01:19 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8406 | 8407 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -37.5 |
| 12:01:19 | 11:55 | SHORT | trend is bullish | 8406 | 8405 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +20.5 |
| 12:01:40 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8406 | 8407 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -37.5 |
| 12:01:40 | 11:55 | SHORT | trend is bullish | 8406 | 8405 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +20.5 |
| 12:02:07 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8406 | 8407 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -37.5 |
| 12:02:07 | 11:55 | SHORT | trend is bullish | 8406 | 8405 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +20.5 |
| 12:02:28 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8404 | 8405 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -35.5 |
| 12:02:28 | 11:55 | SHORT | trend is bullish | 8404 | 8403 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +18.5 |
| 12:02:49 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8409 | 8410 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -40.5 |
| 12:02:49 | 11:55 | SHORT | trend is bullish | 8409 | 8408 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +23.5 |
| 12:03:10 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8415 | 8416 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -46.5 |
| 12:03:10 | 11:55 | SHORT | trend is bullish | 8415 | 8414 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +29.5 |
| 12:03:32 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8413 | 8414 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -44.5 |
| 12:03:32 | 11:55 | SHORT | trend is bullish | 8413 | 8412 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +27.5 |
| 12:03:53 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8412 | 8413 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -43.5 |
| 12:03:53 | 11:55 | SHORT | trend is bullish | 8412 | 8411 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +26.5 |
| 12:04:14 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8411 | 8412 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -42.5 |
| 12:04:14 | 11:55 | SHORT | trend is bullish | 8411 | 8410 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +25.5 |
| 12:04:35 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8410 | 8411 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -41.5 |
| 12:04:35 | 11:55 | SHORT | trend is bullish | 8410 | 8409 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +24.5 |
| 12:04:56 | 11:55 | LONG | candle filter: stretched 4.7 ATR above VWAP (chasing) | 8412 | 8413 | 8368 | 8448 | INCOMPLETE | 8377 | 12:44:57 | -43.5 |
| 12:04:56 | 11:55 | SHORT | trend is bullish | 8412 | 8411 | 8428 | 8348 | INCOMPLETE | 8377 | 12:44:57 | +26.5 |
| 12:05:18 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8415 | 8416 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -42.5 |
| 12:05:18 | 12:00 | SHORT | trend is bullish | 8415 | 8414 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +29.5 |
| 12:05:39 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8412 | 8413 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -39.5 |
| 12:05:39 | 12:00 | SHORT | trend is bullish | 8412 | 8411 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +26.5 |
| 12:06:00 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8414 | 8415 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -41.5 |
| 12:06:00 | 12:00 | SHORT | trend is bullish | 8414 | 8413 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +28.5 |
| 12:06:21 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8414 | 8415 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -41.5 |
| 12:06:21 | 12:00 | SHORT | trend is bullish | 8414 | 8413 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +28.5 |
| 12:06:43 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8415 | 8416 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -42.5 |
| 12:06:43 | 12:00 | SHORT | trend is bullish | 8415 | 8414 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +29.5 |
| 12:07:10 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8410 | 8411 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -37.5 |
| 12:07:10 | 12:00 | SHORT | trend is bullish | 8410 | 8409 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +24.5 |
| 12:07:31 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8411 | 8412 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -38.5 |
| 12:07:31 | 12:00 | SHORT | trend is bullish | 8411 | 8410 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +25.5 |
| 12:07:52 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8411 | 8412 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -38.5 |
| 12:07:52 | 12:00 | SHORT | trend is bullish | 8411 | 8410 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +25.5 |
| 12:08:13 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8418 | 8419 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -45.5 |
| 12:08:13 | 12:00 | SHORT | trend is bullish | 8418 | 8417 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +32.5 |
| 12:08:34 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8417 | 8418 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -44.5 |
| 12:08:34 | 12:00 | SHORT | trend is bullish | 8417 | 8416 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +31.5 |
| 12:08:56 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8418 | 8419 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -45.5 |
| 12:08:56 | 12:00 | SHORT | trend is bullish | 8418 | 8417 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +32.5 |
| 12:09:17 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8416 | 8417 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -43.5 |
| 12:09:17 | 12:00 | SHORT | trend is bullish | 8416 | 8415 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +30.5 |
| 12:09:38 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8417 | 8418 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -44.5 |
| 12:09:38 | 12:00 | SHORT | trend is bullish | 8417 | 8416 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +31.5 |
| 12:09:59 | 12:00 | LONG | candle filter: stretched 5.3 ATR above VWAP (chasing) | 8420 | 8421 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -47.5 |
| 12:09:59 | 12:00 | SHORT | trend is bullish | 8420 | 8419 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +34.5 |
| 12:10:20 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8420 | 8421 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -39.5 |
| 12:10:20 | 12:05 | SHORT | trend is bullish | 8420 | 8419 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +34.5 |
| 12:10:42 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8421 | 8422 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -40.5 |
| 12:10:42 | 12:05 | SHORT | trend is bullish | 8421 | 8420 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +35.5 |
| 12:11:03 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8419 | 8420 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -38.5 |
| 12:11:03 | 12:05 | SHORT | trend is bullish | 8419 | 8418 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +33.5 |
| 12:11:24 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8411 | 8412 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -30.5 |
| 12:11:24 | 12:05 | SHORT | trend is bullish | 8411 | 8410 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +25.5 |
| 12:11:45 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8410 | 8411 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -29.5 |
| 12:11:45 | 12:05 | SHORT | trend is bullish | 8410 | 8409 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +24.5 |
| 12:12:12 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8409 | 8410 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -28.5 |
| 12:12:12 | 12:05 | SHORT | trend is bullish | 8409 | 8408 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +23.5 |
| 12:12:33 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8408 | 8409 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -27.5 |
| 12:12:33 | 12:05 | SHORT | trend is bullish | 8408 | 8407 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +22.5 |
| 12:12:54 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8406 | 8407 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -25.5 |
| 12:12:54 | 12:05 | SHORT | trend is bullish | 8406 | 8405 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +20.5 |
| 12:13:16 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8412 | 8413 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -31.5 |
| 12:13:16 | 12:05 | SHORT | trend is bullish | 8412 | 8411 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +26.5 |
| 12:13:37 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8413 | 8414 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -32.5 |
| 12:13:37 | 12:05 | SHORT | trend is bullish | 8413 | 8412 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +27.5 |
| 12:13:58 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8412 | 8413 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -31.5 |
| 12:13:58 | 12:05 | SHORT | trend is bullish | 8412 | 8411 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +26.5 |
| 12:14:19 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8418 | 8419 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -37.5 |
| 12:14:19 | 12:05 | SHORT | trend is bullish | 8418 | 8417 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +32.5 |
| 12:14:40 | 12:05 | LONG | candle filter: stretched 5.6 ATR above VWAP (chasing) | 8415 | 8416 | 8390 | 8470 | STOP | 8389 | 12:18:39 | -34.5 |
| 12:14:40 | 12:05 | SHORT | trend is bullish | 8415 | 8414 | 8450 | 8370 | INCOMPLETE | 8377 | 12:44:57 | +29.5 |
| 12:15:02 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8412 | 8413 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -39.5 |
| 12:15:02 | 12:10 | SHORT | trend is bullish | 8412 | 8411 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +26.5 |
| 12:15:23 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8402 | 8403 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -29.5 |
| 12:15:23 | 12:10 | SHORT | trend is bullish | 8402 | 8401 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +16.5 |
| 12:15:44 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8402 | 8403 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -29.5 |
| 12:15:44 | 12:10 | SHORT | trend is bullish | 8402 | 8401 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +16.5 |
| 12:16:05 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8402 | 8403 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -29.5 |
| 12:16:05 | 12:10 | SHORT | trend is bullish | 8402 | 8401 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +16.5 |
| 12:16:26 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8399 | 8400 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -26.5 |
| 12:16:26 | 12:10 | SHORT | trend is bullish | 8399 | 8398 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +13.5 |
| 12:16:48 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8396 | 8397 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -23.5 |
| 12:16:48 | 12:10 | SHORT | trend is bullish | 8396 | 8395 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +10.5 |
| 12:17:15 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8395 | 8396 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -22.5 |
| 12:17:15 | 12:10 | SHORT | trend is bullish | 8395 | 8394 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +9.5 |
| 12:17:36 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8394 | 8395 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -21.5 |
| 12:17:36 | 12:10 | SHORT | trend is bullish | 8394 | 8393 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +8.5 |
| 12:17:57 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8394 | 8395 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -21.5 |
| 12:17:57 | 12:10 | SHORT | trend is bullish | 8394 | 8393 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +8.5 |
| 12:18:18 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8391 | 8392 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -18.5 |
| 12:18:18 | 12:10 | SHORT | trend is bullish | 8391 | 8390 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +5.5 |
| 12:18:39 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8388 | 8389 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -15.5 |
| 12:18:39 | 12:10 | SHORT | trend is bullish | 8388 | 8387 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +2.5 |
| 12:19:01 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8390 | 8391 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -17.5 |
| 12:19:01 | 12:10 | SHORT | trend is bullish | 8390 | 8389 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +4.5 |
| 12:19:22 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8391 | 8392 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -18.5 |
| 12:19:22 | 12:10 | SHORT | trend is bullish | 8391 | 8390 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +5.5 |
| 12:19:43 | 12:10 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8396 | 8397 | 8382 | 8462 | STOP | 8381 | 12:22:17 | -23.5 |
| 12:19:43 | 12:10 | SHORT | trend is bullish | 8396 | 8395 | 8442 | 8362 | INCOMPLETE | 8377 | 12:44:57 | +10.5 |
| 12:20:04 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8395 | 8396 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -26.5 |
| 12:20:04 | 12:15 | SHORT | trend is bullish | 8395 | 8394 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | +9.5 |
| 12:20:25 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8387 | 8388 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -18.5 |
| 12:20:25 | 12:15 | SHORT | trend is bullish | 8387 | 8386 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | +1.5 |
| 12:20:47 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8392 | 8393 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -23.5 |
| 12:20:47 | 12:15 | SHORT | trend is bullish | 8392 | 8391 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | +6.5 |
| 12:21:08 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8390 | 8391 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -21.5 |
| 12:21:08 | 12:15 | SHORT | trend is bullish | 8390 | 8389 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | +4.5 |
| 12:21:29 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8390 | 8391 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -21.5 |
| 12:21:29 | 12:15 | SHORT | trend is bullish | 8390 | 8389 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | +4.5 |
| 12:21:50 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8389 | 8390 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -20.5 |
| 12:21:50 | 12:15 | SHORT | trend is bullish | 8389 | 8388 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | +3.5 |
| 12:22:17 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8380 | 8381 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:22:17 | 12:15 | SHORT | trend is bullish | 8380 | 8379 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:22:38 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8380 | 8381 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:22:38 | 12:15 | SHORT | trend is bullish | 8380 | 8379 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:23:00 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8378 | 8379 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:23:00 | 12:15 | SHORT | trend is bullish | 8378 | 8377 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:23:21 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8378 | 8379 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:23:21 | 12:15 | SHORT | trend is bullish | 8378 | 8377 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:23:42 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8379 | 8380 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -10.5 |
| 12:23:42 | 12:15 | SHORT | trend is bullish | 8379 | 8378 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 12:24:03 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8380 | 8381 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:24:03 | 12:15 | SHORT | trend is bullish | 8380 | 8379 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:24:24 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8378 | 8379 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:24:24 | 12:15 | SHORT | trend is bullish | 8378 | 8377 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:24:46 | 12:15 | LONG | candle filter: signal bar closed in the lower half of its range (0.37) | 8380 | 8381 | 8365 | 8445 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:24:46 | 12:15 | SHORT | trend is bullish | 8380 | 8379 | 8425 | 8345 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:25:07 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8384 | 8385 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -15.5 |
| 12:25:07 | 12:20 | SHORT | trend is bullish | 8384 | 8383 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -1.5 |
| 12:25:28 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8380 | 8381 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:25:28 | 12:20 | SHORT | trend is bullish | 8380 | 8379 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:25:49 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8381 | 8382 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:25:49 | 12:20 | SHORT | trend is bullish | 8381 | 8380 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:26:10 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8382 | 8383 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -13.5 |
| 12:26:10 | 12:20 | SHORT | trend is bullish | 8382 | 8381 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -3.5 |
| 12:26:32 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8382 | 8383 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -13.5 |
| 12:26:32 | 12:20 | SHORT | trend is bullish | 8382 | 8381 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -3.5 |
| 12:26:53 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8381 | 8382 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:26:53 | 12:20 | SHORT | trend is bullish | 8381 | 8380 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:27:20 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8379 | 8380 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -10.5 |
| 12:27:20 | 12:20 | SHORT | trend is bullish | 8379 | 8378 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 12:27:41 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8382 | 8383 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -13.5 |
| 12:27:41 | 12:20 | SHORT | trend is bullish | 8382 | 8381 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -3.5 |
| 12:28:02 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8385 | 8386 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -16.5 |
| 12:28:02 | 12:20 | SHORT | trend is bullish | 8385 | 8384 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -0.5 |
| 12:28:24 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8381 | 8382 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:28:24 | 12:20 | SHORT | trend is bullish | 8381 | 8380 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:28:46 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8390 | 8391 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -21.5 |
| 12:28:46 | 12:20 | SHORT | trend is bullish | 8390 | 8389 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | +4.5 |
| 12:29:07 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8393 | 8394 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -24.5 |
| 12:29:07 | 12:20 | SHORT | trend is bullish | 8393 | 8392 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | +7.5 |
| 12:29:28 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8391 | 8392 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -22.5 |
| 12:29:28 | 12:20 | SHORT | trend is bullish | 8391 | 8390 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | +5.5 |
| 12:29:49 | 12:20 | LONG | candle filter: signal bar closed in the lower half of its range (0.32) | 8390 | 8391 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -21.5 |
| 12:29:49 | 12:20 | SHORT | trend is bullish | 8390 | 8389 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | +4.5 |
| 12:30:10 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8389 | 8390 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -20.5 |
| 12:30:10 | 12:25 | SHORT | trend is bullish | 8389 | 8388 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | +3.5 |
| 12:30:32 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8390 | 8391 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -21.5 |
| 12:30:32 | 12:25 | SHORT | trend is bullish | 8390 | 8389 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | +4.5 |
| 12:30:53 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8386 | 8387 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -17.5 |
| 12:30:53 | 12:25 | SHORT | trend is bullish | 8386 | 8385 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | +0.5 |
| 12:31:14 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8380 | 8381 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:31:14 | 12:25 | SHORT | trend is bullish | 8380 | 8379 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:31:35 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8382 | 8383 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -13.5 |
| 12:31:35 | 12:25 | SHORT | trend is bullish | 8382 | 8381 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -3.5 |
| 12:31:56 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8381 | 8382 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:31:56 | 12:25 | SHORT | trend is bullish | 8381 | 8380 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:32:24 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8380 | 8381 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:32:24 | 12:25 | SHORT | trend is bullish | 8380 | 8379 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:32:45 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8380 | 8381 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:32:45 | 12:25 | SHORT | trend is bullish | 8380 | 8379 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:33:07 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8380 | 8381 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:33:07 | 12:25 | SHORT | trend is bullish | 8380 | 8379 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:33:28 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8387 | 8388 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -18.5 |
| 12:33:28 | 12:25 | SHORT | trend is bullish | 8387 | 8386 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | +1.5 |
| 12:33:49 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8384 | 8385 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -15.5 |
| 12:33:49 | 12:25 | SHORT | trend is bullish | 8384 | 8383 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -1.5 |
| 12:34:10 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8386 | 8387 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -17.5 |
| 12:34:10 | 12:25 | SHORT | trend is bullish | 8386 | 8385 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | +0.5 |
| 12:34:31 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8381 | 8382 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:34:31 | 12:25 | SHORT | trend is bullish | 8381 | 8380 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:34:52 | 12:25 | LONG | candle filter: stretched 3.2 ATR above VWAP (chasing) | 8382 | 8383 | 8363 | 8443 | INCOMPLETE | 8377 | 12:44:57 | -13.5 |
| 12:34:52 | 12:25 | SHORT | trend is bullish | 8382 | 8381 | 8423 | 8343 | INCOMPLETE | 8377 | 12:44:57 | -3.5 |
| 12:35:14 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8380 | 8381 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:35:14 | 12:30 | SHORT | trend is bullish | 8380 | 8379 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:35:35 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8380 | 8381 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:35:35 | 12:30 | SHORT | trend is bullish | 8380 | 8379 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:35:56 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8384 | 8385 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -15.5 |
| 12:35:56 | 12:30 | SHORT | trend is bullish | 8384 | 8383 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -1.5 |
| 12:36:17 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8384 | 8385 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -15.5 |
| 12:36:17 | 12:30 | SHORT | trend is bullish | 8384 | 8383 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -1.5 |
| 12:36:38 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8385 | 8386 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -16.5 |
| 12:36:38 | 12:30 | SHORT | trend is bullish | 8385 | 8384 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -0.5 |
| 12:37:00 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8384 | 8385 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -15.5 |
| 12:37:00 | 12:30 | SHORT | trend is bullish | 8384 | 8383 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -1.5 |
| 12:37:26 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8383 | 8384 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -14.5 |
| 12:37:26 | 12:30 | SHORT | trend is bullish | 8383 | 8382 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -2.5 |
| 12:37:47 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8378 | 8379 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:37:47 | 12:30 | SHORT | trend is bullish | 8378 | 8377 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:38:08 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8379 | 8380 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -10.5 |
| 12:38:08 | 12:30 | SHORT | trend is bullish | 8379 | 8378 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 12:38:30 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8376 | 8377 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:38:30 | 12:30 | SHORT | trend is bullish | 8376 | 8375 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:38:51 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8378 | 8379 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:38:51 | 12:30 | SHORT | trend is bullish | 8378 | 8377 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:39:12 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8377 | 8378 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -8.5 |
| 12:39:12 | 12:30 | SHORT | trend is bullish | 8377 | 8376 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -8.5 |
| 12:39:33 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8380 | 8381 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:39:33 | 12:30 | SHORT | trend is bullish | 8380 | 8379 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:39:54 | 12:30 | LONG | candle filter: signal bar closed in the lower half of its range (0.31) | 8381 | 8382 | 8352 | 8432 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:39:54 | 12:30 | SHORT | trend is bullish | 8381 | 8380 | 8412 | 8332 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:40:16 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8378 | 8379 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:40:16 | 12:35 | SHORT | trend is bullish | 8378 | 8377 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:40:37 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8375 | 8376 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 12:40:37 | 12:35 | SHORT | trend is bullish | 8375 | 8374 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -10.5 |
| 12:40:58 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8378 | 8379 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:40:58 | 12:35 | SHORT | trend is bullish | 8378 | 8377 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:41:19 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8379 | 8380 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -10.5 |
| 12:41:19 | 12:35 | SHORT | trend is bullish | 8379 | 8378 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 12:41:40 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8381 | 8382 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:41:40 | 12:35 | SHORT | trend is bullish | 8381 | 8380 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:42:02 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8379 | 8380 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -10.5 |
| 12:42:02 | 12:35 | SHORT | trend is bullish | 8379 | 8378 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 12:42:28 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8380 | 8381 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:42:28 | 12:35 | SHORT | trend is bullish | 8380 | 8379 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:42:50 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8378 | 8379 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:42:50 | 12:35 | SHORT | trend is bullish | 8378 | 8377 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:43:11 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8381 | 8382 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -12.5 |
| 12:43:11 | 12:35 | SHORT | trend is bullish | 8381 | 8380 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -4.5 |
| 12:43:32 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8380 | 8381 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -11.5 |
| 12:43:32 | 12:35 | SHORT | trend is bullish | 8380 | 8379 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -5.5 |
| 12:43:53 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8379 | 8380 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -10.5 |
| 12:43:53 | 12:35 | SHORT | trend is bullish | 8379 | 8378 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -6.5 |
| 12:44:15 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8376 | 8377 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -7.5 |
| 12:44:15 | 12:35 | SHORT | trend is bullish | 8376 | 8375 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -9.5 |
| 12:44:36 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8377 | 8378 | 8351 | 8431 | INCOMPLETE | 8377 | 12:44:57 | -8.5 |
| 12:44:36 | 12:35 | SHORT | trend is bullish | 8377 | 8376 | 8411 | 8331 | INCOMPLETE | 8377 | 12:44:57 | -8.5 |
| 12:44:57 | 12:35 | LONG | candle filter: rejected at resistance 8382.17 (upper wick 36% of the bar) | 8377 |  | 8351 | 8431 | NO_LATER_PRICES |  |  |  |
| 12:44:57 | 12:35 | SHORT | trend is bullish | 8377 |  | 8411 | 8331 | NO_LATER_PRICES |  |  |  |
