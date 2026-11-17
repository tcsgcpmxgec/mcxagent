# Pending setting change (saved 2026-11-17, NOT applied; owner will decide after some days of live paper)

Stronger momentum settings from the PROXY robustness test (research/proxy_robustness.py, Dukascopy WTI x FRED USD/INR,
2021-2026; chosen on 2021-2023 only, held up on 2024-2026; all 27 small-change neighbours PF > 1):

    CMV_MA_FAST=25  CMV_STOP_ATR=1.5  CMV_DAILY_FAST=20  CMV_DAILY_SLOW=60   (breakout stays 8)

Apply:  gcloud run services update mcxagent-quant-council --project mcx01-514711 --region asia-south1 \
          --update-env-vars CMV_MA_FAST=25,CMV_STOP_ATR=1.5,CMV_DAILY_FAST=20,CMV_DAILY_SLOW=60
Undo:   ... --remove-env-vars CMV_MA_FAST,CMV_STOP_ATR,CMV_DAILY_FAST,CMV_DAILY_SLOW

Proxy result, 1 lot, costs included: PF 1.15-1.16 before costs (+3 pts/trade) but still about -Rs 26 to -30 per trade
after costs. Trade-off: the 20/60 daily trend lags sharp reversals (it blocked the Nov-2026 short breakouts; on the
real Oct-Nov MCX window the current 5/20 did better). Results in gs://mcx01-514711-mcx-history/proxy/WTI_INR/.

## BLOCKER found 2026-11-17 (replay of 16 Nov 2026, real MCX DEC vs JAN)
The live engine reads the daily trend from the CURRENT contract's own daily candles. CRUDEOILM26DECFUT had only 21
stored sessions on 16 Nov, so a 20/60 daily trend is UNAVAILABLE and the engine fails closed: 0 trades all day.
The 6-year proxy test used one continuous series, so it never hit this. Before applying 20/60 the daily trend must
come from a continuous series (Kite continuous day candles, or the stitched M1 history), with a test.
Same replay: live rules (daily 5/20) took 0 trades on a 250-pt fall (daily read NONE after a 3-day bounce); with the
daily filter off they took 1 SHORT 8239 -> 8028 (2 lots, +Rs 4,143). One day only: not evidence to change anything.

# Rule-variant backtest, 17 Nov 2026 (why CMV and VER missed the 16:00-19:45 rally) - NOTHING applied
Script: research/rule_variants.py, results: research/results/rule_variants_2026-11-17.json. Real MCX 5m, 10 Aug - 16 Nov
2026 (71 sessions; 17 Nov is stored only by the 23:58 job, re-run to include it), Rs 40,000, costs included, halves split
28 Sep. Verdict rule: more net Rs overall AND in each half, no deeper drawdown, >= 20 trades.

CMV, live settings: 62 trades, PF 1.70, net +Rs 7,094, max DD -Rs 5,071.
- Daily filter off: -Rs 7,797 (180 trades). Daily off + half size when it disagrees: -Rs 1,537. The daily filter cost the
  16/17 Nov moves but is worth ~Rs 9-15k over the period: KEEP IT.
- Session trend (close > MA20 > rising, above the session average): -Rs 6,633. Gap rule: +Rs 2,075 (worse). Time stop
  (8 bars < 0.5 ATR): +Rs 6,927 (neutral). All combinations worse.
- Slow MA 40 instead of 60: +Rs 8,677, PF 1.95, same DD, passes the rule, BUT half 1 is only +Rs 19 better and the
  neighbours are unstable (MA35 +3,176, MA45 +9,926 but worse half 1, MA50 +7,305 but half 1 -714). Candidate only:
  re-test with 17 Nov and the next sessions before applying (CMV_MA_SLOW=40).
