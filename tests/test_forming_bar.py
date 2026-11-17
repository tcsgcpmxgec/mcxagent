import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import engine_runner

IST = timezone(timedelta(hours=5, minutes=30))


class FormingBarTest(unittest.TestCase):
    def _runner(self):
        return SimpleNamespace(cfg=SimpleNamespace(timeframe_min=15), _forming={})

    def test_tracks_ohlc_and_resets_on_new_bar(self):
        r = self._runner()
        track = engine_runner.LiveEngineRunner._track_forming
        t0 = datetime(2026, 11, 17, 15, 31, tzinfo=IST)
        for i, px in enumerate([7950, 7962, 7941, 7955]):
            track(r, "CRUDEOILM", px, t0 + timedelta(seconds=5 * i))
        f = r._forming["CRUDEOILM"]
        self.assertEqual(f["t"], int(datetime(2026, 11, 17, 15, 30, tzinfo=IST).timestamp()))
        self.assertEqual((f["o"], f["h"], f["l"], f["c"]), (7950, 7962, 7941, 7955))
        track(r, "CRUDEOILM", 7960, datetime(2026, 11, 17, 15, 45, 2, tzinfo=IST))
        f = r._forming["CRUDEOILM"]
        self.assertEqual(f["t"], int(datetime(2026, 11, 17, 15, 45, tzinfo=IST).timestamp()))
        self.assertEqual((f["o"], f["h"], f["l"], f["c"]), (7960, 7960, 7960, 7960))


if __name__ == "__main__":
    unittest.main()
