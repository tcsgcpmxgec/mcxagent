import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

from core.freshness import IST_TZ
from core.today import WHATS_NEW, build_today


def pos(**kw):
    d = dict(symbol="CRUDEOILM", side="LONG", lots=1, entry_price=Decimal("8400"), stop_loss=Decimal("8390"),
             initial_stop=Decimal("8390"), target_price=Decimal("8430"), current_price=Decimal("8410"),
             unrealized_pnl_inr=Decimal("100"), management_log="NEWS_AT_OPEN:|+1.00R reached; stop to breakeven",
             opened_at="2026-11-16T10:00:00+05:30")
    d.update(kw)
    return NS(**d)


def fresh_runner(now, age_s=10, **extra):
    return {"running": True, "cycle_count": 7, "poll_interval_seconds": 60.0,
            "last_cycle_at": (now - timedelta(seconds=age_s)).isoformat(), "last_error": None, "last_reports": {}, **extra}


def call(**kw):
    now = kw.get("now", datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc))
    args = dict(now=now, kite={"session_state": "ACTIVE", "token_expires_at": "x"},
                redis_backend="MEMORYSTORE", news={"status": "OK", "recent_high_impact": [], "latest": []},
                open_positions=[], closed_trades=[], baseline_capital_inr=20000.0, market_open=True,
                runner=fresh_runner(now), connection={"symbols": {"CRUDEOIL": {"tick_age_s": 4.0}, "CRUDEOILM": {"tick_age_s": 5.0}}})
    args.update(kw)
    return build_today(**args)