VER (same ver.rules; exits checked on 5m closes, live checks every 5 s):
- Live start 12:30: 180 trades, 19% wins, -Rs 9,380, DD -Rs 21,363. Start 18:00 (the original spec): 89 trades,
  +Rs 2,024 (half 1 -3,666, half 2 +5,690). 09:30: -Rs 8,306. 4H MACD filter off: -Rs 42,656. 1H filter: -Rs 16,343.
  The 4H filter is essential; the 12:30 start looks like the problem. Owner to decide (VER_START=18:00).

# 30-point scalp rules, 17 Nov 2026 - NOTHING applied; review with the owner
Script: research/scalp_rules.py, results: research/results/scalp_rules_2026-11-17.json (1,200 rule sets). Real MCX 5m,
10 Aug - 16 Nov (71 sessions), target +30, stops 15/20/25, breakeven +15, time stop 60 min, 1 lot, costs (about Rs 63 =
6.3 pts per trade plus 1 pt slippage per side), max 6 scalps a day. Chosen on 10 Aug - 27 Sep, checked on 28 Sep - 16 Nov.
- 0 of 1,068 rule sets (>= 20 trades) were positive in both halves; none positive over the full period.
- Only 25 of 1,200 have a positive GROSS edge before costs. Best: momentum bar (>= 1.5 ATR, close in top/bottom 20%)
  + VWAP side + 15m trend + 30 pts of room, US session 17:30-22:45, stop 25: 84 trades, 52% wins, +3.0 pts/trade gross,
  -Rs 2,747 net (both halves negative). Even counting bars that touched stop and target as wins: about -Rs 1,627.
- Breakouts (brk6) and EMA pullbacks are worst (median -Rs 35k / -37k): they trade too often into noise.
Read: with 5m rules alone a 30-pt scalp does not beat ~8 pts of costs + slippage per trade. The best base (momo + vw +
t15 + room, US session) has ~3 pts/trade gross; Gemini would have to remove enough losing scalps to add ~4-5 pts/trade.
Gemini+CMV hybrid backtest (research/gemini_hybrid.py) dropped by the owner on 17 Nov 2026; script removed (git history keeps it).

