"""Unit tests for the safe 1-lot Zerodha Kite Live Order Manager (`core.live_orders`)."""

from __future__ import annotations

from datetime import datetime
import os
from types import SimpleNamespace
import unittest
from unittest import mock

from core.freshness import IST_TZ
from core.journal import DecisionJournal
from core.kite_session import KiteSession
from core.live_orders import KiteLiveOrderManager, MAX_LIVE_LOTS


class FakeKite:
    def __init__(self, *, reject_next: bool = False) -> None:
        self.reject_next = reject_next
        self.placed: list[dict] = []
        self.cancelled: list[tuple[str, str]] = []
        self.net_positions: list[dict] = []
        self.orders_list: list[dict] = []
        self._seq = 1000

    def place_order(self, **kwargs):
        self._seq += 1
        oid = str(self._seq)
        self.placed.append({"order_id": oid, **kwargs})
        if kwargs.get("order_type") == "SL-M":
            self.orders_list.append({
                "order_id": oid, "variety": kwargs.get("variety", "regular"),
                "exchange": kwargs["exchange"], "tradingsymbol": kwargs["tradingsymbol"],
                "transaction_type": kwargs["transaction_type"], "order_type": "SL-M",
                "product": kwargs["product"], "quantity": kwargs["quantity"],
                "trigger_price": kwargs.get("trigger_price", 0), "status": "TRIGGER PENDING",
                "tag": kwargs.get("tag", ""),
            })
        elif not self.reject_next:
            self.orders_list.append({
                "order_id": oid, "variety": "regular", "exchange": kwargs["exchange"],
                "tradingsymbol": kwargs["tradingsymbol"], "transaction_type": kwargs["transaction_type"],
                "order_type": kwargs["order_type"], "product": kwargs["product"],
                "quantity": kwargs["quantity"], "status": "COMPLETE", "tag": kwargs.get("tag", ""),
            })
            sgn = 1 if kwargs["transaction_type"] == "BUY" else -1
            # Update net positions
            found = False
            for p in self.net_positions:
                if p["tradingsymbol"] == kwargs["tradingsymbol"]:
                    p["quantity"] += sgn * kwargs["quantity"]
                    found = True
            if not found:
                self.net_positions.append({
                    "exchange": "MCX", "tradingsymbol": kwargs["tradingsymbol"],
                    "product": kwargs["product"], "quantity": sgn * kwargs["quantity"],
                    "average_price": 7800.0, "last_price": 7800.0, "pnl": 0.0,
                })
        return oid

    def order_history(self, order_id: str):
        if self.reject_next:
            return [{"order_id": order_id, "status": "REJECTED", "average_price": 0.0,
                     "filled_quantity": 0, "status_message": "Insufficient margin"}]
        return [{"order_id": order_id, "status": "COMPLETE", "average_price": 7800.0,
                 "filled_quantity": 1, "status_message": ""}]

    def positions(self):
        return {"net": list(self.net_positions)}

    def orders(self):
        return list(self.orders_list)

    def cancel_order(self, variety: str, order_id: str):
        self.cancelled.append((variety, order_id))
        for o in self.orders_list:
            if o["order_id"] == order_id:
                o["status"] = "CANCELLED"
        return order_id


def _make_feed(kite: FakeKite, active: bool = True):
    sess = KiteSession()
    if active:
        sess.mark_active("tok", persist=False)
    return SimpleNamespace(
        session=sess,
        kite=kite if active else None,
        resolve_active_mcx_contract=lambda sym: {"tradingsymbol": f"{sym}26DECFUT", "instrument_token": 111},
    )


