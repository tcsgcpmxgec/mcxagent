"""Complete asynchronous end-to-end dry-run simulation harness for the MCX Crude Oil trading agent.

Validates:
1. Google Cloud Memorystore (Redis) paper ledger initialization at the ₹20,000 capital baseline.
2. 5-minute OHLCV candle matrix ingestion for CRUDEOIL (CPR compression, ATR, POC, Rejection Wicks).
3. Quantitative structure & expectancy gate (E >= 0.35R) via AdvancedMarketAnalyzer.
4. Multi-Agent LangGraph AI Council deliberation & Gemini 2.5 Flash Risk Judge JSON verification.
5. Interactive Telegram alert formatting & manual inline button sign-off ([ ✅ APPROVE 1 LOT ]).
6. Paper position execution in Redis, live mark-to-market (MTM) P&L tracking, and position closure.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
import sys
import time

# Ensure repository root is on sys.path when invoked as `python3 scripts/dry_run_simulator.py`
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.contracts import get_contract_specs
from engine.advanced_analyzer import AdvancedMarketAnalyzer
from engine.ai_council import AICouncilOrchestrator
from services.redis_client import MemorystoreRedisClient
from services.telegram_bot import TelegramSignalBot


async def run_simulation_dry_run() -> dict[str, object]:
    print("🚀 INITIALIZING MCX CRUDE DUMMY BOT DRY-RUN HARNESS...")

    # 1. Initialize Redis / Paper Ledger with ₹20,000 capital baseline
    redis_client = MemorystoreRedisClient()
    ledger_init = await redis_client.initialize_paper_ledger(
        initial_capital=Decimal("20000.00"),
        force_reset=True,
    )
    print(
        f"✅ Paper Ledger initialized at ₹{ledger_init['baseline_capital_inr']:,.2f} capital baseline."
    )

    # 2. Generate Mock 5-Minute OHLCV Candle Matrix for CRUDEOIL
    # Simulating a classic CPR compression followed by volume expansion and bullish rejection wick
    mock_candles = [
        {"timestamp": "2026-03-30T10:00:00", "open": 6120.0, "high": 6140.0, "low": 6115.0, "close": 6135.0, "volume": 12500},
        {"timestamp": "2026-03-30T10:05:00", "open": 6135.0, "high": 6150.0, "low": 6130.0, "close": 6145.0, "volume": 14200},
        {"timestamp": "2026-03-30T10:10:00", "open": 6145.0, "high": 6180.0, "low": 6142.0, "close": 6175.0, "volume": 28900},  # Breakout candle
    ]

    print(f"📊 Ingesting {len(mock_candles)} mock 5-minute candles for CRUDEOIL...")

    # 3. Test Quantitative Engine & Expectancy Validation (E >= 0.35R)
    start_time = time.perf_counter()
    analyzer = AdvancedMarketAnalyzer(symbol="CRUDEOIL")
    signal_metrics = await analyzer.evaluate_candles(symbol="CRUDEOIL", candles=mock_candles)
    quant_latency = (time.perf_counter() - start_time) * 1000.0

    print(f"⏱️ Quantitative Engine evaluated in {quant_latency:.2f}ms")
    print(
        f"📈 Signal Evaluation Result: signal={signal_metrics['signal']}, "
        f"expectancy={signal_metrics['expectancy_r']}R, "
        f"entry=₹{signal_metrics['entry_price']}, stop=₹{signal_metrics['stop_loss']}, "
        f"target=₹{signal_metrics['target_price']}"
    )

    if signal_metrics.get("is_valid_setup", False):
        print("✅ Setup passed quantitative filters (E >= 0.35R). Triggering Multi-Agent AI Council...")

        # 4. Test Multi-Agent AI Council & Gemini 2.5 Flash Risk Judge
        council_start = time.perf_counter()
        council = AICouncilOrchestrator()
        council_verdict = await council.evaluate_trade_setup(
            symbol="CRUDEOIL",
            metrics=signal_metrics,
            market_context={
                "news_sentiment": "Bullish EIA inventory draw expected",
                "macro_parity": "WTI crude holding above support",
            },
        )
        council_latency = (time.perf_counter() - council_start) * 1000.0

        print(f"⏱️ Multi-Agent AI Council deliberated in {council_latency:.2f}ms")
        print(f"🤖 AI Council Verdict: {council_verdict.to_json()}")

        # 5. Simulate Telegram Human-in-the-Loop Approval & Redis Ledger Execution
        if council_verdict.get("approved", False):
            telegram_bot = TelegramSignalBot(
                redis_client=redis_client,
                default_chat_id="mcx_ops_desk",
            )
            staged_alert = await telegram_bot.stage_and_send_signal_alert(
                symbol="CRUDEOIL",
                direction=council_verdict["direction"],
                entry_price=signal_metrics["entry_price"],
                stop_loss=signal_metrics["stop_loss"],
                target_price=signal_metrics["target_price"],
                expectancy_r=signal_metrics["expectancy_r"],
                confidence_score=council_verdict["confidence_score"],
                rationale=council_verdict["rationale"],
            )
            signal_id = staged_alert["signal_id"]
            print(f"📨 Staged Telegram Signal Alert (ID: {signal_id}) with inline buttons:")
            print(f"   Buttons: {staged_alert['reply_markup']['inline_keyboard'][0]}")

            print("🔔 Simulating Telegram Webhook: [ ✅ APPROVE 1 LOT ] clicked...")
            webhook_result = await telegram_bot.handle_webhook_update(
                {
                    "callback_query": {
                        "id": "cb_dry_run_01",
                        "data": f"approve_1lot:{signal_id}",
                        "message": {"message_id": 101, "chat": {"id": "mcx_ops_desk"}},
                    }
                }
            )
            position_id = webhook_result["position"]["trade_id"]
            contract_spec = get_contract_specs("CRUDEOIL")
            entry_price = float(signal_metrics["entry_price"])
            print(
                f"📦 Position opened successfully in Redis Ledger. ID: {position_id} "
                f"(Multiplier: ₹{contract_spec['pnl_multiplier']}/pt)"
            )

            # 6. Simulate live tick movement to test mark-to-market (MTM) P&L
            mtm_price = entry_price + 25.0  # +25 points unrealized move
            redis_client.buffer_tick("CRUDEOIL", ltp=mtm_price, volume=450)
            mtm_summary = redis_client.get_portfolio_summary()
            print(
                f"📡 Live MTM Tick @ ₹{mtm_price:.2f} -> Unrealized P&L: ₹{mtm_summary['unrealized_pnl_inr']:,.2f} | "
                f"Effective Equity: ₹{mtm_summary['effective_equity_inr']:,.2f}"
            )

            # 7. Simulate target exit to close position and realize P&L
            simulated_exit_price = entry_price + 45.0  # +45 points profit
            closed_trade = await redis_client.close_paper_position(
                position_id,
                exit_price=simulated_exit_price,
                exit_reason="TARGET_HIT",
            )
            final_summary = redis_client.get_portfolio_summary()
            print(
                f"💰 Position closed @ ₹{simulated_exit_price:.2f}. "
                f"Realized P&L: ₹{closed_trade} | Updated Capital: ₹{final_summary['realized_capital_inr']:,.2f}"
            )
            print("🏁 Dry-run simulation completed successfully!")
            return {
                "status": "SUCCESS",
                "position_id": position_id,
                "realized_pnl_inr": float(closed_trade.realized_pnl_inr),
                "final_capital_inr": final_summary["realized_capital_inr"],
            }
        else:
            print("❌ AI Council / Risk Judge rejected the trade setup. Zero risk taken.")
    else:
        print("❌ Quantitative filters did not meet the E >= 0.35R expectancy threshold. No trade generated.")

    print("🏁 Dry-run simulation completed successfully!")
    return {"status": "NO_TRADE"}


if __name__ == "__main__":
    asyncio.run(run_simulation_dry_run())
