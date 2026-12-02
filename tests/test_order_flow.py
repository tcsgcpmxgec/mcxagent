import os
import unittest
from datetime import datetime, timedelta
from unittest import mock
from core import order_flow as of
from core.freshness import IST_TZ

T0 = datetime(2026, 11, 23, 11, 45, tzinfo=IST_TZ)


def feed(flow, seq, t0=T0, step=2, v0=1000):
    """seq: (price, volume since last, who) with who +1 trades at the ask, -1 at the bid."""
    v = v0
    prev = seq[0][0]
    for i, (px, dv, who) in enumerate(seq):
        v += dv
        # the book BEFORE this trade is what the previous snapshot showed; put the next trade's side into it
        nxt = seq[i + 1] if i + 1 < len(seq) else (px, 0, 1)
        bid, ask = (nxt[0] - 1, nxt[0]) if nxt[2] > 0 else (nxt[0], nxt[0] + 1)
        flow.on_ticks([{"instrument_token": 1, "last_price": px, "volume_traded": v, "oi": 100 + i,
                        "depth": {"buy": [{"price": bid, "quantity": 10}], "sell": [{"price": ask, "quantity": 5}]}}],
                      t0 + timedelta(seconds=step * i))
        prev = px
    return flow


class OrderFlowTest(unittest.TestCase):
    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(of.enabled())
            from cmv.ticks import PriceStream
            self.assertIsNone(PriceStream(object()).flow)

    def test_buyers_push_price_obeys(self):
        r = feed(of.OrderFlow(), [(7700 + i, 5, 1) for i in range(40)]).read(1)
        self.assertGreater(r["delta"], 0)
        self.assertEqual(r["lean"], 1)

    def test_absorption(self):
        """Heavy buying at the top, price ends lower: sellers absorbed it."""
        seq = [(7700 + min(i, 10), 10, 1) for i in range(30)] + [(7710 - i, 1, -1) for i in range(15)]
        r = feed(of.OrderFlow(), seq).read(1)
        self.assertGreater(r["delta"], 0)
        self.assertEqual(r["lean"], -1)
        self.assertIn("absorbing", r["read"])
        self.assertIn("trapped at the top", r["read"])

    def test_mirror(self):
        up = feed(of.OrderFlow(), [(7700 + i, 5, 1) for i in range(40)]).read(1)
        dn = feed(of.OrderFlow(), [(7700 - i, 5, -1) for i in range(40)]).read(1)
        self.assertEqual(up["delta"], -dn["delta"])
        self.assertEqual(up["lean"], -dn["lean"])

    def test_reconnect_gap_and_new_session_are_not_credited(self):
        f = feed(of.OrderFlow(), [(7700, 5, 1)] * 3)
        f.on_ticks([{"instrument_token": 1, "last_price": 7701, "volume_traded": 9000}], T0 + timedelta(minutes=5))
        c = f.cur[1]
        self.assertLess(c.buy + c.sell, 100)
        self.assertGreater(c.unknown, 1000)
        f.on_ticks([{"instrument_token": 1, "last_price": 7701, "volume_traded": 3}], T0 + timedelta(days=1))
        self.assertEqual(f.cur[1].buy + f.cur[1].sell + f.cur[1].unknown, 0)

    def test_bad_ticks_never_raise(self):
        f = of.OrderFlow()
        f.on_ticks([{}, {"instrument_token": "x"}, {"instrument_token": 1, "last_price": 5, "depth": {"buy": [{"price": 1}]}}], T0)
        self.assertGreater(f.errors, 0)

    def test_new_candle_starts(self):
        f = feed(of.OrderFlow(), [(7700 + i % 3, 5, 1) for i in range(30)])
        f.on_ticks([{"instrument_token": 1, "last_price": 7701, "volume_traded": 9999}], T0 + timedelta(minutes=16))
        self.assertEqual(len(f.done[1]), 1)
        self.assertIsNotNone(f.read(1, closed=True))

    def test_record_once(self):
        fs, got = of.FlowSet(), []
        feed(fs, [(7700 + i % 3, 5, 1) for i in range(90)])
        j = mock.Mock(record=got.append)
        n = fs.record(j)
        self.assertGreaterEqual(n, 2)                      # two closed 1m candles, the 15m one still forming
        self.assertEqual(fs.record(j), 0)
        self.assertTrue(all(g["event"] == "ORDER_FLOW" and g["minutes"] == 1 for g in got))

    def test_flow_beside_signal(self):
        from core.journal import DecisionJournal
        j, seen = DecisionJournal(), []
        fs = of.FlowSet()
        fs.attach(j)
        fs.clock = lambda: T0 + timedelta(seconds=165)
        j.add_listener(seen.append)
        feed(fs, [(7700 + i // 2, 5, 1) for i in range(80)])
        j.record({"event": "RULEBOOK_DECISION", "book": "rej", "action": "ENTER", "side": "SHORT", "reason": "x"})
        self.assertFalse([e for e in seen if e["event"] == "FLOW_AT_SIGNAL"])      # token not known yet
        fs.token = 1
        for side, want in (("SHORT", "WARNS"), ("LONG", "SUPPORTS")):
            j.record({"event": "RULEBOOK_DECISION", "book": "rej", "action": "ENTER", "side": side, "reason": "x"})
            self.assertEqual([e for e in seen if e["event"] == "FLOW_AT_SIGNAL"][-1]["verdict"], want)
        n = len(seen)
        j.record({"event": "VER_DECISION", "action": "NONE", "side": None})
        self.assertEqual(len(seen), n + 1)
        fs.speak(j, T0 + timedelta(minutes=3))
        fs.speak(j, T0 + timedelta(minutes=3, seconds=10))
        self.assertEqual(sum(e["event"] == "FLOW_NOW" for e in seen), 1)

    def test_dead_feed_has_no_opinion(self):
        fs = feed(of.FlowSet(), [(7700 + i // 4, 5, 1) for i in range(200)])
        last = T0 + timedelta(seconds=398)
        self.assertNotEqual(fs.leans(1, last + timedelta(seconds=5)), (0, 0))
        self.assertEqual(fs.leans(1, last + timedelta(seconds=45)), (0, 0))
        self.assertEqual(fs.leans(99, last), (0, 0))

    def test_contract_labels_and_speak_return_value(self):
        from core.journal import DecisionJournal
        j, seen = DecisionJournal(), []
        fs = of.FlowSet()
        fs.attach(j)
        fs.clock = lambda: T0 + timedelta(seconds=185)
        fs.set_contracts(1, "CRUDEOILM26DECFUT", 2, "CRUDEOILM27JANFUT")
        j.add_listener(seen.append)
        feed(fs, [(7700 + i // 2, 5, 1) for i in range(90)])
        # feed M2 ticks across 2 minutes so M2 also closes a 1m candle
        for i in range(90):
            fs.on_ticks([{"instrument_token": 2, "last_price": 7720 + (i % 2), "volume_traded": 100 + i * 3}],
                        T0 + timedelta(seconds=2 * i))
        n = fs.record(j)
        self.assertGreaterEqual(n, 4)
        of_events = [e for e in seen if e["event"] == "ORDER_FLOW"]
        by_tok = {e["token"]: (e.get("tradingsymbol"), e.get("leg")) for e in of_events}
        self.assertEqual(by_tok[1], ("CRUDEOILM26DECFUT", "M1"))
        self.assertEqual(by_tok[2], ("CRUDEOILM27JANFUT", "M2"))
        self.assertTrue(fs.speak(j, T0 + timedelta(minutes=3)))
        self.assertFalse(fs.speak(j, T0 + timedelta(minutes=3, seconds=10)))
        now_ev = [e for e in seen if e["event"] == "FLOW_NOW"][-1]
        self.assertEqual(now_ev["tradingsymbol"], "CRUDEOILM26DECFUT")
        self.assertEqual(now_ev["leg"], "M1")
        j.record({"event": "CMV_DECISION", "action": "ENTER", "side": "LONG", "reason": "breakout"})
        sig_ev = [e for e in seen if e["event"] == "FLOW_AT_SIGNAL"][-1]
        self.assertEqual(sig_ev["tradingsymbol"], "CRUDEOILM26DECFUT")
        self.assertEqual(sig_ev["verdict"], "SUPPORTS")

    def test_snapshot_series_and_cvd(self):
        from core.journal import DecisionJournal
        j = DecisionJournal()
        fs = of.FlowSet()
        fs.attach(j)
        fs.set_contracts(1, "CRUDEOILM26DECFUT")
        feed(fs, [(7700 + i // 2, 5, 1) for i in range(90)])
        fs.clock = lambda: T0 + timedelta(seconds=185)
        fs.speak(j, T0 + timedelta(minutes=3))
        j.record({"event": "CMV_DECISION", "action": "ENTER", "side": "LONG", "reason": "ok"})
        snap = fs.snapshot()
        self.assertTrue(snap["enabled"])
        self.assertTrue(snap["ready"])
        self.assertFalse(snap["stale"])
        self.assertEqual(snap["tradingsymbol"], "CRUDEOILM26DECFUT")
        self.assertEqual(len(snap["series_15m"]), 1)
        self.assertTrue(snap["series_15m"][0]["forming"])
        self.assertGreater(snap["series_15m"][0]["cvd"], 0)
        self.assertGreaterEqual(len(snap["series_1m"]), 3)
        self.assertEqual(len(snap["recent_signals"]), 1)
        self.assertEqual(len(snap["recent_calls"]), 1)

    def test_runner_attaches_flow_to_journal_and_cloudbuild_enables_order_flow(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "cloudbuild.yaml")) as fh:
            cb = fh.read()
        self.assertIn("ORDER_FLOW=true", cb)
        with mock.patch.dict(os.environ, {"APP_ENV": "test", "ORDER_FLOW": "true"}):
            from core.journal import DecisionJournal
            from engine_runner import LiveEngineRunner
            j, seen = DecisionJournal(), []
            r = LiveEngineRunner(journal=j, clock=lambda: T0 + timedelta(seconds=165))
            self.assertIsNotNone(r.stream.flow)
            self.assertIs(r.stream.flow._journal, j)
            r.stream.flow.set_contracts(1, "CRUDEOILM26DECFUT")
            feed(r.stream.flow, [(7700 + i // 2, 5, 1) for i in range(80)])
            j.add_listener(seen.append)
            j.record({"event": "CMV_DECISION", "action": "ENTER", "side": "LONG", "reason": "test"})
            self.assertTrue(any(e["event"] == "FLOW_AT_SIGNAL" and e["verdict"] == "SUPPORTS" for e in seen))

    def test_orderflow_live_route_and_dashboard_elements(self):
        with mock.patch.dict(os.environ, {"APP_ENV": "test", "ADMIN_API_KEY": "k"}):
            from fastapi.testclient import TestClient
            import main
            c = TestClient(main.app)
            r = c.get("/api/orderflow/live")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertIn("enabled", body)
            self.assertIn("series_15m", body)
            self.assertIn("trade_calls", body)
            page = c.get("/").text
            self.assertIn("rb-flow-chart", page)
            self.assertIn("of-panel", page)
            self.assertIn("of-call-banner", page)
            self.assertIn("/api/orderflow/live", page)

    def test_buy_call_t1_breakeven_and_t2_hit(self):
        from core.journal import DecisionJournal
        j, seen = DecisionJournal(), []
        j.add_listener(seen.append)
        fs = of.FlowSet()
        fs.set_contracts(1, "CRUDEOILM26DECFUT")
        # 3.5 minutes of steady buyer push (+1 on 15m and closed 1m), range ~20 pts
        feed(fs, [(7700 + i // 5, 5, 1) for i in range(105)], t0=T0, step=2)
        t_call = T0 + timedelta(seconds=210)
        self.assertTrue(fs.step_calls(j, t_call))
        act = fs.tracker.snapshot()["active"]
        self.assertIsNotNone(act)
        self.assertEqual(act["side"], "BUY")
        self.assertEqual(act["status"], "ACTIVE")
        self.assertGreater(act["t1"], act["entry"])
        self.assertGreater(act["t2"], act["t1"])
        self.assertLess(act["stop"], act["entry"])
        self.assertEqual(seen[-1]["event"], "FLOW_CALL_OPENED")
        # Price hits T1 -> stop moves to breakeven
        t1_px = act["t1"] + 1
        fs.on_ticks([{"instrument_token": 1, "last_price": t1_px, "volume_traded": 2000}], t_call + timedelta(seconds=5))
        self.assertTrue(fs.step_calls(j, t_call + timedelta(seconds=5)))
        act2 = fs.tracker.snapshot()["active"]
        self.assertTrue(act2["t1_hit"])
        self.assertEqual(act2["stop"], act2["entry"])
        self.assertEqual(seen[-1]["event"], "FLOW_CALL_UPDATE")
        # Price hits T2 -> closes with T2_HIT and blended points
        t2_px = act["t2"] + 1
        fs.on_ticks([{"instrument_token": 1, "last_price": t2_px, "volume_traded": 2050}], t_call + timedelta(seconds=10))
        self.assertTrue(fs.step_calls(j, t_call + timedelta(seconds=10)))
        snap = fs.tracker.snapshot()
        self.assertIsNone(snap["active"])
        self.assertEqual(snap["stats"]["wins"], 1)
        self.assertEqual(snap["today"][0]["status"], "T2_HIT")
        self.assertAlmostEqual(snap["today"][0]["realized_pts"], round(0.5 * act["t1_pts"] + 0.5 * act["t2_pts"], 1))
        # No second call in the same 15m candle
        self.assertFalse(fs.step_calls(j, t_call + timedelta(seconds=15)))

    def test_sell_call_mirror_and_stop_loss_and_guards(self):
        from core.journal import DecisionJournal
        j, seen = DecisionJournal(), []
        j.add_listener(seen.append)
        fs = of.FlowSet()
        fs.set_contracts(1, "CRUDEOILM26DECFUT")
        # Before 09:15 IST: no call allowed
        t_early = datetime(2026, 11, 23, 9, 0, tzinfo=IST_TZ)
        feed(fs, [(7800 - i // 5, 5, -1) for i in range(105)], t0=t_early, step=2)
        self.assertFalse(fs.step_calls(j, t_early + timedelta(seconds=210)))
        self.assertIsNone(fs.tracker.snapshot()["active"])
        # During regular session: SELL call opens symmetrically
        fs2 = of.FlowSet()
        fs2.set_contracts(1, "CRUDEOILM26DECFUT")
        feed(fs2, [(7800 - i // 5, 5, -1) for i in range(105)], t0=T0, step=2)
        t_call = T0 + timedelta(seconds=210)
        self.assertTrue(fs2.step_calls(j, t_call))
        act = fs2.tracker.snapshot()["active"]
        self.assertEqual(act["side"], "SELL")
        self.assertGreater(act["stop"], act["entry"])
        self.assertLess(act["t1"], act["entry"])
        # Hits stop before T1 -> STOPPED with -risk_pts
        fs2.on_ticks([{"instrument_token": 1, "last_price": act["stop"] + 1, "volume_traded": 2000}], t_call + timedelta(seconds=5))
        self.assertTrue(fs2.step_calls(j, t_call + timedelta(seconds=5)))
        snap = fs2.tracker.snapshot()
        self.assertIsNone(snap["active"])
        self.assertEqual(snap["today"][0]["status"], "STOPPED")
        self.assertEqual(snap["today"][0]["realized_pts"], -act["risk_pts"])
        self.assertEqual(snap["stats"]["losses"], 1)


if __name__ == "__main__":
    unittest.main()
