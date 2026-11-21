import unittest
from datetime import datetime, timedelta

from cmv.bars import Bar
from cmv.config import CmvConfig
from core.freshness import IST_TZ
from research import region_amd as R


class RegionAmdTest(unittest.TestCase):
    def test_local_13_19_nov_readout_poc_and_clarity(self):
        bars = R.load_local_15m()
        daily = R.daily_from_15m(bars)
        start, end = bars[0].start.date(), bars[-1].start.date()

        trans = R.session_transition_stats(bars, daily, start, end)
        by_date = {r["date"]: r for r in trans["days"]}
        self.assertEqual(by_date["2026-11-16"]["london_state"], "BREAK_DN_HOLD")
        self.assertEqual(by_date["2026-11-17"]["london_state"], "BREAK_UP_HOLD")
        self.assertEqual(by_date["2026-11-18"]["london_state"], "MANIP_DN")
        self.assertEqual(by_date["2026-11-19"]["london_state"], "BOTH_SIDES_SWEEP")
        self.assertIsNotNone(by_date["2026-11-18"]["dpoc"])
        self.assertIsNotNone(by_date["2026-11-18"]["ppoc"])

        # RuleBooks clarity: REJ + CLEAR only avoids 16 Nov falling-knife fades against London BREAK_DN_HOLD
        rej_cmp = R.compare_rulebook_clarity("rej", bars, daily, start, end)
        self.assertGreater(rej_cmp["rej + CLEAR only"]["overall"]["net_inr"], rej_cmp["rej as it is"]["overall"]["net_inr"])
        self.assertLess(rej_cmp["rej + CLEAR only"]["overall"]["max_dd_inr"], rej_cmp["rej as it is"]["overall"]["max_dd_inr"])

        # CMV clarity skips exhausted bottom-tick/top-tick losers and reduces drawdown vs baseline
        cmv_cmp = R.compare_cmv_clarity(bars, daily, CmvConfig(curve_filter=False, daily_bias=False, vol_sizing=False), start, end)
        self.assertGreater(cmv_cmp["cmv + skip AVOID"]["overall"]["net_inr"], cmv_cmp["cmv as it is"]["overall"]["net_inr"])
        self.assertGreater(cmv_cmp["cmv + CLEAR only"]["overall"]["net_inr"], cmv_cmp["cmv as it is"]["overall"]["net_inr"])
        self.assertLess(cmv_cmp["cmv + CLEAR only"]["overall"]["max_dd_inr"], cmv_cmp["cmv + skip AVOID"]["overall"]["max_dd_inr"])

        # CTB clarity (runs when ctb package is present on the branch)
        ctb_cmp = R.compare_ctb_clarity(bars, daily, start, end)
        if ctb_cmp is not None:
            self.assertEqual(ctb_cmp["ctb as it is"]["overall"]["trades"], 1)
            self.assertEqual(ctb_cmp["ctb + skip AVOID"]["overall"]["trades"], 0)
            sk = ctb_cmp["ctb + skip AVOID"]["skipped_by_clarity"][0]
            self.assertEqual((sk["clarity"], sk["time"]), ("AVOID", "2026-11-18 14:15"))

    def test_tpo_poc_and_macro_wall_flags_caution(self):
        t_prev = datetime(2026, 11, 18, 9, 0, tzinfo=IST_TZ)
        t_day = datetime(2026, 11, 19, 9, 0, tzinfo=IST_TZ)
        daily = [Bar(t_prev, 100, 120, 95, 115, 24 * 60)]
        bars = [Bar(t_day + timedelta(minutes=15 * i), 110, 114, 108, 112, 15) for i in range(18)]
        bars.append(Bar(t_day + timedelta(minutes=15 * 18), 112, 118, 112, 118, 15))
        ctx = R.build_region_context(bars, daily)
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertIsNotNone(ctx.dpoc)
        cl = R.evaluate_signal_clarity("LONG", 118.0, 110.0, ctx)
        self.assertIn("PREV_DAY HIGH 120", cl.macro_wall)
        self.assertEqual(cl.verdict, "CAUTION")


if __name__ == "__main__":
    unittest.main()
