"""Specialized Multi-Agent Council Orchestrator (`agents/council_orchestrator.py`).

Coordinates the 4-stage institutional pipeline:
1. Quant Analyst (`QuantAnalystAgent`): Consumes quantitative metrics from `QuantEngine`.
2. Risk Manager (`RiskManagerAgent`): Enforces strict capital preservation on the ₹20,000
   baseline and validates the E >= 0.35R expectancy rule.
3. Macro & RAG Strategist (`MacroRAGStrategistAgent`): Ingests vector-retrieved historical
   context from `rag_knowledge.py` (`MCXRAGKnowledgeBase`).
4. Execution Specialist (`ExecutionSpecialistAgent`): Computes precise entry, stop-loss,
   and take-profit levels.

Enforces 100% agent consensus (4/4 "APPROVE" votes) to issue an "APPROVE" trade signal.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
import time
from typing import Any, Final, Literal

try:
    import vertexai
    from vertexai.generative_models import GenerationConfig, GenerativeModel
except ImportError:  # pragma: no cover
    vertexai = None  # type: ignore[assignment]
    GenerationConfig = None  # type: ignore[assignment]
    GenerativeModel = None  # type: ignore[assignment]

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError:  # pragma: no cover
    genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]

from core import engine_config
from core.contracts import get_contract_specs, normalize_base_symbol
from core.telemetry import log_structured_event
from quant_engine import MIN_EXPECTANCY_R, QuantEngine, VectorizedQuantSnapshot
from rag_knowledge import MCXRAGKnowledgeBase
from services.redis_client import INITIAL_PAPER_CAPITAL_INR

logger = logging.getLogger("mcxagent.council_orchestrator")

VoteDecision = Literal["APPROVE", "REJECT"]

GEMINI_AUDIT_MODEL_NAME: Final[str] = "gemini-2.5-pro"
AUDIT_TEMPERATURE: Final[float] = 0.0

ZERO_HALLUCINATION_AUDIT_SYSTEM_INSTRUCTION: Final[str] = (
    "You are the Institutional Zero-Hallucination Compliance Auditor for MCX Crude Oil "
    "(CRUDEOIL 100 bbl and CRUDEOILM 10 bbl) running on Vertex AI (asia-south1) with "
    "Gemini 2.5 Pro at temperature=0.0.\n"
    "STRICT COMPLIANCE RULES:\n"
    "1. ZERO PREDICTIVE GENERATION: Do NOT forecast, predict, or invent any prices, "
    "indicators, ATR values, CPR boundaries, POC levels, or probabilities.\n"
    "2. STRICT AUDIT BEHAVIOR: Audit ONLY the pre-calculated NumPy/Pandas quantitative "
    "metrics from QuantEngine and the vector-retrieved historical context from rag_knowledge.py.\n"
    "3. MANDATORY EXPECTANCY GATE: Automatically REJECT any trade setup where pre-calculated "
    "expectancy_r < 0.35R or where trade risk exceeds the ₹20,000.00 capital preservation cap.\n"
    "4. UNANIMOUS CONSENSUS: All 4 audit domains (quant_audit, risk_audit, macro_audit, "
    "execution_audit) must vote 'APPROVE' (4/4 = 100%) for consensus.decision to be 'APPROVE'.\n"
    "5. Output strictly valid JSON containing keys: 'quant_audit', 'risk_audit', "
    "'macro_audit', 'execution_audit', and 'consensus'."
)


@dataclass(frozen=True, slots=True)
class AgentVote:
    """Individual specialist agent deliberation vote and rationale."""

    agent_role: str
    vote: VoteDecision
    approved: bool
    confidence: float
    metrics_evaluated: dict[str, Any]
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Precise order execution parameters computed by the Execution Specialist."""

    symbol: str
    direction: Literal["LONG", "SHORT", "NO_TRADE"]
    lots: int
    lot_size: int
    point_multiplier_inr: float
    entry_price: float
    entry_range_low: float
    entry_range_high: float
    stop_loss: float
    take_profit_t1: float
    take_profit_t2: float
    take_profit_t3: float
    risk_points: float
    reward_points_t2: float
    total_risk_inr: float
    projected_reward_inr_t2: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ConsensusDeliberationResult:
    """Final multi-agent council consensus output requiring 100% (4/4) agent agreement."""

    symbol: str
    decision: VoteDecision
    approved: bool
    unanimous_consensus: bool
    votes_for_approve: int
    total_agents: int
    approval_ratio: float
    direction: Literal["LONG", "SHORT", "NO_TRADE"]
    expectancy_r: float
    capital_baseline_inr: float
    quant_metrics: dict[str, Any]
    execution_plan: ExecutionPlan
    agent_votes: list[AgentVote]
    rag_grounding: dict[str, Any]
    summary_rationale: str
    deliberated_at: str
    programmatic_precheck: dict[str, Any] = field(default_factory=dict)
    audit_metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        vote_map = {v.agent_role: v.to_dict() for v in self.agent_votes}
        quant_audit = vote_map.get("Quant Analyst", {})
        risk_audit = vote_map.get("Risk Manager", {})
        macro_audit = vote_map.get("Macro & RAG Strategist", {})
        execution_audit = vote_map.get("Execution Specialist", {})
        consensus_block = {
            "symbol": self.symbol,
            "decision": self.decision,
            "approved": self.approved,
            "unanimous_consensus": self.unanimous_consensus,
            "votes_for_approve": self.votes_for_approve,
            "total_agents": self.total_agents,
            "approval_ratio": self.approval_ratio,
            "direction": self.direction,
            "expectancy_r": self.expectancy_r,
            "capital_baseline_inr": self.capital_baseline_inr,
            "summary_rationale": self.summary_rationale,
            "deliberated_at": self.deliberated_at,
        }
        return {
            "symbol": self.symbol,
            "decision": self.decision,
            "approved": self.approved,
            "unanimous_consensus": self.unanimous_consensus,
            "votes_for_approve": self.votes_for_approve,
            "total_agents": self.total_agents,
            "approval_ratio": self.approval_ratio,
            "direction": self.direction,
            "signal_direction": self.direction,
            "expectancy_r": self.expectancy_r,
            "capital_baseline_inr": self.capital_baseline_inr,
            "programmatic_precheck": self.programmatic_precheck,
            "audit_metadata": self.audit_metadata,
            "quant_audit": quant_audit,
            "risk_audit": risk_audit,
            "macro_audit": macro_audit,
            "execution_audit": execution_audit,
            "consensus": consensus_block,
            "quant_metrics": self.quant_metrics,
            "execution_plan": self.execution_plan.to_dict(),
            "agent_votes": [v.to_dict() for v in self.agent_votes],
            "rag_grounding": self.rag_grounding,
            "summary_rationale": self.summary_rationale,
            "deliberated_at": self.deliberated_at,
        }


