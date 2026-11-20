# Live MCX crude, 17-20 Nov 2026, read with The Candlestick Trading Bible

Real MCX CRUDEOILM (DEC) 15-minute candles from the stored history (`candles_mcx.csv`); live trades from the decision
journal. Page numbers refer to the book. This is a reading of the live charts, not an engine and not a backtest.

## The understanding used

The book describes one story that the market repeats on every timeframe, and every chapter is a stage of it:

```
BALANCE -> BREAKOUT -> IMPULSE -> RETRACEMENT -> IMPULSE -> EXHAUSTION -> BALANCE / REVERSAL
(range)    (attempt)   (one side   (profit-       (from a     (tails, dojis,   (new range or
                       wins)       taking)        level)      inside bars)     the turn)
```

- **Balance (range)**: buyers = sellers between two edges, each touched at least twice (p.63, 103). No edge inside the range:
  trade only at the edges (p.160). A tight noisy balance is chop: no trade; markets rest after big moves (p.68-69).
- **Breakout**: edges are often overshot to take stops and trap breakout traders (p.66, 148-152). An inside bar right after
  a break = not confirmed (p.144-145). Confirmation = the pause breaks the same way, or the pullback to the broken edge is
  rejected (role reversal, p.67). A close back inside = false breakout: the trapped side must exit (p.129, 156-157).
- **Impulse**: long bodies, small tails (p.12). Where price left fast is a supply/demand zone (p.130-131). Do not enter late
  in an impulse; that is where professionals take profit (p.55).
- **Retracement**: ends at a level: the previous swing, the broken level (role reversal), the 21 MA, 50-61% of the impulse,
  a trendline (p.58-62, 89-91, 117-121). The candle at the level shows the handover: a rejection tail, an engulfing bar, an
  inside-bar false break (p.88-89, 93). That is the start of the next impulse, the book's entry.
- **Exhaustion**: shorter pushes, small bodies / dojis at the extreme (p.21), tails against the move at new extremes (p.34-38),
  inside bars at tops/bottoms (p.138-140), then a handover pattern at a level or a new balance.
- **Bigger frames dominate** (p.70-77): on MCX intraday, the previous days' range and levels frame today's session.

Reading every candle: which stage are we in; where are the levels; is this candle at one; what do its body and tails say
about who won there; does the stage continue or change. A trade only where the story turns our way at a level, stop beyond
the tail, target the next level, at least 2:1 (p.93, 133-134), then hands off (p.135).

---

## Monday-Tuesday context

16 Nov: trend down 8313 -> 8010. 17 Nov opens 7929, below 16 Nov's close: the down impulse is still the bigger picture.

## 17 Nov: balance, breakout up, retracement to the broken level, impulse up, exhaustion at 8072

| Time | Stage | Candles | Book decision |
|---|---|---|---|
| 09:00-12:45 | **balance / chop** 7851-7920 | small bodies, tails both ways, overlapping | no trade inside |
| 13:00 | test of the top 7920 | +38 body to 7920 | no trade yet (at the edge, not broken) |
| 13:45-14:00 | rejection of the bottom | 26-pt upper tail at 7910 then a swing low 7872 holds | lows rising inside the box |
| 14:15-15:00 | **breakout up** of 7920, **impulse** to 7963 | +15, +15 bodies | wait (breakout, not confirmed) |
| 15:45 | **retracement** to the broken top | -33 body to 7912, into 7910-7920 (old top = new support) | watch the level |
| 16:00 | **handover at the level** | +26 body from 7898, 13-pt lower tail, closes back above 7920 | **BUY ~7937**, stop below 7898, target the 16 Nov zone 8000+ |
| 16:15-19:45 | **impulse up** to 8072 | +34 (18:45), +19 (19:30) | the buy pays (+60 to +130) |
| 19:00-19:45 | **exhaustion** at 8044-8072 | 18-pt upper tails, small bodies, close below at 20:15 | take profit / no new buys |
| 20:45-23:30 | back to a **balance** 7947-8044 | | no trade |

