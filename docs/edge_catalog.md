# MCX crude edge catalog: proven rules for parallel books

Written 2026-11-18 for Claude Code sessions working on mcxagent. Owner's goal: run several small, independent edges as
parallel paper books (each its own Redis book, like `rulebooks/`), so that whatever type of day crude gives, at
least one book is built for it. A published paper is a reason to TEST a rule on MCX, never proof that it works on MCX.

## Evidence levels

- **A**: proven on MCX in this repo's own backtest, after costs.
- **B**: proven in published research on crude or other futures; untested on MCX.
- **C**: idea only, no study behind it.

## The bar (unchanged owner rules apply: live data only, no rule changes during a live session, deploy is the owner's)

A book goes from research to paper when its MCX backtest (real CRUDEOILM 5m in GCS, `research/` code) shows:
1. >= 30 trades, after costs at 1 AND 2 points slippage;
2. profit factor >= 1.3 and positive in BOTH halves of the test period;
3. small parameter changes (neighbours) do not flip it to a loss.

Paper to real money: 40+ live paper trades inside the backtest's range. Books that win and lose on the same days count
as one edge: report the daily-P&L correlation between books with every combined result.

## Regime coverage today

| Book | Trend day | Range day | Reversal day | News / EIA | Evidence |
| --- | --- | --- | --- | --- | --- |
| CMV (momentum + curve) | earns | loses | loses | - | A, weak at live settings |
| VER (VWAP + 9 EMA + RSI) | earns | loses | - | exits before EIA | A, weak |
| ses (session breakout) | earns | stopped out | - | - | A |
| rej (rejection) | - | sometimes | earns | - | A |
| eia (EIA follow-through) | - | - | - | earns if momentum holds | B, live from 18 Nov |
| **missing: range book** | - | **needed** | - | - | - |

Day types 10 Aug - 17 Nov (research/results/points_by_daytype_2026-11-17.json): trend up 18, trend down 11, reversal
up 6, reversal down 5, range 13, mixed 19 of 72. CMV candidate's LONG trades on range + mixed days lost Rs 3,198.

## Already running (research branch results, 10 Aug - 17 Nov 2026, 1 pt slippage, after costs)

| Book | Trades | Win % | PF | Net Rs | Note |
| --- | --- | --- | --- | --- | --- |
| ses | 58 | 57 | 1.91 | +20,804 | +18,781 of it in the 2nd half: not yet proven across regimes |
| CMV candidate (not live) | 60 | 73 | 1.86 | +15,709 | PF 1.25 at 2 pt slippage |
| rej | 69 | 30 | 1.43 | +10,555 | positive both halves |
| CMV live | 63 | 54 | 1.20 | +4,985 | loses at 2 pt slippage (-1,511) |
| VER from 18:00 | 89 | - | - | +2,024 | half 1 -3,666, half 2 +5,690 |
| eia | 0 | - | - | - | starts 18 Nov 2026; B evidence only |

## Candidate edges to add, in build order

