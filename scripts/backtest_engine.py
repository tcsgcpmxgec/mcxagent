"""Institutional Historical Backtesting Engine for MCX Crude Oil (CRUDEOIL & CRUDEOILM).

Capabilities:
1. Loads 5-minute OHLCV historical datasets (.csv / .json) from `data/historical/`.
2. Evaluates rolling candle matrices via `AdvancedMarketAnalyzer` (CPR compression,
   ATR, Volume Profile POC, Behavioral Rejection Wicks, and E >= 0.35R filter).
3. Invokes `AICouncilOrchestrator` to generate multi-agent Risk Judge verdicts under
   simulated market conditions.
4. Tracks a virtual ₹20,000 capital ledger via `MemorystoreRedisClient`, recording
   every trade, mark-to-market equity curve, peak-to-trough drawdown, and realized P&L
   to output a comprehensive institutional performance summary report.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
from pathlib import Path
import sys
import time
from typing import Any, Final

# Ensure repository root is on sys.path when invoked as `python3 scripts/backtest_engine.py`
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.contracts import get_contract_specs, normalize_base_symbol
from engine.advanced_analyzer import AdvancedMarketAnalyzer
from engine.ai_council import AICouncilOrchestrator
from services.redis_client import INITIAL_PAPER_CAPITAL_INR, ClosedPaperTrade, MemorystoreRedisClient

DEFAULT_HISTORICAL_DIR: Final[Path] = ROOT_DIR / "data" / "historical"
DEFAULT_LOOKBACK_WINDOW: Final[int] = 5


@dataclass(frozen=True, slots=True)
class BacktestPerformanceReport:
    """Comprehensive institutional backtest performance summary."""

    symbol: str
    dataset_path: str
    total_candles: int
    evaluated_windows: int
    quant_passed_count: int
    council_approved_count: int
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    profit_factor: float
    average_realized_r: float
    initial_capital_inr: float
    ending_capital_inr: float
    net_realized_pnl_inr: float
    return_pct: float
    peak_equity_inr: float
    max_drawdown_inr: float
    max_drawdown_pct: float
    execution_time_ms: float
    closed_trades: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class HistoricalBacktestEngine:
    """Executes historical 5-minute OHLCV simulations across the Quant Engine and AI Council."""

    def __init__(
        self,
        *,
        data_dir: str | Path = DEFAULT_HISTORICAL_DIR,
        initial_capital_inr: Decimal = INITIAL_PAPER_CAPITAL_INR,
        lookback_window: int = DEFAULT_LOOKBACK_WINDOW,
        lots_per_trade: int = 1,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.initial_capital_inr = Decimal(str(initial_capital_inr)).quantize(Decimal("0.01"))
        self.lookback_window = max(lookback_window, 3)
        self.lots_per_trade = max(lots_per_trade, 1)

    def ensure_sample_historical_data(self) -> Path:
        """Create default sample 5-minute OHLCV CSV data if `data/historical/` is empty."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        existing = list(self.data_dir.glob("*.csv")) + list(self.data_dir.glob("*.json"))
        if existing:
            return existing[0]

        sample_file = self.data_dir / "CRUDEOIL_5m_sample.csv"
        sample_rows = [
            ("2026-03-30T09:00:00", 6118.0, 6124.0, 6114.0, 6120.0, 8400),
            ("2026-03-30T09:05:00", 6120.0, 6125.0, 6116.0, 6122.0, 9100),
            ("2026-03-30T09:10:00", 6122.0, 6126.0, 6118.0, 6123.0, 8800),
            ("2026-03-30T09:15:00", 6123.0, 6127.0, 6119.0, 6124.0, 9500),
            ("2026-03-30T09:20:00", 6124.0, 6128.0, 6120.0, 6125.0, 10200),
            ("2026-03-30T09:25:00", 6125.0, 6148.0, 6123.0, 6145.0, 26400),
            ("2026-03-30T09:30:00", 6145.0, 6162.0, 6141.0, 6158.0, 22100),
            ("2026-03-30T09:35:00", 6158.0, 6176.0, 6154.0, 6172.0, 24800),
            ("2026-03-30T09:40:00", 6172.0, 6185.0, 6168.0, 6180.0, 19500),
            ("2026-03-30T09:45:00", 6180.0, 6183.0, 6174.0, 6178.0, 11200),
            ("2026-03-30T09:50:00", 6178.0, 6182.0, 6173.0, 6177.0, 10500),
            ("2026-03-30T09:55:00", 6177.0, 6181.0, 6172.0, 6176.0, 9800),
            ("2026-03-30T10:00:00", 6176.0, 6180.0, 6171.0, 6175.0, 10100),
            ("2026-03-30T10:05:00", 6175.0, 6198.0, 6173.0, 6195.0, 29300),
            ("2026-03-30T10:10:00", 6195.0, 6212.0, 6191.0, 6208.0, 24100),
            ("2026-03-30T10:15:00", 6208.0, 6228.0, 6204.0, 6225.0, 27600),
            ("2026-03-30T10:20:00", 6225.0, 6236.0, 6218.0, 6232.0, 21400),
        ]
        with sample_file.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
            writer.writerows(sample_rows)
        return sample_file

    @staticmethod
    def load_historical_candles(file_path: str | Path) -> list[dict[str, Any]]:
        """Load 5-minute OHLCV candles from a CSV or JSON file."""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Historical data file not found: {path}")

        if path.suffix.lower() == ".json":
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError(f"Expected a JSON array of candles in {path}")
            return [
                {
                    "timestamp": str(item.get("timestamp", "")),
                    "open": float(item["open"]),
                    "high": float(item["high"]),
                    "low": float(item["low"]),
                    "close": float(item["close"]),
                    "volume": float(item["volume"]),
                }
                for item in raw
            ]

        candles: list[dict[str, Any]] = []
        with path.open("r", newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                lowered = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
                candles.append(
                    {
                        "timestamp": str(lowered.get("timestamp", "")),
                        "open": float(lowered["open"]),
                        "high": float(lowered["high"]),
                        "low": float(lowered["low"]),
                        "close": float(lowered["close"]),
                        "volume": float(lowered["volume"]),
                    }
                )
        if not candles:
            raise ValueError(f"No valid 5-minute OHLCV rows found in {path}")
        return candles

    async def run_backtest(
        self,
        *,
        symbol: str = "CRUDEOIL",
        dataset_path: str | Path | None = None,
    ) -> BacktestPerformanceReport:
        """Run a full historical backtest for `symbol` on the virtual ₹20,000 ledger."""
        t0 = time.perf_counter()
        base_symbol = normalize_base_symbol(symbol)
        contract_spec = get_contract_specs(base_symbol)

        resolved_path = Path(dataset_path) if dataset_path else self.ensure_sample_historical_data()
        candles = self.load_historical_candles(resolved_path)

        redis_client = MemorystoreRedisClient(initial_capital_inr=self.initial_capital_inr)
        await redis_client.initialize_paper_ledger(
            initial_capital=self.initial_capital_inr,
            force_reset=True,
        )

        analyzer = AdvancedMarketAnalyzer(symbol=base_symbol)
        council = AICouncilOrchestrator()

        peak_equity = float(self.initial_capital_inr)
        max_drawdown_inr = 0.0
        max_drawdown_pct = 0.0

        evaluated_windows = 0
        quant_passed_count = 0
        council_approved_count = 0
        closed_trades: list[ClosedPaperTrade] = []

        def _update_drawdown(current_equity: float) -> None:
            nonlocal peak_equity, max_drawdown_inr, max_drawdown_pct
            if current_equity > peak_equity:
                peak_equity = current_equity
            dd_inr = peak_equity - current_equity
            dd_pct = (dd_inr / peak_equity) * 100.0 if peak_equity > 0 else 0.0
            if dd_inr > max_drawdown_inr:
                max_drawdown_inr = dd_inr
            if dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct

        for idx in range(len(candles)):
            bar = candles[idx]
            bar_high = float(bar["high"])
            bar_low = float(bar["low"])
            bar_close = float(bar["close"])

            # 1. Manage any active position against current 5-minute candle high/low/close
            open_positions = redis_client.list_open_positions(symbol=base_symbol)
            if open_positions:
                pos = open_positions[0]
                stop_px = float(pos.stop_loss)
                target_px = float(pos.target_price)

                exit_triggered = False
                exit_price = bar_close
                exit_reason = ""

                if pos.side == "LONG":
                    if bar_low <= stop_px:
                        exit_triggered = True
                        exit_price = stop_px
                        exit_reason = "STOP_LOSS_HIT"
                    elif bar_high >= target_px:
                        exit_triggered = True
                        exit_price = target_px
                        exit_reason = "TARGET_HIT"
                else:
                    if bar_high >= stop_px:
                        exit_triggered = True
                        exit_price = stop_px
                        exit_reason = "STOP_LOSS_HIT"
                    elif bar_low <= target_px:
                        exit_triggered = True
                        exit_price = target_px
                        exit_reason = "TARGET_HIT"

                if exit_triggered:
                    closed = await redis_client.close_paper_position(
                        pos.trade_id,
                        exit_price=exit_price,
                        exit_reason=exit_reason,
                    )
                    closed_trades.append(closed)
                    summary = redis_client.get_portfolio_summary()
                    _update_drawdown(float(summary["effective_equity_inr"]))
                    continue

                # Update mark-to-market at candle close and track intrabar drawdown
                redis_client.buffer_tick(base_symbol, ltp=bar_close, volume=float(bar["volume"]))
                summary = redis_client.get_portfolio_summary()
                _update_drawdown(float(summary["effective_equity_inr"]))
                continue

            # 2. When flat, evaluate rolling 5-minute candle window once enough history is available
            if idx + 1 < self.lookback_window:
                continue

            window = candles[idx + 1 - self.lookback_window : idx + 1]
            evaluated_windows += 1

            signal_metrics = await analyzer.evaluate_candles(
                symbol=base_symbol,
                candles=window,
            )
            if not signal_metrics.get("is_valid_setup", False):
                continue

            quant_passed_count += 1

            # 3. Invoke Multi-Agent AI Council & Gemini 2.5 Flash Risk Judge
            verdict = await council.evaluate_trade_setup(
                symbol=base_symbol,
                metrics=signal_metrics,
                market_context={
                    "backtest_timestamp": bar.get("timestamp", ""),
                    "simulated_regime": signal_metrics["structure"]["regime"],
                },
            )
            if not verdict.get("approved", False):
                continue

            council_approved_count += 1

            # 4. Execute virtual position on the ₹20,000 paper ledger if capital allows
            try:
                await redis_client.open_paper_position(
                    symbol=base_symbol,
                    side=verdict["direction"],
                    lots=self.lots_per_trade,
                    entry_price=signal_metrics["entry_price"],
                    stop_loss=signal_metrics["stop_loss"],
                    target_price=signal_metrics["target_price"],
                    multiplier=contract_spec["pnl_multiplier"],
                    expectancy_r=signal_metrics["expectancy_r"],
                    strategy_tag="historical_backtest",
                )
            except ValueError:
                # Skip if position risk exceeds remaining available equity
                continue

        # 5. Settle any remaining open position at the final bar's close
        for open_pos in redis_client.list_open_positions(symbol=base_symbol):
            final_close = float(candles[-1]["close"])
            closed = await redis_client.close_paper_position(
                open_pos.trade_id,
                exit_price=final_close,
                exit_reason="END_OF_BACKTEST_SETTLEMENT",
            )
            closed_trades.append(closed)

        final_summary = redis_client.get_portfolio_summary()
        ending_capital = float(final_summary["realized_capital_inr"])
        _update_drawdown(ending_capital)

        total_trades = len(closed_trades)
        wins = [t for t in closed_trades if t.realized_pnl_inr > 0]
        losses = [t for t in closed_trades if t.realized_pnl_inr <= 0]

        gross_profit = float(sum((t.realized_pnl_inr for t in wins), Decimal("0.00")))
        gross_loss = abs(float(sum((t.realized_pnl_inr for t in losses), Decimal("0.00"))))

        if gross_loss > 0:
            profit_factor = round(gross_profit / gross_loss, 2)
        elif gross_profit > 0:
            profit_factor = 99.99
        else:
            profit_factor = 0.0

        win_rate_pct = round((len(wins) / total_trades) * 100.0, 2) if total_trades > 0 else 0.0
        avg_r = (
            round(sum(t.realized_r_multiple for t in closed_trades) / total_trades, 4)
            if total_trades > 0
            else 0.0
        )
        net_pnl = round(ending_capital - float(self.initial_capital_inr), 2)
        return_pct = round((net_pnl / float(self.initial_capital_inr)) * 100.0, 2)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        return BacktestPerformanceReport(
            symbol=base_symbol,
            dataset_path=str(resolved_path),
            total_candles=len(candles),
            evaluated_windows=evaluated_windows,
            quant_passed_count=quant_passed_count,
            council_approved_count=council_approved_count,
            total_trades=total_trades,
            winning_trades=len(wins),
            losing_trades=len(losses),
            win_rate_pct=win_rate_pct,
            profit_factor=profit_factor,
            average_realized_r=avg_r,
            initial_capital_inr=float(self.initial_capital_inr),
            ending_capital_inr=ending_capital,
            net_realized_pnl_inr=net_pnl,
            return_pct=return_pct,
            peak_equity_inr=round(peak_equity, 2),
            max_drawdown_inr=round(max_drawdown_inr, 2),
            max_drawdown_pct=round(max_drawdown_pct, 2),
            execution_time_ms=elapsed_ms,
            closed_trades=[t.to_dict() for t in closed_trades],
        )


def format_institutional_backtest_report(report: BacktestPerformanceReport) -> str:
    """Format a human-readable institutional performance summary report."""
    lines = [
        "=" * 78,
        f"🏛️  MCX INSTITUTIONAL BACKTEST PERFORMANCE REPORT ({report.symbol})",
        "=" * 78,
        f"Dataset Path          : {report.dataset_path}",
        f"Total 5m Candles      : {report.total_candles} (Evaluated Windows: {report.evaluated_windows})",
        f"Quant Gate (E>=0.35R) : {report.quant_passed_count} passed",
        f"AI Council Verdicts   : {report.council_approved_count} approved",
        "-" * 78,
        f"Initial Capital       : ₹{report.initial_capital_inr:,.2f}",
        f"Ending Capital        : ₹{report.ending_capital_inr:,.2f}",
        f"Net Realized P&L      : ₹{report.net_realized_pnl_inr:+,.2f} ({report.return_pct:+.2f}%)",
        f"Peak Equity           : ₹{report.peak_equity_inr:,.2f}",
        f"Max Drawdown          : ₹{report.max_drawdown_inr:,.2f} ({report.max_drawdown_pct:.2f}%)",
        "-" * 78,
        f"Total Closed Trades   : {report.total_trades} (Wins: {report.winning_trades} | Losses: {report.losing_trades})",
        f"Win Rate              : {report.win_rate_pct:.2f}%",
        f"Profit Factor         : {report.profit_factor:.2f}",
        f"Avg Realized R-Mult   : {report.average_realized_r:+.2f}R",
        f"Execution Time        : {report.execution_time_ms:.2f} ms",
        "-" * 78,
        "📜 CLOSED TRADE LEDGER:",
    ]

    if not report.closed_trades:
        lines.append("  No trades executed during simulation window.")
    else:
        for idx, t in enumerate(report.closed_trades, start=1):
            lines.append(
                f"  {idx:02d}. [{t['trade_id']}] {t['symbol']} {t['side']} ({t['lots']} lot) | "
                f"Entry: ₹{t['entry_price']:.2f} -> Exit: ₹{t['exit_price']:.2f} ({t['exit_reason']}) | "
                f"PnL: ₹{t['realized_pnl_inr']:+,.2f} ({t['realized_r_multiple']:+.2f}R) | "
                f"Balance: ₹{t['capital_after_inr']:,.2f}"
            )
    lines.append("=" * 78)
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run MCX Crude Oil (CRUDEOIL / CRUDEOILM) 5-minute historical backtest."
    )
    parser.add_argument("--symbol", default="CRUDEOIL", help="Contract symbol: CRUDEOIL or CRUDEOILM")
    parser.add_argument("--file", default=None, help="Optional path to historical CSV/JSON file")
    parser.add_argument("--window", type=int, default=DEFAULT_LOOKBACK_WINDOW, help="Rolling candle window size")
    args = parser.parse_args()

    engine = HistoricalBacktestEngine(lookback_window=args.window)
    report = await engine.run_backtest(symbol=args.symbol, dataset_path=args.file)
    print(format_institutional_backtest_report(report))


if __name__ == "__main__":
    asyncio.run(main())
