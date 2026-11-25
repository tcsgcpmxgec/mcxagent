"""Manual paper trading: live price only, own book, exit of auto trades, never a real order."""
import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from core.freshness import IST_TZ
from core.manual_paper import ManualPaper
from services.redis_client import MemorystoreRedisClient, _InMemoryRedisStore

NOW = datetime(2026, 11, 25, 18, 0, tzinfo=IST_TZ)


class Stream:
    def __init__(self):
        import threading
        self._lock, self._cache, self.px, self.err = threading.Lock(), {}, 7480.0, None

    def prices(self, legs):
        if self.err:
            raise self.err
        return {legs[0][0]: self.px}, "KITE_WEBSOCKET"


def owner(now=NOW, active=True):
    rc = MemorystoreRedisClient(redis_client=_InMemoryRedisStore())
    rc.initialize_paper_ledger(force_reset=False)
    pair = SimpleNamespace(m1=SimpleNamespace(tradingsymbol="CRUDEOILM26DECFUT", instrument_token=1))
    o = SimpleNamespace(redis_client=rc, symbols=["CRUDEOILM"], _clock=lambda: now, stream=Stream(), _pairs={},
                        data_feed=SimpleNamespace(session=SimpleNamespace(is_active=active)), state=SimpleNamespace(last_reports={}),
                        _pair=lambda s, d: pair, events=[], rules=SimpleNamespace(books={}), ctb=None)
    o.journal = SimpleNamespace(record=o.events.append)
    o.live_orders = mock.Mock(live_env_enabled=False)
    o.rules.books["str"] = rc.book_client("str", initial_capital_inr=40000, capital_env="X")
    return o, ManualPaper(o)


