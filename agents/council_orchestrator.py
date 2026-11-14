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

from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Final, Literal

from core.contracts import get_contract_specs, normalize_base_symbol
from quant_engine import MIN_EXPECTANCY_R, QuantEngine, VectorizedQuantSnapshot
from rag_knowledge import MCXRAGKnowledgeBase
from services.redis_client import INITIAL_PAPER_CAPITAL_INR

VoteDecision = Literal["APPROVE", "REJECT"]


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

    def to_dict(self) -> dict[str, Any]:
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
            "quant_metrics": self.quant_metrics,
            "execution_plan": self.execution_plan.to_dict(),
            "agent_votes": [v.to_dict() for v in self.agent_votes],
            "rag_grounding": self.rag_grounding,
            "summary_rationale": self.summary_rationale,
            "deliberated_at": self.deliberated_at,
        }


def _normalize_quant_dict(metrics: VectorizedQuantSnapshot | dict[str, Any]) -> dict[str, Any]:
    if hasattr(metrics, "to_dict") and callable(metrics.to_dict):
        return metrics.to_dict()
    if is_dataclass(metrics) and not isinstance(metrics, type):
        return asdict(metrics)
    if isinstance(metrics, dict):
        return dict(metrics)
    raise TypeError(f"Unsupported quant metrics type: {type(metrics)!r}")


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

        has_structural_edge = (
            trend_bias in ("BULLISH", "BEARISH")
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
            },
            rationale=rationale,
        )


class RiskManagerAgent:
    """Agent 2 — Enforces capital preservation on the ₹20,000 baseline and validates E >= 0.35R."""

    role: Final[str] = "Risk Manager"

    def __init__(
        self,
        *,
        capital_baseline_inr: Decimal = INITIAL_PAPER_CAPITAL_INR,
        min_expectancy_r: float = MIN_EXPECTANCY_R,
        max_capital_risk_fraction: float = 0.20,
    ) -> None:
        self.capital_baseline_inr = float(capital_baseline_inr)
        self.min_expectancy_r = min_expectancy_r
        self.max_capital_risk_fraction = max_capital_risk_fraction

    def evaluate(
        self,
        quant_metrics: dict[str, Any],
        *,
        symbol: str,
        current_equity_inr: float | None = None,
        lots: int = 1,
    ) -> AgentVote:
        spec = get_contract_specs(symbol)
        multiplier = float(spec["pnl_multiplier"])
        equity = float(current_equity_inr if current_equity_inr is not None else self.capital_baseline_inr)

        entry_price = float(quant_metrics.get("entry_price", quant_metrics.get("latest_close", 0.0)))
        stop_loss = float(quant_metrics.get("stop_loss", 0.0))
        target_price = float(quant_metrics.get("target_price", 0.0))
        expectancy_r = float(quant_metrics.get("expectancy_r", 0.0))
        rr_ratio = float(quant_metrics.get("reward_to_risk_ratio", 0.0))
        win_prob = float(quant_metrics.get("win_probability", 0.0))

        risk_points = abs(entry_price - stop_loss)
        trade_risk_inr = round(risk_points * multiplier * lots, 2)
        max_allowed_risk_inr = round(equity * self.max_capital_risk_fraction, 2)

        passes_expectancy = expectancy_r >= (self.min_expectancy_r - 1e-9)
        passes_capital_cap = 0.0 < trade_risk_inr <= max_allowed_risk_inr
        approved = bool(passes_expectancy and passes_capital_cap)
        vote: VoteDecision = "APPROVE" if approved else "REJECT"

        reasons: list[str] = []
        if not passes_expectancy:
            reasons.append(f"expectancy {expectancy_r:.3f}R < required {self.min_expectancy_r:.2f}R")
        if not passes_capital_cap:
            reasons.append(
                f"trade risk ₹{trade_risk_inr:,.2f} exceeds {self.max_capital_risk_fraction:.0%} "
                f"cap (₹{max_allowed_risk_inr:,.2f}) on ₹{equity:,.2f} equity"
            )

        if approved:
            rationale = (
                f"Risk Manager APPROVED: E={expectancy_r:.3f}R (>= {self.min_expectancy_r:.2f}R), "
                f"R:R={rr_ratio:.2f}, trade risk ₹{trade_risk_inr:,.2f} within ₹{max_allowed_risk_inr:,.2f} limit "
                f"on ₹{equity:,.2f} baseline."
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
                "trade_risk_inr": trade_risk_inr,
                "max_allowed_risk_inr": max_allowed_risk_inr,
                "equity_baseline_inr": equity,
            },
            rationale=rationale,
        )


