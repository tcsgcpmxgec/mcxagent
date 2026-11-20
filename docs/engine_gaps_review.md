# Engine gaps review: pending task list (owner, 19 Nov 2026)

Found while reviewing the 18 Nov session. Nothing here is changed live: each item is tested first (stored history,
then live paper), per the evidence-before-changes rule. Run everything in one Cloud Shell session once quota is back.

## Setup (Cloud Shell)
```
cd ~/mcxagent && git fetch origin && git checkout research && git pull
mkdir -p ~/hist && gsutil -m cp "gs://mcx01-514711-mcx-history/history/CRUDEOILM/contract/*.parquet" ~/hist/
```

## Tasks

| # | Engine | Gap | Test | Status |
|---|---|---|---|---|
| 1 | STR | After T1 the stop stays 1.5 ATR away (2 lots open): a reversal after T1 = net -2 ATR | extend research/t1_protect.py to STR | to build |
| 2 | CMV | No breakeven after T1: a reversal after T1 = net -1 ATR; with 1 lot T1 closes everything | `python3 -m research.t1_protect --hist ~/hist --out research/results/t1_protect.json` | ready |
| 3 | EIA | No target and no trail (18 Nov: +122 of 173 pts); targets in ATR and in R, 1-3 lots | `python3 -m research.eia_exits --hist ~/hist --out research/results/eia_exits.json` | ready |
| 4 | REJ | No target, 1 lot, hold to 23:15: a winner can turn into a full stop | REJ exit variants (targets, breakeven, trail, lock) | to build |
| 5 | VER | Only the 4H trend filter: shorts into the intraday bounce (3 losses 18 Nov) | intraday trend filter variants | to build |
| 6 | SES | Stop at the day extreme can be very wide | review stop width vs results | to review |
| 7 | All | No combined exposure limit: books stack the same direction (18 Nov all short) | combined-books backtest with a net-exposure cap | to build |
| 8 | All | No daily loss limit (PAPER_NO_LIMITS); must change before real money | decision only | note |
| 9 | All | 23:15 flatten takes the first tick (18 Nov EIA exit 7669 = that candle's high) | flatten variants (trail into the close, earlier exit) | to build |
| 10 | All | After the daily Kite login the engine runs on REST quotes (5 s) until a restart | restart after login, or fix the KiteTicker restart | to fix |
| 11 | All | Costs (~7-8 pts round trip) unverified against Kite's calculator | check a few trades by hand | to check |
| 12 | Dashboard | Ledger panel shows -587 while CMV made +3,121 on 18 Nov | find which ledger the panel reads | to check |
| 13 | Research | research/cmv_backtest.py verdict(): the drawdown test is reversed (never flags a deeper drawdown) | fix + re-read past CONVINCING verdicts | to fix |
| 14 | CMV | Daily trend (5/20) lags: misses V-shaped rebounds for days | review later with more history | note |
| 15 | CMV | Candidate settings (MA_SLOW 40 + targets 1/1.5/3); owner 19 Nov: stretch filter only for the most extreme chases. Compare stretch 4 / 5 / 6 / none, include the sessions since 17 Nov | `python3 -m research.lookback_variants --hist ~/hist --out research/results/candidate_stretch.json --only "stretch5,stretch6,no stretch"` (the candidate with stretch 4 always runs as the reference) | ready |

## New books still to build (docs/edge_catalog.md build order; status 19 Nov 2026)

| # | Item | Day type it covers | Status |
|---|---|---|---|
| E1 | Volatility-state filter on ses and rej, and on CMV after the 19 Nov loss (trade only when range/ATR >= 20-session median) | trend / breakout days | **to discuss** (with L1) |
| E2 | Overnight-gap direction filter on ses (09:00 open vs previous close) | trend days | to build (research only) |
| E3 | Range book `rng`: failed-breakout fade back into the India range + quiet-day range fade | **range days: no book covers them** (13 of 72 days, the known weak spot) | to build: highest value |
| E4 | US-open opening range breakout (first 30 min after 19:30 IST winter) | US-session trend | the existing grid "US breaks the Europe range" lost in 35 of 36 variants, so it needs the true 30-minute US-open range, not a rerun |
| E5 | `eia_fade` shadow book (mirror of eia), keep the side that wins after 10+ Wednesdays | news / EIA | to build |
| E6-E9 | basis-momentum curve, daily trend as size input, MCX vs WTI x USDINR fair value, Monday size cut | - | later: need more data / the continuous daily series first |
| done | eia follow-through book | news / EIA | live since 18 Nov |

Also pending from docs/pending_settings.md (owner decisions, nothing applied): CMV candidate settings (stretch 4 ATR,
MA_SLOW 40, targets 1/1.5/3); VER start 18:00 instead of 12:30 (12:30 lost -9,380 over 71 sessions, 18:00 +2,024);
continuous daily series for the daily trend (blocker for the 20/60 daily setting and for E7).

## Next Cloud Shell session: order of work
0. Review the 19 Nov live paper session first (all books, untouched engine) and add its findings to this list.
1. Setup (top of this file), then run the ready tests: #2 t1_protect, #3 eia_exits, #15 candidate stretch 4/5/6/none.
2. Claude builds the remaining tests: #1 STR T1 protection, #4 REJ exits, #5 VER intraday filter, #7 combined exposure,
   #9 flatten, #13 verdict fix; run them.
3. Engine build-ups (research scripts first, each new book off by default with a parity test): E3 range book `rng`
   (first: the only uncovered day type), E1/E2 ses filters, E4 US-open ORB, E5 eia_fade shadow book.
4. Owner decides from the numbers; changes go live only on his deploy, never during a live session.

## Go-live plan (owner 19 Nov 2026: real orders from end of December, small capital)

| # | Task | Status |
|---|---|---|
| G1 | Finish this list; pick the 1-2 books that pass the tests | pending |
| G2 | Execution logging on paper (free): bid/ask + 5-level depth at every paper fill, signal-to-action delay, costs checked against Zerodha's calculator | to build |
| G3 | Move from Cloud Run + Memorystore (~Rs 7-9k/month est.) to one e2-small VM in asia-south1 (~Rs 1-1.5k/month est.): same Docker image, open-source Redis on the VM, static external IP on the VM, GCS kept for journal/history | to build |
| G4 | Static IP whitelisted in the Kite developer console (orders are rejected from other IPs since 1 Apr 2026; one change per week). Written confirmation from Zerodha support: own app, <= 10 orders/sec, no algo registration | owner |
| G5 | Order module: place_order on MCX, order updates, rejections, partial fills, broker-held SL orders modified on trail / cancelled on target, reconcile with kite.positions() every cycle, one instance only, idempotent retries, margin check | to build |
| G6 | Risk on: daily loss limit (PAPER_NO_LIMITS off), max trades, consecutive-loss cut, combined exposure cap, kill switch that cancels and squares off (tested) | to build |
| G7 | Rotate the exposed admin key and Kite API secret; phone alerts for every order, rejection and mismatch | owner + build |
| G8 | Dry-run mode: logs exactly what it would send, for a week of live sessions | to build |
| G9 | End of December: 1 lot CRUDEOILM, one book; compare real fills and contract notes with paper before adding lots or books | owner |

## Books must be truly different (owner 19 Nov 2026)
A book's value comes from winning and losing on different days. On 18 Nov CMV, EIA, VER and STR's signals were all
short at once: on a reversal they all lose together, which is one bet placed four times, not four edges.

| # | Task | Status |
|---|---|---|
| D1 | Daily P&L correlation between every pair of books in every combined result (backtest and live paper); books that move together count as one edge | to build |
| D2 | Combined exposure cap across books, e.g. at most 2 books in the same direction at once (extends item 7); backtest the cap at 1 / 2 / 3 | to build |
| D3 | All books keep running on paper; real money starts with the 1-2 books that pass the bar, then one book at a time, each only if its daily P&L does not move with the books already live | owner |

## From the 19 Nov live session (TO DISCUSS with the owner before building)
19 Nov 13:30: CMV SHORT 4 lots at 7686 (13:15 close broke the 8-candle low 7697), stop 7731 (2 ATR = 45 pts), stopped
at 7733 at 14:14, -47 pts, -Rs 1,984; best only +5 pts. A range day: India range 7659-7735 (76 pts), the "breakout"
was mid-box; ATR fell from ~40 to ~22, so the stop was tight and risk sizing gave 4 lots (~Rs 37k margin, nearly the
whole account). Stop filled ~2 pts worse (REST polling).

| # | Item | Status |
|---|---|---|
| L1 | Lot cap per trade (e.g. max 2-3 lots) so a quiet-day tight stop does not put nearly all margin in one trade; check against E1 (volatility filter) which would also have blocked this entry; L1 and E1 are discussed together (cap, filter, or both) | **to discuss** |
| L2 | Opposite trades across books: 19 Nov SES LONG 7757 (14:45, India-range breakout) and REJ SHORT 7730 (16:30, failed new high 7770) open together = about flat net exposure, costs paid twice. Coordinator (D1/D2) to decide: block opposite trades in the same window, allow as a deliberate hedge, or net them | **to discuss** (with L1/E1) |

## Book exit study (owner 19 Nov: entries right, stop/target not configured): research/book_exits.py
Ready. One-day check on 19 Nov (15m candles): REJ best with PROFIT_LOCK 1/0.5 (+1,088 vs -768 live), reversal (+798),
trail 2 ATR (+488), BE +1 ATR (+408); fixed targets lost (re-entry after the target). SES only a stop 0.5-1 ATR beyond
the day low survived the 7644 sweep (+379 open at 18:15 vs -1,061). STR with no filter lost (-1,438 on 3 lots then +480
open): the filter was right on the 14:30 long. One day only.
Runs: `python3 -m research.book_exits --hist ~/hist --out research/results/book_exits.json` (MCX, ~72 sessions) and
`python3 -m research.book_exits --proxy ~/hist/PROXY_WTI_INR_5minute.parquet --start 2026-05-19 --out research/results/book_exits_proxy6m.json`
(6 months on the PROXY). | ready |

## 19 Nov full-session review (daily routine, 20 Nov; data from /api/v1/rulebooks/chart, untouched engine)
Day: open 7659, high 7858 (19:30), low 7644 (17:00), close 7808; range 214 = ~5 ATR. India range 7659-7735 (76 pts,
ATR fell to ~21) = quiet; Europe swept both sides (7644-7811) = whipsaw; US trended up to 7858 then chopped.
Net: CMV -1,983.67 | SES -1,061.29 | REJ -851.41 | STR +212.66 | EIA no trade (Thursday) | VER no trade shown. Total -3,683.71.

| Book | Side/lots | Entry | Stop | Exit | Pts | Rs | Best while open |
|---|---|---|---|---|---|---|---|
| CMV | S 4 | 7686 13:30 | 7730.9 | 7733 14:14 SL | -47 | -1,984 | +5 |
| SES | L 1 | 7757 14:45 | 7658 | 7657 17:00 SL | -100 | -1,061 | +13 |
| REJ | S 1 | 7730 16:30 | 7800.6 | 7809 18:24 SL | -79 | -851 | +86 (7644) |
| STR 5m | S 1 / 2 | 7809 20:55 | 7858 | 7784 T1 / 7804 23:15 | +25 / +5 | +188 / +24 | +64 (7745) |

Signals not taken: STR LONG 14:30 (+102 best) and 18:00 (+77): trend filter (MA20 < MA60); REJ LONG 17:15 (+139):
REJ short still open (one position per book). book_exits one-day run (60 bars): REJ PROFIT_LOCK 1/0.5 +958/lot vs -920,
reverse +586, trail 2 ATR +150; SES stop 0.5-1 ATR beyond the low -71 vs -1,061; STR without filter still -248 (filter
right again). ONE DAY: not evidence.

Supports: #4 / book exit study (REJ was +86 then a full stop), L1+E1 (CMV 4 lots on a quiet India range), #6 (SES stop
at the day extreme, swept by 14 pts then +201 to the high), #10 (REJ stop filled 8 pts worse than 7800.6), #1 (STR
stop stayed at 7858 after T1; 2 lots gave back +64 to +5), D1/D2 (SES long and REJ short open together 16:30-17:00).
New, to discuss:
- N1: REJ reverse on an opposite rejection while a REJ position is open (17:15 long blocked, +139 best). Already a
  variant in research/book_exits.py; judge it on the --hist / --proxy runs, not this day.
- N2: Data check: chart has no VER trades for 19 Nov and the watchdog still reads the CMV run (8 live trades); confirm
  VER was off or idle on 19 Nov.
