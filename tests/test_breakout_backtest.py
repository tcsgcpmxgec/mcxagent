import pandas as pd

from research.breakout_backtest import Cfg, simulate, summarise


def _frame(closes):
    ts = pd.date_range("2026-11-10 10:00", periods=len(closes), freq="5min", tz="Asia/Kolkata")
    rows = [{"timestamp": t, "open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 100, "oi": 0} for t, c in zip(ts, closes)]
    return pd.DataFrame(rows)


def test_long_break_then_run_wins_and_trail_exits():
    # chop around 8300 forms swings, then a clean break up that runs 60 points and pulls back
    closes = [8300, 8304, 8300, 8296, 8300, 8304, 8300, 8296, 8300, 8308, 8316, 8330, 8350, 8365, 8360, 8350, 8340, 8330]
    tr = simulate(_frame(closes), Cfg("t", max_ext_atr=None, use_eia_skip=False), "CRUDEOILM")
    assert tr and tr[0]["side"] == "LONG"
    assert tr[0]["net_pts"] > 0 and tr[0]["r"] > 0


def test_summarise_handles_no_trades():
    assert summarise([])["n"] == 0
