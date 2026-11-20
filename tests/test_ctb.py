"""Unit tests for the Candlestick Trading Bible (CTB) decision engine and standalone runner."""

from __future__ import annotations

from datetime import datetime, timedelta
import unittest

from cmv.bars import Bar
from core.freshness import IST_TZ
from core.journal import DecisionJournal
from ctb import decision as dec_mod
from ctb.config import CtbConfig
from ctb.levels import KeyLevel, build_levels, next_target_level, opposing_cluster_ahead
from ctb.live import CtbRunner
from ctb.patterns import (
    detect_engulfing,
    detect_inside_break,
    detect_inside_fakey,
    detect_pin_bar,
    is_doji,
)
from ctb.structure import HtfContext, analyze_structure, confirmed_swings, resample_1h
from services.redis_client import MemorystoreRedisClient


def _t(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=IST_TZ)


def _bar(start: datetime, o: float, h: float, l: float, c: float, minutes: int = 15) -> Bar:
    return Bar(start, o, h, l, c, minutes)


def _uptrend_bars(n: int = 40, base: float = 7800.0) -> list[Bar]:
    """Build clean closed 15m uptrend bars with clear HH/HL swings, ending on a pullback to support."""
    bars: list[Bar] = []
    t = _t(17, 9, 0)
    px = base
    for i in range(n):
        # Wave pattern: climb 6 bars, pull back 3 bars, repeat
        phase = i % 9
        if phase < 6:
            o = px
            c = px + 8.0
            h = c + 2.0
            l = o - 2.0
            px = c
        else:
            o = px
            c = px - 6.0
            h = o + 2.0
            l = c - 2.0
            px = c
        bars.append(_bar(t, o, h, l, c))
        t += timedelta(minutes=15)
    return bars


class CtbPatternTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = CtbConfig()

    def test_bullish_and_bearish_pin_bar(self) -> None:
        t = _t(17, 15, 45)
        bull = _bar(t, 7928, 7935, 7895, 7933)  # range 40, body 5, lower wick 33 (82.5%)
        sig = detect_pin_bar(bull, atr_val=30.0, cfg=self.cfg)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.pattern, "PIN_BAR")
        self.assertEqual(sig.side, "LONG")
        self.assertEqual(sig.stop_ref, 7895.0)
        self.assertTrue(sig.strong_color)

        bear = _bar(t, 7905, 7945, 7898, 7900)  # range 47, body 5, upper wick 40 (85%)
        sig2 = detect_pin_bar(bear, atr_val=30.0, cfg=self.cfg)
        self.assertIsNotNone(sig2)
        self.assertEqual(sig2.side, "SHORT")
        self.assertEqual(sig2.stop_ref, 7945.0)

        # Tiny noise candle rejected
        tiny = _bar(t, 7900, 7902, 7896, 7901)
        self.assertIsNone(detect_pin_bar(tiny, atr_val=30.0, cfg=self.cfg))

    def test_engulfing_bar(self) -> None:
        t = _t(17, 16, 0)
        prev = _bar(t - timedelta(minutes=15), 7925, 7928, 7908, 7912)
        cur = _bar(t, 7911, 7942, 7909, 7939)
        sig = detect_engulfing(prev, cur, atr_val=30.0, cfg=self.cfg)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.pattern, "ENGULFING")
        self.assertEqual(sig.side, "LONG")
        self.assertEqual(sig.stop_ref, 7908.0)

        # Bearish engulfing
        prev_b = _bar(t - timedelta(minutes=15), 7910, 7928, 7908, 7925)
        cur_b = _bar(t, 7926, 7929, 7895, 7898)
        sig_b = detect_engulfing(prev_b, cur_b, atr_val=30.0, cfg=self.cfg)
        self.assertIsNotNone(sig_b)
        self.assertEqual(sig_b.side, "SHORT")

    def test_inside_bar_breakout_and_fakey(self) -> None:
        t = _t(17, 14, 0)
        mother = _bar(t, 7900, 7945, 7895, 7940)
        inside = _bar(t + timedelta(minutes=15), 7935, 7940, 7915, 7925)

        brk = _bar(t + timedelta(minutes=30), 7926, 7965, 7924, 7962)
        s_brk = detect_inside_break([mother, inside, brk], atr_val=30.0, cfg=self.cfg)
        self.assertIsNotNone(s_brk)
        self.assertEqual(s_brk.pattern, "INSIDE_BREAK")
        self.assertEqual(s_brk.side, "LONG")

        fakey = _bar(t + timedelta(minutes=30), 7925, 7938, 7902, 7935)
        s_fak = detect_inside_fakey([mother, inside, fakey], atr_val=30.0, cfg=self.cfg)
        self.assertIsNotNone(s_fak)
        self.assertEqual(s_fak.pattern, "INSIDE_FAKEY")
        self.assertEqual(s_fak.side, "LONG")

    def test_doji(self) -> None:
        self.assertTrue(is_doji(_bar(_t(17, 12, 0), 7900, 7915, 7885, 7901)))
        self.assertFalse(is_doji(_bar(_t(17, 12, 0), 7900, 7925, 7898, 7922)))


