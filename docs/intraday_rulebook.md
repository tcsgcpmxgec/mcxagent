# MCX Crude Intraday Rulebook (draft, 2026-11-17)

Plain rules built from what the backtests showed. The combined set below has NOT been backtested as one system yet;
the next step is one backtest of exactly these rules, then live paper trading.

## When to trade
1. Only in the US session: new trades from 18:00 to 22:30 IST. Flat by 23:15.
   Why: the biggest, cleanest moves happen after the US opens; mornings chop.
2. Only on volatile days: the average range of the last 5 sessions must be at least the normal (60-session median)
   range. Why: every profitable year (2022, 2026) was a high-range year; this filter improved results on unseen data.
3. Wednesday EIA: no new trade 30 min before or after the report; close any trade 15 min before it.

## Which direction
4. Follow the 1-hour trend: price above the 1-hour 50 EMA = buy only; below = sell only.
   Why: trading against the bigger trend was the most common way the tests lost.

## Entry (15-minute chart)
5. Buy when the 15-minute MACD crosses above its signal line and RSI is above 50 (sell: the mirror).
   Why: this was the only entry that stayed above break-even (before costs) in every period and every small change.
6. At most 2 trades a day. Why: each round trip costs about 6 points at 1 lot; more trades = more costs.

## Stop and exit
7. Stop: 1.5 x ATR (15-minute) from entry, about 30-45 points. Why: good trades rarely go further than this against you.
8. No fixed profit target. Exit with a trailing stop 2-3 x ATR behind the best price, or at 23:15.
   Why: the money comes from a few long runners; profit locks (like Rs 250) and early breakeven made results worse.

## Size
9. 1 lot until live paper results match the backtest; then 2-3 lots (costs per lot fall as lots rise).

## Do not
- Do not trade 09:00-17:00 (chop).
- Do not chase pullbacks to the 9 EMA or VWAP crossings (too many trades, coin-flip entries).
- Do not lock profit early or move to breakeven early.
- Do not trade quiet, narrow-range days.
