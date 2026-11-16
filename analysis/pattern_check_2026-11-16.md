# Pattern check: CRUDEOILM, 2026-11-16

Read-only review of the day's decision journal. No engine code, rules or settings were changed.

- Script: `analysis/pattern_check_2026-11-16.py` (run: `python3 analysis/pattern_check_2026-11-16.py ~/j`)
- Source: `gs://mcx01-514711-mcx-history/journal/2026-11-16/*.jsonl` (386 files; raw files are not in the repo)
- Coverage: the Kite session was expired 09:00-09:49 (49 CYCLE_BLOCKED per symbol). CRUDEOILM has 337 CYCLE_EVALUATED
  cycles with live ltp from **09:49:34 to 12:44:57**, roughly one cycle every 21 s.

## Question

Would a rule "bearish **structure shift** plus a **rejection at a resistance zone**" have taken the 12:05-12:15 reversal
short without also taking the shorts that were stopped between 11:15 and 11:50?

## 1. Bars where `pa_bearish` contained structure shift, pin bar or engulfing

Patterns are read on the last closed 5-minute bar, so each one repeats on every cycle until the next bar closes
(14 cycles per bar here). `ltp` is the live price on those cycles.

| Bar (closed) | Cycles | ltp range on those cycles | `pa_bearish` | `pa_bullish` on same bar | Nearest resistance (kind), pts above first ltp | Trend / regime |
|---|---|---|---|---|---|---|
| 11:50 | 11:55:18-11:59:54 | 8383-8398 | pin bar | break & retest of SWING_HIGH | 8385 (SWING_HIGH), 2.0 | BULLISH / BREAKOUT_EXPANSION |
| 12:10 | 12:15:02-12:19:43 | 8388-8412 | engulfing bar | none | 8416 (SWING_HIGH), 4.0 | BULLISH / BREAKOUT_EXPANSION |
| 12:30 | 12:35:14-12:39:54 | 8376-8385 | engulfing bar, break & retest of SWING_HIGH | none | 8382.17 (VAH), 2.2 | BULLISH / BREAKOUT_EXPANSION |

**Bearish structure shift: 0 cycles all day.**

Other bearish patterns outside the three requested (for context): 12:15 bar "break & retest of SWING_HIGH",
12:20 bar "break & retest of SWING_LOW". The 11:20-11:45 bars had **no** bearish pattern at all.

## 2. SHORT scoring (30-point stop, 50-point target, stop checked first)

Entry is the ltp on the first cycle that showed the pattern for that bar. The trade is walked forward over every later
CRUDEOILM ltp sample.

| Bar | Entry | Result | P&L (pts) | Best / worst excursion (pts) |
|---|---|---|---|---|
| 11:50 pin bar | 8383 at 11:55:18 | **STOP** at 12:03:10 | -30 | 0 / 32 |
| 12:10 engulfing | 8412 at 12:15:02 | OPEN at journal end 12:44:57 | +35 (unrealised) | 37 / 0 |
| 12:30 engulfing + B&R | 8380 at 12:35:14 | OPEN at journal end 12:44:57 | +3 (unrealised) | 5 / 5 |

No short reached its 50-point target before the journal ends.

## 3. Verdict

**The rule cannot be tested on this day as written; it takes no trades.**

- No bar had a bearish structure shift, at any resistance distance (5, 10, 15, 20, 30 points or unlimited), with or
  without a pin bar / engulfing bar on the same bar. So it would **not** have taken the 12:05-12:15 reversal.
- **No shorts were taken or stopped between 11:15 and 11:50 in this journal.** The paper note is "no signal" on every
  cycle, the council decision is REJECT / NO_TRADE all day, and the 11:20-11:45 bars carry no bearish pattern. Those bars
  were rejected as *long* plans (VWAP "stretched", "closed in the lower half", "no room" to resistance). If the stopped
  shorts came from another source (CRUDEOIL, a replay, or a manual read), they still need to be identified and scored.
- The only short that these patterns would have produced and that was stopped is the **11:50 pin bar**
  (8383, stopped 12:03:10).

What *does* separate the bars on this day (a comparison, not the requested rule):

| Rule (no structure shift required) | Bars taken | Result |
|---|---|---|
| Bearish pin bar or engulfing, resistance within 5 pts (any distance gives the same) | 11:50, 12:10, 12:30 | -30, +35 open, +3 open |
| Same, **and no bullish pattern on the same bar** | 12:10, 12:30 | +35 open, +3 open |

The "no opposing pattern" filter drops the 11:50 pin bar, which also showed a bullish break & retest. That is **two
trades on one day**, and the filter was found by looking at this same day. It is a hypothesis to backtest, not evidence.

## 4. Assumptions

- Symbol CRUDEOILM only; CRUDEOIL was not analysed (the journal shows identical cycle counts for both).
- Pattern names are matched by substring in `quant.pa_bearish`: "structure shift", "pin bar", "engulfing".
- One trade per 5-minute bar, entered at the ltp of the first cycle that showed the pattern.
- Fixed 30-point stop and 50-point target, measured from ltp; stop checked before target on each sample.
- "At a resistance zone" = `quant.nearest_resistance` at most N points above ltp on the entry cycle (several N tested).
  The engine's own nearest resistance was used; zones were not rebuilt.
- "Rejection" = a bearish pin bar or engulfing bar on the same bar.

## 5. Limits

- **Sample size:** one session, three qualifying bars. Nothing here is statistically meaningful.
- **Price resolution:** ltp is sampled about every 21 s. Spikes between samples are missed, so stops and targets that
  were touched intrabar may not register. Stop-first ordering only matters within a single sample here.
- **Truncated day:** the journal ends at 12:44:57, so two of three trades are unrealised.
- **No costs:** the roughly 7-8 points per round trip (unverified against Kite calculators) are not deducted.
- **Why structure shift stayed silent is not verified.** `core/price_action.py::structure_shift` needs the last two swing
  highs *and* the last two swing lows rising, then the first close through the last confirmed swing low. Swings are only
  confirmed after later bars, so it likely lags. The journal does not hold the bars, so this needs a replay of the day's
  stored 5-minute history.

## Next steps (read-only)

1. Replay 2026-11-16 from stored 5-minute bars to see which structure-shift condition failed at 12:05-12:15.
2. Find the source of the "11:15-11:50 stopped shorts" and score them with the same method.
3. Backtest "bearish rejection pattern near resistance, no opposing pattern" over the ~6 months of stored history
   before treating it as a rule.
