import json
import unittest
from datetime import datetime, timedelta, timezone

from core import daily_jobs, global_markets as gm


def payload(bars):
    return json.dumps({"chart": {"result": [{
        "meta": {}, "timestamp": [int(b[0].timestamp()) for b in bars],
        "indicators": {"quote": [{"open": [b[1] for b in bars], "high": [b[2] for b in bars],
                                  "low": [b[3] for b in bars], "close": [b[4] for b in bars]}]}}], "error": None}}).encode()


def series(end, start_price, end_price, hours=60, step_min=15):
    n = int(hours * 60 / step_min)
    out = []
    for i in range(n):
        t = end - timedelta(minutes=step_min * (n - 1 - i))
        p = start_price + (end_price - start_price) * i / (n - 1)
        out.append((t, p, p + 0.05, p - 0.05, p))
    return out


NOW = datetime(2026, 11, 16, 3, 15, tzinfo=timezone.utc)      # Mon 08:45 IST
REF = NOW - timedelta(hours=9)                                  # previous MCX close


def fake_fetch(moves):
    def fetch(sym):
        if sym not in moves:
            raise OSError("blocked")
        a, b = moves[sym]
        return payload(series(NOW, a, b))
    return fetch


class ParseTests(unittest.TestCase):
    def test_none_values_are_dropped_and_empty_raises(self):
        raw = json.dumps({"chart": {"result": [{"timestamp": [1, 2], "indicators": {"quote": [
            {"open": [1, None], "high": [1, 1], "low": [1, 1], "close": [1, None]}]}}]}})
        self.assertEqual(len(gm.parse_chart(raw)), 1)
        with self.assertRaises(ValueError):
            gm.parse_chart(json.dumps({"chart": {"result": None, "error": {"code": "Not Found"}}}))


class ViewTests(unittest.TestCase):
    ALL = {"CL=F": (70.0, 75.0), "BZ=F": (74.0, 78.5), "USDINR=X": (84.0, 84.3), "DX-Y.NYB": (104.0, 108.0),
           "ES=F": (5000.0, 4700.0), "NQ=F": (17000.0, 16900.0), "^VIX": (15.0, 25.0), "^TNX": (4.2, 4.25)}

    def test_measured_moves_and_gap(self):
        v = gm.build_view(NOW, REF, fetch=fake_fetch(self.ALL))
        self.assertEqual(v["unavailable"], [])
        wti = v["instruments"]["WTI"]
        self.assertEqual(wti["status"], "OK")
        # 240 bars, linear ramp 70 -> 75 over 239 steps; the reference bar (9h back) is 36 bars from the end
        ref = 75.0 - 5.0 * 36 / 239
        self.assertAlmostEqual(wti["chg_since_mcx_close_pct"], (75.0 / ref - 1) * 100, places=2)
        self.assertGreater(v["implied_mcx_move"]["parity_gap_inr_per_bbl"], 0)
        self.assertEqual(v["brent_wti_spread_usd"], 3.5)  # 78.5 - 75.0

    def test_classification_rules(self):
        v = gm.build_view(NOW, REF, fetch=fake_fetch(self.ALL))
        b = v["behaviour"]
        self.assertEqual(b["crude_tone"], "UP")
        self.assertEqual(b["us_risk_tone"], "RISK_OFF")     # ES down >0.7%, VIX up >5%
        self.assertEqual(b["dollar"], "STRONG")
        self.assertTrue(any("supply-driven" in c for c in b["conflicts"]))

    def test_unavailable_source_is_reported_not_filled(self):
        partial = {k: v for k, v in self.ALL.items() if k != "CL=F"}
        v = gm.build_view(NOW, REF, fetch=fake_fetch(partial))
        self.assertIn("WTI", v["unavailable"])
        self.assertEqual(v["instruments"]["WTI"]["status"], "UNAVAILABLE")
        self.assertIsNone(v["implied_mcx_move"]["parity_gap_inr_per_bbl"])
        self.assertEqual(v["behaviour"]["crude_tone"], "UNKNOWN")
        self.assertEqual(v["behaviour"]["implied_mcx_open"], "UNKNOWN")

    def test_everything_down_flags_everything_unknown(self):
        v = gm.build_view(NOW, REF, fetch=fake_fetch({}))
        self.assertEqual(len(v["available"]), 0)
        self.assertEqual(v["behaviour"]["us_risk_tone"], "UNKNOWN")

    def test_stale_weekend_data_is_flagged(self):
        sat = NOW + timedelta(days=1, hours=20)
        v = gm.build_view(sat, REF, fetch=lambda s: payload(series(NOW, 70, 71)))
        self.assertEqual(v["instruments"]["WTI"]["status"], "STALE")

    def test_us_clock_and_last_session(self):
        c = gm.us_session_clock(NOW)
        self.assertFalse(c["us_cash_open_now"])
        self.assertEqual((c["next_us_open_ist"], c["next_us_close_ist"]), ("Mon 20:00", "Tue 02:30"))
        self.assertEqual(c["next_us_cash_session_date"], "2026-11-16")
        bars = [gm.Bar(datetime(2026, 11, 13, 14, 30, tzinfo=timezone.utc) + timedelta(minutes=15 * i), 70 + i * .1,
                       70.2 + i * .1, 69.9 + i * .1, 70.1 + i * .1) for i in range(26)]  # Fri 09:30-16:00 NY
        s = gm.last_us_cash_session(bars, NOW)
        self.assertEqual(s["date"], "2026-11-13")
        self.assertGreater(s["change_pct"], 0)


class BriefTests(unittest.TestCase):
    def test_brief_warns_on_missing_global_data(self):
        gv = gm.build_view(NOW, None, fetch=fake_fetch({}))
        rep = daily_jobs.pre_market_brief(now=datetime(2026, 11, 16, 8, 45, tzinfo=timezone(timedelta(hours=5, minutes=30))),
                                          session={"session_state": "ACTIVE"}, contracts={}, levels={},
                                          news={"status": "OK"}, global_view=gv)
        self.assertTrue(any("US/overnight data unavailable" in w for w in rep["warnings"]))
        self.assertTrue(any("24h ago" in w for w in rep["warnings"]))


if __name__ == "__main__":
    unittest.main()
