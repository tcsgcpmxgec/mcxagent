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
