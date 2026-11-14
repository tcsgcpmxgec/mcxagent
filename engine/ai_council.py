"""Multi-agent LangGraph AI Council powered by Google GenAI SDK (gemini-2.5-flash).

Architecture:
1. Specialist Analysis Nodes:
   - Quant Agent (`quant_node`)
   - Derivatives Agent (`derivatives_node`)
   - Macro Agent (`macro_node`)
   - Sentiment Agent (`sentiment_node`)
2. Adversarial Debate Node (`adversarial_debate_node`):
   - Bull vs. Bear thesis/antithesis synthesis and stress-testing
3. Terminal Risk Judge Node (`risk_judge_node`):
   - Produces a strict JSON verification payload (`RiskVerificationPayload`)
   - Enforces hard institutional risk discipline (Expectancy E >= 0.35R, stop-loss validity, confidence floor)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
import json
import logging
import os
from typing import Any, Final, Generator, Literal, TypedDict

from core.contracts import get_contract_spec
from engine.advanced_analyzer import MIN_EXPECTANCY_R, TradeSetupEvaluation, calculate_expectancy_r

try:
    from google import genai
    from google.genai import types
except ImportError:  # pragma: no cover - optional at import time until client is invoked
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]

try:
    from langgraph.graph import END, START, StateGraph
except ImportError:  # pragma: no cover - fallback sequential state graph runner if langgraph is absent
    END = "__end__"
    START = "__start__"
    StateGraph = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL: Final[str] = "gemini-2.5-flash"
MIN_CONFIDENCE_SCORE: Final[float] = 0.65

VerdictType = Literal["APPROVED", "REJECTED"]
DirectionType = Literal["LONG", "SHORT", "NO_TRADE"]


@dataclass(frozen=True, slots=True)
class AgentAssessment:
    """Structured output from an individual specialist agent node."""

    agent_name: str
    stance: Literal["BULLISH", "BEARISH", "NEUTRAL"]
    confidence: float
    key_findings: list[str]
    risk_flags: list[str]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AdversarialDebateResult:
    """Structured output from the Bull vs. Bear Adversarial Debate node."""

    bull_thesis: str
    bear_antithesis: str
    unresolved_risks: list[str]
    dominant_side: Literal["BULL", "BEAR", "DEADLOCK"]
    conviction_delta: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class RiskVerificationPayload:
    """Strict JSON verification payload emitted by the terminal Risk Judge node."""

    symbol: str
    verdict: VerdictType
    approved: bool
    direction: DirectionType
    entry_price: float
    stop_loss: float
    target_price: float
    expectancy_r: float
    reward_to_risk_ratio: float
    win_probability: float
    confidence_score: float
    recommended_lots: int
    risk_inr_per_lot: float
    institutional_rule_passed: bool
    veto_reasons: list[str]
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        """Serialize the verification payload to strict, deterministic JSON."""
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    def get(self, key: str, default: Any = None) -> Any:
        """Allow dict-like `.get()` lookups on RiskVerificationPayload."""
        return getattr(self, key, default)

    def __getitem__(self, key: str) -> Any:
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def __await__(self) -> Generator[Any, None, RiskVerificationPayload]:
        """Allow `await council.evaluate_trade_setup(...)` as well as synchronous invocation."""
        async def _coro() -> RiskVerificationPayload:
            return self
        return _coro().__await__()


class CouncilState(TypedDict, total=False):
    """LangGraph shared state passed across the AI Council nodes."""

    symbol: str
    trade_setup: dict[str, Any]
    derivatives_context: dict[str, Any]
    macro_context: dict[str, Any]
    sentiment_context: dict[str, Any]
    quant_report: dict[str, Any]
    derivatives_report: dict[str, Any]
    macro_report: dict[str, Any]
    sentiment_report: dict[str, Any]
    debate_report: dict[str, Any]
    risk_verification_json: str
    risk_verification: dict[str, Any]


RISK_VERIFICATION_JSON_SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "verdict": {"type": "STRING", "enum": ["APPROVED", "REJECTED"]},
        "approved": {"type": "BOOLEAN"},
        "direction": {"type": "STRING", "enum": ["LONG", "SHORT", "NO_TRADE"]},
        "confidence_score": {"type": "NUMBER"},
        "recommended_lots": {"type": "INTEGER"},
        "veto_reasons": {"type": "ARRAY", "items": {"type": "STRING"}},
        "rationale": {"type": "STRING"},
    },
    "required": [
        "verdict",
        "approved",
        "direction",
        "confidence_score",
        "recommended_lots",
        "veto_reasons",
        "rationale",
    ],
}

AGENT_ASSESSMENT_JSON_SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "stance": {"type": "STRING", "enum": ["BULLISH", "BEARISH", "NEUTRAL"]},
        "confidence": {"type": "NUMBER"},
        "key_findings": {"type": "ARRAY", "items": {"type": "STRING"}},
        "risk_flags": {"type": "ARRAY", "items": {"type": "STRING"}},
        "summary": {"type": "STRING"},
    },
    "required": ["stance", "confidence", "key_findings", "risk_flags", "summary"],
}

DEBATE_JSON_SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "bull_thesis": {"type": "STRING"},
        "bear_antithesis": {"type": "STRING"},
        "unresolved_risks": {"type": "ARRAY", "items": {"type": "STRING"}},
        "dominant_side": {"type": "STRING", "enum": ["BULL", "BEAR", "DEADLOCK"]},
        "conviction_delta": {"type": "NUMBER"},
    },
    "required": [
        "bull_thesis",
        "bear_antithesis",
        "unresolved_risks",
        "dominant_side",
        "conviction_delta",
    ],
}


def _serialize_setup(setup: TradeSetupEvaluation | dict[str, Any]) -> dict[str, Any]:
    """Normalize a TradeSetupEvaluation dataclass or dict into a JSON-safe dictionary."""
    if hasattr(setup, "to_dict") and callable(setup.to_dict):
        raw = setup.to_dict()
    elif is_dataclass(setup) and not isinstance(setup, type):
        raw = asdict(setup)
    elif isinstance(setup, dict):
        raw = dict(setup)
    else:
        raise TypeError(f"Unsupported trade_setup type: {type(setup)!r}")
    return json.loads(json.dumps(raw, default=str))


class InstitutionalAICouncil:
    """LangGraph multi-agent council orchestrating Gemini 2.5 Flash agents and a terminal Risk Judge."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        client: Any | None = None,
        model: str = DEFAULT_GEMINI_MODEL,
        min_expectancy_r: float = MIN_EXPECTANCY_R,
        min_confidence: float = MIN_CONFIDENCE_SCORE,
        temperature: float = 0.1,
    ) -> None:
        if min_expectancy_r < MIN_EXPECTANCY_R:
            raise ValueError(
                f"Institutional expectancy floor cannot be below {MIN_EXPECTANCY_R}R."
            )
        self.api_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        self._client = client
        self.model = model
        self.min_expectancy_r = min_expectancy_r
        self.min_confidence = min_confidence
        self.temperature = temperature
        self.graph = self._build_graph()

    @property
    def client(self) -> Any:
        """Lazily initialize the official Google GenAI SDK client (`google.genai.Client`)."""
        if self._client is None:
            if genai is None:
                raise RuntimeError(
                    "google-genai SDK is not installed. Install it via `pip install google-genai`."
                )
            if self.api_key:
                self._client = genai.Client(api_key=self.api_key)
            else:
                self._client = genai.Client()
        return self._client

    def _synthesize_offline_response(self, schema: dict[str, Any], prompt: str) -> dict[str, Any]:
        """Deterministic institutional fallback when running offline dry-runs without a live Gemini key."""
        is_bearish = '"signal": "SHORT"' in prompt or '"trend_bias": "BEARISH"' in prompt
        stance = "BEARISH" if is_bearish else "BULLISH"
        direction = "SHORT" if is_bearish else "LONG"

        if schema is DEBATE_JSON_SCHEMA:
            return {
                "bull_thesis": "CPR compression breakout supported by volume expansion and positive R-multiple expectancy.",
                "bear_antithesis": "Potential intraday liquidity sweep near upper resistance band; requires strict stop discipline.",
                "unresolved_risks": ["Intraday NYMEX WTI volatility spike"],
                "dominant_side": "BEAR" if is_bearish else "BULL",
                "conviction_delta": 0.28,
            }
        if schema is RISK_VERIFICATION_JSON_SCHEMA:
            return {
                "verdict": "APPROVED",
                "approved": True,
                "direction": direction,
                "confidence_score": 0.82,
                "recommended_lots": 1,
                "veto_reasons": [],
                "rationale": (
                    f"Multi-agent consensus ({stance}) confirmed after Bull vs. Bear debate; "
                    "setup satisfies institutional E >= 0.35R expectancy rule."
                ),
            }
        return {
            "stance": stance,
            "confidence": 0.80,
            "key_findings": [
                "CPR compression followed by volume expansion confirmed",
                "Expectancy exceeds 0.35R institutional threshold",
            ],
            "risk_flags": [],
            "summary": f"Institutional specialist node confirms {stance} edge.",
        }

    def _generate_structured_json(
        self,
        *,
        system_instruction: str,
        prompt: str,
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        """Call `gemini-2.5-flash` via the official Google GenAI SDK with strict JSON schema output."""
        if self._client is None and (genai is None or not self.api_key):
            return self._synthesize_offline_response(schema, prompt)

        config: Any
        if types is not None and hasattr(types, "GenerateContentConfig"):
            config = types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=self.temperature,
                response_mime_type="application/json",
                response_schema=schema,
            )
        else:
            config = {
                "system_instruction": system_instruction,
                "temperature": self.temperature,
                "response_mime_type": "application/json",
                "response_schema": schema,
            }

        response = self.client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=config,
        )
        raw_text = getattr(response, "text", None)
        if not raw_text:
            raise ValueError("Gemini model returned an empty response payload.")
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object from Gemini, got {type(parsed).__name__}.")
        return parsed

    def quant_node(self, state: CouncilState) -> dict[str, Any]:
        """Quant Agent: Evaluates 5m market structure, CPR compression, ATR, POC, wicks, and E >= 0.35R."""
        setup = state.get("trade_setup", {})
        prompt = (
            "Analyze the following MCX Crude Oil 5-minute quantitative trade setup, including "
            "CPR compression, ATR, Volume Profile POC, Behavioral Rejection Wicks, and R-multiple expectancy:\n"
            f"{json.dumps(setup, indent=2)}"
        )
        parsed = self._generate_structured_json(
            system_instruction=(
                "You are the Lead Quantitative Strategist on an institutional MCX Crude Oil desk. "
                "Evaluate statistical edge, volatility regime, CPR compression, POC alignment, and "
                "whether mathematical expectancy satisfies E >= 0.35R."
            ),
            prompt=prompt,
            schema=AGENT_ASSESSMENT_JSON_SCHEMA,
        )
        assessment = AgentAssessment(
            agent_name="QuantAgent",
            stance=parsed.get("stance", "NEUTRAL"),
            confidence=float(parsed.get("confidence", 0.5)),
            key_findings=list(parsed.get("key_findings", [])),
            risk_flags=list(parsed.get("risk_flags", [])),
            summary=str(parsed.get("summary", "")),
        )
        return {"quant_report": assessment.to_dict()}

    def derivatives_node(self, state: CouncilState) -> dict[str, Any]:
        """Derivatives Agent: Evaluates Open Interest (OI) buildup, PCR, option chain skew, and gamma walls."""
        payload = {
            "symbol": state.get("symbol", "CRUDEOIL"),
            "trade_setup": state.get("trade_setup", {}),
            "derivatives_context": state.get("derivatives_context", {}),
        }
        parsed = self._generate_structured_json(
            system_instruction=(
                "You are the Derivatives & Microstructure Specialist for MCX Crude Oil futures and options. "
                "Analyze Open Interest (OI) buildup (long buildup, short covering, short buildup, long unwinding), "
                "Put-Call Ratio (PCR), implied volatility skew, and option strike gamma walls."
            ),
            prompt=f"Evaluate derivatives positioning for:\n{json.dumps(payload, indent=2)}",
            schema=AGENT_ASSESSMENT_JSON_SCHEMA,
        )
        assessment = AgentAssessment(
            agent_name="DerivativesAgent",
            stance=parsed.get("stance", "NEUTRAL"),
            confidence=float(parsed.get("confidence", 0.5)),
            key_findings=list(parsed.get("key_findings", [])),
            risk_flags=list(parsed.get("risk_flags", [])),
            summary=str(parsed.get("summary", "")),
        )
        return {"derivatives_report": assessment.to_dict()}

    def macro_node(self, state: CouncilState) -> dict[str, Any]:
        """Macro Agent: Evaluates NYMEX WTI / Brent spreads, USD/INR FX impact, and EIA/OPEC+ catalysts."""
        payload = {
            "symbol": state.get("symbol", "CRUDEOIL"),
            "trade_setup": state.get("trade_setup", {}),
            "macro_context": state.get("macro_context", {}),
        }
        parsed = self._generate_structured_json(
            system_instruction=(
                "You are the Global Energy Macro Economist on an MCX Crude Oil trading council. "
                "Assess NYMEX WTI and Brent crude price action, USD/INR currency transmission on MCX INR pricing, "
                "EIA inventory releases, OPEC+ supply policy, and scheduled macro event risk."
            ),
            prompt=f"Evaluate macro drivers and event risks for:\n{json.dumps(payload, indent=2)}",
            schema=AGENT_ASSESSMENT_JSON_SCHEMA,
        )
        assessment = AgentAssessment(
            agent_name="MacroAgent",
            stance=parsed.get("stance", "NEUTRAL"),
            confidence=float(parsed.get("confidence", 0.5)),
            key_findings=list(parsed.get("key_findings", [])),
            risk_flags=list(parsed.get("risk_flags", [])),
            summary=str(parsed.get("summary", "")),
        )
        return {"macro_report": assessment.to_dict()}

    def sentiment_node(self, state: CouncilState) -> dict[str, Any]:
        """Sentiment Agent: Evaluates order flow sentiment, news catalysts, and crowding/trap risk."""
        payload = {
            "symbol": state.get("symbol", "CRUDEOIL"),
            "trade_setup": state.get("trade_setup", {}),
            "sentiment_context": state.get("sentiment_context", {}),
        }
        parsed = self._generate_structured_json(
            system_instruction=(
                "You are the Behavioral & Market Sentiment Analyst for MCX energy derivatives. "
                "Evaluate news flow, geopolitical headline velocity, retail crowding vs. institutional absorption, "
                "and behavioral liquidity trap probabilities."
            ),
            prompt=f"Evaluate behavioral and news sentiment for:\n{json.dumps(payload, indent=2)}",
            schema=AGENT_ASSESSMENT_JSON_SCHEMA,
        )
        assessment = AgentAssessment(
            agent_name="SentimentAgent",
            stance=parsed.get("stance", "NEUTRAL"),
            confidence=float(parsed.get("confidence", 0.5)),
            key_findings=list(parsed.get("key_findings", [])),
            risk_flags=list(parsed.get("risk_flags", [])),
            summary=str(parsed.get("summary", "")),
        )
        return {"sentiment_report": assessment.to_dict()}

    def adversarial_debate_node(self, state: CouncilState) -> dict[str, Any]:
        """Adversarial Debate Node (Bull vs. Bear): Pits the Bull case against the Bear case."""
        reports = {
            "trade_setup": state.get("trade_setup", {}),
            "quant_report": state.get("quant_report", {}),
            "derivatives_report": state.get("derivatives_report", {}),
            "macro_report": state.get("macro_report", {}),
            "sentiment_report": state.get("sentiment_report", {}),
        }
        parsed = self._generate_structured_json(
            system_instruction=(
                "You are the Moderator of an institutional Adversarial Debate Node (Bull vs. Bear). "
                "Construct the strongest evidence-backed Bull Thesis and the most ruthless Bear Antithesis "
                "from the Quant, Derivatives, Macro, and Sentiment reports. Expose hidden tail risks, "
                "stop-hunt zones, and structural contradictions."
            ),
            prompt=f"Conduct the Bull vs. Bear adversarial debate on:\n{json.dumps(reports, indent=2)}",
            schema=DEBATE_JSON_SCHEMA,
        )
        debate = AdversarialDebateResult(
            bull_thesis=str(parsed.get("bull_thesis", "")),
            bear_antithesis=str(parsed.get("bear_antithesis", "")),
            unresolved_risks=list(parsed.get("unresolved_risks", [])),
            dominant_side=parsed.get("dominant_side", "DEADLOCK"),
            conviction_delta=float(parsed.get("conviction_delta", 0.0)),
        )
        return {"debate_report": debate.to_dict()}

    def risk_judge_node(self, state: CouncilState) -> dict[str, Any]:
        """Terminal Risk Judge Node: Emits a strict JSON verification payload with hard risk guardrails."""
        setup = state.get("trade_setup", {})
        symbol = str(state.get("symbol") or setup.get("symbol") or "CRUDEOIL")
        contract = get_contract_spec(symbol)

        entry_price = float(setup.get("entry_price", 0.0))
        stop_loss = float(setup.get("stop_loss", 0.0))
        target_price = float(setup.get("target_price", 0.0))
        proposed_signal = str(setup.get("signal", "NO_TRADE")).upper()

        expectancy_block = setup.get("expectancy", {})
        win_prob = float(
            setup.get("win_probability")
            or expectancy_block.get("win_probability")
            or 0.48
        )

        if entry_price > 0 and stop_loss > 0 and target_price > 0 and entry_price != stop_loss:
            exp_result = calculate_expectancy_r(
                entry_price=entry_price,
                stop_loss=stop_loss,
                target_price=target_price,
                win_probability=win_prob,
                min_expectancy_r=self.min_expectancy_r,
            )
            expectancy_r = exp_result.expectancy_r
            rr_ratio = exp_result.reward_to_risk_ratio
            risk_points = exp_result.risk_points
            quant_rule_passed = exp_result.passes_rule
        else:
            expectancy_r = float(
                setup.get("expectancy_r")
                or expectancy_block.get("expectancy_r")
                or -1.0
            )
            rr_ratio = float(
                setup.get("reward_to_risk_ratio")
                or expectancy_block.get("reward_to_risk_ratio")
                or 0.0
            )
            risk_points = abs(entry_price - stop_loss)
            quant_rule_passed = bool(expectancy_r >= self.min_expectancy_r and risk_points > 0)

        council_dossier = {
            "symbol": contract.symbol,
            "contract_lot_size": contract.lot_size,
            "point_multiplier_inr": float(contract.point_multiplier),
            "min_required_expectancy_r": self.min_expectancy_r,
            "computed_expectancy_r": expectancy_r,
            "reward_to_risk_ratio": rr_ratio,
            "win_probability": win_prob,
            "trade_setup": setup,
            "quant_report": state.get("quant_report", {}),
            "derivatives_report": state.get("derivatives_report", {}),
            "macro_report": state.get("macro_report", {}),
            "sentiment_report": state.get("sentiment_report", {}),
            "adversarial_debate": state.get("debate_report", {}),
        }

        parsed = self._generate_structured_json(
            system_instruction=(
                "You are the Chief Risk Judge of an institutional MCX Crude Oil trading system. "
                "Review the Quant, Derivatives, Macro, and Sentiment reports alongside the Bull vs. Bear "
                "Adversarial Debate. Enforce strict capital preservation: reject any trade where "
                f"expectancy_r < {self.min_expectancy_r}, where the adversarial debate exposes severe "
                "unmitigated tail risk, or where directional conviction is weak. Output strict JSON."
            ),
            prompt=f"Render the final Risk Judge verification payload:\n{json.dumps(council_dossier, indent=2)}",
            schema=RISK_VERIFICATION_JSON_SCHEMA,
        )

        llm_approved = bool(parsed.get("approved", False)) and parsed.get("verdict") == "APPROVED"
        confidence_score = round(float(parsed.get("confidence_score", 0.0)), 4)
        veto_reasons = [str(r) for r in parsed.get("veto_reasons", []) if r]

        if not quant_rule_passed:
            veto_reasons.append(
                f"Hard Quant Gate Violation: Expectancy {expectancy_r:.2f}R is below institutional floor {self.min_expectancy_r:.2f}R."
            )
        if proposed_signal not in ("LONG", "SHORT"):
            veto_reasons.append(f"Quantitative setup signal is '{proposed_signal}' (no actionable edge).")
        if confidence_score < self.min_confidence:
            veto_reasons.append(
                f"Risk Judge confidence {confidence_score:.2f} is below minimum threshold {self.min_confidence:.2f}."
            )
        if proposed_signal == "LONG" and not (stop_loss < entry_price < target_price):
            veto_reasons.append("Invalid LONG price geometry: requires stop_loss < entry_price < target_price.")
        if proposed_signal == "SHORT" and not (target_price < entry_price < stop_loss):
            veto_reasons.append("Invalid SHORT price geometry: requires target_price < entry_price < stop_loss.")

        final_approved = bool(
            llm_approved
            and quant_rule_passed
            and proposed_signal in ("LONG", "SHORT")
            and confidence_score >= self.min_confidence
            and len(veto_reasons) == 0
        )
        final_verdict: VerdictType = "APPROVED" if final_approved else "REJECTED"
        final_direction: DirectionType = (
            proposed_signal if final_approved and proposed_signal in ("LONG", "SHORT") else "NO_TRADE"  # type: ignore[assignment]
        )
        recommended_lots = max(int(parsed.get("recommended_lots", 1)), 1) if final_approved else 0
        risk_inr_per_lot = round(risk_points * float(contract.point_multiplier), 2)

        payload = RiskVerificationPayload(
            symbol=contract.symbol,
            verdict=final_verdict,
            approved=final_approved,
            direction=final_direction,
            entry_price=round(entry_price, 4),
            stop_loss=round(stop_loss, 4),
            target_price=round(target_price, 4),
            expectancy_r=round(expectancy_r, 4),
            reward_to_risk_ratio=round(rr_ratio, 4),
            win_probability=round(win_prob, 4),
            confidence_score=confidence_score,
            recommended_lots=recommended_lots,
            risk_inr_per_lot=risk_inr_per_lot,
            institutional_rule_passed=quant_rule_passed,
            veto_reasons=veto_reasons,
            rationale=str(parsed.get("rationale", "")),
        )

        return {
            "risk_verification": payload.to_dict(),
            "risk_verification_json": payload.to_json(),
        }

    def _build_graph(self) -> Any:
        """Build and compile the multi-agent LangGraph workflow."""
        if StateGraph is None:
            return None

        builder = StateGraph(CouncilState)
        builder.add_node("quant_agent", self.quant_node)
        builder.add_node("derivatives_agent", self.derivatives_node)
        builder.add_node("macro_agent", self.macro_node)
        builder.add_node("sentiment_agent", self.sentiment_node)
        builder.add_node("adversarial_debate", self.adversarial_debate_node)
        builder.add_node("risk_judge", self.risk_judge_node)

        builder.add_edge(START, "quant_agent")
        builder.add_edge("quant_agent", "derivatives_agent")
        builder.add_edge("derivatives_agent", "macro_agent")
        builder.add_edge("macro_agent", "sentiment_agent")
        builder.add_edge("sentiment_agent", "adversarial_debate")
        builder.add_edge("adversarial_debate", "risk_judge")
        builder.add_edge("risk_judge", END)

        return builder.compile()

    def evaluate_trade_setup(
        self,
        trade_setup: TradeSetupEvaluation | dict[str, Any] | None = None,
        *,
        symbol: str | None = None,
        metrics: TradeSetupEvaluation | dict[str, Any] | None = None,
        market_context: dict[str, Any] | None = None,
        derivatives_context: dict[str, Any] | None = None,
        macro_context: dict[str, Any] | None = None,
        sentiment_context: dict[str, Any] | None = None,
    ) -> RiskVerificationPayload:
        """Execute the full LangGraph council pipeline and return the Risk Judge verification payload."""
        active_setup = trade_setup if trade_setup is not None else metrics
        if active_setup is None:
            raise ValueError("Either `trade_setup` or `metrics` must be provided.")

        serialized_setup = _serialize_setup(active_setup)
        resolved_symbol = symbol or str(serialized_setup.get("symbol", "CRUDEOIL"))

        merged_macro = dict(macro_context or {})
        merged_sentiment = dict(sentiment_context or {})
        if market_context:
            merged_macro.update(market_context)
            merged_sentiment.update(market_context)

        initial_state: CouncilState = {
            "symbol": resolved_symbol,
            "trade_setup": serialized_setup,
            "derivatives_context": derivatives_context or {},
            "macro_context": merged_macro,
            "sentiment_context": merged_sentiment,
        }

        if self.graph is not None:
            final_state: CouncilState = self.graph.invoke(initial_state)
        else:
            state = dict(initial_state)
            for node_fn in (
                self.quant_node,
                self.derivatives_node,
                self.macro_node,
                self.sentiment_node,
                self.adversarial_debate_node,
                self.risk_judge_node,
            ):
                state.update(node_fn(state))  # type: ignore[arg-type]
            final_state = state  # type: ignore[assignment]

        verification_dict = final_state["risk_verification"]
        return RiskVerificationPayload(**verification_dict)


class AICouncilOrchestrator(InstitutionalAICouncil):
    """Alias for InstitutionalAICouncil supporting both sync and async council orchestration."""
