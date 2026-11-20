"""The Candlestick Trading Bible (CTB) decision engine.

Pure, deterministic price-action rules derived from *The Candlestick Trading Bible*
(market structure, top-down HTF analysis, wick-cluster S&R & role reversal, dynamic 8/21 EMA,
50-61.8% Fibonacci retracement, supply/demand zones, Pin Bar / Engulfing / Inside Bar & Fakey
patterns, and >= 2:1 risk-to-reward management).

One rule set in ``ctb.decision`` drives both the live standalone paper book (``ctb.live``)
and the historical backtest (``research.ctb_backtest``).
"""

from ctb.config import CtbConfig
from ctb.decision import CtbDecision, OpenTrade, on_bar, on_price

__all__ = ["CtbConfig", "CtbDecision", "OpenTrade", "on_bar", "on_price"]
