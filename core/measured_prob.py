"""Win rates counted from closed paper trades per setup (regime + side). Never invented.

`MeasuredRates.get(key)` returns (win_rate, n) only when n >= min_trades; otherwise None, and the caller
must NOT pretend to know a probability (the gate then uses plain pass/fail rules).
A win is a trade closed with a positive R after costs.
"""

from __future__ import annotations

from typing import Any


def setup_key(regime: str | None, side: str | None) -> str:
    return f"{regime or '?'}|{side or '?'}"


class MeasuredRates:
    def __init__(self, min_trades: int = 30) -> None:
        self.min_trades = int(min_trades)
        self._n: dict[str, int] = {}
        self._wins: dict[str, int] = {}

    def add(self, key: str, r: float) -> None:
        self._n[key] = self._n.get(key, 0) + 1
        if r > 0:
            self._wins[key] = self._wins.get(key, 0) + 1

    def count(self, key: str) -> int:
        return self._n.get(key, 0)

    def get(self, key: str) -> tuple[float, int] | None:
        n = self._n.get(key, 0)
        if n < self.min_trades:
            return None
        return self._wins.get(key, 0) / n, n

    def summary(self) -> dict[str, dict[str, Any]]:
        return {k: {"n": n, "win_rate": round(self._wins.get(k, 0) / n, 4), "enough": n >= self.min_trades}
                for k, n in sorted(self._n.items())}

    @classmethod
    def from_closed_trades(cls, trades: list[dict[str, Any]], min_trades: int = 30) -> "MeasuredRates":
        """Live: Redis closed trades carry `setup` = 'auto_rule|REGIME|SIDE' (older rows without it are skipped)."""
        rates = cls(min_trades)
        for t in trades:
            parts = str(t.get("setup") or "").split("|")
            if len(parts) == 3 and parts[0] == "auto_rule":
                rates.add(setup_key(parts[1], parts[2]), float(t.get("realized_r_multiple", 0.0) or 0.0))
        return rates


def apply_measured(q: dict[str, Any], rates: MeasuredRates, min_expectancy_r: float) -> dict[str, Any]:
    """Replay equivalent of the engine's measured-probability gate, applied to a rule-only snapshot.

    The snapshot was computed without rates (probability_basis starts with 'unmeasured'), so its gate is the
    pass/fail rules. Once the setup has enough trades the gate also needs measured expectancy >= the minimum.
    """
    if not str(q.get("probability_basis", "")).startswith("unmeasured") or not q.get("passes_expectancy_gate"):
        return q
    rate = rates.get(setup_key(q.get("regime"), q.get("signal")))
    if rate is None:
        return q
    p, n = max(0.05, min(0.95, rate[0])), rate[1]
    rr = float(q.get("reward_to_risk_ratio") or 0.0)
    exp = round(p * rr - (1.0 - p), 4)
    return {**q, "win_probability": round(p, 4), "expectancy_r": exp, "passes_expectancy_gate": exp >= min_expectancy_r - 1e-9,
            "probability_basis": f"measured on {n} trades"}