# Scalping guide (CL/MCL article), tested 17 Nov 2026 - DROPPED, nothing applied
Scripts: research/scalp_master.py (5m, all combinations, also the 6-year PROXY), research/scalp_article.py (the whole
guide: US-session timing, EIA, VWAP + 9/20 EMA, pin bars, key-level momentum on volume, volume-node breakout, low-vol
range rejection, the 80% rule on yesterday's value area, max 15-pt stops, scale-out), research/fetch_kite_minute.py
(real Kite 1-minute candles). Results in research/results/scalp_*_2026-11-17.json and PROXY_scalp_va80_crudeoil_2025.json.
- Costs: brokerage is a flat Rs 20 an order, so ~6.2 pts a round trip on 1 CRUDEOILM lot, ~1.9 on 1 CRUDEOIL lot.
- 5m CRUDEOILM (10 Aug - 16 Nov; Aug-Sep was the thin far month): only the 80% rule looked positive (22 trades, 3 lots).
- That rule on the 2025 PROXY year: 77 trades, -3.9 pts a trade BEFORE costs, -Rs 41,447 on 1 CRUDEOIL lot.
- Real 1-minute CRUDEOIL, 1 Oct - 17 Nov (34 sessions), 1 lot: key-level momentum -Rs 51k to -60k (117 trades),
  volume-node breakout -Rs 54k to -59k (130 trades); US-morning only (first 2.5 h) is better, +1.5 to +2 pts a trade
  before ~4 pts of costs + slippage, still a net loss. Range rejection / 80% rule / VWAP bounce: too few trades.
- Order flow (DOM, tape) could not be tested: no order-book history. Gemini as a scalp gate was not built (owner: Gemini
  is not usable for entries after the 17 Nov live losses).
Lesson kept: timing matters (US morning is the best window); the setups' edge is smaller than MCX retail costs.

# PLAN SAVED 17 Nov 2026 (owner: "save this for now") - NOTHING applied, nothing deployed
Backtest: research/plan_backtest.py -> research/results/plan_backtest_2026-11-17.json. Real MCX CRUDEOILM 5m,
10 Aug - 17 Nov (72 sessions), costs, Rs 40,000 CMV book; rejection rule 1 lot in its own book.
| slip 1 pt            | trades | net      | maxDD   | half1   | half2    | Aug    | Sep     | Oct     | Nov    |
| live CMV             | 63     | +4,985   | -5,071  | +1,011  | +3,974   | -4,914 | +5,925  | +4,850  | -876   |
| CMV candidate        | 60     | +15,709  | -5,205  | +3,694  | +12,015  | -5,127 | +8,821  | +8,673  | +3,342 |
| rejection rule alone | 69     | +10,555  | -3,897  | +3,514  | +7,041   | -2,599 | +5,107  | +2,392  | +5,655 |
| PLAN (both)          | 129    | +26,264  | -8,188  | +7,208  | +19,056  | -7,726 | +13,928 | +11,065 | +8,997 |
Slippage 2 pts a side: live -1,511; candidate +6,294; rejection +9,175; plan +15,469 (both halves positive).
Plan:
1. CMV candidate: stretch filter (NEW code: no entry > 4 ATR from 15m MA20, CMV_MAX_STRETCH_ATR=4) + CMV_MA_SLOW=40 +
   CMV_TARGETS_ATR=1/1.5/3 (owner chose the closer targets). research/reversal_variants.py, lookback_variants.py.
2. Rejection rule as its own paper book, 1 lot, NO target (targets turn it negative): research/rejection_rule.py X2 W0.3.
   Price moved >= 2 ATR from the day's other extreme; a candle makes a new day high/low with a wick >= 30% of its range;
   within 4 candles a close beyond that candle's opposite end -> enter; stop the day extreme +/- 1; exit stop or 23:15.
3. Range breakout (research/range_breakout.py K20 R4 stop-mid): shadow log only, it made money only in November.
4. Remove all Gemini work and stop its services (owner's decision, after this).
Rejected on evidence: candle-sign partial booking, breakeven/giveback exits on the candidate, faster MAs / 5m-10m candles,
session reversal entries, structure (HH/HL) rule, weekly re-fitting (research/exit_variants.py, structure_rule.py,
bounce_search.py, adaptive_walkforward.py). Owner's chart of 17 Nov: https://claude.ai/artifact/3uKvncc8WxVaATtFVGFm29

# RULE BOOKS BUILT 17 Nov 2026 (owner: "make these changes and deploy") - paper only, CMV unchanged
rulebooks/ (signals.py pure rules, live.py runner), wired in engine_runner.py, GET /api/rulebooks/status.
Each rule trades its OWN paper book, 1 lot, Rs 40,000 (RULEBOOKS_CAPITAL_INR), no filters between the rules:
- rej (mcx:paper:rej:*): rejection rule X2 W0.3, stop day extreme, no target, 23:15 flatten.
- ses (mcx:paper:ses:*): Europe breaks the India range (09:00-13:30) 13:30-18:30, stop day extreme, extended targets
  every 1x range (stop -> previous target), candle exit after 3 ATR (new day high, then within 2 candles a close below
  the previous candle's low).
Turn on/off: RULEBOOKS_ENABLED=true|false. Parity (research/rulebooks_parity.py): the live code replayed on 72 sessions
takes the same 127 trades as the backtest (rej +10,220 vs +10,555; ses +21,094 vs +21,104).
Day-type study, shared-filter and one-algorithm tests (research/points_by_daytype.py, day_bias.py, unified_algo.py):
every filter between the rules made less; owner chose no filters. Range days (-6.6k) are the known weak spot.
Not applied: the CMV candidate settings (stretch 4 ATR, MA_SLOW 40, targets 1/1.5/3); Gemini removal.