class MacroRAGStrategistAgent:
    """Agent 3 — Ingests vector-retrieved historical context from `rag_knowledge.py`."""

    role: Final[str] = "Macro & RAG Strategist"

    def evaluate(
        self,
        quant_metrics: dict[str, Any],
        rag_grounding: dict[str, Any],
        *,
        inventory_event_active: bool = False,
    ) -> AgentVote:
        composite_win_rate = float(rag_grounding.get("composite_historical_win_rate", 0.0))
        composite_exp_r = float(rag_grounding.get("composite_historical_expectancy_r", 0.0))
        regime_match = rag_grounding.get("historical_regime_match") or {}
        cpr_study = rag_grounding.get("cpr_compression_study") or {}
        opec_pattern = rag_grounding.get("opec_inventory_pattern") or {}

        regime_win_rate = float(regime_match.get("historical_win_rate", 0.50))
        regime_exp_r = float(regime_match.get("avg_expectancy_r", 0.0))

        # Reject if the matched historical volatility regime has negative expectancy (e.g., ROTATIONAL_CHOP)
        # or if an unscheduled/imminent EIA/OPEC inventory whip-saw window is active.
        approved = bool(
            not inventory_event_active
            and regime_exp_r >= 0.35
            and composite_exp_r >= 0.35
            and regime_win_rate >= 0.50
            and str(quant_metrics.get("signal", "NO_TRADE")) in ("LONG", "SHORT")
        )
        vote: VoteDecision = "APPROVE" if approved else "REJECT"

        if approved:
            rationale = (
                f"RAG Grounding APPROVED ({rag_grounding.get('vertex_region', 'asia-south1')} / "
                f"{rag_grounding.get('embedding_model', 'text-embedding-004')}): "
                f"matched '{regime_match.get('title', 'Historical Regime')}' "
                f"(historical win rate={regime_win_rate:.0%}, avg E={regime_exp_r:+.2f}R; "
                f"CPR study='{cpr_study.get('title', '')}'; macro='{opec_pattern.get('title', '')}')."
            )
        elif inventory_event_active:
            rationale = (
                "Macro & RAG Strategist VETO: Active EIA/OPEC+ inventory release window detected; "
                "historical pattern guardrail blocks pre-release whip-saw entries."
            )
        else:
            rationale = (
                f"Macro & RAG Strategist VETO: historical regime '{regime_match.get('title', 'Chop')}' "
                f"shows unfavorable expectancy ({regime_exp_r:+.2f}R, win rate {regime_win_rate:.0%})."
            )

        return AgentVote(
            agent_role=self.role,
            vote=vote,
            approved=approved,
            confidence=round(composite_win_rate, 4) if approved else 0.30,
            metrics_evaluated={
                "composite_historical_win_rate": composite_win_rate,
                "composite_historical_expectancy_r": composite_exp_r,
                "inventory_event_active": inventory_event_active,
                "regime_doc_id": regime_match.get("doc_id"),
                "cpr_doc_id": cpr_study.get("doc_id"),
                "opec_doc_id": opec_pattern.get("doc_id"),
            },
            rationale=rationale,
        )


