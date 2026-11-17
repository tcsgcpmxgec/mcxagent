//+------------------------------------------------------------------+
//|                                         TripleEMAPullback.mq5    |
//|                                  Copyright 2026, EA Developer    |
//|                                             https://www.mql5.com |
//+------------------------------------------------------------------+
#property copyright "Copyright 2026, EA Developer"
#property link      "https://www.mql5.com"
#property version   "1.00"
#property strict

// Include Trade library for reliable order management
#include <Trade\Trade.mqh>
CTrade trade;

//--- Input Parameters
input group "--- Meta Data ---"
input ulong    InpMagicNumber    = 123456;      // Magic Number

input group "--- EMA Settings ---"
input int      InpEMAFastPeriod  = 20;          // Fast EMA Period
input int      InpEMAMidPeriod   = 50;          // Medium EMA Period
input int      InpEMASlowPeriod  = 200;         // Slow EMA (Trend) Period

input group "--- Trade Confirmation Toggles ---"
input bool     InpUseEngulfing   = true;        // Enable Engulfing Pattern
input bool     InpUsePinBar      = false;        // Enable Pin Bar Pattern
input bool     InpUseStrongClose = false;        // Enable Strong Close Confirmation

input group "--- Risk Management ---"
input bool     InpUseDynamicLot  = true;        // Dynamic Lot Sizing ($1000 step)
input double   InpFixedLotSize   = 0.1;         // Fixed Lot Size (if Dynamic is false)
input double   InpStopLossPips   = 20.0;        // Stop Loss (Standard Pips)
input double   TakeProfitPips    = 40.0;        // Take Profit (Standard Pips)

//--- Global Variables
int      fastEmaHandle;
int      midEmaHandle;
int      slowEmaHandle;
datetime lastBarTime;

//+------------------------------------------------------------------+
//| Expert initialization function                                   |
//+------------------------------------------------------------------+
int OnInit()
{
   // Set magic number for trade operations
   trade.SetExpertMagicNumber(InpMagicNumber);
   
   // Initialize EMA Handles
   fastEmaHandle = iMA(_Symbol, _Period, InpEMAFastPeriod, 0, MODE_EMA, PRICE_CLOSE);
   midEmaHandle  = iMA(_Symbol, _Period, InpEMAMidPeriod, 0, MODE_EMA, PRICE_CLOSE);
   slowEmaHandle = iMA(_Symbol, _Period, InpEMASlowPeriod, 0, MODE_EMA, PRICE_CLOSE);
   
   // Validate handles
   if(fastEmaHandle == INVALID_HANDLE || midEmaHandle == INVALID_HANDLE || slowEmaHandle == INVALID_HANDLE)
   {
      Print("Error creating indicator handles.");
      return(INIT_FAILED);
   }
   
   lastBarTime = 0;
   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Expert deinitialization function                                 |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   // Release handles to optimize resources
   IndicatorRelease(fastEmaHandle);
   IndicatorRelease(midEmaHandle);
   IndicatorRelease(slowEmaHandle);
}

