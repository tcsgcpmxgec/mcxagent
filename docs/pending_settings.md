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
