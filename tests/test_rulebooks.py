"""Rule books (rejection + session breakout) on the real 17 Nov 2026 CRUDEOILM 15m candles (tests/data_crude_15m_*.json,
13-17 Nov so ATR has history). Expected trades are the research backtest's: rejection LONG 13:15 @ ~7911 held to the
23:15 flatten; session breakout LONG 15:00 @ ~7944, T1 8007 reached (stop -> entry), candle exit at 20:15 @ ~8043."""

import json
import os
import unittest
from datetime import date, time, timedelta
from types import SimpleNamespace
from unittest import mock

from cmv.bars import from_rows
from core.freshness import IST_TZ
from core.journal import DecisionJournal
from rulebooks import signals
from rulebooks.live import RuleBooks
from services.redis_client import MemorystoreRedisClient, _InMemoryRedisStore

HERE = os.path.dirname(os.path.abspath(__file__))
ROWS = json.load(open(os.path.join(HERE, "data_crude_15m_2026-11-13_17.json")))
BARS = from_rows(ROWS, 15)
ATRS = signals.atr_series(BARS)
DAY = date(2026, 11, 17)
IDX = [i for i, b in enumerate(BARS) if b.start.date() == DAY]


def upto(hhmm):
    """Today's closed bars up to and including the bar that STARTS at hhmm, with their ATRs."""
    k = [i for i in IDX if f"{BARS[i].start:%H:%M}" <= hhmm]
    return [BARS[i] for i in k], [ATRS[i] for i in k]


class SignalTests(unittest.TestCase):
    @mock.patch.dict(os.environ, {"REJ_STOP_BUFFER_ATR": "0"})   # research parity: stop = day extreme -/+ 1
    def test_rejection_buys_after_the_1230_low_wick_only_on_the_1300_candle(self):
        fired = []
        for i in IDX:
            day, atrs = upto(f"{BARS[i].start:%H:%M}")
            for s in signals.rejection_signals(day, atrs):
                fired.append((f"{BARS[i].start:%H:%M}", s.side, s.stop))
        self.assertEqual(fired[0], ("13:00", "LONG", 7850.0))   # fills at the 13:15 close of that candle
        self.assertTrue(all(f[0] != "12:45" for f in fired))

    def test_rejection_stop_buffer_default_gives_more_room(self):
        day, atrs = upto("13:00")
        s = signals.rejection_signals(day, atrs)[0]
        self.assertAlmostEqual(s.stop, 7850.0 - 0.75 * atrs[-1], places=6)      # owner 18 Nov: 0.75 ATR beyond the low
        with mock.patch.dict(os.environ, {"REJ_STOP_BUFFER_ATR": "0"}):
            self.assertEqual(signals.rejection_signals(day, atrs)[0].stop, 7850.0)

    def test_session_breakout_on_the_1445_candle_above_the_india_range(self):
        fired = [(f"{BARS[i].start:%H:%M}", s) for i in IDX for s in signals.session_signals(upto(f"{BARS[i].start:%H:%M}")[0])]
        t, s = fired[0]
        self.assertEqual((t, s.side, s.level, s.range_h, s.stop), ("14:45", "LONG", 7929.0, 78.0, 7850.0))
        self.assertEqual(signals.india_range(upto("14:45")[0]), (7929.0, 7851.0))

    def test_extended_targets_move_the_stop_and_never_loosen_it(self):
        self.assertEqual(signals.ladder_stop("LONG", 7944, 7929, 78, 8006, 7850), (7850, 0))
        self.assertEqual(signals.ladder_stop("LONG", 7944, 7929, 78, 8029, 7850), (7944, 1))   # T1 8007 -> stop entry
        self.assertEqual(signals.ladder_stop("LONG", 7944, 7929, 78, 8090, 7850), (8007, 2))   # T2 8085 -> stop T1
        self.assertEqual(signals.ladder_stop("SHORT", 8000, 7990, 50, 7930, 8100), (8000, 1))
        self.assertEqual(signals.ladder_stop("LONG", 7944, 7929, 78, 8029, 7990), (7990, 1))   # already tighter: kept

    def test_candle_exit_fires_on_the_2000_candle_after_the_8072_high(self):
        opened = BARS[[i for i in IDX if f"{BARS[i].start:%H:%M}" == "15:00"][0]].start
        hits = [f"{BARS[i].start:%H:%M}" for i in IDX if f"{BARS[i].start:%H:%M}" >= "15:00"
                and signals.candle_exit(*upto(f"{BARS[i].start:%H:%M}"), "LONG", 7944.0, opened)]
        self.assertEqual(hits[0], "20:00")