**Our trade:** CMV SHORT 3 lots 7881 at 09:44, **inside the morning balance** with no level and no signal (p.160) ->
stopped -2,071. The book's trade of the day was the **buy at the broken top (16:00)**.

## 18 Nov: false break at yesterday's high, impulse down, retracement to 17 Nov's level, impulse down

| Time | Stage | Candles | Book decision |
|---|---|---|---|
| 09:00 | **false breakout / exhaustion** at 17 Nov's high 8072 | open 7939, spike to 8072, **133-pt upper tail**, close 7847 | the bigger-frame level rejected (p.72-74): **sell side** |
| 09:15-11:00 | **balance** 7821-7880 | small bodies | no trade inside |
| 11:15-12:30 | **breakout down -> impulse** to 7752 | -16, -11, -14, -24, -13 bodies | breakout of 7821 (CMV 11:45 7824 is this; the book prefers the pullback) |
| 12:30-13:00 | **exhaustion** at 7752 | 17-pt lower tail, doji, then +29 | no new sells at the low |
| 13:00-18:30 | **retracement up** to 7936 | rising lows, closes above previous highs | **no trade during the retracement** (p.55-56) |
| 18:30 | **retracement ends at a level** | **42-pt upper tail at 7936**, under 17 Nov's 7937 level (16:00 buy point, now resistance) and below 8072 | **SELL** after the 18:45 close below (7861), stop above 7936, target 7752 and then lower |
| 20:00-22:30 | **impulse down** to 7618 | -76 (20:00), -31, -24, -82 bodies | the sell pays (+240) |
| 22:30-23:30 | exhaustion at 7618-7630 | lower tails 26, 20, 18 | no new sells |

**Our trades:** REJ LONG 7797 (13:15) bought the **start of the retracement** in a down day, not at a level -> -581.
VER SHORT ×3 (13:30, 15:25, 16:20) sold **during the retracement** (p.55-56) -> -1,095. CMV 20:15 / 22:15 and EIA 21:30
sold **inside the impulse** (late by the book) but the trend day carried them -> +967, +1,177, +1,159. The book's entry of
the day was the **18:30-18:45 rejection at 7936** (one trade, about +240).

## 19 Nov: balance with false breaks on both sides, rejection at 18 Nov's low, impulse up, new balance on top