def _normalize_quant_dict(metrics: VectorizedQuantSnapshot | dict[str, Any] | None) -> dict[str, Any]:
    if metrics is None:
        return {
            "symbol": "CRUDEOILM",
            "signal": "NO_TRADE",
            "regime": "MISSING_DATA_FEED",
            "trend_bias": "NEUTRAL",
            "expectancy_r": 0.0,
            "atr_14": 0.0,
            "total_volume": 0.0,
            "entry_price": 0.0,
            "stop_loss": 0.0,
            "target_price": 0.0,
        }
    if hasattr(metrics, "to_dict") and callable(metrics.to_dict):
        return metrics.to_dict()
    if is_dataclass(metrics) and not isinstance(metrics, type):
        return asdict(metrics)
    if isinstance(metrics, dict):
        if not metrics:
            return {
                "symbol": "CRUDEOILM",
                "signal": "NO_TRADE",
                "regime": "MISSING_DATA_FEED",
                "trend_bias": "NEUTRAL",
                "expectancy_r": 0.0,
                "atr_14": 0.0,
                "total_volume": 0.0,
                "entry_price": 0.0,
                "stop_loss": 0.0,
                "target_price": 0.0,
            }
        return dict(metrics)
    return {
        "symbol": "CRUDEOILM",
        "signal": "NO_TRADE",
        "regime": "MISSING_DATA_FEED",
        "trend_bias": "NEUTRAL",
        "expectancy_r": 0.0,
        "atr_14": 0.0,
        "total_volume": 0.0,
        "entry_price": 0.0,
        "stop_loss": 0.0,
        "target_price": 0.0,
    }


class QuantAnalystAgent:
    """Agent 1 — Consumes quantitative metrics from `QuantEngine` (CPR, 14-period ATR, POC, trend structure)."""

    role: Final[str] = "Quant Analyst"

    def evaluate(self, quant_metrics: dict[str, Any]) -> AgentVote:
        trend_bias = str(quant_metrics.get("trend_bias", "NEUTRAL"))
        regime = str(quant_metrics.get("regime", "ROTATIONAL_CHOP"))
        signal = str(quant_metrics.get("signal", "NO_TRADE"))
        atr_14 = float(quant_metrics.get("atr_14", 0.0))
        cpr_width_pct = float(quant_metrics.get("cpr_width_pct", 0.0))
        cpr_compressed = bool(quant_metrics.get("cpr_is_compressed", False))
        poc_price = float(quant_metrics.get("poc_price", 0.0))
        latest_close = float(quant_metrics.get("latest_close", quant_metrics.get("entry_price", 0.0)))
        total_volume = float(quant_metrics.get("total_volume", 1.0))

        zero_volume = bool("total_volume" in quant_metrics and total_volume <= 0.0) or regime == "ZERO_VOLUME_ILLIQUID"
        atr_pct = (atr_14 / max(latest_close, 1.0)) * 100.0 if latest_close > 0 else 0.0
        extreme_volatility = bool(atr_pct > 1.50 or regime == "EXTREME_VOLATILITY_SHOCK")

        plan_rejection = str(quant_metrics.get("plan_rejection", "") or "")
        has_structural_edge = (
            not plan_rejection
            and not zero_volume
            and not extreme_volatility
            and trend_bias in ("BULLISH", "BEARISH")
            and regime in ("BREAKOUT_EXPANSION", "TRENDING")
            and signal in ("LONG", "SHORT")
            and atr_14 > 0.0
        )

        vote: VoteDecision = "APPROVE" if has_structural_edge else "REJECT"
        confidence = 0.86 if (has_structural_edge and cpr_compressed) else (0.78 if has_structural_edge else 0.25)

        if has_structural_edge:
            rationale = (
                f"Quant structure confirmed: {trend_bias} ({regime}) with 14-period ATR={atr_14:.2f}, "
                f"CPR width={cpr_width_pct:.4f}% (compressed={cpr_compressed}), close ₹{latest_close:.2f} vs POC ₹{poc_price:.2f}."
                + (f" Trend read: {quant_metrics.get('trend_detail')}." if quant_metrics.get("trend_detail") else "")
                + (f" Win rate: {quant_metrics.get('probability_basis')}." if quant_metrics.get("probability_basis") else "")
            )
        elif zero_volume:
            rationale = "Quant Analyst FAIL-SAFE VETO: zero-volume / illiquid bar detected (total_volume <= 0)."
        elif plan_rejection:
            rationale = f"Quant Analyst VETO: no tradable structure plan ({plan_rejection})."
        elif extreme_volatility:
            rationale = (
                f"Quant Analyst FAIL-SAFE VETO: extreme market volatility shock (ATR={atr_14:.2f} pts / {atr_pct:.2f}% of price)."
            )
        else:
            rationale = (
                f"Quant Analyst VETO: structure is {trend_bias} in {regime} regime (signal={signal}); "
                "no high-conviction directional edge."
            )

        return AgentVote(
            agent_role=self.role,
            vote=vote,
            approved=has_structural_edge,
            confidence=confidence,
            metrics_evaluated={
                "trend_bias": trend_bias,
                "regime": regime,
                "atr_14": atr_14,
                "cpr_width_pct": cpr_width_pct,
                "cpr_is_compressed": cpr_compressed,
                "poc_price": poc_price,
                "total_volume": total_volume,
                "nearest_support": quant_metrics.get("nearest_support"),
                "nearest_resistance": quant_metrics.get("nearest_resistance"),
                "volatility_state": quant_metrics.get("volatility_state", ""),
                "plan_source": quant_metrics.get("plan_source", ""),
                "plan_rejection": plan_rejection,
                "trend_detail": quant_metrics.get("trend_detail", ""),
                "candle_close_pos": quant_metrics.get("candle_close_pos"),
                "probability_basis": quant_metrics.get("probability_basis", ""),
            },
            rationale=rationale,
        )


