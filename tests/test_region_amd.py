import unittest
from datetime import datetime, timedelta

from cmv.bars import Bar
from core.freshness import IST_TZ
from research import region_amd as R
from research.ctb_backtest import _daily_from_15m
from research.ctb_sweep import load_local_15m


class RegionAmdTest(unittest.TestCase):
    def test_local_13_19_nov_readout_and_ctb_avoid_flag(self):
        bars = load_local_15m()
        daily = _daily_from_15m(bars)
        start, end = bars[0].start.date(), bars[-1].start.date()

        trans = R.session_transition_stats(bars, daily, start, end)
        by_date = {r["date"]: r for r in trans["days"]}
        self.assertEqual(by_date["2026-11-16"]["london_state"], "BREAK_DN_HOLD")
        self.assertEqual(by_date["2026-11-17"]["london_state"], "BREAK_UP_HOLD")
        self.assertEqual(by_date["2026-11-18"]["london_state"], "MANIP_DN")
        self.assertEqual(by_date["2026-11-19"]["london_state"], "BOTH_SIDES_SWEEP")

        cmp = R.compare_ctb_clarity(bars, daily, start, end)
        self.assertEqual(cmp["ctb as it is"]["overall"]["trades"], 1)
        # 18 Nov 14:15 SHORT ENGULFING at bottom 6% of 10.2x ATR crash into MANIP_DN is flagged AVOID
        self.assertEqual(cmp["ctb + skip AVOID"]["overall"]["trades"], 0)
        sk = cmp["ctb + skip AVOID"]["skipped_by_clarity"][0]
        self.assertEqual(sk["clarity"], "AVOID")
        self.assertEqual(sk["time"], "2026-11-18 14:15")

    def test_macro_wall_flags_caution_when_buying_right_under_pdh(self):
        t_prev = datetime(2026, 11, 18, 9, 0, tzinfo=IST_TZ)
        t_day = datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ)
        daily = [Bar(t_prev, 100, 120, 95, 115, 24 * 60)]
        bars = [Bar(t_day + timedelta(minutes=15 * i), 110, 114, 108, 112, 15) for i in range(18)]
        bars.append(Bar(t_day + timedelta(minutes=15 * 18), 112, 118, 112, 118, 15))  # 13:30 London bar
        ctx = R.build_region_context(bars, daily)
        self.assertIsNotNone(ctx)
        assert ctx is not None
        # Entry 118, stop 110 (risk=8), PDH=120 is only 2 pts (< 1R) ahead -> CAUTION with macro_wall
        cl = R.evaluate_signal_clarity("LONG", 118.0, 110.0, ctx)
        self.assertIn("PREV_DAY HIGH 120", cl.macro_wall)
        self.assertEqual(cl.verdict, "CAUTION")


if __name__ == "__main__":
    unittest.main()