| Time | Stage | Candles | Book decision |
|---|---|---|---|
| 09:00-13:00 | **balance / chop** 7697-7735 (18 Nov's low zone 7618-7644 below) | tiny bodies, ATR falling 44 -> 21 | **no trade** (p.68-69: rest after the 18 Nov move) |
| 13:15 | breakout down of 7697 | -35 body to 7686 | not confirmed |
| 13:30-13:45 | **hesitation** after the break | inside candles, 17-pt lower tail | break not confirmed (p.144) |
| 14:00 | **false breakdown** | +27 body back inside the box | the sellers are trapped |
| 14:30 | breakout up of 7735 | +34 to 7763 (25-pt lower tail) | not confirmed |
| 14:45-15:00 | **false breakout up** | -33, -25 bodies back to 7667 (32-pt lower tail) | the buyers are trapped; the day is a **range** 7644/7667-7770 |
| 16:00-16:30 | at the **range top** 7770 | new high 7770, then a -30 body, 24 and 21-pt tails | sell at the top is allowed toward the bottom (p.104) |
| 17:00 | **range bottom = 18 Nov low zone** | new low 7644, **39-pt lower tail**, close 7690 | **BUY** (two-touch zone 7618-7644, rejection; bigger-frame level) stop below 7643, target the top 7770 |
| 17:15-19:30 | **impulse up**, breaks 7770 | +29, +32, +43 bodies to 7858 | the buy pays (+120 to +200) |
| 19:00-20:30 | **exhaustion / new balance** 7745-7858 | upper tails 37, 19, 19, 21 at 7845-7857 | sell rejections at 7853-7858 toward 7745 is allowed; nothing in the middle |
| 21:00-23:30 | balance 7745-7858 | 37-pt lower tail at 7745 (bottom), +40 at 22:45 | trade only the edges |

**Our trades:** CMV SHORT 4 lots 7686 (13:30) sold the **unconfirmed break of a tight balance** -> -1,984. SES LONG 7757
(14:45) bought the **false breakout** (p.66) -> -1,061. REJ SHORT 7730 (16:30) sold the range top correctly but stayed in
the trade through the **rejection at the range bottom (17:00)**, where the book's buy was -> -851. STR SHORT 7809 (20:55)
sold in the **middle of the new balance** -> +213 by luck (stop 1 pt away from being hit). The book's trade of the day was
the **buy at 7644 (17:00)**.

## 20 Nov: balance, breakout down, exhaustion at 7508, retracement to the broken level, impulse, second test, range

| Time | Stage | Candles | Book decision |
|---|---|---|---|
| 09:00-13:30 | **balance / chop** 7686-7788 | small bodies, overlapping, tails both ways | **no trade** |
| 13:45-14:00 | **breakout -> impulse** below 7680-7690 | -52, -59 bodies, closes below previous lows | the edge breaks: **7680-7690 becomes resistance** |
| 14:15-15:30 | **exhaustion** to 7508 | 39-pt lower tail (14:30), 25-pt lower tail at 7508 (15:15), small bodies | **no new sells** at the end of the impulse |
| 15:45-16:45 | **retracement** up | closes above previous highs to 7650-7666 | wait for the level |
| 17:00-17:30 | **retracement ends at the broken level** | **27 and 37-pt upper tails at 7675-7677** under 7680-7690 | **SELL ~7638** (bigger trend down, role-reversal level, rejection), stop above 7678, 2:1 target ~7555 |
| 19:45-20:00 | **impulse** from the level | -70 body to 7564 | the sell pays; the 2:1 target is reached at 20:15 (low 7553) |
| 20:15-21:00 | **second test of the low zone** 7508-7564 | lower tails 16, 33, 24 at 7553-7560, small bodies | **no sells**: two tests = the day's **range bottom** -> **BUY** toward the top 7680-7690 |
| 21:15-22:30 | move to the range top | closes above previous highs, +46 body to 7685 | the buy reaches the top |
| 22:45-23:30 | pause at the top | inside candle, small bodies | no trade |

**Our trades:** REJ LONG 7742 (12:00) **inside the morning chop** -> -871. SES and CMV SHORT 7633 (14:00) sold the
**breakout impulse** (the book prefers confirmation; it worked) -> +729, +958. CMV SHORT 7543 (15:15) sold **at the end of
the impulse, at exhaustion** -> -1,875. STR, CMV and VER SHORT 7565-7583 (20:15-20:30) sold **into the second test of the
low zone, after the impulse was done** -> -1,949, -1,675, -611. The book's trades of the day were the **sell at 7675
(17:00-17:30)** and the **buy at the 7553-7560 rejection (20:45-21:00)**.

---

## What the four days show

| | Book's trades (one or two a day) | Our engines (20 trades) |
|---|---|---|
| Where they entered | at a **level**, where the **stage turned**: a broken edge retested, a range edge with a rejection tail, a bigger-frame level | at **breakouts and trend continuation**, wherever the trend average and a breakout agreed |
| Which stage | end of a retracement / edge of a balance | often **inside chop**, **during a retracement**, or **at exhaustion** (end of an impulse) |
| What went wrong for us | — | 17 Nov 09:44 and 20 Nov 12:00: inside chop. 18 Nov VER ×3: during the retracement. 19 Nov 13:30 and 14:45: unconfirmed and false breakouts. 20 Nov 15:15 and 20:15-20:30: at exhaustion / second test of the low |
| What worked for us | — | entries in the **impulse** on the strong trend day (18 Nov) and at the 20 Nov 13:45 breakout |

Each day has a clear book trade at a level where the story turned: 17 Nov buy 7937 (16:00); 18 Nov sell 7861-7880
(18:30-18:45); 19 Nov buy 7644-7690 (17:00); 20 Nov sell 7638 (17:00-17:30) and buy 7560 (20:45-21:00). Our losses came
from trading in the stages the book says to avoid: chop, retracements, and exhaustion.

This is a reading of four days; how often these book trades work across the 6 months is a separate check.

---

## Wick reading from the candle pictures (15m), exact prices

Charts: `docs/analysis/charts/m15_2026-11-17.png` ... `m15_2026-11-20.png`, `h1_week.png`.
A level = several wicks touching the same price (within about 10 pts) with the bodies closing back inside.

| Day | Wick clusters (touches) | What broke and how | Retest of the broken level |
|---|---|---|---|
| 17 Nov | support 7851-7884 lower wicks x5 (rising: 7851, 7858, 7867, 7877, 7880); resistance 7894-7920 upper wicks x4; later 7962-7963 upper wicks x3 | 14:15-14:30 bodies close above the flat 7910-7920 top | 16:00 lower wick to 7898 on the old top, close 7937, up to 8072 |
| 18 Nov | 09:00 upper wick 133 pts to 8072 = 17 Nov high exactly; support 7738-7767 lower wicks x7; top 7914-7936 upper wicks x3; support 7843-7861 lower wicks x3 under falling tops (7936, 7900) | 20:00 -76 body through the flat 7843-7851 | 20:30 high 7845 and 21:15 7822 rejected under it; 7773-7793 lower wicks x6 then 21:45-22:15 break to 7618; 7618-7630 lower wicks x4 at the close |
| 19 Nov | box 7697-7705 lower wicks x5, 7733-7735 upper wicks x3; 17:00 lower wick 39 to 7644; evening top 7843-7858 upper wicks x9, bottom 7745-7761 lower wicks x3 | 13:15 close below the box, 13:45 / 14:30 lower wicks 7681 / 7697 and back inside: false break | the day ended inside the 7745-7858 box |
| 20 Nov | top 7760-7765 upper wicks x4 (falling: 7788, 7765, 7762); bottom 7680-7694 lower wicks x5 (= 19 Nov box bottom); 7564 x3; 7508-7533 lower wicks x3; 7655-7677 upper wicks x7; 7553-7560 lower wicks x3 | 13:45 -52 body, no lower wick, through the flat 7680-7694; 20:00 -70 through 7625-7635 | 16:45-19:15 seven upper wicks 7655-7677 under the old 7680-7694 support; 22:30-23:00 back up to 7680-7685 and wicked again |

What the wicks show every day:
1. Levels are wick clusters: price touches a price again and again and closes back. The more touches, the more the market respects it.
2. Before a break, one side stays flat while the other side's wicks move toward it (17 Nov rising lows into a flat top -> break up; 18 Nov falling tops into flat 7843-7851 -> break down; 20 Nov falling tops into flat 7680-7694 -> break down).
3. A real break is a full body closing beyond the cluster with little wick on that side (17 Nov 14:30, 18 Nov 20:00, 20 Nov 13:45 and 20:00). A wick through and a close back inside is a false break (19 Nov 13:15-14:30, 18 Nov 09:00).
4. The broken level is then hit from the other side and wicks off it (17 Nov 16:00 at 7898; 18 Nov 20:30 at 7845; 20 Nov 16:45-19:15 at 7655-7677).
5. After an impulse, a cluster of lower (upper) wicks at the extreme stops the move (18 Nov 7738-7767 and 7618-7630; 20 Nov 7508-7533 and 7553-7560).

Every losing engine trade entered into a wick cluster against it: 17 Nov CMV short 7881 on the 7851-7884 support wicks;
19 Nov CMV short 7686 on the 7681-7705 box bottom; 20 Nov REJ long 7742 in the middle of the 7680-7765 box; 20 Nov CMV short
7543 on the 7508-7533 lower wicks; 20 Nov STR/CMV/VER shorts 7565-7583 on the 7553-7560 lower wicks.