def make(books="rej,ses,eia"):
    """The rejection, session and EIA books by default (their expected 17 Nov trades); books="str" for the structure book."""
    j = DecisionJournal()
    events = []
    j.add_listener(events.append)
    main = MemorystoreRedisClient(redis_client=_InMemoryRedisStore())
    main.initialize_paper_ledger(force_reset=True)
    clock = {"now": None}

    def candles(sym, token, interval, days):
        return [r for r, b in zip(ROWS, BARS) if b.end <= clock["now"]]

    owner = SimpleNamespace(journal=j, redis_client=main, _candles=candles, _clock=lambda: clock["now"])
    with mock.patch.dict(os.environ, {"RULEBOOKS_BOOKS": books}):
        rb = RuleBooks(owner, enabled=True)
    for b in rb.books.values():
        b.initialize_paper_ledger(force_reset=True)
    return rb, events, main, clock


def replay(rb, clock):
    """Each 15m candle: a cycle 6 s after it closes at its close, then the next candle's open/low/high/close."""
    pair = SimpleNamespace(m1=SimpleNamespace(instrument_token=1))
    day = [BARS[i] for i in IDX]
    for k, b in enumerate(day):
        if k:
            clock["now"] = b.start + timedelta(seconds=6)
            rb.on_cycle("CRUDEOILM", pair, day[k - 1].c, clock["now"])
        path = [b.o, b.l, b.h, b.c] if b.c < b.o else [b.o, b.h, b.l, b.c]
        for n, px in enumerate(path):
            clock["now"] = b.start + timedelta(seconds=30 + 200 * n)
            rb.on_cycle("CRUDEOILM", pair, px, clock["now"])


class LiveBookTests(unittest.TestCase):
    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RULEBOOKS_ENABLED", None)
            rb = RuleBooks(SimpleNamespace(redis_client=None))
            self.assertFalse(rb.enabled)
            self.assertEqual(rb.on_cycle("CRUDEOILM", None, 1.0, None), {})

    def test_17_nov_both_books_open_and_close_as_backtested_and_cmv_book_untouched(self):
        rb, events, main, clock = make()
        replay(rb, clock)
        opened = [e for e in events if e.get("event") == "PAPER_OPENED"]
        closed = [e for e in events if e.get("event") == "PAPER_CLOSED"]
        self.assertEqual([(e["context"]["engine"], e["side"], e["entry"]) for e in opened],
                         [("REJ", "LONG", 7911.0), ("SES", "LONG", 7944.0)])
        why = {e["trade_id"]: e["exit_reason"] for e in closed}
        rej_id, ses_id = opened[0]["trade_id"], opened[1]["trade_id"]
        self.assertEqual(why[rej_id], "END_OF_DAY_FLATTEN")
        self.assertEqual(why[ses_id], "CANDLE_EXIT")
        ses_exit = [e for e in closed if e["trade_id"] == ses_id][0]
        self.assertAlmostEqual(float(ses_exit["exit_price"]), 8042.0, delta=1.0)
        moved = [e for e in events if e.get("event") == "TRADE_MANAGED" and e.get("trade_id") == ses_id]
        self.assertEqual(moved[0]["new_stop"], 7944.0)                              # T1 8007 reached -> stop to entry
        self.assertEqual(main.list_closed_trades(), [])                            # CMV's book untouched
        self.assertEqual(rb.books["rej"]._capital_key(), "mcx:paper:rej:capital_state")
        self.assertGreater(rb.books["rej"].get_portfolio_summary()["realized_pnl_inr"], 0)
        self.assertGreater(rb.books["ses"].get_portfolio_summary()["realized_pnl_inr"], 0)
        decisions = [e for e in events if e.get("event") == "RULEBOOK_DECISION" and e.get("action") == "ENTER"]
        self.assertEqual(len(decisions), 2)

    def test_rej_breakeven_off_by_default_and_moves_the_stop_to_entry_at_1r(self):
        self.assertEqual(signals.rej_breakeven_r(), 0.0)
        self.assertIsNone(signals.breakeven_stop("LONG", 7911, 7850, 7850, 8100, 0))            # off
        self.assertIsNone(signals.breakeven_stop("LONG", 7911, 7850, 7850, 7971, 1))            # 60 < 1R 61
        self.assertEqual(signals.breakeven_stop("LONG", 7911, 7850, 7850, 7972, 1), 7911)
        self.assertIsNone(signals.breakeven_stop("LONG", 7911, 7850, 7911, 8100, 1))            # already at entry
        self.assertEqual(signals.breakeven_stop("SHORT", 8000, 8040, 8040, 7960, 1), 8000)
        with mock.patch.dict(os.environ, {"REJ_BREAKEVEN_R": "1"}):
            self.assertEqual(signals.rej_breakeven_r(), 1.0)

    def test_17_nov_rej_breakeven_moves_once_then_still_flattens(self):
        with mock.patch.dict(os.environ, {"REJ_BREAKEVEN_R": "1"}):
            rb, events, main, clock = make()
            replay(rb, clock)
        opened = [e for e in events if e.get("event") == "PAPER_OPENED" and e["context"]["engine"] == "REJ"][0]
        moved = [e for e in events if e.get("event") == "TRADE_MANAGED" and e.get("trade_id") == opened["trade_id"]]
        self.assertEqual(len(moved), 1)
        self.assertAlmostEqual(moved[0]["new_stop"], float(opened["entry"]), places=2)
        closed = [e for e in events if e.get("event") == "PAPER_CLOSED" and e["trade_id"] == opened["trade_id"]]
        self.assertEqual(closed[0]["exit_reason"], "END_OF_DAY_FLATTEN")
        rb2, ev2, _, clock2 = make()                                                            # switch off: unchanged
        replay(rb2, clock2)
        rid = [e for e in ev2 if e.get("event") == "PAPER_OPENED" and e["context"]["engine"] == "REJ"][0]["trade_id"]
        self.assertEqual([e for e in ev2 if e.get("event") == "TRADE_MANAGED" and e.get("trade_id") == rid], [])

    def test_status_reports_each_book(self):
        rb, _, _, clock = make()
        replay(rb, clock)
        s = rb.status()
        self.assertEqual(set(s["books"]), {"rej", "ses", "eia", "cmv", "ver"})
        self.assertEqual(s["books"]["ses"]["all"]["trades"], 1)