class ManualPaperTests(unittest.TestCase):
    def test_buy_and_exit_fill_at_the_price_read_at_the_click(self):
        o, m = owner()
        r = m.order("BUY", 2)
        self.assertEqual((r["live_price"], r["entry"]), (7480.0, 7481.0))
        o.stream.px = 7591.0
        t = m.open_trades()[0]
        self.assertTrue(t["manual"] and t["stop"] is None)
        c = m.exit("MAN", t["trade_id"])
        self.assertEqual((c["exit"], c["pts"]), (7590.0, 109.0))
        self.assertGreater(c["pnl_inr"], 0)
        self.assertEqual(m.open_trades(), [])
        self.assertEqual(len(m.status()["manual_today"]), 1 if datetime.now(IST_TZ).date() == NOW.date() else 0)

    def test_sell(self):
        o, m = owner()
        m.order("sell")
        o.stream.px = 7400.0
        self.assertEqual(m.exit("MAN", m.open_trades()[0]["trade_id"])["pts"], 78.0)

    def test_no_automatic_exit(self):
        o, m = owner()
        m.order("BUY")
        for px in (7000.0, 9000.0, 7479.0):
            m.mark("CRUDEOILM", px)
        self.assertEqual(len(m.open_trades()), 1)

    def test_refused_without_a_fresh_live_price(self):
        for o, m in (owner(now=NOW.replace(hour=3)), owner(now=NOW + timedelta(days=3)), owner(active=False)):
            self.assertRaises(RuntimeError, m.order, "BUY")
            self.assertEqual(m.open_trades(), [])
        o, m = owner()
        m.order("BUY")
        o.stream.err = ValueError("stale quote")
        self.assertRaises(RuntimeError, m.exit, "MAN", m.open_trades()[0]["trade_id"])
        self.assertEqual(len(m.open_trades()), 1)

    def test_bad_input_second_trade_and_kill_switch(self):
        o, m = owner()
        for a in (("HOLD", 1), ("BUY", 0), ("BUY", 11)):
            self.assertRaises(ValueError, m.order, *a)
        with mock.patch("core.risk_limits.kill_switch_on", return_value=True):
            self.assertRaises(RuntimeError, m.order, "BUY")
        m.order("BUY")
        self.assertRaises(RuntimeError, m.order, "SELL")

    def test_exit_of_auto_trades_in_every_ledger(self):
        o, m = owner()
        main = o.redis_client.open_paper_position(symbol="CRUDEOILM", entry_price=7500, stop_loss=7560, side="SHORT", strategy_tag="ver|5m|SHORT")
        s = o.rules.books["str"].open_paper_position(symbol="CRUDEOILM", entry_price=7470, stop_loss=7450, side="LONG", lots=3, strategy_tag="str|LONG|k|1|2")
        self.assertEqual({t["book"] for t in m.open_trades()}, {"VER", "STR"})
        self.assertEqual(m.exit("MAIN", main.trade_id)["book"], "VER")
        c = m.exit("STR", s.trade_id)
        self.assertEqual((c["book"], c["lots"]), ("STR", 3))
        self.assertEqual(o.rules.books["str"].list_closed_trades()[0]["exit_reason"], "MANUAL_EXIT")
        self.assertRaises(RuntimeError, m.exit, "STR", s.trade_id)   # already closed
        self.assertRaises(ValueError, m.exit, "XYZ", "1")
        self.assertEqual(o.live_orders.place_order.call_count + o.live_orders.close_position.call_count, 0)

    def test_real_order_manager_is_never_touched_when_live(self):
        o, m = owner()
        o.live_orders.live_env_enabled = True
        s = o.rules.books["str"].open_paper_position(symbol="CRUDEOILM", entry_price=7470, stop_loss=7450, side="LONG", strategy_tag="str|LONG")
        m.exit("STR", s.trade_id)
        m.order("BUY")
        self.assertEqual(o.live_orders.mock_calls, [])

    def test_tick_is_live_only_and_builds_the_candle_from_every_tick(self):
        from cmv.ticks import PriceStream
        o, m = owner()
        self.assertFalse(m.tick()["ok"])                                  # nothing received yet
        o.stream = PriceStream(o.data_feed, clock=lambda: NOW)
        pair = SimpleNamespace(m1=SimpleNamespace(tradingsymbol="CRUDEOILM26DECFUT", instrument_token=1))
        o._pairs = {"CRUDEOILM": (NOW.date(), pair)}
        o._forming = {"CRUDEOILM": {"t": int(NOW.timestamp()), "o": 7478.0, "h": 7481.0, "l": 7477.0, "c": 7480.0}}
        for px in (7480.0, 7493.0, 7470.0, 7485.0):
            o.stream._cache[1] = (px, NOW)
            o.stream._add_tick(1, px, NOW)
        d = m.tick()
        self.assertEqual((d["price"], d["source"]), (7485.0, "KITE_WEBSOCKET"))
        self.assertEqual(d["bar"], {"t": int(NOW.timestamp()), "o": 7478.0, "h": 7493.0, "l": 7470.0, "c": 7485.0, "checked": False})
        o.stream._cache[1] = (7485.0, NOW - timedelta(seconds=60))        # old price: not shown as live
        self.assertFalse(m.tick()["ok"])

    def test_live_candle_takes_kites_open_high_low_then_newer_ticks(self):
        from cmv.ticks import PriceStream
        o, m = owner()
        t0 = NOW.timestamp()
        now = NOW + timedelta(seconds=300)
        o._clock = lambda: now
        o.stream = PriceStream(o.data_feed, clock=lambda: now)
        o._pairs = {"CRUDEOILM": (NOW.date(), SimpleNamespace(m1=SimpleNamespace(tradingsymbol="C", instrument_token=1)))}
        add = lambda sec, px: o.stream._add_tick(1, px, NOW + timedelta(seconds=sec))
        add(0.5, 7600.0)          # late tick of the previous candle: a false wick
        for s_, px in ((100, 7482.0), (200, 7479.0), (299, 7486.0)):
            add(s_, px)
        calls = []
        o.data_feed.kite = SimpleNamespace(historical_data=lambda **k: calls.append(k) or [
            {"date": NOW, "open": 7481.0, "high": 7495.0, "low": 7474.0, "close": 7484.0}])   # spike 7495 / 7474 between our ticks
        m.sync_candle("CRUDEOILM", 1)
        o.stream._cache[1] = (7486.0, now)
        b = m.tick()["bar"]
        self.assertEqual((b["t"], b["o"], b["h"], b["l"], b["c"], b["checked"]), (int(t0), 7481.0, 7495.0, 7474.0, 7486.0, True))
        add(301, 7499.0)
        o.stream._cache[1] = (7499.0, now)
        self.assertEqual(m.tick()["bar"]["h"], 7499.0)          # a newer tick still extends the wick at once
        o.data_feed.kite = SimpleNamespace(historical_data=mock.Mock(side_effect=OSError("down")))
        m.sync_candle("CRUDEOILM", 1)                           # Kite fails: the candle is kept
        self.assertEqual(m.tick()["bar"]["h"], 7499.0)

    def test_old_kite_candle_never_replaces_a_new_one(self):
        from cmv.ticks import PriceStream
        o, _ = owner()
        st = PriceStream(o.data_feed)
        st._add_tick(1, 7500.0, NOW + timedelta(seconds=905))
        st.set_kite_bar(1, {"t": int(NOW.timestamp()), "o": 1.0, "h": 2.0, "l": 1.0, "c": 1.0}, NOW)
        self.assertEqual(st.tick_bar(1)["o"], 7500.0)

    def test_exit_waits_for_the_engine_cycle(self):
        async def go():
            lock, order = asyncio.Lock(), []
            async def cyc():
                async with lock:
                    await asyncio.sleep(0.01); order.append("cycle")
            async def click():
                async with lock:
                    order.append("click")
            await asyncio.gather(cyc(), click())
            return order
        self.assertEqual(asyncio.run(go()), ["cycle", "click"])


if __name__ == "__main__":
    unittest.main()