//+------------------------------------------------------------------+
//| Expert tick function                                             |
//+------------------------------------------------------------------+
void OnTick()
{
   //Show Equity and Balance
   Comment ( StringFormat ( "Equity is %.2f and Balance is %.2f", AccountInfoDouble (ACCOUNT_EQUITY), AccountInfoDouble(ACCOUNT_BALANCE)));
   // Ensure strategy acts only on a clean open of a new bar
   datetime currentBarTime = iTime(_Symbol, _Period, 0);
   if(currentBarTime == lastBarTime) return; 
   
   // Check if we have enough historical bars to read patterns safely
   if(Bars(_Symbol, _Period) < InpEMASlowPeriod + 5) return;

   // Prevent multiple opposing or identical concurrent positions if restriction is desired
   if(PositionsTotal() > 0)
   {
      for(int i = PositionsTotal() - 1; i >= 0; i--)
      {
         if(PositionGetSymbol(i) == _Symbol && PositionGetInteger(POSITION_MAGIC) == InpMagicNumber)
         {
            return; // Exit if a position for this EA asset is already active
         }
      }
   }

   // Dynamic MQL5 Arrays for Rates and Indicator Data
   MqlRates rates[];
   double fastEma[], midEma[], slowEma[];
   
   ArraySetAsSeries(rates, true);
   ArraySetAsSeries(fastEma, true);
   ArraySetAsSeries(midEma, true);
   ArraySetAsSeries(slowEma, true);
   
   // Copy historical candle and technical indicator structural buffers
   if(CopyRates(_Symbol, _Period, 0, 5, rates) < 5 ||
      CopyBuffer(fastEmaHandle, 0, 0, 5, fastEma) < 5 ||
      CopyBuffer(midEmaHandle, 0, 0, 5, midEma) < 5 ||
      CopyBuffer(slowEmaHandle, 0, 0, 5, slowEma) < 5)
   {
      return; // Fetching buffers failed; wait until the next tick calculation
   }

   // Update tracked bar timestamp upon validation structural pass
   lastBarTime = currentBarTime;

   //--- Define Pipeline Variables for Bar [1] (Completed Setup Bar) and Bar [2]
   double close1 = rates[1].close;
   double open1  = rates[1].open;
   double high1  = rates[1].high;
   double low1   = rates[1].low;
   
   double close2 = rates[2].close;
   double open2  = rates[2].open;

   //--- Technical Strategy Filters & Rejection Identifiers
   bool isBullishTrend = (fastEma[1] > midEma[1]) && (midEma[1] > slowEma[1]) && (close1 > slowEma[1]);
   bool isBearishTrend = (fastEma[1] < midEma[1]) && (midEma[1] < slowEma[1]) && (close1 < slowEma[1]);
   
   // Flat/Choppy Market Avoidance Logic (Filter out frequent cross-whipsaws)
   bool isFlatMarket = (MathAbs(fastEma[1] - midEma[1]) < _Point * 10) || (MathAbs(midEma[1] - slowEma[1]) < _Point * 10);
   if(isFlatMarket) return;

   // Pullback Detection (Low or High approaches or penetrates Fast or Medium EMAs)
   bool buyPullback  = (low1 <= fastEma[1] || low1 <= midEma[1]);
   bool sellPullback = (high1 >= fastEma[1] || high1 >= midEma[1]);

   // Rejection Pattern Flags
   bool buyPatternConfirmed  = false;
   bool sellPatternConfirmed = false;

   // --- Pattern Identification Engine ---
   
   // 1. Engulfing Identification
   if(InpUseEngulfing)
   {
      if(close1 > open1 && close2 < open2 && close1 >= open2 && open1 <= close2) buyPatternConfirmed = true;
      if(close1 < open1 && close2 > open2 && close1 <= open2 && open1 >= close2) sellPatternConfirmed = true;
   }
   
   // 2. Pin Bar Identification (Long rejection shadow)
   if(InpUsePinBar)
   {
      double candleBody = MathAbs(close1 - open1);
      double totalRange = high1 - low1;
      if(totalRange > 0)
      {
         // Bullish Rejection: long lower wick, body in the upper part of range
         if((MathMin(open1, close1) - low1) > (totalRange * 0.5) && (high1 - MathMax(open1, close1)) < (totalRange * 0.2)) buyPatternConfirmed = true;
         // Bearish Rejection: long upper wick, body in the lower part of range
         if((high1 - MathMax(open1, close1)) > (totalRange * 0.5) && (MathMin(open1, close1) - low1) < (totalRange * 0.2)) sellPatternConfirmed = true;
      }
   }
   
   // 3. Strong Close Identification (Closes near the absolute high/low of structural bar)
   if(InpUseStrongClose)
   {
      double totalRange = high1 - low1;
      if(totalRange > 0)
      {
         if(close1 > open1 && (high1 - close1) / totalRange < 0.15) buyPatternConfirmed = true;
         if(close1 < open1 && (close1 - low1) / totalRange < 0.15) sellPatternConfirmed = true;
      }
   }

   // Default catch-all if no specific confirmation patterns are enabled: requires basic bullish/bearish alignment
   if(!InpUseEngulfing && !InpUsePinBar && !InpUseStrongClose)
   {
      buyPatternConfirmed  = (close1 > open1);
      sellPatternConfirmed = (close1 < open1);
   }

   //--- Trade Calculation & Execution Matrix
   double lotSize = CalculateLotSize();
   
   // Adjust pip variables based on point sizes (safeguard for 3/5 digit broker pricing matrix)
   double pipsMultiplier = (_Digits == 3 || _Digits == 5) ? 10.0 : 1.0;
   double slDistance     = InpStopLossPips * pipsMultiplier * _Point;
   double tpDistance     = TakeProfitPips * pipsMultiplier * _Point;

   // Execute Long Order Entry
   if(isBullishTrend && buyPullback && buyPatternConfirmed)
   {
      double askPrice = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
      double slPrice  = askPrice - slDistance;
      double tpPrice  = askPrice + tpDistance;
      
      trade.Buy(lotSize, _Symbol, askPrice, slPrice, tpPrice, "Triple EMA Bullish Pullback");
   }
   
   // Execute Short Order Entry
   if(isBearishTrend && sellPullback && sellPatternConfirmed)
   {
      double bidPrice = SymbolInfoDouble(_Symbol, SYMBOL_BID);
      double slPrice  = bidPrice + slDistance;
      double tpPrice  = bidPrice - tpDistance;
      
      trade.Sell(lotSize, _Symbol, bidPrice, slPrice, tpPrice, "Triple EMA Bearish Pullback");
   }
}

//+------------------------------------------------------------------+
//| Dynamic Lot Sizing Calculator                                   |
//+------------------------------------------------------------------+
double CalculateLotSize()
{
   if(!InpUseDynamicLot) return InpFixedLotSize;

   double accountBalance = AccountInfoDouble(ACCOUNT_BALANCE);
   
   // Linear structural increments: Balance $1,000 = 0.1, $2,000 = 0.2, etc.
   int increments = (int)(accountBalance / 1000.0);
   if(increments < 1) increments = 1; // Default to scale minimum floor boundary if capital falls sub-$1,000
   
   double calculatedLot = increments * 0.1;
   
   // Align parameters precisely against individual broker allocation volumes
   double minLot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double maxLot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   double stepLot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   
   calculatedLot = MathRound(calculatedLot / stepLot) * stepLot;
   
   if(calculatedLot < minLot) calculatedLot = minLot;
   if(calculatedLot > maxLot) calculatedLot = maxLot;
   
   return calculatedLot;
}