class EiaBookTests(unittest.TestCase):
    """EIA follow-through: 17 Nov is a Tuesday, so the EIA book stays flat on the real replay; with the report moved to
    17 Nov 21:00 the half-hour 21:00-21:30 went 7982 -> 7994 (+12) -> LONG at the 21:30 close, stop 7966 - 1."""

    def test_eia_times(self):
        self.assertEqual(signals.eia_time(date(2026, 11, 18)), time(21, 0))   # Wednesday, US winter time
        self.assertEqual(signals.eia_time(date(2026, 7, 15)), time(20, 0))    # Wednesday, US summer time
        self.assertIsNone(signals.eia_time(date(2026, 11, 17)))

    def test_signal_only_on_the_candle_that_completes_the_half_hour(self):
        with mock.patch.object(signals, "eia_time", lambda d: time(21, 0)):
            fired = []
            for i in IDX:
                for s in signals.eia_signals(upto(f"{BARS[i].start:%H:%M}")[0]):
                    fired.append((f"{BARS[i].start:%H:%M}", s.side, s.stop))
        self.assertEqual(fired, [("21:15", "LONG", 7965.0)])

    def test_no_signal_on_a_non_eia_day(self):
        self.assertEqual([s for i in IDX for s in signals.eia_signals(upto(f"{BARS[i].start:%H:%M}")[0])], [])

    def test_eia_book_trades_its_own_book_and_leaves_the_others(self):
        with mock.patch.object(signals, "eia_time", lambda d: time(21, 0) if d == DAY else None):
            rb, events, main, clock = make()
            replay(rb, clock)
        opened = [e for e in events if e.get("event") == "PAPER_OPENED"]
        self.assertEqual([(e["context"]["engine"], e["side"], e["entry"]) for e in opened],
                         [("REJ", "LONG", 7911.0), ("SES", "LONG", 7944.0), ("EIA", "LONG", 7995.0)])
        eia_id = opened[2]["trade_id"]
        self.assertEqual(float([e for e in opened if e["trade_id"] == eia_id][0]["stop"]), 7965.0)
        closed = {e["trade_id"]: e["exit_reason"] for e in events if e.get("event") == "PAPER_CLOSED"}
        self.assertIn(closed[eia_id], ("END_OF_DAY_FLATTEN", "STOP_LOSS"))
        self.assertEqual(rb.books["eia"]._capital_key(), "mcx:paper:eia:capital_state")
        self.assertEqual(main.list_closed_trades(), [])                            # CMV's book untouched

    def test_eia_body_swing_exit_only_with_the_switch(self):
        from core import body_swing
        hit = lambda side, entry, opened, bars, atrs, k=None: (True, 7990.0)   # noqa: E731 - force the swing exit
        with mock.patch.object(signals, "eia_time", lambda d: time(21, 0) if d == DAY else None), \
                mock.patch.object(body_swing, "check", hit), mock.patch.dict(os.environ, {"EIA_EXIT": "body_swing"}):
            rb, events, main, clock = make(books="eia")
            replay(rb, clock)
        opened = [e for e in events if e.get("event") == "PAPER_OPENED"]
        closed = [e for e in events if e.get("event") == "PAPER_CLOSED" and e["trade_id"] == opened[0]["trade_id"]]
        self.assertEqual(closed[0]["exit_reason"], "BODY_SWING_EXIT")
        with mock.patch.object(signals, "eia_time", lambda d: time(21, 0) if d == DAY else None), \
                mock.patch.object(body_swing, "check", hit):                                 # switch off: never asked
            rb, events, main, clock = make(books="eia")
            replay(rb, clock)
        closed = [e for e in events if e.get("event") == "PAPER_CLOSED"]
        self.assertIn(closed[0]["exit_reason"], ("END_OF_DAY_FLATTEN", "STOP_LOSS"))