class CtbStructureAndLevelsTests(unittest.TestCase):
    def test_confirmed_swings_have_zero_lookahead(self) -> None:
        t = _t(17, 9, 0)
        prices = [100, 105, 115, 108, 102]
        bars = [_bar(t + timedelta(minutes=15 * i), p - 1, p, p - 2, p - 1) for i, p in enumerate(prices)]
        # With only first 4 bars, pivot at index 2 is NOT yet confirmed (needs k=2 bars after it)
        self.assertEqual(confirmed_swings(bars[:4], k=2), [])
        # Once 5th bar closes, pivot at index 2 IS confirmed
        sw = confirmed_swings(bars, k=2)
        self.assertEqual(len(sw), 1)
        self.assertEqual((sw[0].index, sw[0].kind, sw[0].price), (2, "HIGH", 115))

    def test_resample_1h_drops_incomplete_hour(self) -> None:
        t = _t(17, 9, 0)
        # 5 bars = 1 complete 1H bar (09:00-10:00) + 1 incomplete bar (10:00-10:15)
        bars = [_bar(t + timedelta(minutes=15 * i), 100 + i, 105 + i, 98 + i, 102 + i) for i in range(5)]
        h1 = resample_1h(bars)
        self.assertEqual(len(h1), 1)
        self.assertEqual(h1[0].o, 100)
        self.assertEqual(h1[0].c, 105)

    def test_chop_detection_vetoes_entries(self) -> None:
        cfg = CtbConfig()
        t = _t(17, 9, 0)
        bars: list[Bar] = []
        # Tight oscillating chop: 35 bars bouncing inside 7900-7916
        for i in range(35):
            if i % 2 == 0:
                bars.append(_bar(t, 7906, 7915, 7901, 7910))
            else:
                bars.append(_bar(t, 7910, 7914, 7900, 7905))
            t += timedelta(minutes=15)
        st = analyze_structure(bars, atr_val=15.0, cfg=cfg)
        self.assertEqual(st.regime, "CHOP")
        dec = dec_mod.on_bar(bars, [], None, bars[-1].end, cfg)
        self.assertEqual(dec.action, "NONE")
        self.assertIn("chop", dec.reason.lower())

    def test_opposing_wick_cluster_blocks_entry(self) -> None:
        wall = KeyLevel(7920.0, 7915.0, 7925.0, "RESISTANCE", touches=4, role_reversed=False, source="WICK_CLUSTER")
        hit = opposing_cluster_ahead("LONG", entry=7905.0, risk=25.0, levels=[wall])
        self.assertIsNotNone(hit)
        self.assertEqual(hit.price, 7920.0)
        # Far away cluster (> risk) does not block
        far = KeyLevel(8000.0, 7995.0, 8005.0, "RESISTANCE", touches=4, role_reversed=False, source="WICK_CLUSTER")
        self.assertIsNone(opposing_cluster_ahead("LONG", entry=7905.0, risk=25.0, levels=[far]))

    def test_next_target_enforces_rr(self) -> None:
        cfg = CtbConfig(min_rr=2.0, default_rr=2.5)
        bars = _uptrend_bars(32)
        st = analyze_structure(bars, atr_val=15.0, cfg=cfg)
        close_wall = KeyLevel(7940.0, 7938.0, 7942.0, "RESISTANCE", touches=4, role_reversed=False, source="WICK_CLUSTER")
        tgt, rr, src = next_target_level("LONG", entry=7910.0, risk=25.0, levels=[close_wall], struct=st, cfg=cfg)
        self.assertLess(rr, 2.0)
        self.assertIn("BLOCKED", src)