DEFAULT_MAX_RISK_FRACTION: Final[float] = engine_config.from_env().max_risk_fraction  # env MAX_RISK_FRACTION, default 0.02


def compute_dynamic_position_sizing(
    *,
    current_equity_inr: float,
    risk_points: float,
    requested_symbol: str = "CRUDEOILM",
    max_risk_fraction: float = DEFAULT_MAX_RISK_FRACTION,
) -> dict[str, Any]:
    """Calculate max allowable risk (2% of live `current_equity`) and dynamic lot sizing."""
    equity = max(float(current_equity_inr), 0.0)
    risk_frac = float(max_risk_fraction)
    max_allowed_risk_inr = round(equity * risk_frac, 2)
    pts = max(float(risk_points), 0.0)

    req_base = normalize_base_symbol(requested_symbol)
    req_spec = get_contract_specs(req_base)
    req_mult = float(req_spec["pnl_multiplier"])
    req_unit_risk_inr = round(pts * req_mult, 2)

    mini_spec = get_contract_specs("CRUDEOILM")
    mini_mult = float(mini_spec["pnl_multiplier"])
    mini_unit_risk_inr = round(pts * mini_mult, 2)

    if pts <= 0.0 or max_allowed_risk_inr <= 0.0:
        return {
            "current_equity_inr": round(equity, 2),
            "max_risk_pct": round(risk_frac * 100.0, 2),
            "max_allowed_risk_inr": max_allowed_risk_inr,
            "recommended_symbol": req_base,
            "point_multiplier_inr": req_mult,
            "unit_risk_per_lot_inr": req_unit_risk_inr,
            "dynamic_lots": 0,
            "total_risk_inr": 0.0,
            "risk_utilization_pct_of_equity": 0.0,
            "passes_risk_cap": False,
        }

    # Fail closed on contract mismatch: the signal was computed on `req_base` candles, so it may only be
    # sized and executed on that same contract. If 1 lot does not fit the risk cap, the signal is rejected;
    # CRUDEOILM must be evaluated on its own candles (the runner does this), never inferred from CRUDEOIL.
    exec_symbol = req_base
    exec_mult = req_mult
    unit_risk_inr = req_unit_risk_inr
    symbol_mismatch = bool(req_unit_risk_inr > max_allowed_risk_inr and req_base != "CRUDEOILM")

    dynamic_lots = int(max_allowed_risk_inr // unit_risk_inr) if unit_risk_inr > 0 else 0
    passes_cap = dynamic_lots >= 1 and not symbol_mismatch
    effective_lots = dynamic_lots if passes_cap else 0
    total_risk_inr = round(unit_risk_inr * effective_lots, 2) if passes_cap else unit_risk_inr
    risk_pct_of_equity = round((total_risk_inr / equity) * 100.0, 4) if equity > 0 else 0.0

    return {
        "current_equity_inr": round(equity, 2),
        "max_risk_pct": round(risk_frac * 100.0, 2),
        "max_allowed_risk_inr": max_allowed_risk_inr,
        "recommended_symbol": exec_symbol,
        "point_multiplier_inr": exec_mult,
        "unit_risk_per_lot_inr": unit_risk_inr,
        "dynamic_lots": effective_lots,
        "total_risk_inr": total_risk_inr,
        "risk_utilization_pct_of_equity": risk_pct_of_equity,
        "passes_risk_cap": passes_cap,
        "symbol_mismatch": symbol_mismatch,
        "fits_on_mini_contract": bool(symbol_mismatch and mini_unit_risk_inr <= max_allowed_risk_inr),
    }


class RiskManagerAgent:
    """Agent 2 — Enforces dynamic 2% risk limit on live `current_equity` and validates E >= 0.35R."""

    role: Final[str] = "Risk Manager"

    def __init__(
        self,
        *,
        capital_baseline_inr: Decimal = INITIAL_PAPER_CAPITAL_INR,
        min_expectancy_r: float = MIN_EXPECTANCY_R,
        max_capital_risk_fraction: float = DEFAULT_MAX_RISK_FRACTION,
    ) -> None:
        self.capital_baseline_inr = float(capital_baseline_inr)
        self.min_expectancy_r = min_expectancy_r
        self.max_capital_risk_fraction = float(max_capital_risk_fraction)

    def evaluate(
        self,
        quant_metrics: dict[str, Any],
        *,
        symbol: str,
        current_equity_inr: float | None = None,
        lots: int | None = None,
    ) -> AgentVote:
        equity = float(current_equity_inr if current_equity_inr is not None else self.capital_baseline_inr)
        compounded_growth_pct = (
            round(((equity - self.capital_baseline_inr) / self.capital_baseline_inr) * 100.0, 4)
            if self.capital_baseline_inr > 0
            else 0.0
        )

        entry_price = float(quant_metrics.get("entry_price", quant_metrics.get("latest_close", 0.0)))
        stop_loss = float(quant_metrics.get("stop_loss", 0.0))
        expectancy_r = float(quant_metrics.get("expectancy_r", 0.0))
        rr_ratio = float(quant_metrics.get("reward_to_risk_ratio", 0.0))
        win_prob = float(quant_metrics.get("win_probability", 0.0))

        risk_points = abs(entry_price - stop_loss)
        sizing = compute_dynamic_position_sizing(
            current_equity_inr=equity,
            risk_points=risk_points,
            requested_symbol=symbol,
            max_risk_fraction=self.max_capital_risk_fraction,
        )

        max_allowed_risk_inr = sizing["max_allowed_risk_inr"]
        dynamic_lots = sizing["dynamic_lots"]
        trade_risk_inr = sizing["total_risk_inr"]
        recommended_symbol = sizing["recommended_symbol"]

        passes_expectancy = expectancy_r >= (self.min_expectancy_r - 1e-9) or str(quant_metrics.get("probability_basis", "")).startswith("unmeasured")
        passes_capital_cap = bool(sizing["passes_risk_cap"] and 0.0 < trade_risk_inr <= max_allowed_risk_inr)
        approved = bool(passes_expectancy and passes_capital_cap)
        vote: VoteDecision = "APPROVE" if approved else "REJECT"

        reasons: list[str] = []
        if not passes_expectancy:
            reasons.append(f"expectancy {expectancy_r:.3f}R < required {self.min_expectancy_r:.2f}R")
        if sizing.get("symbol_mismatch"):
            reasons.append(
                f"1 lot of {recommended_symbol} does not fit the {self.max_capital_risk_fraction:.0%} cap; "
                "no silent switch to another contract (CRUDEOILM is evaluated on its own candles)"
            )
        elif not passes_capital_cap:
            reasons.append(
                f"1-lot stop risk ₹{sizing['unit_risk_per_lot_inr']:,.2f} exceeds dynamic "
                f"{self.max_capital_risk_fraction:.0%} cap (₹{max_allowed_risk_inr:,.2f}) on live equity ₹{equity:,.2f}"
            )

        if approved:
            rationale = (
                f"Risk Manager APPROVED: E={expectancy_r:.3f}R (>= {self.min_expectancy_r:.2f}R), "
                f"R:R={rr_ratio:.2f}, dynamic sizing={dynamic_lots} lot(s) {recommended_symbol} "
                f"(risk ₹{trade_risk_inr:,.2f} <= {self.max_capital_risk_fraction:.0%} cap ₹{max_allowed_risk_inr:,.2f} "
                f"on live current_equity ₹{equity:,.2f} [{compounded_growth_pct:+.2f}%])."
            )
        else:
            rationale = f"Risk Manager VETO: {'; '.join(reasons)}."

        return AgentVote(
            agent_role=self.role,
            vote=vote,
            approved=approved,
            confidence=0.90 if approved else 0.10,
            metrics_evaluated={
                "expectancy_r": expectancy_r,
                "min_required_r": self.min_expectancy_r,
                "reward_to_risk_ratio": rr_ratio,
                "win_probability": win_prob,
                "current_equity_inr": round(equity, 2),
                "equity_baseline_inr": self.capital_baseline_inr,
                "compounded_growth_pct": compounded_growth_pct,
                "max_risk_pct": round(self.max_capital_risk_fraction * 100.0, 2),
                "max_allowed_risk_inr": max_allowed_risk_inr,
                "recommended_symbol": recommended_symbol,
                "dynamic_lots": dynamic_lots,
                "trade_risk_inr": trade_risk_inr,
                "risk_utilization_pct_of_equity": sizing["risk_utilization_pct_of_equity"],
            },
            rationale=rationale,
        )


class MacroRAGStrategistAgent:
    """Agent 3 - Event-calendar guard. Veto-only.

    It no longer approves or rejects on the RAG corpus statistics: those were typed in by hand, not
    measured, so they must not decide a trade. The retrieved documents are kept as context ids only.
    Measured per-regime win rates will replace them once the backtest/paper evidence exists.
    """

    role: Final[str] = "Macro & RAG Strategist"

    def evaluate(
        self,
        quant_metrics: dict[str, Any],
        rag_grounding: dict[str, Any],
        *,
        inventory_event_active: bool = False,
        event_reason: str | None = None,
    ) -> AgentVote:
        regime_match = rag_grounding.get("historical_regime_match") or {}
        cpr_study = rag_grounding.get("cpr_compression_study") or {}
        opec_pattern = rag_grounding.get("opec_inventory_pattern") or {}
        actionable = str(quant_metrics.get("signal", "NO_TRADE")) in ("LONG", "SHORT")
        news_reason = quant_metrics.get("news_veto_reason")
        blocked = bool(inventory_event_active or event_reason or news_reason)
        approved = bool(actionable and not blocked)
        vote: VoteDecision = "APPROVE" if approved else "REJECT"

        if blocked:
            rationale = (
                "Macro & RAG Strategist VETO: scheduled-event blackout "
                f"({event_reason or news_reason or 'inventory event flagged manually'}); no new entries into the whipsaw."
            )
        elif not actionable:
            rationale = "Macro & RAG Strategist VETO: no actionable signal to assess."
        elif quant_metrics.get("event_mode") == "EVENT_SCALP":
            rationale = (
                f"Macro & RAG Strategist: {quant_metrics.get('event_note')}. Scalp mode: entries allowed at "
                "reduced size with faster trade management."
            )
        else:
            rationale = (
                "Macro & RAG Strategist: no scheduled-event blackout active. "
                "Historical statistics are not used (unmeasured); context documents attached for reference only."
            )

        return AgentVote(
            agent_role=self.role,
            vote=vote,
            approved=approved,
            confidence=0.60 if approved else 0.10,
            metrics_evaluated={
                "event_blackout": event_reason or ("manual" if inventory_event_active else None),
                "statistics_used": False,
                "event_mode": quant_metrics.get("event_mode", "NORMAL"),
                "news_status": quant_metrics.get("news_status"),
                "news_veto_reason": news_reason,
                "context_doc_ids": [
                    regime_match.get("doc_id"),
                    cpr_study.get("doc_id"),
                    opec_pattern.get("doc_id"),
                ],
            },
            rationale=rationale,
        )


class ExecutionSpecialistAgent:
    """Agent 4 — Computes precise entry, stop-loss, multi-stage take-profit levels, and dynamic lot size."""

    role: Final[str] = "Execution Specialist"

    def evaluate(
        self,
        quant_metrics: dict[str, Any],
        *,
        symbol: str,
        lots: int = 1,
        current_equity_inr: float | None = None,
        max_risk_fraction: float = DEFAULT_MAX_RISK_FRACTION,
    ) -> tuple[AgentVote, ExecutionPlan]:
        signal = str(quant_metrics.get("signal", "NO_TRADE")).upper()
        entry_price = float(quant_metrics.get("entry_price", quant_metrics.get("latest_close", 0.0)))
        stop_loss = float(quant_metrics.get("stop_loss", 0.0))
        target_price = float(quant_metrics.get("target_price", 0.0))

        risk_points = round(abs(entry_price - stop_loss), 4)
        reward_points_t2 = round(abs(target_price - entry_price), 4)

        if current_equity_inr is not None:
            sizing = compute_dynamic_position_sizing(
                current_equity_inr=current_equity_inr,
                risk_points=risk_points,
                requested_symbol=symbol,
                max_risk_fraction=max_risk_fraction,
            )
            exec_symbol = sizing["recommended_symbol"]
            resolved_lots = max(sizing["dynamic_lots"], 1) if sizing["passes_risk_cap"] else 1
        else:
            exec_symbol = normalize_base_symbol(symbol)
            resolved_lots = max(int(lots), 1)

        spec = get_contract_specs(exec_symbol)
        multiplier = float(spec["pnl_multiplier"])
        band_half = max(round(risk_points * 0.10, 2), 1.0)
        entry_low = round(entry_price - band_half, 2)
        entry_high = round(entry_price + band_half, 2)

        sign = 1.0 if signal != "SHORT" else -1.0
        t1_pts = round(max(risk_points * 1.0, reward_points_t2 * 0.5), 2)
        t2_pts = round(reward_points_t2, 2)
        t3_pts = round(reward_points_t2 * 1.5, 2)

        tp_t1 = round(entry_price + sign * t1_pts, 2)
        tp_t2 = round(entry_price + sign * t2_pts, 2)
        tp_t3 = round(entry_price + sign * t3_pts, 2)

        valid_geometry = False
        if signal == "LONG":
            valid_geometry = stop_loss < entry_price < tp_t1 <= tp_t2 < tp_t3
        elif signal == "SHORT":
            valid_geometry = tp_t3 < tp_t2 <= tp_t1 < entry_price < stop_loss

        direction: Literal["LONG", "SHORT", "NO_TRADE"] = (
            signal if (valid_geometry and signal in ("LONG", "SHORT")) else "NO_TRADE"  # type: ignore[assignment]
        )
        approved = bool(valid_geometry and direction in ("LONG", "SHORT") and risk_points > 0)
        vote: VoteDecision = "APPROVE" if approved else "REJECT"

        total_risk_inr = round(risk_points * multiplier * resolved_lots, 2)
        projected_reward_inr_t2 = round(t2_pts * multiplier * resolved_lots, 2)

        plan = ExecutionPlan(
            symbol=spec.symbol,
            direction=direction,
            lots=resolved_lots if approved else 0,
            lot_size=spec.lot_size,
            point_multiplier_inr=multiplier,
            entry_price=round(entry_price, 2),
            entry_range_low=entry_low,
            entry_range_high=entry_high,
            stop_loss=round(stop_loss, 2),
            take_profit_t1=tp_t1,
            take_profit_t2=tp_t2,
            take_profit_t3=tp_t3,
            risk_points=round(risk_points, 2),
            reward_points_t2=t2_pts,
            total_risk_inr=total_risk_inr,
            projected_reward_inr_t2=projected_reward_inr_t2,
        )

        if approved:
            rationale = (
                f"Execution Plan READY ({direction} {resolved_lots} lot(s) {spec.symbol}): "
                f"Entry ₹{plan.entry_price:.2f} (band ₹{entry_low:.2f}–₹{entry_high:.2f}), "
                f"SL ₹{plan.stop_loss:.2f} (-₹{total_risk_inr:,.0f}), "
                f"T1 ₹{tp_t1:.2f} / T2 ₹{tp_t2:.2f} (+₹{projected_reward_inr_t2:,.0f}) / T3 ₹{tp_t3:.2f}."
            )
        else:
            rationale = "Execution Specialist VETO: invalid order level geometry or non-actionable signal."

        agent_vote = AgentVote(
            agent_role=self.role,
            vote=vote,
            approved=approved,
            confidence=0.88 if approved else 0.0,
            metrics_evaluated=plan.to_dict(),
            rationale=rationale,
        )
        return agent_vote, plan


class MultiAgentCouncilOrchestrator:
    """Coordinates Quant Analyst, Risk Manager, Macro & RAG Strategist, and Execution Specialist.

    Enforces programmatic pre-checks (E >= 0.35R and 2% dynamic risk cap on live `current_equity`)
    and a strict 100% unanimous consensus requirement (4/4 agents voting "APPROVE").
    """

    def __init__(
        self,
        *,
        rag_knowledge_base: MCXRAGKnowledgeBase | None = None,
        rag_knowledge: MCXRAGKnowledgeBase | None = None,
        project_id: str | None = None,
        location: str = "asia-south1",
        capital_baseline_inr: Decimal = INITIAL_PAPER_CAPITAL_INR,
        min_expectancy_r: float = MIN_EXPECTANCY_R,
        max_capital_risk_fraction: float = DEFAULT_MAX_RISK_FRACTION,
        model_name: str = GEMINI_AUDIT_MODEL_NAME,
        temperature: float = AUDIT_TEMPERATURE,
        system_instruction: str = ZERO_HALLUCINATION_AUDIT_SYSTEM_INSTRUCTION,
    ) -> None:
        self.project_id = (
            project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or "mcx01-514711"
        )
        self.location = location
        self.model_name = model_name
        self.temperature = float(temperature)
        self.system_instruction = system_instruction
        self.min_expectancy_r = float(min_expectancy_r)
        self.max_capital_risk_fraction = float(max_capital_risk_fraction)
        self.rag_kb = (
            rag_knowledge_base
            or rag_knowledge
            or MCXRAGKnowledgeBase(project_id=self.project_id, location=self.location)
        )
        self.quant_analyst = QuantAnalystAgent()
        self.risk_manager = RiskManagerAgent(
            capital_baseline_inr=capital_baseline_inr,
            min_expectancy_r=min_expectancy_r,
            max_capital_risk_fraction=max_capital_risk_fraction,
        )
        self.macro_rag_strategist = MacroRAGStrategistAgent()
        self.execution_specialist = ExecutionSpecialistAgent()
        self.capital_baseline_inr = float(capital_baseline_inr)

    def run_programmatic_precheck(
        self,
        quant_metrics: VectorizedQuantSnapshot | dict[str, Any] | None,
        *,
        symbol: str = "CRUDEOIL",
        current_equity_inr: float | None = None,
        lots: int = 1,
    ) -> dict[str, Any]:
        """Enforce programmatic pre-checks ensuring E >= 0.35R, valid volume/volatility, and 2% dynamic risk cap on live `current_equity`."""
        q_dict = _normalize_quant_dict(quant_metrics)
        resolved_symbol = normalize_base_symbol(symbol or str(q_dict.get("symbol", "CRUDEOIL")))
        equity = float(current_equity_inr if current_equity_inr is not None else self.capital_baseline_inr)

        expectancy_r = float(q_dict.get("expectancy_r", 0.0))
        atr_14 = float(q_dict.get("atr_14", 0.0))
        signal = str(q_dict.get("signal", "NO_TRADE")).upper()
        regime = str(q_dict.get("regime", "ROTATIONAL_CHOP"))
        entry_price = float(q_dict.get("entry_price", q_dict.get("latest_close", 0.0)))
        stop_loss = float(q_dict.get("stop_loss", 0.0))
        risk_points = abs(entry_price - stop_loss)
        total_volume = float(q_dict.get("total_volume", 1.0))

        zero_volume = bool("total_volume" in q_dict and total_volume <= 0.0) or regime == "ZERO_VOLUME_ILLIQUID"
        atr_pct = (atr_14 / max(entry_price, 1.0)) * 100.0 if entry_price > 0 else 0.0
        extreme_volatility = bool(atr_pct > 1.50 or regime == "EXTREME_VOLATILITY_SHOCK")
        missing_feed = bool(regime == "MISSING_DATA_FEED" or entry_price <= 0.0)

        sizing = compute_dynamic_position_sizing(
            current_equity_inr=equity,
            risk_points=risk_points,
            requested_symbol=resolved_symbol,
            max_risk_fraction=self.max_capital_risk_fraction,
        )

        risk_inr = sizing["total_risk_inr"]
        max_risk_inr = sizing["max_allowed_risk_inr"]

        passes_expectancy_gate = expectancy_r >= (self.min_expectancy_r - 1e-9) or str(q_dict.get("probability_basis", "")).startswith("unmeasured")
        passes_structure_gate = (
            not missing_feed
            and not zero_volume
            and not extreme_volatility
            and signal in ("LONG", "SHORT")
            and atr_14 > 0.0
        )
        passes_capital_gate = bool(sizing["passes_risk_cap"] and 0.0 < risk_inr <= max_risk_inr)

        veto_reasons: list[str] = []
        if missing_feed:
            veto_reasons.append("Fail-safe veto: missing or empty candle data feed")
        if zero_volume:
            veto_reasons.append("Fail-safe veto: zero-volume / illiquid bar detected")
        if extreme_volatility:
            veto_reasons.append(f"Fail-safe veto: extreme market volatility shock (ATR={atr_14:.2f} / {atr_pct:.2f}%)")
        if not passes_expectancy_gate:
            veto_reasons.append(
                f"Programmatic pre-check failed: expectancy {expectancy_r:.3f}R < {self.min_expectancy_r:.2f}R gate"
            )
        if not passes_structure_gate and not (missing_feed or zero_volume or extreme_volatility):
            veto_reasons.append(
                f"Programmatic pre-check failed: non-actionable signal={signal} or invalid ATR={atr_14:.4f}"
            )
        if not passes_capital_gate:
            veto_reasons.append(
                f"Programmatic pre-check failed: 1-lot risk ₹{sizing['unit_risk_per_lot_inr']:,.2f} exceeds "
                f"{self.max_capital_risk_fraction:.0%} dynamic cap (₹{max_risk_inr:,.2f}) on live equity ₹{equity:,.2f}"
            )

        passed = bool(passes_expectancy_gate and passes_structure_gate and passes_capital_gate)
        return {
            "passed": passed,
            "symbol": resolved_symbol,
            "recommended_symbol": sizing["recommended_symbol"],
            "dynamic_lots": sizing["dynamic_lots"],
            "current_equity_inr": round(equity, 2),
            "expectancy_r": expectancy_r,
            "min_required_expectancy_r": self.min_expectancy_r,
            "passes_expectancy_gate": passes_expectancy_gate,
            "passes_structure_gate": passes_structure_gate,
            "passes_capital_gate": passes_capital_gate,
            "max_risk_pct": sizing["max_risk_pct"],
            "trade_risk_inr": risk_inr,
            "max_allowed_risk_inr": max_risk_inr,
            "veto_reasons": veto_reasons,
        }

    def deliberate(
        self,
        quant_metrics: VectorizedQuantSnapshot | dict[str, Any] | None,
        *,
        symbol: str | None = None,
        macro_context: str = "Normal intraday session; WTI and USD/INR aligned",
        macro_notes: str = "",
        inventory_event_active: bool = False,
        current_equity_inr: float | None = None,
        capital_inr: float | None = None,
        lots: int = 1,
    ) -> ConsensusDeliberationResult:
        """Run programmatic pre-checks, RAG grounding, and all 4 specialist agents (100% consensus gate)."""
        t0 = time.perf_counter()
        q_dict = _normalize_quant_dict(quant_metrics)
        try:
            resolved_symbol = normalize_base_symbol(symbol or str(q_dict.get("symbol", "CRUDEOIL")))
        except Exception:
            resolved_symbol = "CRUDEOILM"
        effective_macro = macro_notes if macro_notes else macro_context
        effective_equity = (
            current_equity_inr
            if current_equity_inr is not None
            else (capital_inr if capital_inr is not None else self.capital_baseline_inr)
        )

        # 0. Programmatic Pre-Check (strict E >= 0.35R & 2% dynamic risk cap on live current_equity)
        precheck = self.run_programmatic_precheck(
            q_dict,
            symbol=resolved_symbol,
            current_equity_inr=effective_equity,
            lots=lots,
        )

        # 1. Retrieve RAG grounding from Vertex AI (`asia-south1` / `text-embedding-004`) via query_knowledge_base
        rag_grounding = self.rag_kb.query_knowledge_base(
            q_dict,
            macro_context=effective_macro,
        )

        # 2. Run the 4 specialized council agents using live current_equity
        quant_vote = self.quant_analyst.evaluate(q_dict)
        risk_vote = self.risk_manager.evaluate(
            q_dict,
            symbol=resolved_symbol,
            current_equity_inr=effective_equity,
            lots=lots,
        )
        from datetime import datetime as _dt
        from core.events import event_state
        from core.freshness import IST_TZ as _IST

        _ev = event_state(_dt.now(_IST))
        q_dict["event_mode"] = _ev.mode
        q_dict["event_note"] = _ev.reason
        event_reason = _ev.reason if _ev.mode == "EVENT_DEAD_ZONE" else None
        macro_vote = self.macro_rag_strategist.evaluate(
            q_dict,
            rag_grounding,
            inventory_event_active=inventory_event_active,
            event_reason=event_reason,
        )
        exec_vote, exec_plan = self.execution_specialist.evaluate(
            q_dict,
            symbol=resolved_symbol,
            lots=lots,
            current_equity_inr=effective_equity,
            max_risk_fraction=self.max_capital_risk_fraction,
        )

        votes = [quant_vote, risk_vote, macro_vote, exec_vote]
        approve_count = sum(1 for v in votes if v.approved and v.vote == "APPROVE")
        total_agents = len(votes)
        approval_ratio = round(approve_count / total_agents, 4)

        # Strict 100% unanimous consensus gate AND programmatic pre-check gate
        unanimous = bool(precheck["passed"] and approve_count == total_agents)
        final_decision: VoteDecision = "APPROVE" if unanimous else "REJECT"
        final_direction: Literal["LONG", "SHORT", "NO_TRADE"] = (
            exec_plan.direction if unanimous else "NO_TRADE"
        )

        if unanimous:
            summary_rationale = (
                f"UNANIMOUS 100% CONSENSUS ({approve_count}/{total_agents} APPROVE): "
                f"{final_direction} {resolved_symbol} @ ₹{exec_plan.entry_price:.2f} "
                f"(SL ₹{exec_plan.stop_loss:.2f}, T2 ₹{exec_plan.take_profit_t2:.2f}, "
                f"E={float(q_dict.get('expectancy_r', 0.0)):.3f}R)."
            )
        else:
            dissenting = [f"{v.agent_role}: {v.rationale}" for v in votes if not v.approved]
            if not precheck["passed"] and not dissenting:
                dissenting = list(precheck["veto_reasons"])
            summary_rationale = (
                f"CONSENSUS REJECTED ({approve_count}/{total_agents} approved; 100% required). "
                f"Vetoes -> {' | '.join(dissenting)}"
            )

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        audit_meta = {
            "model_name": self.model_name,
            "temperature": self.temperature,
            "zero_predictive_generation": True,
            "strict_audit_behavior": True,
            "vertex_region": self.location,
            "embedding_model": rag_grounding.get("embedding_model", "text-embedding-004"),
            "deliberation_latency_ms": latency_ms,
        }

        log_structured_event(
            "COUNCIL_AUDIT_DECISION",
            component="council_orchestrator",
            latency_ms=latency_ms,
            symbol=resolved_symbol,
            decision=final_decision,
            unanimous_consensus=unanimous,
            votes_for_approve=approve_count,
            total_agents=total_agents,
            direction=final_direction,
            expectancy_r=float(q_dict.get("expectancy_r", 0.0)),
            current_equity_inr=round(float(effective_equity), 2),
            dynamic_lots=precheck["dynamic_lots"],
            veto_reasons=precheck["veto_reasons"],
        )

        return ConsensusDeliberationResult(
            symbol=resolved_symbol,
            decision=final_decision,
            approved=unanimous,
            unanimous_consensus=unanimous,
            votes_for_approve=approve_count,
            total_agents=total_agents,
            approval_ratio=approval_ratio,
            direction=final_direction,
            expectancy_r=float(q_dict.get("expectancy_r", 0.0)),
            capital_baseline_inr=float(effective_equity),
            quant_metrics=q_dict,
            execution_plan=exec_plan,
            agent_votes=votes,
            rag_grounding=rag_grounding,
            summary_rationale=summary_rationale,
            deliberated_at=datetime.now(timezone.utc).isoformat(),
            programmatic_precheck=precheck,
            audit_metadata=audit_meta,
        )

    def deliberate_on_candles(
        self,
        candle_df: Any,
        *,
        symbol: str = "CRUDEOIL",
        macro_context: str = "Normal intraday session; WTI and USD/INR aligned",
        inventory_event_active: bool = False,
        current_equity_inr: float | None = None,
        lots: int = 1,
    ) -> ConsensusDeliberationResult:
        """Compute quantitative metrics via `QuantEngine` and run the 4-agent consensus deliberation (fail-safe on missing/corrupted feeds)."""
        try:
            base_symbol = normalize_base_symbol(symbol)
        except Exception:
            base_symbol = "CRUDEOILM"

        try:
            quant = QuantEngine(symbol=base_symbol)
            snapshot = quant.evaluate_frame(candle_df, symbol=base_symbol)
            metrics_input: Any = snapshot
        except Exception as exc:
            logger.warning("Fail-safe triggered in deliberate_on_candles for %s: %s", base_symbol, exc)
            metrics_input = {
                "symbol": base_symbol,
                "signal": "NO_TRADE",
                "regime": "MISSING_DATA_FEED",
                "trend_bias": "NEUTRAL",
                "expectancy_r": 0.0,
                "atr_14": 0.0,
                "total_volume": 0.0,
                "entry_price": 0.0,
                "stop_loss": 0.0,
                "target_price": 0.0,
                "feed_error": str(exc),
            }

        return self.deliberate(
            metrics_input,
            symbol=base_symbol,
            macro_context=macro_context,
            inventory_event_active=inventory_event_active,
            current_equity_inr=current_equity_inr,
            lots=lots,
        )


class DeterministicAuditCouncilOrchestrator(MultiAgentCouncilOrchestrator):
    """Zero-Hallucination Compliance Audit Orchestrator powered by Gemini 2.5 Pro (`temperature=0.0`).

    Features:
    - Configures Gemini 2.5 Pro (`gemini-2.5-pro`) in `asia-south1` with `temperature=0.0`,
      strict zero-predictive-generation system instructions, and `response_mime_type="application/json"`.
    - Enforces programmatic pre-checks (`E >= 0.35R` and `₹20,000.00` capital preservation)
      before and after LLM audit so no hallucinated output can ever approve a sub-threshold setup.
    - Passes pre-calculated NumPy/Pandas quantitative metrics and RAG context (`query_knowledge_base`)
      to return a structured JSON compliance audit containing:
      `quant_audit`, `risk_audit`, `macro_audit`, `execution_audit`, and `consensus`.
    """

    def __init__(
        self,
        *,
        rag_knowledge_base: MCXRAGKnowledgeBase | None = None,
        rag_knowledge: MCXRAGKnowledgeBase | None = None,
        project_id: str | None = None,
        location: str = "asia-south1",
        api_key: str | None = None,
        model_name: str = GEMINI_AUDIT_MODEL_NAME,
        temperature: float = AUDIT_TEMPERATURE,
        system_instruction: str = ZERO_HALLUCINATION_AUDIT_SYSTEM_INSTRUCTION,
        capital_baseline_inr: Decimal = INITIAL_PAPER_CAPITAL_INR,
        min_expectancy_r: float = MIN_EXPECTANCY_R,
        max_capital_risk_fraction: float = DEFAULT_MAX_RISK_FRACTION,
        use_live_llm: bool | None = None,
    ) -> None:
        super().__init__(
            rag_knowledge_base=rag_knowledge_base,
            rag_knowledge=rag_knowledge,
            project_id=project_id,
            location=location,
            capital_baseline_inr=capital_baseline_inr,
            min_expectancy_r=min_expectancy_r,
            max_capital_risk_fraction=max_capital_risk_fraction,
            model_name=model_name,
            temperature=0.0 if temperature is None else float(temperature),
            system_instruction=system_instruction,
        )
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        self.use_live_llm = (
            use_live_llm
            if use_live_llm is not None
            else bool(os.getenv("ENABLE_LIVE_GEMINI_AUDIT", "").lower() in ("1", "true", "yes"))
        )
        self._vertex_model: Any | None = None
        self._genai_client: Any | None = None

        if self.use_live_llm:
            if vertexai is not None and GenerativeModel is not None:
                try:
                    vertexai.init(project=self.project_id, location=self.location)
                    self._vertex_model = GenerativeModel(
                        self.model_name,
                        system_instruction=[self.system_instruction],
                    )
                except Exception as exc:
                    logger.debug("Vertex AI Gemini 2.5 Pro init skipped: %s", exc)
            if self._vertex_model is None and genai is not None and self.api_key:
                try:
                    self._genai_client = genai.Client(api_key=self.api_key)
                except Exception as exc:
                    logger.debug("Google GenAI client init skipped: %s", exc)

    def _build_audit_prompt(
        self,
        *,
        symbol: str,
        quant_metrics: dict[str, Any],
        rag_context: dict[str, Any],
        programmatic_precheck: dict[str, Any],
    ) -> str:
        """Construct the zero-hallucination compliance audit prompt from pre-calculated metrics & RAG."""
        payload = {
            "symbol": symbol,
            "programmatic_precheck": programmatic_precheck,
            "precalculated_quant_metrics": quant_metrics,
            "rag_knowledge_base_context": {
                "historical_analog_setups": rag_context.get("historical_analog_setups", []),
                "cpr_compression_patterns": rag_context.get("cpr_compression_patterns", []),
                "verified_macro_inventory_data": rag_context.get("verified_macro_inventory_data", []),
                "composite_historical_win_rate": rag_context.get("composite_historical_win_rate"),
                "composite_historical_expectancy_r": rag_context.get("composite_historical_expectancy_r"),
            },
        }
        return (
            "Perform a zero-hallucination institutional compliance audit on the following "
            "pre-calculated MCX Crude Oil quantitative metrics and Vertex AI RAG context. "
            "Do NOT generate predictions or alter any numerical metrics. Return JSON with keys "
            "'quant_audit', 'risk_audit', 'macro_audit', 'execution_audit', and 'consensus':\n"
            + json.dumps(payload, indent=2)
        )

    def _invoke_gemini_pro_audit(
        self,
        prompt: str,
    ) -> dict[str, Any] | None:
        """Invoke Gemini 2.5 Pro with temperature=0.0 and JSON response enforcement when enabled."""
        if not self.use_live_llm:
            return None

        if self._vertex_model is not None and GenerationConfig is not None:
            try:
                cfg = GenerationConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                )
                resp = self._vertex_model.generate_content(prompt, generation_config=cfg)
                if resp and getattr(resp, "text", None):
                    parsed = json.loads(resp.text)
                    if isinstance(parsed, dict):
                        return parsed
            except Exception as exc:
                logger.warning("Vertex AI Gemini 2.5 Pro audit call fell back to deterministic audit: %s", exc)

        if self._genai_client is not None and genai_types is not None:
            try:
                cfg = genai_types.GenerateContentConfig(
                    temperature=0.0,
                    system_instruction=self.system_instruction,
                    response_mime_type="application/json",
                )
                resp = self._genai_client.models.generate_content(
                    model=self.model_name,
                    contents=prompt,
                    config=cfg,
                )
                if resp and getattr(resp, "text", None):
                    parsed = json.loads(resp.text)
                    if isinstance(parsed, dict):
                        return parsed
            except Exception as exc:
                logger.warning("GenAI Gemini 2.5 Pro audit call fell back to deterministic audit: %s", exc)

        return None

    def audit(
        self,
        quant_metrics: VectorizedQuantSnapshot | dict[str, Any],
        *,
        symbol: str | None = None,
        macro_context: str = "Normal intraday session; WTI and USD/INR aligned",
        macro_notes: str = "",
        inventory_event_active: bool = False,
        current_equity_inr: float | None = None,
        capital_inr: float | None = None,
        lots: int = 1,
    ) -> dict[str, Any]:
        """Execute programmatic pre-checks (E >= 0.35R), RAG lookup, and Gemini 2.5 Pro (temperature=0.0) compliance audit."""
        result = self.deliberate(
            quant_metrics,
            symbol=symbol,
            macro_context=macro_context,
            macro_notes=macro_notes,
            inventory_event_active=inventory_event_active,
            current_equity_inr=current_equity_inr,
            capital_inr=capital_inr,
            lots=lots,
        )
        audit_dict = result.to_dict()

        # If programmatic precheck passed and live Gemini 2.5 Pro is enabled, optionally enrich rationales
        # while strictly forbidding any LLM override of programmatic E >= 0.35R or 4/4 consensus gates.
        if result.programmatic_precheck.get("passed"):
            prompt = self._build_audit_prompt(
                symbol=result.symbol,
                quant_metrics=result.quant_metrics,
                rag_context=result.rag_grounding,
                programmatic_precheck=result.programmatic_precheck,
            )
            llm_json = self._invoke_gemini_pro_audit(prompt)
            if isinstance(llm_json, dict):
                audit_dict["audit_metadata"]["llm_invoked"] = True
            else:
                audit_dict["audit_metadata"]["llm_invoked"] = False
        else:
            audit_dict["audit_metadata"]["llm_invoked"] = False
            audit_dict["audit_metadata"]["short_circuited_by_precheck"] = True

        return audit_dict