class TodayTests(unittest.TestCase):
    def test_live_and_idle(self):
        r = call()
        self.assertEqual(r["headline"]["level"], "go")
        self.assertEqual(r["today"]["trades"], 0)
        self.assertGreater(len(r["whats_new"]), 5)

    def test_no_kite_session_says_so(self):
        r = call(kite={"session_state": "EXPIRED"})
        self.assertEqual(r["headline"]["level"], "stop")
        self.assertIn("EXPIRED", r["headline"]["text"])

    def test_market_closed(self):
        self.assertEqual(call(market_open=False)["headline"]["level"], "idle")

    def test_eia_dead_zone_is_wait_not_stop(self):
        r = call(now=datetime(2026, 11, 18, 15, 29, tzinfo=timezone.utc))  # 20:59 IST, 1 min before print
        self.assertEqual(r["event"]["mode"], "EVENT_DEAD_ZONE")
        self.assertEqual(r["headline"]["level"], "wait")

    def test_today_totals_net_of_costs_and_limit_reason(self):
        closed = [{"closed_at": datetime(2026, 11, 16, 5, 0, tzinfo=IST_TZ).isoformat(), "symbol": "CRUDEOILM", "side": "LONG",
                   "entry_price": 8400, "exit_price": 8389, "exit_reason": "STOP_LOSS", "realized_r_multiple": -1.2,
                   "gross_pnl_inr": -110.0, "costs_inr": 62.6, "realized_pnl_inr": -172.6}]
        r = call(closed_trades=closed, now=datetime(2026, 11, 16, 5, 0, tzinfo=IST_TZ).astimezone(timezone.utc))
        self.assertEqual((r["today"]["gross_inr"], r["today"]["costs_inr"], r["today"]["net_inr"]), (-110.0, 62.6, -172.6))
        self.assertEqual(r["closed_today"][0]["net_inr"], -172.6)

    def test_engine_that_stopped_cycling_is_flagged_during_market_hours(self):
        now = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)
        r = call(runner=fresh_runner(now, age_s=900))
        self.assertEqual(r["headline"]["level"], "stop")
        self.assertTrue(r["engine"]["stalled"])
        self.assertIn("not cycling", r["headline"]["text"])
        self.assertTrue(call(runner=None)["engine"]["stalled"])  # never cycled
        self.assertFalse(call(market_open=False, runner=fresh_runner(now, age_s=900))["engine"]["stalled"])

    def test_symbol_view_explains_why_there_is_no_trade(self):
        now = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)
        reports = {
            "CRUDEOIL": {"status": "OK", "ltp": 8400.0, "timestamp": "t", "council_decision": "REJECT", "direction": "NO_TRADE",
                         "view": {"plan_rejection": "no room: nearest R1 gives 0.80R (min 1.5)", "nearest_support": 8380.0,
                                  "nearest_resistance": 8410.0, "trend_bias": "LONG", "signal": "NO_TRADE", "win_probability": 0.58}},
            "CRUDEOILM": {"status": "STALE_DATA", "status_reason": "last bar 12 min old", "ltp": 0.0, "timestamp": "t"},
        }
        syms = {s["symbol"]: s for s in call(runner=fresh_runner(now, last_reports=reports))["symbols"]}
        self.assertIn("no room", syms["CRUDEOIL"]["why"])
        self.assertIsNone(syms["CRUDEOIL"]["stop"])  # no plan shown when there is no signal
        self.assertEqual(syms["CRUDEOIL"]["win_probability"], 0.58)
        self.assertFalse(syms["CRUDEOILM"]["ok"])
        self.assertIn("STALE_DATA", syms["CRUDEOILM"]["why"])
        self.assertIsNone(syms["CRUDEOILM"]["ltp"])

    def test_state_is_exactly_one_of_four_and_gates_explain_it(self):
        self.assertEqual(call()["state"], "TRADING")
        self.assertEqual(call(open_positions=[pos()])["state"], "IN A TRADE")
        self.assertEqual(call(kite={"session_state": "EXPIRED"})["state"], "NOT OBSERVING")
        self.assertEqual(call(market_open=False)["state"], "NOT OBSERVING")
        stale = call(connection={"symbols": {"CRUDEOIL": {"tick_age_s": 400.0}}})
        self.assertEqual(stale["state"], "NOT OBSERVING")
        self.assertFalse(next(g for g in stale["gates"] if g["id"] == "data")["ok"])
        self.assertEqual(call(now=datetime(2026, 11, 18, 15, 29, tzinfo=timezone.utc))["state"], "OBSERVING ONLY")  # EIA dead zone
        self.assertTrue(all(g["ok"] for g in call()["gates"]))

    def test_limits_pause_is_observing_only_with_numbers(self):
        now = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)
        loss = [{"closed_at": (now - timedelta(minutes=60 * (i + 1))).isoformat(), "symbol": "CRUDEOILM", "side": "LONG",
                 "realized_pnl_inr": -300.0, "gross_pnl_inr": -280.0, "costs_inr": 20.0} for i in range(3)]
        r = call(closed_trades=loss, now=now, runner=fresh_runner(now))
        self.assertEqual(r["state"], "OBSERVING ONLY")
        self.assertEqual((r["limits"]["trades_today"], r["limits"]["max_trades"], r["limits"]["loss_limit_inr"]), (3, 6, 800.0))

    def test_open_trade_headline_is_not_reported_as_a_pause(self):
        r = call(open_positions=[pos()])
        self.assertEqual(r["headline"]["level"], "go")
        self.assertIn("paper trade", r["headline"]["text"])

    def test_open_position_view_shows_moved_stop(self):
        v = call(open_positions=[pos(stop_loss=Decimal("8402"))])["open_positions"][0]
        self.assertTrue(v["stop_moved"])
        self.assertEqual(v["r_now"], 1.0)
        self.assertIn("breakeven", v["last_management"])



class WhatsNewTests(unittest.TestCase):
    def test_limits_line_follows_the_live_settings(self):
        from core import risk_limits
        from core.today import whats_new
        line = next(x for x in whats_new() if x.startswith("Daily limits"))
        self.assertIn(f"-{risk_limits.MAX_DAILY_LOSS_FRACTION * 100:g}%", line)
        self.assertIn(f"max {risk_limits.MAX_TRADES_PER_DAY} trades", line)
        self.assertIn("Risk per trade", line)


if __name__ == "__main__":
    unittest.main()