class CtbDecisionAndLiveTests(unittest.TestCase):
    def test_on_price_stop_target_and_breakeven(self) -> None:
        cfg = CtbConfig(breakeven_r=1.0)
        tr = dec_mod.OpenTrade("LONG", entry=7900.0, stop=7875.0, target=7960.0, lots=1, atr=20.0,
                               pattern="PIN_BAR", risk_points=25.0, peak=7900.0)
        # Hit 1R -> move stop to breakeven
        hit, _, ns = dec_mod.on_price(tr, 7926.0, cfg)
        self.assertFalse(hit)
        self.assertEqual(ns, 7900.0)
        # Hit target -> exit
        hit_t, why_t, _ = dec_mod.on_price(tr, 7961.0, cfg)
        self.assertTrue(hit_t)
        self.assertIn("target", why_t)
        # Hit stop -> exit
        hit_s, why_s, _ = dec_mod.on_price(tr, 7874.0, cfg)
        self.assertTrue(hit_s)
        self.assertIn("stop", why_s)

    def test_on_bar_enters_high_confluence_trend_pullback_pin_bar(self) -> None:
        cfg = CtbConfig(capital_inr=40000.0, max_risk_fraction=0.05, min_confluence=2, require_htf_align=False, pin_confirm=True)
        bars = _uptrend_bars(38, base=7700.0)
        st = analyze_structure(bars, atr_val=15.0, cfg=cfg)
        self.assertEqual(st.regime, "TREND_UP")
        # Append a crisp bullish pin bar touching EMA21 followed by a bullish confirmation close
        last_t = bars[-1].end
        e21 = st.ema21
        pin = _bar(last_t, e21 + 6.0, e21 + 9.0, e21 - 7.0, e21 + 8.0)
        confirm = _bar(pin.end, e21 + 8.0, e21 + 13.0, e21 + 7.0, e21 + 11.0)
        bars.extend([pin, confirm])
        dec = dec_mod.on_bar(bars, [], None, confirm.end, cfg, symbol="CRUDEOILM", capital=40000.0)
        self.assertEqual(dec.action, "ENTER", dec.reason)
        self.assertEqual(dec.side, "LONG")
        self.assertEqual(dec.pattern, "PIN_BAR")
        self.assertGreaterEqual(dec.rr, 2.0)
        self.assertGreaterEqual(dec.lots, 1)
        self.assertIn("TREND_ALIGN", dec.confluence)
        self.assertIn("EMA_21", dec.confluence)

    def test_kill_switch_blocks_entry(self) -> None:
        cfg = CtbConfig()
        bars = _uptrend_bars(35)
        dec = dec_mod.on_bar(bars, [], None, bars[-1].end, cfg, kill_switch=True)
        self.assertEqual(dec.action, "BLOCK")
        self.assertIn("KILL_SWITCH", dec.reason)

    def test_ctb_runner_disabled_by_default_and_isolated_when_enabled(self) -> None:
        class _DummyOwner:
            def __init__(self) -> None:
                self.redis_client = MemorystoreRedisClient()
                self.redis_client.initialize_paper_ledger(force_reset=True)
                self.journal = DecisionJournal()

        owner = _DummyOwner()
        disabled = CtbRunner(owner, cfg=CtbConfig(enabled=False))
        self.assertFalse(disabled.enabled)
        self.assertIsNone(disabled.book)
        self.assertEqual(disabled.status()["enabled"], False)

        enabled = CtbRunner(owner, cfg=CtbConfig(enabled=True, capital_inr=40000.0))
        self.assertTrue(enabled.enabled)
        self.assertIsNotNone(enabled.book)
        # Verify separate book namespace from CMV's default paper ledger
        self.assertEqual(owner.redis_client.book, "")
        self.assertEqual(enabled.book.book, "ctb")
        enabled.book.open_paper_position(
            symbol="CRUDEOILM", entry_price=7900.0, stop_loss=7875.0, side="LONG", lots=1,
            target_price=7960.0, expectancy_r=2.0, strategy_tag="ctb|PIN_BAR|LONG", atr=20.0,
        )
        self.assertEqual(len(enabled.positions("CRUDEOILM")), 1)
        self.assertEqual(len(owner.redis_client.list_open_positions(symbol="CRUDEOILM")), 0)
        st = enabled.status()
        self.assertTrue(st["enabled"])
        self.assertEqual(st["book"], "ctb")


if __name__ == "__main__":
    unittest.main()
