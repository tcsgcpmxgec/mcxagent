import unittest
from datetime import datetime, timezone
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


def call(**kw):
    args = dict(now=datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc), kite={"session_state": "ACTIVE", "token_expires_at": "x"},
                redis_backend="MEMORYSTORE", news={"status": "OK", "recent_high_impact": [], "latest": []},
                open_positions=[], closed_trades=[], baseline_capital_inr=20000.0, market_open=True)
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

    def test_open_trade_headline_is_not_reported_as_a_pause(self):
        r = call(open_positions=[pos()])
        self.assertEqual(r["headline"]["level"], "go")
        self.assertIn("paper trade", r["headline"]["text"])

    def test_open_position_view_shows_moved_stop(self):
        v = call(open_positions=[pos(stop_loss=Decimal("8402"))])["open_positions"][0]
        self.assertTrue(v["stop_moved"])
        self.assertEqual(v["r_now"], 1.0)
        self.assertIn("breakeven", v["last_management"])


if __name__ == "__main__":
    unittest.main()