`ses` runs live with no filters between the rules (owner's choice, see CLAUDE.md). Filters 1 and 2 are research only:
report them, and change the live book only when the owner approves.

### 1. Volatility-state filter on ses and rej (B, cheapest, data in hand)
- Evidence: ORB on crude oil futures, average return difference between the highest and lowest volatility state of
  about 200 basis points per day (Lundström); intraday predictability is stronger on higher-volatility, larger-jump
  days (Gao/Han/Li/Zhou-type intraday momentum studies on commodity markets).
- Rule to test: trade `ses` only when the India range height (09:00-13:30) or ATR14(15m) at 13:30 is >= its trailing
  20-session median. Variants: 50th / 60th / 70th percentile; ratio to the 20-day average daily range.
- Test: `research/session_ranges.py` stop "day", sessions (1,), + the filter; same verdict rule as above.

### 2. Overnight-gap direction filter on ses (B)
- Evidence: in crude, the first half-hour return predicts the last half-hour, and its OVERNIGHT component carries more
  of the predictive information than the open half-hour (Wen, Gong, Ma, Xu, Economic Modelling 2021, USO 2006-2018).
- MCX rule: gap = 09:00 open vs the previous session's close (WTI and USDINR moved it overnight). Take `ses`
  breakouts only in the gap's direction; variant: only when |gap| >= 0.3 x ATR(daily).
- Test: same as 1; also report gap-against trades separately (they may be a fade edge).

### 3. Range book: failed-breakout fade (B for the idea, the missing regime)
- Evidence: intraday overreaction followed by proportional reversals is confirmed for commodity futures (overreaction
  hypothesis on intraday commodity data, PMC9759686); rej already shows reversal works on MCX (A).
- Rule to test: after a `ses` breakout, a 15m close back INSIDE the India range (past the broken edge, or past its
  middle) = failed breakout -> enter the other way, target the opposite range edge, stop beyond the failed
  breakout's extreme, flatten 23:15. `session_ranges.run(..., fail="level"|"mid")` already detects failures as an
  EXIT; add the reverse ENTRY as a new book.
- Also test a plain range fade: on days whose India range is < its 20-session median (quiet-range days), fade 15m
  closes outside the range back to the middle, until 18:30.

### 4. US-session opening range breakout (B)
- Evidence: ORB on crude oil futures earns significantly more than zero with a higher success rate (Holmberg,
  Lönnbark, Lundström, Finance Research Letters 2013); ORB profitable 2016-2023 on QQQ (Zarattini, Aziz 2023).
- MCX rule: the US regular session opens 09:00 New York = 19:30 IST in winter, 18:30 IST in US summer time. Range =
  first 30 minutes after that open; trade a 15m close beyond it, stop at the other side, flatten 23:15.
- First check `research/results/session_ranges_2026-11-17.json`: its grid already tried "US breaks Europe range"
  (sessions (2,)); if that lost, the US-open ORB needs a different range definition, not a rerun.

### 5. EIA: follow-through vs fade, side by side (B, conflicting papers)
- For follow-through: on EIA days the third half-hour (the release) predicts the last half-hour (Wen, Indriawan,
  Lien, Xu, Energy Journal 2023). This is the live `eia` book.
- Against: the price response to oil-inventory news over-reacts and is partly compensated in the hours after
  (IAEE study on WTI intraday data and inventory releases).
- Do: add `eia_fade` as a SHADOW book (journal only, or a separate paper book) with the mirror rule; after 10+ EIA
  Wednesdays, keep the side whose result is positive. MCX closes before the NYSE last half-hour, so the paper's exact
  rule cannot be traded: our exit is 23:15.

### 6. Basis-momentum on the M1/M2 curve (B, wait for data)
- Evidence: basis-momentum (momentum of the first-nearby minus the second-nearby contract) is the strongest commodity
  return predictor in the cross section and time series (Boons and Porras Prado, Journal of Finance 2019). It is
  measured over 12 months there; intraday use is untested.
- Use: a curve method for CMV (`CMV_SPREAD_METHOD`), next to zscore / carry / carrymom, measured over N sessions of M1
  vs M2 returns. Test only when stored M1/M2/M3 history reaches 60+ sessions (it starts 19 Oct 2026).

### 7. Time-series momentum as the daily bias (B, already partly in CMV)
- Evidence: significant time-series momentum in every one of 58 liquid futures including commodities (Moskowitz,
  Ooi, Pedersen 2012); profitable for nearly all commodity futures since 1985 (Hurst, Ooi, Pedersen 2017); volatility
  scaling raises its alpha from 0.41% to 1.27% a month in one re-test.
- Use: daily trend as a SIZE input (full size with the trend, half against), not a hard block: the blocker in
  docs/pending_settings.md (daily trend unavailable after a roll) must be fixed first with a continuous daily series.

### 8. MCX vs WTI x USDINR fair value (C for trading; B for the linkage)
- Evidence for the link only: MCX and NYMEX energy prices are cointegrated, and NYMEX/ICE lead price discovery with
  MCX following.
- Idea: fair = WTI x USDINR (+ a rolling basis). When MCX trades unusually rich/cheap vs fair (z-score of the basis
  over 20 sessions), expect reversion. Needs a live WTI feed (Kite has no NYMEX); the Dukascopy WTI x FRED USD/INR
  proxy in gs://mcx01-514711-mcx-history/proxy/WTI_INR/ is enough for a first backtest at 15m-1h.

### 9. Monday size cut (B, weak)
- Evidence: crude volatility on Mondays is significantly higher than other weekdays and returns lower, but a Monday
  long-short rule did not beat buy-and-hold significantly (Auer, Energy Economics 2014).
- Use: risk sizing only (e.g. half size on Monday mornings), never a signal. Low priority.

## What NOT to add
- Lead-lag between WTI ticks and MCX: real, but retail latency through Kite is too slow.
- More trend books: four of five books already earn on trend days; another one adds correlation, not coverage.

## Build order
1. Filters 1 and 2 on `ses` (research scripts only, existing data). Report with and without, both halves.
2. Range book 3 (new rule book `rng`, same pattern as `rulebooks/`: pure signals + parity test + own Redis book).
3. Check the existing US-session grid, then 4 if warranted.
4. `eia_fade` shadow book (5).
5. Later, when data allows: 6, 7 (after the continuous daily series), 8 (proxy backtest first).

Every new book: off by default, `RULEBOOKS_BOOKS` controls it, parity test vs its research script on all stored
sessions, journal `RULEBOOK_DECISION`, and the owner decides when it goes live.

## Sources
- Moskowitz, Ooi, Pedersen, "Time Series Momentum", JFE 2012: https://papers.ssrn.com/abstract=2089463
- Hurst, Ooi, Pedersen, "A Century of Evidence on Trend-Following Investing", 2017: https://fairmodel.econ.yale.edu/ec439/hurst.pdf
- Kim, Tse, Wald, "Time Series Momentum and Volatility Scaling" (summary): https://quantpedia.com/deconstructing-the-time-series-momentum-strategy/
- Wen, Gong, Ma, Xu, "Intraday momentum and return predictability: Evidence from the crude oil market", Economic Modelling 2021: https://econpapers.repec.org/RePEc:eee:ecmode:v:95:y:2021:i:c:p:374-384
- Wen, Indriawan, Lien, Xu, "Intraday Return Predictability in the Crude Oil Market: The Role of EIA Inventory Announcements", Energy Journal 2023: https://ideas.repec.org/a/aen/journl/ej44-5-xu.html
- Intraday return predictability across commodity markets (stronger on high-volatility days): https://distantreader.org/stacks/cord/cord-0842534-suyml1ad.txt
- Holmberg, Lönnbark, Lundström, "Assessing the profitability of intraday opening range breakout strategies", FRL 2013 (crude oil futures): https://econpapers.repec.org/RePEc:hhs:umnees:0845
- Lundström, "On the Returns of Trend-Following Trading" (ORB across volatility states, crude): https://econpapers.repec.org/RePEc:hhs:umnees:0974
- Zarattini, Aziz, "Can Day Trading Really Be Profitable?", 2023: https://papers.ssrn.com/abstract=4416622
- Intraday overreaction in commodity futures: https://pmc.ncbi.nlm.nih.gov/articles/PMC9759686
- WTI intraday response to inventory news (over-reaction partly compensated): https://www.iaee.org/en/publications/download-view.aspx?id=3334
- Boons, Porras Prado, "Basis-Momentum", Journal of Finance 2019: https://ideas.repec.org/a/bla/jfinan/v74y2019i1p239-279.html
- Auer, "Daily seasonality in crude oil returns and volatilities", Energy Economics 2014: https://econpapers.repec.org/RePEc:eee:eneeco:v:43:y:2014:i:c:p:82-88
- Commodity term structure strategies (backwardation long / contango short): https://www.cxoadvisory.com/commodity-futures/classic-paper-returns-from-commodity-futures
- Term structure no better than random for single commodities: https://ageconsearch.umn.edu/record/285844/files/Peterson_NCCC_134_2015.pdf
- MCX-NYMEX energy cointegration: https://pure.jgu.edu.in/id/eprint/2295/1/International%20linkages%20of%20the%20Indian%20commodity%20futures%20markets.pdf
- Crude price discovery led by NYMEX/ICE, then MCX: https://e-helvetica.nb.admin.ch/api/download/urn%3Anbn%3Ach%3Abel-352945%3Adis4206.pdf
