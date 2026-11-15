import unittest
from datetime import datetime, timedelta

from core.freshness import IST_TZ
from core.sessions import InsufficientHistoryError, prepare_session_window
from quant_engine import QuantEngine, compute_vectorized_cpr


def ist(d, h, m=0):
    return datetime(2026, 11, d, h, m, tzinfo=IST_TZ)


def bar(ts, o, h, l, c, v=100, **extra):
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v, **extra}


def two_day_fixture():
    thu = [bar(ist(12, 9), 500, 900, 100, 700)]  # must NOT leak into the window (older than prior session)
    fri = [
        bar(ist(13, 9, 0), 95, 100, 90, 95),
        bar(ist(13, 9, 5), 95, 110, 92, 105),
        bar(ist(13, 9, 10), 105, 108, 88, 100),
    ]
    mon = [
        bar(ist(16, 9, 0), 100, 103, 99, 102),
        bar(ist(16, 9, 5), 102, 104, 101, 103),
        bar(ist(16, 9, 10), 103, 106, 102, 105),
        bar(ist(16, 9, 15), 105, 107, 104, 106),  # still forming at 09:17
    ]
    return thu + fri + mon


class WindowTests(unittest.TestCase):
    def test_forming_bar_is_dropped(self):
        w = prepare_session_window(two_day_fixture(), now=ist(16, 9, 17), interval_minutes=5)
        self.assertTrue(w.dropped_forming_bar)
        self.assertEqual(w.records[-1]["timestamp"], ist(16, 9, 10))

    def test_bar_is_closed_exactly_at_interval_end(self):
        w = prepare_session_window(two_day_fixture(), now=ist(16, 9, 20), interval_minutes=5)
        self.assertEqual(w.records[-1]["timestamp"], ist(16, 9, 15))
        self.assertFalse(w.dropped_forming_bar)

    def test_prior_session_hlc_and_window_excludes_older_days(self):
        w = prepare_session_window(two_day_fixture(), now=ist(16, 9, 17), interval_minutes=5)
        self.assertEqual(w.prior_hlc, (110.0, 88.0, 100.0))  # Friday only; Thursday's 900/100 excluded
        self.assertEqual(len(w.records), 3 + 3)
        self.assertEqual((w.prior_date.day, w.current_date.day), (13, 16))  # weekend skipped

    def test_single_session_raises(self):
        only_mon = [r for r in two_day_fixture() if r["timestamp"].day == 16]
        with self.assertRaises(InsufficientHistoryError):
            prepare_session_window(only_mon, now=ist(16, 9, 20), interval_minutes=5)

    def test_never_mixes_contracts(self):
        rows = [dict(r, contract="OLD") for r in two_day_fixture()[:3]] + [
            dict(r, contract="NEW") for r in two_day_fixture()[3:]
        ]
        # NEW contract has Friday's last bar + Monday; OLD rows (Thursday, early Friday) must be ignored
        w = prepare_session_window(rows, now=ist(16, 9, 20), interval_minutes=5)
        self.assertTrue(all(r["contract"] == "NEW" for r in w.records))


class CprTests(unittest.TestCase):
    def test_cpr_from_explicit_reference(self):
        frame = [bar(ist(16, 9, i * 5), 1, 2, 1, 1) for i in range(5)]
        cpr = compute_vectorized_cpr(frame, atr_14=1.0, ref_hlc=(110.0, 88.0, 100.0))
        self.assertAlmostEqual(cpr["pivot"], 99.3333, places=3)  # (110+88+100)/3
        self.assertAlmostEqual(cpr["bc"], 99.0, places=3)  # (110+88)/2
        self.assertAlmostEqual(cpr["tc"], 99.6667, places=3)  # 2*pivot - bc


class EngineSessionTests(unittest.TestCase):
    def sessions(self):
        rows = []
        for day, base in ((12, 7900), (13, 8000), (16, 8040)):
            for i in range(30):
                px = base + (i % 6)
                rows.append(bar(ist(day, 9, 0) + timedelta(minutes=5 * i), px, px + 3, px - 3, px + 1, 100 + i))
        return rows

    def test_engine_uses_previous_session_for_cpr_and_ignores_forming_bar(self):
        rows = self.sessions()
        fri = [r for r in rows if r["timestamp"].day == 13]
        exp_pivot = (max(r["high"] for r in fri) + min(r["low"] for r in fri) + fri[-1]["close"]) / 3.0
        now = ist(16, 9, 0) + timedelta(minutes=5 * 29 + 2)  # last bar (index 29) still forming
        snap = QuantEngine(symbol="CRUDEOIL").evaluate_frame(rows, now=now, interval_minutes=5)
        self.assertAlmostEqual(snap.cpr_pivot, exp_pivot, places=3)
        self.assertEqual(datetime.fromisoformat(snap.latest_timestamp), ist(16, 9, 0) + timedelta(minutes=5 * 28))
        self.assertEqual(snap.bar_count, 59)  # Friday 30 bars + 29 closed Monday bars

    def test_single_session_is_insufficient(self):
        mon = [r for r in self.sessions() if r["timestamp"].day == 16]
        with self.assertRaises(InsufficientHistoryError):
            QuantEngine(symbol="CRUDEOIL").evaluate_frame(mon, now=ist(16, 14, 0), interval_minutes=5)


if __name__ == "__main__":
    unittest.main()
