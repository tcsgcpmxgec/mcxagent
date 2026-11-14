"""Advanced 5-minute OHLCV market structure analyzer and institutional expectancy gate.

Ingests 5-minute OHLCV candle matrices, evaluates market structure using CPR compression,
ATR, Volume Profile POC, and Behavioral Rejection Wicks, and strictly enforces the
institutional risk-reward expectancy rule:
    E = (P_win * R_reward) - ((1 - P_win) * 1.0) >= 0.35R
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any, Final, Literal, Sequence

from core.contracts import get_contract_spec, normalize_base_symbol
from engine.indicators import (
    CPRMetrics,
    RejectionWickMetrics,
    VolumeProfileMetrics,
    _compute_atr_list,
    _extract_ohlcv_rows,
    compute_behavioral_rejection_wicks,
    compute_cpr_compression,
    compute_volume_profile_poc,
    validate_ohlcv_dataframe,
)

MIN_EXPECTANCY_R: Final[float] = 0.35

TrendBias = Literal["BULLISH", "BEARISH", "NEUTRAL"]
MarketRegime = Literal["BREAKOUT_EXPANSION", "TRENDING", "MEAN_REVERSION", "ROTATIONAL_CHOP"]
TradeSignal = Literal["LONG", "SHORT", "NO_TRADE"]


@dataclass(frozen=True, slots=True)
class ExpectancyResult:
    """Institutional risk-reward expectancy evaluation in R-multiples."""

    win_probability: float
    loss_probability: float
    risk_points: float
    reward_points: float
    reward_to_risk_ratio: float
    expectancy_r: float
    min_required_r: float
    passes_rule: bool


@dataclass(frozen=True, slots=True)
class MarketStructureState:
    """Evaluated 5-minute market structure state."""

    last_close: float
    atr: float
    swing_high: float
    swing_low: float
    higher_highs_higher_lows: bool
    lower_highs_lower_lows: bool
    price_vs_cpr: Literal["ABOVE_CPR", "BELOW_CPR", "INSIDE_CPR"]
    price_vs_poc: Literal["ABOVE_POC", "BELOW_POC", "AT_POC"]
    trend_bias: TrendBias
    regime: MarketRegime
    cpr: CPRMetrics
    volume_profile: VolumeProfileMetrics
    rejection_wick: RejectionWickMetrics


@dataclass(frozen=True, slots=True)
class TradeSetupEvaluation:
    """Complete trade setup decision gated by the E >= 0.35R institutional rule."""

    symbol: str
    signal: TradeSignal
    approved: bool
    entry_price: float
    stop_loss: float
    target_price: float
    risk_inr_per_lot: Decimal
    reward_inr_per_lot: Decimal
    expectancy: ExpectancyResult
    structure: MarketStructureState
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "signal": self.signal,
            "is_valid_setup": self.approved,
            "approved": self.approved,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "target_price": self.target_price,
            "risk_inr_per_lot": float(self.risk_inr_per_lot),
            "reward_inr_per_lot": float(self.reward_inr_per_lot),
            "expectancy_r": self.expectancy.expectancy_r,
            "reward_to_risk_ratio": self.expectancy.reward_to_risk_ratio,
            "win_probability": self.expectancy.win_probability,
            "expectancy": asdict(self.expectancy),
            "structure": asdict(self.structure),
            "rationale": self.rationale,
        }


def calculate_expectancy_r(
    *,
    entry_price: float,
    stop_loss: float,
    target_price: float,
    win_probability: float,
    min_expectancy_r: float = MIN_EXPECTANCY_R,
) -> ExpectancyResult:
    """Compute mathematical expectancy in R-multiples and enforce E >= 0.35R.

    Formula:
        R_reward = |target_price - entry_price| / |entry_price - stop_loss|
        E = (P_win * R_reward) - ((1 - P_win) * 1.0)
    """
    if not (0.0 <= win_probability <= 1.0):
        raise ValueError(
            f"win_probability must be between 0.0 and 1.0, got {win_probability}."
        )

    risk_points = abs(float(entry_price) - float(stop_loss))
    reward_points = abs(float(target_price) - float(entry_price))

    if risk_points <= 0.0:
        raise ValueError("Stop loss cannot equal entry price (zero risk distance).")

    rr_ratio = reward_points / risk_points
    loss_probability = 1.0 - win_probability
    expectancy_r = (win_probability * rr_ratio) - (loss_probability * 1.0)
    passes_rule = bool(expectancy_r >= (min_expectancy_r - 1e-9))

    return ExpectancyResult(
        win_probability=round(win_probability, 4),
        loss_probability=round(loss_probability, 4),
        risk_points=round(risk_points, 4),
        reward_points=round(reward_points, 4),
        reward_to_risk_ratio=round(rr_ratio, 4),
        expectancy_r=round(expectancy_r, 4),
        min_required_r=round(min_expectancy_r, 4),
        passes_rule=passes_rule,
    )


class AdvancedMarketAnalyzer:
    """Ingests 5-minute OHLCV candle matrices, evaluates structure, and gates setups on E >= 0.35R."""

    def __init__(
        self,
        *,
        symbol: str = "CRUDEOIL",
        atr_length: int = 14,
        swing_lookback: int = 12,
        num_profile_bins: int = 24,
        min_expectancy_r: float = MIN_EXPECTANCY_R,
    ) -> None:
        if min_expectancy_r < MIN_EXPECTANCY_R:
            raise ValueError(
                f"Institutional expectancy floor cannot be lower than {MIN_EXPECTANCY_R}R."
            )
        self.symbol = normalize_base_symbol(symbol)
        self.contract_spec = get_contract_spec(self.symbol)
        self.atr_length = atr_length
        self.swing_lookback = swing_lookback
        self.num_profile_bins = num_profile_bins
        self.min_expectancy_r = min_expectancy_r

    @staticmethod
    def ingest_candle_matrix(candles: Any) -> Any:
        """Validate a 5-minute OHLCV DataFrame, list of dicts, or 2D numeric matrix."""
        return validate_ohlcv_dataframe(candles)

    def evaluate_market_structure(
        self,
        candles: Any,
    ) -> MarketStructureState:
        """Evaluate 5-minute swing structure, CPR position/compression, POC alignment, and wick behavior."""
        rows = _extract_ohlcv_rows(candles)
        if len(rows) < 3:
            raise ValueError(
                f"At least 3 five-minute OHLCV candles are required for structure analysis, got {len(rows)}."
            )

        atr_list = _compute_atr_list(rows, length=self.atr_length)
        _, wick_metrics = compute_behavioral_rejection_wicks(
            rows, atr_length=self.atr_length
        )
        cpr_metrics = compute_cpr_compression(rows, atr_length=self.atr_length)
        vp_metrics = compute_volume_profile_poc(rows, num_bins=self.num_profile_bins)

        last_close = float(rows[-1]["close"])
        latest_atr = max(float(atr_list[-1]), 1e-4)

        window = rows[-max(self.swing_lookback, 3) :]
        half = max(len(window) // 2, 1)
        first_half = window[:half]
        second_half = window[half:]

        swing_high = max(r["high"] for r in window)
        swing_low = min(r["low"] for r in window)

        first_mean_close = sum(r["close"] for r in first_half) / len(first_half)
        hh_hl = bool(
            max(r["high"] for r in second_half) >= max(r["high"] for r in first_half)
            and min(r["low"] for r in second_half) >= min(r["low"] for r in first_half)
            and last_close > first_mean_close
        )
        lh_ll = bool(
            max(r["high"] for r in second_half) <= max(r["high"] for r in first_half)
            and min(r["low"] for r in second_half) <= min(r["low"] for r in first_half)
            and last_close < first_mean_close
        )

        if last_close > cpr_metrics.cpr_top:
            price_vs_cpr: Literal["ABOVE_CPR", "BELOW_CPR", "INSIDE_CPR"] = "ABOVE_CPR"
        elif last_close < cpr_metrics.cpr_bottom:
            price_vs_cpr = "BELOW_CPR"
        else:
            price_vs_cpr = "INSIDE_CPR"

        poc_tol = latest_atr * 0.15
        if last_close > vp_metrics.poc_price + poc_tol:
            price_vs_poc: Literal["ABOVE_POC", "BELOW_POC", "AT_POC"] = "ABOVE_POC"
        elif last_close < vp_metrics.poc_price - poc_tol:
            price_vs_poc = "BELOW_POC"
        else:
            price_vs_poc = "AT_POC"

        bull_score = 0
        bear_score = 0

        if hh_hl:
            bull_score += 2
        if lh_ll:
            bear_score += 2

        if price_vs_cpr == "ABOVE_CPR":
            bull_score += 2
        elif price_vs_cpr == "BELOW_CPR":
            bear_score += 2

        if price_vs_poc == "ABOVE_POC":
            bull_score += 1
        elif price_vs_poc == "BELOW_POC":
            bear_score += 1

        if wick_metrics.bullish_rejection:
            bull_score += 2
        elif wick_metrics.bearish_rejection:
            bear_score += 2

        if bull_score >= bear_score + 2:
            trend_bias: TrendBias = "BULLISH"
        elif bear_score >= bull_score + 2:
            trend_bias = "BEARISH"
        else:
            trend_bias = "NEUTRAL"

        if cpr_metrics.is_compressed and price_vs_cpr != "INSIDE_CPR":
            regime: MarketRegime = "BREAKOUT_EXPANSION"
        elif trend_bias != "NEUTRAL" and price_vs_cpr != "INSIDE_CPR":
            regime = "TRENDING"
        elif wick_metrics.bullish_rejection or wick_metrics.bearish_rejection:
            regime = "MEAN_REVERSION"
        else:
            regime = "ROTATIONAL_CHOP"

        return MarketStructureState(
            last_close=round(last_close, 4),
            atr=round(latest_atr, 4),
            swing_high=round(swing_high, 4),
            swing_low=round(swing_low, 4),
            higher_highs_higher_lows=hh_hl,
            lower_highs_lower_lows=lh_ll,
            price_vs_cpr=price_vs_cpr,
            price_vs_poc=price_vs_poc,
            trend_bias=trend_bias,
            regime=regime,
            cpr=cpr_metrics,
            volume_profile=vp_metrics,
            rejection_wick=wick_metrics,
        )

    def _estimate_win_probability(
        self,
        structure: MarketStructureState,
        direction: Literal["LONG", "SHORT"],
    ) -> float:
        """Estimate institutional setup win probability from structural confluence factors."""
        base_prob = 0.45

        if direction == "LONG":
            if structure.trend_bias == "BULLISH":
                base_prob += 0.05
            if structure.cpr.is_compressed and structure.price_vs_cpr == "ABOVE_CPR":
                base_prob += 0.05
            if structure.price_vs_poc in ("ABOVE_POC", "AT_POC"):
                base_prob += 0.03
            if structure.rejection_wick.bullish_rejection:
                base_prob += 0.06
            if structure.rejection_wick.bearish_rejection:
                base_prob -= 0.08
        else:
            if structure.trend_bias == "BEARISH":
                base_prob += 0.05
            if structure.cpr.is_compressed and structure.price_vs_cpr == "BELOW_CPR":
                base_prob += 0.05
            if structure.price_vs_poc in ("BELOW_POC", "AT_POC"):
                base_prob += 0.03
            if structure.rejection_wick.bearish_rejection:
                base_prob += 0.06
            if structure.rejection_wick.bullish_rejection:
                base_prob -= 0.08

        if structure.regime == "ROTATIONAL_CHOP":
            base_prob -= 0.07

        return max(0.20, min(0.75, base_prob))

    def analyze(
        self,
        candles: Any,
        *,
        symbol: str | None = None,
        entry_price: float | None = None,
        stop_loss: float | None = None,
        target_price: float | None = None,
        win_probability: float | None = None,
    ) -> TradeSetupEvaluation:
        """Analyze 5-minute OHLCV candles and enforce the institutional expectancy gate (E >= 0.35R)."""
        active_spec = get_contract_spec(symbol) if symbol else self.contract_spec
        structure = self.evaluate_market_structure(candles)
        resolved_entry = float(entry_price if entry_price is not None else structure.last_close)

        if stop_loss is not None and target_price is not None:
            candidate_dir: Literal["LONG", "SHORT"] = (
                "LONG" if target_price >= resolved_entry else "SHORT"
            )
        elif structure.trend_bias == "BEARISH":
            candidate_dir = "SHORT"
        else:
            candidate_dir = "LONG"

        if candidate_dir == "LONG":
            default_stop = resolved_entry - (1.2 * structure.atr)
            rr_multiple = 2.4 if structure.regime in ("BREAKOUT_EXPANSION", "TRENDING") else 1.5
            default_target = resolved_entry + (rr_multiple * (resolved_entry - default_stop))
        else:
            default_stop = resolved_entry + (1.2 * structure.atr)
            rr_multiple = 2.4 if structure.regime in ("BREAKOUT_EXPANSION", "TRENDING") else 1.5
            default_target = resolved_entry - (rr_multiple * (default_stop - resolved_entry))

        resolved_stop = float(stop_loss if stop_loss is not None else default_stop)
        resolved_target = float(target_price if target_price is not None else default_target)
        resolved_win_prob = float(
            win_probability
            if win_probability is not None
            else self._estimate_win_probability(structure, candidate_dir)
        )

        expectancy = calculate_expectancy_r(
            entry_price=resolved_entry,
            stop_loss=resolved_stop,
            target_price=resolved_target,
            win_probability=resolved_win_prob,
            min_expectancy_r=self.min_expectancy_r,
        )

        has_directional_edge = structure.trend_bias != "NEUTRAL" or (
            win_probability is not None and stop_loss is not None and target_price is not None
        )
        approved = bool(expectancy.passes_rule and has_directional_edge)
        signal: TradeSignal = candidate_dir if approved else "NO_TRADE"

        multiplier = active_spec.point_multiplier
        risk_inr_per_lot = Decimal(str(expectancy.risk_points)) * multiplier
        reward_inr_per_lot = Decimal(str(expectancy.reward_points)) * multiplier

        if approved:
            rationale = (
                f"Setup APPROVED ({signal}): regime={structure.regime}, "
                f"expectancy={expectancy.expectancy_r:.2f}R (>= {self.min_expectancy_r:.2f}R), "
                f"R:R={expectancy.reward_to_risk_ratio:.2f}, P_win={expectancy.win_probability:.0%}."
            )
        else:
            reasons: list[str] = []
            if not expectancy.passes_rule:
                reasons.append(
                    f"expectancy {expectancy.expectancy_r:.2f}R < required {self.min_expectancy_r:.2f}R"
                )
            if not has_directional_edge:
                reasons.append("neutral market structure / rotational chop")
            rationale = f"Setup REJECTED (NO_TRADE): {'; '.join(reasons)}."

        return TradeSetupEvaluation(
            symbol=active_spec.symbol,
            signal=signal,
            approved=approved,
            entry_price=round(resolved_entry, 4),
            stop_loss=round(resolved_stop, 4),
            target_price=round(resolved_target, 4),
            risk_inr_per_lot=risk_inr_per_lot.quantize(Decimal("0.01")),
            reward_inr_per_lot=reward_inr_per_lot.quantize(Decimal("0.01")),
            expectancy=expectancy,
            structure=structure,
            rationale=rationale,
        )

    async def evaluate_candles(
        self,
        *,
        symbol: str = "CRUDEOIL",
        candles: Any,
        entry_price: float | None = None,
        stop_loss: float | None = None,
        target_price: float | None = None,
        win_probability: float | None = None,
    ) -> dict[str, Any]:
        """Asynchronously evaluate a 5-minute OHLCV candle matrix and return setup metrics dictionary."""
        evaluation = self.analyze(
            candles,
            symbol=symbol,
            entry_price=entry_price,
            stop_loss=stop_loss,
            target_price=target_price,
            win_probability=win_probability,
        )
        return evaluation.to_dict()
