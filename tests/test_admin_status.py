import unittest
from datetime import datetime, timedelta, timezone

from core.admin_status import build_status
from core.freshness import IST_TZ

NOW = datetime(2026, 11, 16, 10, 0, tzinfo=IST_TZ)


def args(**kw):
    a = dict(
        now=NOW, trading_mode="PAPER", kite={"session_state": "ACTIVE", "token_expires_at": (NOW + timedelta(hours=20)).isoformat()},
        connection={"symbols": {"CRUDEOIL": {"tick_age_s": 5.0}, "CRUDEOILM": {"tick_age_s": 6.0}}},
        runner={"running": True, "cycle_count": 50, "poll_interval_seconds": 60, "last_cycle_at": (NOW - timedelta(seconds=20)).isoformat(), "last_error": None},
        redis_backend="MEMORYSTORE", news_status="OK",
        contracts={"CRUDEOIL": {"tradingsymbol": "CRUDEOIL26DECFUT", "days_to_expiry": 33, "next_tradingsymbol": "CRUDEOIL27JANFUT"}},
        history={"bucket": "b", "files": 4, "missing": []}, reports={"pre_today": True, "post_prev": True},
        journal_enabled=True, kill_switch=False,
        limits={"max_risk_pct": 5.0, "max_loss_pct": 4.0, "max_open": 1},
        engine={"timeframe_min": 15, "ma_fast": 20, "ma_slow": 60, "breakout_n": 8, "daily_bias": True, "daily_fast": 5,
                "daily_slow": 20, "curve_filter": True, "spread_method": "carrymom", "stop_atr": 2.0, "trail_atr": 3.0,
                "vol_sizing": True, "roll_trading_days": 5},
        costs={"brokerage": 20, "ctt": 0.0001, "margin": 0.12, "exit_slip": 1.0}, closed_trades=0,
        admin_key_configured=True, plain_env_secrets=[], market_open=True,
    )
    a.update(kw)
    return build_status(**a)


def row(r, id_):
    return next(x for x in r["rows"] if x["id"] == id_)


class AdminStatusTests(unittest.TestCase):
    def test_healthy_system_only_flags_assumptions(self):
        r = args()
        self.assertEqual(r["overall"], "WARN")
        self.assertEqual(set(r["needs_action"]), {"costs"})  
        self.assertEqual(r["counts"]["FAIL"], 0)

    def test_expired_kite_is_a_failure_with_a_connect_action(self):
        r = args(kite={"session_state": "EXPIRED"})
        self.assertEqual(r["overall"], "FAIL")
        self.assertEqual(row(r, "kite")["button"]["link"], "/api/kite/login")
        self.assertEqual(row(r, "data")["status"], "FAIL")

    def test_stalled_engine_and_stale_tick_and_redis_fallback(self):
        r = args(runner={"running": True, "cycle_count": 3, "poll_interval_seconds": 60, "last_cycle_at": (NOW - timedelta(minutes=10)).isoformat()},
                 connection={"symbols": {"CRUDEOIL": {"tick_age_s": 300.0}}}, redis_backend="IN_MEMORY_FALLBACK")
        self.assertEqual(row(r, "engine")["status"], "FAIL")
        self.assertEqual(row(r, "data")["status"], "FAIL")
        self.assertEqual(row(r, "redis")["status"], "FAIL")
        self.assertIn("reset on restart", row(r, "redis")["action"])

    def test_market_closed_is_not_a_failure(self):
        r = args(market_open=False, runner={"running": True, "cycle_count": 3, "poll_interval_seconds": 60, "last_cycle_at": None})
        self.assertEqual(row(r, "data")["status"], "INFO")
        self.assertNotEqual(row(r, "engine")["status"], "FAIL")

    def test_ok_rows_carry_no_action(self):
        r = args()
        self.assertEqual(row(r, "redis")["action"], "")
        self.assertIsNone(row(r, "redis")["button"])

    def test_missing_reports_history_and_secrets_offer_actions(self):
        r = args(reports={"pre_today": False, "post_prev": False}, history={"bucket": "b", "files": 0, "missing": ["CRUDEOILM26DECFUT"]},
                 plain_env_secrets=["BROKER_API_SECRET"], now=NOW)
        self.assertEqual(row(r, "pre")["button"]["post"], "/api/admin/pre-market-report")
        self.assertEqual(row(r, "post")["button"]["post"], "/api/admin/daily-close")
        self.assertIn("backfill", row(r, "history")["button"]["post"])
        self.assertEqual(row(r, "secrets")["status"], "WARN")

    def test_pre_market_before_due_time_is_info(self):
        early = datetime(2026, 11, 16, 7, 0, tzinfo=IST_TZ)
        self.assertEqual(row(args(now=early, reports={"pre_today": False, "post_prev": True}), "pre")["status"], "INFO")

    def test_engine_settings_and_limits_rows(self):
        self.assertIn("curve carrymom", row(args(), "settings")["detail"])
        self.assertIn("daily 5/20", row(args(), "settings")["detail"])
        self.assertIn("risk per trade 5%", row(args(), "limits")["detail"])
        self.assertFalse(any(r["id"] == "winprob" for r in args()["rows"]))


if __name__ == "__main__":
    unittest.main()
