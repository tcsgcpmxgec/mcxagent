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