class ExecutionSpecialistAgent:
    """Agent 4 — Computes precise entry, stop-loss, and multi-stage take-profit levels."""

    role: Final[str] = "Execution Specialist"

    def evaluate(
        self,
        quant_metrics: dict[str, Any],
        *,
        symbol: str,
        lots: int = 1,
    ) -> tuple[AgentVote, ExecutionPlan]:
        spec = get_contract_specs(symbol)
        multiplier = float(spec["pnl_multiplier"])
        signal = str(quant_metrics.get("signal", "NO_TRADE")).upper()
        entry_price = float(quant_metrics.get("entry_price", quant_metrics.get("latest_close", 0.0)))
        stop_loss = float(quant_metrics.get("stop_loss", 0.0))
        target_price = float(quant_metrics.get("target_price", 0.0))

        risk_points = round(abs(entry_price - stop_loss), 4)
        reward_points_t2 = round(abs(target_price - entry_price), 4)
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

        total_risk_inr = round(risk_points * multiplier * lots, 2)
        projected_reward_inr_t2 = round(t2_pts * multiplier * lots, 2)

        plan = ExecutionPlan(
            symbol=spec.symbol,
            direction=direction,
            lots=lots if approved else 0,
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
                f"Execution Plan READY ({direction} {lots} lot {spec.symbol}): "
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

    Enforces a strict 100% unanimous consensus requirement (4/4 agents voting "APPROVE")
    before issuing an "APPROVE" trade signal.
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
        max_capital_risk_fraction: float = 0.20,
    ) -> None:
        self.rag_kb = (
            rag_knowledge_base
            or rag_knowledge
            or MCXRAGKnowledgeBase(project_id=project_id, location=location)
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

    def deliberate(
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
    ) -> ConsensusDeliberationResult:
        """Run all 4 specialist agents and enforce 100% unanimous consensus for trade approval."""
        q_dict = _normalize_quant_dict(quant_metrics)
        resolved_symbol = normalize_base_symbol(symbol or str(q_dict.get("symbol", "CRUDEOIL")))
        effective_macro = macro_notes if macro_notes else macro_context
        effective_equity = (
            current_equity_inr
            if current_equity_inr is not None
            else (capital_inr if capital_inr is not None else self.capital_baseline_inr)
        )

        # 1. Retrieve RAG grounding from Vertex AI (`asia-south1` / `text-embedding-004`)
        rag_grounding = self.rag_kb.query_rag_grounding_bundle(
            q_dict,
            macro_context=effective_macro,
        )

        # 2. Run the 4 specialized council agents
        quant_vote = self.quant_analyst.evaluate(q_dict)
        risk_vote = self.risk_manager.evaluate(
            q_dict,
            symbol=resolved_symbol,
            current_equity_inr=effective_equity,
            lots=lots,
        )
        macro_vote = self.macro_rag_strategist.evaluate(
            q_dict,
            rag_grounding,
            inventory_event_active=inventory_event_active,
        )
        exec_vote, exec_plan = self.execution_specialist.evaluate(
            q_dict,
            symbol=resolved_symbol,
            lots=lots,
        )

        votes = [quant_vote, risk_vote, macro_vote, exec_vote]
        approve_count = sum(1 for v in votes if v.approved and v.vote == "APPROVE")
        total_agents = len(votes)
        approval_ratio = round(approve_count / total_agents, 4)

        # Strict 100% unanimous consensus gate
        unanimous = approve_count == total_agents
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
            summary_rationale = (
                f"CONSENSUS REJECTED ({approve_count}/{total_agents} approved; 100% required). "
                f"Vetoes -> {' | '.join(dissenting)}"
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
        """Compute quantitative metrics via `QuantEngine` and run the 4-agent consensus deliberation."""
        base_symbol = normalize_base_symbol(symbol)
        quant = QuantEngine(symbol=base_symbol)
        snapshot = quant.evaluate_frame(candle_df, symbol=base_symbol)
        return self.deliberate(
            snapshot,
            symbol=base_symbol,
            macro_context=macro_context,
            inventory_event_active=inventory_event_active,
            current_equity_inr=current_equity_inr,
            lots=lots,
        )