class LiveOrderManagerTests(unittest.TestCase):
    def test_paper_mode_blocks_live_orders_by_default(self) -> None:
        kite = FakeKite()
        with mock.patch.dict(os.environ, {"LIVE_TRADING_ENABLED": "false", "TRADING_MODE": "PAPER"}, clear=False):
            mgr = KiteLiveOrderManager(data_feed=_make_feed(kite), journal=DecisionJournal(), ip_fetcher=lambda: "1.2.3.4")
            self.assertFalse(mgr.live_env_enabled)
            with self.assertRaises(RuntimeError) as ctx:
                mgr.place_order(side="LONG", lots=1)
            self.assertIn("PAPER", str(ctx.exception))
            self.assertEqual(kite.placed, [])

    def test_hard_1_lot_cap_enforced(self) -> None:
        kite = FakeKite()
        with mock.patch.dict(os.environ, {"LIVE_TRADING_ENABLED": "true"}, clear=False):
            mgr = KiteLiveOrderManager(data_feed=_make_feed(kite), journal=DecisionJournal(), ip_fetcher=lambda: "1.2.3.4")
            self.assertEqual(MAX_LIVE_LOTS, 1)
            with self.assertRaises(ValueError):
                mgr.place_order(side="LONG", lots=2)
            with self.assertRaises(ValueError):
                mgr.place_order(side="LONG", lots=0)
            self.assertEqual(kite.placed, [])

    def test_static_ip_mismatch_blocks_order(self) -> None:
        kite = FakeKite()
        with mock.patch.dict(os.environ, {"LIVE_TRADING_ENABLED": "true", "KITE_STATIC_IP": "34.93.10.20"}, clear=False):
            mgr = KiteLiveOrderManager(data_feed=_make_feed(kite), journal=DecisionJournal(), ip_fetcher=lambda: "35.200.1.9")
            st = mgr.status()
            self.assertFalse(st["static_ip_verified"])
            with self.assertRaises(RuntimeError) as ctx:
                mgr.place_order(side="LONG", lots=1)
            self.assertIn("Static IP", str(ctx.exception))
            self.assertEqual(kite.placed, [])

    def test_rejected_order_raises_and_places_no_sl(self) -> None:
        kite = FakeKite(reject_next=True)
        with mock.patch.dict(os.environ, {"LIVE_TRADING_ENABLED": "true", "KITE_STATIC_IP": "34.93.10.20"}, clear=False):
            mgr = KiteLiveOrderManager(data_feed=_make_feed(kite), journal=DecisionJournal(), ip_fetcher=lambda: "34.93.10.20")
            with self.assertRaises(RuntimeError) as ctx:
                mgr.place_order(side="LONG", lots=1, stop_loss=7740.0)
            self.assertIn("REJECTED", str(ctx.exception))
            self.assertEqual(len(kite.placed), 1)  # entry tried, NO SL placed after rejection

    def test_place_order_with_sl_blocks_second_lot_and_manual_close_cancels_sl_first(self) -> None:
        kite = FakeKite()
        with mock.patch.dict(os.environ, {"LIVE_TRADING_ENABLED": "true", "KITE_STATIC_IP": "34.93.10.20", "LIVE_SYMBOL": "CRUDEOIL"}, clear=False):
            mgr = KiteLiveOrderManager(data_feed=_make_feed(kite), journal=DecisionJournal(), ip_fetcher=lambda: "34.93.10.20")
            rec = mgr.place_order(side="LONG", lots=1, stop_loss=7740.0, source="MANUAL_UI")
            self.assertEqual(rec["action"], "OPENED")
            self.assertEqual(rec["tradingsymbol"], "CRUDEOIL26DECFUT")
            self.assertEqual(rec["average_price"], 7800.0)
            self.assertIsNotNone(rec["sl_order_id"])
            self.assertEqual(len(kite.placed), 2)
            self.assertEqual(kite.placed[0]["quantity"], 1)
            self.assertEqual(kite.placed[1]["order_type"], "SL-M")
            self.assertEqual(kite.placed[1]["transaction_type"], "SELL")

            # Second entry refused because 1 lot is already open on broker!
            with self.assertRaises(RuntimeError) as ctx:
                mgr.place_order(side="LONG", lots=1, stop_loss=7740.0)
            self.assertIn("already open", str(ctx.exception))

            # Manual Close cancels SL-M FIRST and then flattens the 1-lot position at MARKET
            cls = mgr.close_position(reason="MANUAL_CLOSE")
            self.assertEqual(cls["action"], "CLOSED")
            self.assertEqual(cls["cancelled_order_ids"], [rec["sl_order_id"]])
            self.assertEqual(len(cls["closed_positions"]), 1)
            self.assertEqual(cls["closed_positions"][0]["quantity"], 1)
            self.assertEqual(kite.net_positions[0]["quantity"], 0)

    def test_eod_flatten_runs_at_2250_ist(self) -> None:
        kite = FakeKite()
        with mock.patch.dict(os.environ, {"LIVE_TRADING_ENABLED": "true", "LIVE_FLATTEN_AT": "22:50"}, clear=False):
            mgr = KiteLiveOrderManager(data_feed=_make_feed(kite), journal=DecisionJournal(), ip_fetcher=lambda: "1.2.3.4")
            mgr.place_order(side="SHORT", lots=1, stop_loss=7860.0)
            # Before 22:50 -> stays open
            self.assertIsNone(mgr.check_eod_flatten(datetime(2026, 11, 20, 22, 45, tzinfo=IST_TZ)))
            self.assertEqual(kite.net_positions[0]["quantity"], -1)
            # At 22:50 -> cancels SL & flattens
            res = mgr.check_eod_flatten(datetime(2026, 11, 20, 22, 50, tzinfo=IST_TZ))
            self.assertIsNotNone(res)
            self.assertEqual(res["action"], "CLOSED")
            self.assertEqual(kite.net_positions[0]["quantity"], 0)

    def test_crude_mini_custom_lots_limit_order_and_status_table(self) -> None:
        kite = FakeKite()
        with mock.patch.dict(os.environ, {"LIVE_TRADING_ENABLED": "true", "LIVE_SYMBOL": "CRUDEOILM", "LIVE_MAX_MINI_LOTS": "10"}, clear=False):
            mgr = KiteLiveOrderManager(data_feed=_make_feed(kite), journal=DecisionJournal(), ip_fetcher=lambda: "1.2.3.4")
            cfg = mgr.configure(symbol="CRUDEOILM", lots=4, product="NRML", auto_engine="REJ")
            self.assertEqual(cfg["symbol"], "CRUDEOILM")
            self.assertEqual(cfg["lots"], 4)
            self.assertEqual(cfg["max_lots"], 10)

            # Rejects over-cap mini lots
            with self.assertRaises(ValueError):
                mgr.place_order(side="LONG", symbol="CRUDEOILM", lots=11)
            # Rejects LIMIT without limit_price
            with self.assertRaises(ValueError):
                mgr.place_order(side="LONG", symbol="CRUDEOILM", lots=4, order_type="LIMIT")

            # Valid 4-lot Crude Mini LIMIT order with SL-M + Target
            rec = mgr.place_order(
                side="LONG", symbol="CRUDEOILM", lots=None, order_type="LIMIT",
                limit_price=7795.0, stop_loss=7740.0, target=7900.0, product="NRML",
            )
            self.assertEqual(rec["lots"], 4)
            self.assertEqual(rec["order_type"], "LIMIT")
            self.assertEqual(kite.placed[0]["quantity"], 4)
            self.assertEqual(kite.placed[0]["price"], 7795)
            self.assertIsNotNone(rec["sl_order_id"])
            self.assertIsNotNone(rec["target_order_id"])

            st = mgr.status()
            self.assertEqual(st["lots"], 4)
            self.assertEqual(st["max_lots_by_symbol"], {"CRUDEOIL": 1, "CRUDEOILM": 10})
            self.assertGreaterEqual(len(st["broker_orders"]), 2)

            # Switching back to CRUDEOIL automatically clamps lots to 1
            cfg2 = mgr.configure(symbol="CRUDEOIL")
            self.assertEqual(cfg2["symbol"], "CRUDEOIL")
            self.assertEqual(cfg2["lots"], 1)
            self.assertEqual(cfg2["max_lots"], 1)


if __name__ == "__main__":
    unittest.main()
