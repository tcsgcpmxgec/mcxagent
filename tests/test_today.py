import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

from core.freshness import IST_TZ
from core.today import build_today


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

    def test_eia_window_is_no_longer_a_trading_rule(self):
        r = call(now=datetime(2026, 11, 18, 15, 29, tzinfo=timezone.utc))  # 20:59 IST, 1 min before the EIA print
        self.assertNotIn("event", r)
        self.assertEqual(r["state"], "TRADING")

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

    def test_symbol_view_explains_the_last_engine_decision(self):
        now = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)
        reports = {
            "CRUDEOILM": {"status": "OK", "ltp": 8400.0, "timestamp": "t", "action": "BLOCK", "m1": "M26DEC", "m2": "M27JAN",
                          "reason": "trend UP but curve LOOSE: trend and curve disagree, staying flat", "trend": "UP",
                          "curve": "LOOSE", "spread": 42.0, "live_spread": 40.0, "atr": 25.0, "spread_method": "carrymom"},
            "CRUDEOIL": {"status": "NO_LIVE_DATA", "status_reason": "stale quote", "timestamp": "t"},
        }
        syms = {s["symbol"]: s for s in call(runner=fresh_runner(now, last_reports=reports))["symbols"]}
        self.assertIn("disagree", syms["CRUDEOILM"]["why"])
        self.assertEqual((syms["CRUDEOILM"]["curve"], syms["CRUDEOILM"]["live_spread"]), ("LOOSE", 40.0))
        self.assertFalse(syms["CRUDEOIL"]["ok"])
        self.assertIn("NO_LIVE_DATA", syms["CRUDEOIL"]["why"])
        self.assertIsNone(syms["CRUDEOIL"]["ltp"])

    def test_state_is_exactly_one_of_four_and_gates_explain_it(self):
        self.assertEqual(call()["state"], "TRADING")
        self.assertEqual(call(open_positions=[pos()])["state"], "IN A TRADE")
        self.assertEqual(call(kite={"session_state": "EXPIRED"})["state"], "NOT OBSERVING")
        self.assertEqual(call(market_open=False)["state"], "NOT OBSERVING")
        stale = call(connection={"symbols": {"CRUDEOIL": {"tick_age_s": 400.0}}})
        self.assertEqual(stale["state"], "NOT OBSERVING")
        self.assertFalse(next(g for g in stale["gates"] if g["id"] == "data")["ok"])
        self.assertTrue(all(g["ok"] for g in call()["gates"]))

    def test_limits_pause_is_observing_only_with_numbers(self):
        now = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)
        loss = [{"closed_at": (now - timedelta(minutes=60 * (i + 1))).isoformat(), "symbol": "CRUDEOILM", "side": "LONG",
                 "realized_pnl_inr": -300.0, "gross_pnl_inr": -280.0, "costs_inr": 20.0} for i in range(3)]
        r = call(closed_trades=loss, now=now, runner=fresh_runner(now))
        self.assertEqual(r["state"], "OBSERVING ONLY")  # -900 is past the 4% daily loss limit
        self.assertIn("daily loss limit", r["limits"]["reason"])
        self.assertEqual((r["limits"]["trades_today"], r["limits"]["day_net_inr"], r["limits"]["loss_limit_inr"]), (3, -900.0, 800.0))

    def test_open_trade_headline_is_not_reported_as_a_pause(self):
        r = call(open_positions=[pos()])
        self.assertEqual(r["headline"]["level"], "go")
        self.assertIn("paper trade", r["headline"]["text"])

    def test_open_position_view_shows_moved_stop(self):
        v = call(open_positions=[pos(stop_loss=Decimal("8402"))])["open_positions"][0]
        self.assertTrue(v["stop_moved"])
        self.assertEqual(v["r_now"], 1.0)
        self.assertIn("breakeven", v["last_management"])

    def test_open_position_view_shows_staged_targets_from_atr(self):
        from dataclasses import replace
        from core.today import staged_targets
        from cmv.config import CmvConfig
        p = pos()
        p.side, p.entry_price, p.atr_at_entry, p.strategy_tag = "SHORT", Decimal("7881"), Decimal("32.14"), "cmv|carrymom|SHORT"
        self.assertEqual(staged_targets(p, replace(CmvConfig(), targets_atr="1/2/3")), [7848.86, 7816.72, 7784.58])
        self.assertEqual(staged_targets(p, CmvConfig()), [])     # targets off



class WhatsNewTests(unittest.TestCase):
    def test_description_follows_the_live_settings(self):
        from core import risk_limits
        from core.today import whats_new
        text = " ".join(whats_new())
        self.assertIn(f"-{risk_limits.MAX_DAILY_LOSS_FRACTION * 100:g}%", text)
        self.assertIn(f"{risk_limits.MAX_RISK_FRACTION * 100:g}%", text)
        self.assertIn("Curve + Momentum + Volatility", text)
        self.assertNotIn("council", text.replace("No AI council", ""))


if __name__ == "__main__":
    unittest.main()