class FeedTests(unittest.TestCase):
    @mock.patch.dict(os.environ, {"REJ_STOP_BUFFER_ATR": "0"})   # research parity: stop = day extreme -/+ 1
    def test_17_nov_feed_lines_and_looking_for(self):
        from core import narrator
        rb, events, _, clock = make()
        seen = {}
        orig = rb._after_bar

        def spy(sym, bars, day, atrs, today):
            orig(sym, bars, day, atrs, today)
            seen[f"{day[-1].start:%H:%M}"] = {k: v.get("looking") for k, v in rb.report.items()}
        rb._after_bar = spy
        replay(rb, clock)
        market = [x for e in events if e.get("event") == "RULEBOOK_MARKET" for x in e["lines"]]
        self.assertIn("India range set 7851-7929 (78 pts): session breakout buys a close above, sells a close below, until 18:30", market)
        self.assertTrue(any(x.startswith("Rejection setup: 12:30 new day low 7851 with a 22-pt lower wick") for x in market))
        self.assertIn("Closed 7943 above the India range high 7929", market)
        self.assertTrue(any("Swing HH 8072 (higher high) confirmed" in x for x in market))
        self.assertIn("BUY if a candle closes above 7875", seen["12:30"]["rej"])
        self.assertEqual(seen["14:00"]["ses"], "BUY on a 15m close above 7929 / SELL on a 15m close below 7851 until 18:30")
        self.assertTrue(seen["16:00"]["ses"].startswith("holding LONG from 7944, stop 7850, next target T1 8007"))
        lines = [x for e in events for x in narrator.narrate_journal(e)]
        opened = [x[3] for x in lines if "OPENED" in x[3]]
        self.assertTrue(opened[0].startswith("REJ (Rejection) OPENED LONG CRUDEOILM x1 at 7,911 | stop 7,850 | no target"))
        self.assertTrue(opened[1].startswith("SES (Session breakout) OPENED LONG"))
        self.assertTrue(any(x[3].startswith("SES stop 7,850 -> 7,944") for x in lines))
        self.assertTrue(any(x[3].startswith("SES CLOSED LONG CRUDEOILM: candle exit at 8,04") for x in lines))
        self.assertFalse(any("CMV OPENED" in x[3] or "CMV CLOSED" in x[3] for x in lines))

    def test_today_counts_every_book(self):
        from datetime import datetime
        from core import today as today_mod
        rb, _, main, clock = make()
        import datetime as _dt

        class C(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return clock["now"].astimezone(tz)
        with mock.patch("services.redis_client.datetime", C):
            replay(rb, clock)
        out = today_mod.build_today(now=clock["now"], kite={"session_state": "ACTIVE"}, redis_backend="memory", news={},
                                    open_positions=[], closed_trades=[], baseline_capital_inr=40000.0, market_open=True,
                                    books={k.upper(): {"open": v.list_open_positions(), "closed": v.list_closed_trades()}
                                           for k, v in rb.books.items()})
        self.assertEqual(out["today"]["trades"], 2)
        self.assertEqual(set(out["today"]["by_book"]), {"REJ", "SES", "EIA"})
        self.assertEqual({t["engine"].split("-")[0] for t in out["closed_today"]}, {"REJ", "SES"})
        self.assertGreater(out["today"]["net_inr"], 0)


class FakeBucket:
    """Enough of a GCS bucket for the daily backup: blob upload / exists / download and list_blobs."""
    def __init__(self):
        self.files, self.name = {}, "fake"
        self.client = SimpleNamespace(list_blobs=lambda name, prefix: [SimpleNamespace(name=k) for k in sorted(self.files) if k.startswith(prefix)])

    def blob(self, key):
        b = self
        return SimpleNamespace(upload_from_string=lambda data, content_type=None: b.files.__setitem__(key, data),
                               exists=lambda: key in b.files, download_as_text=lambda: b.files[key])


class BackupTests(unittest.TestCase):
    def test_daily_backup_saves_the_day_and_the_chart_opens_it_later(self):
        import datetime as _dt
        rb, _, _, clock = make()

        class C(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return clock["now"].astimezone(tz)
        with mock.patch("services.redis_client.datetime", C):
            replay(rb, clock)
        rb._bars["CRUDEOILM"] = BARS
        bucket = FakeBucket()
        with mock.patch.object(RuleBooks, "_bucket", staticmethod(lambda: bucket)):
            res = rb.save_day("CRUDEOILM", "2026-11-17", bucket)
            self.assertEqual((res["saved"], res["key"], res["bars"], res["trades"]), (True, "reports/rulebooks/2026-11-17.json", 59, 2))
            saved = json.loads(bucket.files["reports/rulebooks/2026-11-17.json"])
            self.assertEqual(saved["source"], "daily backup")
            self.assertIn("lower-wick rejection 92% at the day low", [b for b in saved["bars"] if b["t"][11:16] == "12:30"][0]["tags"])
            self.assertEqual(set(saved["books_summary"]), {"rej", "ses", "eia", "cmv", "ver"})
            rb._bars["CRUDEOILM"] = [b for b in BARS if b.start.date() < DAY]   # 17 Nov no longer in memory
            out = rb.chart("CRUDEOILM", "2026-11-17")
            self.assertEqual(out["source"], "daily backup")
            self.assertEqual([t["book"] for t in out["trades"]], ["REJ", "SES"])
            self.assertIn("2026-11-17", out["days"])
            # after a restart with no live candles (weekend): the saved days stay in the date list, latest day shown
            rb._bars["CRUDEOILM"] = []
            rb._saved_days = (0.0, [])
            rb.o.data_feed = None
            out = rb.chart("CRUDEOILM")
            self.assertEqual(out["days"], ["2026-11-17"])
            self.assertEqual(out["source"], "daily backup")
            self.assertTrue(out["bars"])


class ChartTests(unittest.TestCase):
    def test_day_chart_reads_17_nov_like_the_chart_page(self):
        from rulebooks.chart import day_chart
        d = day_chart(BARS, DAY)
        self.assertEqual(len(d["bars"]), 59)
        self.assertEqual(d["levels"]["prev"], {"day": "2026-11-16", "h": 8338.0, "l": 8000.0, "c": 8010.0})
        self.assertEqual((d["levels"]["day_low"], d["levels"]["day_high"]), (7851.0, 8072.0))
        r = {x["name"]: (x["l"], x["h"]) for x in d["ranges"]}
        self.assertEqual(r, {"India": (7851.0, 7929.0), "Europe": (7877.0, 7991.0), "US": (7947.0, 8072.0)})
        sw = [(x["t"][11:16], x["label"]) for x in d["swings"]]
        self.assertIn(("12:30", "LL"), sw)
        self.assertIn(("19:45", "HH"), sw)
        self.assertIn(("21:30", "LH"), sw)
        sig = [(x["t"][11:16], x["rule"], x["side"]) for x in d["signals"]]
        self.assertEqual(sig[:3], [("10:45", "STR", "SHORT"), ("13:00", "REJ", "LONG"), ("13:00", "STR", "LONG")])
        self.assertIn(("14:45", "SES", "LONG"), sig)
        self.assertEqual([x for x in d["signals"] if x["rule"] == "SES"][0]["targets"], [8007.0, 8085.0, 8163.0])
        b1230 = [b for b in d["bars"] if b["t"][11:16] == "12:30"][0]
        self.assertEqual((b1230["lo_wick"], b1230["lo_pct"]), (22.0, 92))
        self.assertIn("lower-wick rejection 92% at the day low", b1230["tags"])
        b1845 = [b for b in d["bars"] if b["t"][11:16] == "18:45"][0]
        self.assertIn("close above Europe range high 7991", b1845["tags"])
        self.assertIn("big green body +34", b1845["tags"])
        st = d["stats"]
        self.assertEqual((st["open"], st["high"], st["high_t"][11:16], st["low"], st["low_t"][11:16]), (7929.0, 8072.0, "19:45", 7851.0, "12:30"))
        self.assertEqual(d["levels"]["opening"], {"h": 7929.0, "l": 7875.0})            # 09:00-10:00, as on the chart page
        b1945 = [b for b in d["bars"] if b["t"][11:16] == "19:45"][0]
        self.assertEqual(b1945["trend"], "UP")                                             # chart page: trend turned UP at 19:45
        self.assertIsNotNone(b1945["ma60"])

    @mock.patch.dict(os.environ, {"REJ_STOP_BUFFER_ATR": "0"})   # research parity: stop = day extreme -/+ 1
    def test_chart_lists_each_books_trades_and_marks_signals_taken(self):
        import datetime as _dt
        rb, _, _, clock = make()

        class ReplayClock(_dt.datetime):  # the ledger stamps opened_at/closed_at with the replay time
            @classmethod
            def now(cls, tz=None):
                return clock["now"].astimezone(tz) if clock["now"] else _dt.datetime.now(tz)
        with mock.patch("services.redis_client.datetime", ReplayClock):
            replay(rb, clock)
        rb._bars["CRUDEOILM"] = BARS
        out = rb.chart("CRUDEOILM", "2026-11-17")
        self.assertEqual([(t["book"], t["side"], t["open"]) for t in out["trades"]], [("REJ", "LONG", False), ("SES", "LONG", False)])
        taken = {(s["rule"], s["side"]): s["taken"] for s in out["signals"]}
        self.assertTrue(taken[("REJ", "LONG")] and taken[("SES", "LONG")])
        self.assertFalse(taken[("REJ", "SHORT")])   # 15:45 short signal: the book was already long
        ses = out["trades"][1]
        self.assertEqual(ses["events"], [{"t": "2026-11-17T18:45:00+05:30", "text": "T1 8007 hit, stop -> 7944"}])
        self.assertEqual((ses["path"][0]["stop"], ses["path"][-1]["stop"]), (7850.0, 7944.0))
        self.assertEqual(ses["path"][-1]["t"][11:16], "20:00")       # last candle while open; it exited at that close
        self.assertEqual(out["trades"][0]["path"][-1]["stop"], 7850.0)  # rejection: the stop never moves
        b = {x["t"][11:16]: x for x in out["bars"]}
        self.assertEqual((b["19:45"]["imm_l"], b["19:45"]["imm_h"]), (7970.0, 8072.0))   # immediate range moves with the candles
        self.assertEqual((b["15:00"]["day_l"], b["15:00"]["day_h"]), (7851.0, 7963.0))


    def test_chart_maps_ver_trades_from_the_cmv_ledger(self):
        from rulebooks.live import _cmv_or_ver
        from core import paper_trader
        self.assertEqual(_cmv_or_ver("CMV", "ver|5m|SHORT|LONDON"), "VER")
        self.assertEqual(_cmv_or_ver("CMV", paper_trader.STRATEGY_TAG + "|x"), "CMV")
        self.assertIsNone(_cmv_or_ver("CMV", "auto_rule|TRENDING|LONG"))
        self.assertEqual(_cmv_or_ver("REJ", ""), "REJ")


class StructureBookTests(unittest.TestCase):
    """Book "str" (owner 18 Nov 2026): structure break entry, stop 1.5 ATR, T1 1 ATR / T2 next level, runner on a 3 ATR
    trail, 3 lots. 17 Nov: SHORT at the 11:00 close (higher high 7899 then a close below the higher low 7875), LONG at
    the 13:15 close (lower low 7851 then a close above the lower high 7904), as in the research backtest."""

    def test_signals_match_the_research_backtest_and_one_trade_per_setup(self):
        fired = []
        for i in IDX:
            day, atrs = upto(f"{BARS[i].start:%H:%M}")
            fired += [(f"{day[-1].end:%H:%M}", s.side, f"{s.key:%H%M}") for s in signals.structure_signals(day, atrs)]
        self.assertEqual(fired[0], ("11:00", "SHORT", "1000"))
        self.assertIn(("13:15", "LONG", "1230"), fired)

    def test_targets_use_the_next_level_beyond_t1_else_2_atr(self):
        day, _ = upto("13:00")                     # day high 7929, swing highs 7899 / 7892 / 7904
        self.assertEqual(signals.structure_targets(day, "LONG", 7880.0, 30.0), (7910.0, 7929.0))   # next level: day high
        self.assertEqual(signals.structure_targets(day, "LONG", 7911.0, 30.0), (7941.0, 7971.0))   # none beyond T1: 2 ATR

    def test_17_nov_replay_matches_the_backtest(self):
        rb, events, main, clock = make("str")
        replay(rb, clock)
        opened = [e for e in events if e.get("event") == "PAPER_OPENED"]
        self.assertEqual([(e["context"]["engine"], e["side"], e["entry"], e["lots"]) for e in opened][:1],
                         [("STR", "SHORT", 7859.0, 3)])
        self.assertAlmostEqual(opened[0]["stop"], 7859.0 + 1.5 * opened[0]["context"]["atr"], delta=0.01)
        closed = [e for e in events if e.get("event") == "PAPER_CLOSED"]
        self.assertEqual(closed[0]["exit_reason"], "STOP_LOSS")                                # stopped at the range top
        skips = [e for e in events if e.get("event") == "RULEBOOK_DECISION" and e.get("book") == "str" and e.get("action") == "SKIP"]
        self.assertTrue(any("against the 15m trend (DOWN" in e["reason"] and e["side"] == "LONG" for e in skips))   # 13:00 long
        self.assertEqual(main.list_closed_trades(), [])                                       # CMV's book untouched
        self.assertEqual(rb.books["str"]._capital_key(), "mcx:paper:str:capital_state")

    def test_t1_t2_one_lot_each_then_the_runner_trails_3_atr(self):
        from core import paper_trader
        rb, events, _, clock = make("str")
        clock["now"] = BARS[IDX[20]].end
        rc = rb.books["str"]
        paper_trader.open_position(redis_client=rc, journal=rb.o.journal, symbol="CRUDEOILM", side="LONG", ltp=7899.0,
                                   stop_points=30.0, lots=3, atr=20.0, bar_ts="x", reason="test", context={"engine": "STR"},
                                   strategy_tag="str|LONG|1230|7920.0|7940.0")
        for px in (7910.0, 7921.0, 7930.0, 7941.0, 7960.0, 7990.0, 7935.0, 7928.0):
            rc.mark_to_market("CRUDEOILM", px)
            for q in rc.list_open_positions(symbol="CRUDEOILM"):
                rb._manage_str(q, px, clock["now"])
        closed = [e for e in events if e.get("event") == "PAPER_CLOSED"]
        self.assertEqual([(e["exit_reason"], e["lots"]) for e in closed], [("TARGET_1", 1), ("TARGET_2", 1), ("TRAILING_STOP", 1)])
        stops = [e["new_stop"] for e in events if e.get("event") == "TRADE_MANAGED"]
        self.assertEqual(max(stops), 7930.0)                                   # best 7990 - 3 x 20, never loosened
        self.assertEqual(rc.list_open_positions(symbol="CRUDEOILM"), [])

    def test_short_side_mirrors_t1_t2_and_the_trail(self):
        from core import paper_trader
        rb, events, _, clock = make("str")
        clock["now"] = BARS[IDX[20]].end
        rc = rb.books["str"]
        p = paper_trader.open_position(redis_client=rc, journal=rb.o.journal, symbol="CRUDEOILM", side="SHORT", ltp=7901.0,
                                       stop_points=30.0, lots=3, atr=20.0, bar_ts="x", reason="test", context={"engine": "STR"},
                                       strategy_tag="str|SHORT|1000|7880.0|7860.0")
        self.assertEqual(float(p.stop_loss), 7930.0)                               # entry 7900 + 1.5 ATR (30)
        for px in (7890.0, 7879.0, 7870.0, 7859.0, 7840.0, 7810.0, 7865.0, 7872.0):
            rc.mark_to_market("CRUDEOILM", px)
            for q in rc.list_open_positions(symbol="CRUDEOILM"):
                rb._manage_str(q, px, clock["now"])
        closed = [e for e in events if e.get("event") == "PAPER_CLOSED"]
        self.assertEqual([(e["exit_reason"], e["lots"]) for e in closed], [("TARGET_1", 1), ("TARGET_2", 1), ("TRAILING_STOP", 1)])
        stops = [e["new_stop"] for e in events if e.get("event") == "TRADE_MANAGED"]
        self.assertEqual(min(stops), 7870.0)                                   # best 7810 + 3 x 20, only moves down
        self.assertEqual(rc.list_open_positions(symbol="CRUDEOILM"), [])

    def test_18_nov_5m_addon_sells_the_7936_top_at_the_1850_close(self):
        """Real 18 Nov candles (DEC contract, from Kite 1m): the 15m short level is the 7738 higher low, far below; on the
        5m chart the 18:35 high 7936 is confirmed by the 18:45 candle (closes 18:50), price is already below the 18:10 higher low 7883
        (late trigger) -> SHORT. Nothing earlier in the evening on 5m."""
        data = json.load(open(os.path.join(HERE, "data_crude_2026-11-18_5m_15m.json")))
        b5, b15 = from_rows(data["5m"], 5), from_rows(data["15m"], 15)
        fired = []
        for n in range(2, len(b5) + 1):
            day5 = b5[:n]
            day15 = [b for b in b15 if b.end <= day5[-1].end]
            for sig in signals.structure_signals_5m(day5, day15, 30.0):
                fired.append((f"{day5[-1].start:%H:%M}", sig.side, sig.level))
        evening = [f for f in fired if f[0] >= "18:00"]
        self.assertEqual(evening[0], ("18:45", "SHORT", 7883.0))          # the 18:45-18:50 candle (labels = candle start)

    def test_late_trigger_only_when_asked(self):
        data = json.load(open(os.path.join(HERE, "data_crude_2026-11-18_5m_15m.json")))
        b5 = [b for b in from_rows(data["5m"], 5) if f"{b.start:%H:%M}" <= "18:45"]
        self.assertEqual([x.side for x in signals.structure_signals(b5, [30.0] * len(b5))], [])
        self.assertEqual([x.side for x in signals.structure_signals(b5, [30.0] * len(b5), late=True)], ["SHORT"])

    def test_runner_closes_on_the_opposite_break_only_after_t1_and_t2(self):
        from core import paper_trader
        rb, events, _, clock = make("str")
        rc = rb.books["str"]
        day, atrs = upto("13:00")                                  # 13:00 candle: LONG structure break (setup 1230)
        clock["now"] = day[-1].end
        p = paper_trader.open_position(redis_client=rc, journal=rb.o.journal, symbol="CRUDEOILM", side="SHORT", ltp=7900.0,
                                       stop_points=60.0, lots=3, atr=20.0, bar_ts="x", reason="test", context={"engine": "STR"},
                                       strategy_tag="str|SHORT|1000|7880.0|7860.0")
        rb._on_bar_str("CRUDEOILM", day, atrs, 7910.0, clock["now"])
        self.assertEqual(rb.positions("str", "CRUDEOILM")[0].side, "SHORT")        # 3 lots open: not reversed
        rc.close_paper_position(p.trade_id, 7880.0, exit_reason="TARGET_1", lots=1, position_updates={"targets_hit": 1})
        rc.close_paper_position(p.trade_id, 7860.0, exit_reason="TARGET_2", lots=1, position_updates={"targets_hit": 2})
        with mock.patch.object(signals, "structure_trend", return_value="UP"):
            rb._on_bar_str("CRUDEOILM", day, atrs, 7910.0, clock["now"])
        now_pos = rb.positions("str", "CRUDEOILM")
        self.assertEqual((now_pos[0].side, now_pos[0].lots), ("LONG", 3))           # runner closed, new LONG taken (trend up)
        self.assertIn("REVERSE", [e.get("exit_reason") for e in events if e.get("event") == "PAPER_CLOSED"])
    def test_counter_trend_break_closes_the_runner_but_opens_nothing(self):
        from core import paper_trader
        rb, events, _, clock = make("str")
        rc = rb.books["str"]
        day, atrs = upto("13:00")
        clock["now"] = day[-1].end
        p = paper_trader.open_position(redis_client=rc, journal=rb.o.journal, symbol="CRUDEOILM", side="SHORT", ltp=7900.0,
                                       stop_points=60.0, lots=3, atr=20.0, bar_ts="x", reason="test", context={"engine": "STR"},
                                       strategy_tag="str|SHORT|1000|7880.0|7860.0")
        rc.close_paper_position(p.trade_id, 7880.0, exit_reason="TARGET_1", lots=1, position_updates={"targets_hit": 1})
        rc.close_paper_position(p.trade_id, 7860.0, exit_reason="TARGET_2", lots=1, position_updates={"targets_hit": 2})
        with mock.patch.object(signals, "structure_trend", return_value="DOWN"):
            rb._on_bar_str("CRUDEOILM", day, atrs, 7910.0, clock["now"])
        self.assertEqual(rb.positions("str", "CRUDEOILM"), [])                     # runner closed, no counter-trend LONG
        self.assertTrue(any(e.get("action") == "SKIP" and "against the 15m trend" in e.get("reason", "") for e in events))

    def test_trend_is_cmv_ma20_vs_ma60(self):
        self.assertIsNone(signals.structure_trend(BARS[:59]))
        up = [b for b in BARS]
        self.assertIn(signals.structure_trend(up), ("UP", "DOWN"))

    def test_18_nov_5m_short_books_at_the_immediate_level_stop_above_the_swing(self):
        data = json.load(open(os.path.join(HERE, "data_crude_2026-11-18_5m_15m.json")))
        b5, b15 = from_rows(data["5m"], 5), from_rows(data["15m"], 15)
        day5 = [b for b in b5 if f"{b.start:%H:%M}" <= "18:45"]
        day15 = [b for b in b15 if b.end <= day5[-1].end]
        sig = signals.structure_signals_5m(day5, day15, 30.0)[0]
        t1, t2, stop = signals.structure_5m_booking(day5, day15, "SHORT", 7860.0, sig.extreme, 30.0)
        self.assertEqual(stop, 7937.0)                         # 1 pt above the 7936 5m swing high
        self.assertEqual(t1, 7848.0)                           # the 2-hour low (16:50 candle), 12 pts below
        self.assertLess(t2, t1)


if __name__ == "__main__":
    unittest.main()
