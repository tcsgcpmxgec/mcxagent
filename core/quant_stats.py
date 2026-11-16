"""Plain statistics for judging a backtest honestly with little data. Pure functions, no I/O.

The protocol is fixed before any result is seen:
- time-ordered folds (default 3): a concept has to work in most of them, not just on average
- a bootstrap interval for the average R, so a lucky handful of trades shows up as a wide interval
- a verdict that needs enough trades, positive forward folds, and a win over the random-side baseline
"""

from __future__ import annotations

import random
from typing import Final

MIN_TRADES: Final[int] = 30
FOLDS: Final[int] = 3


def _avg(xs: list[float]) -> float:
    return round(sum(xs) / len(xs), 4) if xs else 0.0


def walk_forward(rs: list[float], folds: int = FOLDS) -> list[dict[str, float]]:
    """Trades are already time-ordered; split into equal consecutive folds."""
    n = len(rs)
    out = []
    for i in range(folds):
        part = rs[i * n // folds:(i + 1) * n // folds]
        out.append({"n": len(part), "avg_r": _avg(part)})
    return out


def bootstrap_ci(rs: list[float], *, resamples: int = 2000, level: float = 0.90, seed: int = 7) -> tuple[float, float]:
    if len(rs) < 2:
        return 0.0, 0.0
    rng = random.Random(seed)
    n = len(rs)
    means = sorted(sum(rs[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    lo = means[int(resamples * (1 - level) / 2)]
    hi = means[int(resamples * (1 - (1 - level) / 2)) - 1]
    return round(lo, 4), round(hi, 4)


def verdict(n: int, avg_r: float, folds: list[dict[str, float]], ci_lo: float, random_avg: float) -> str:
    if n < MIN_TRADES:
        return f"TOO FEW TRADES ({n} < {MIN_TRADES})"
    positive = sum(1 for f in folds if f["n"] > 0 and f["avg_r"] > 0)
    needed = len(folds) // 2 + 1
    if avg_r <= 0:
        return "NO EDGE (average R is not positive after costs)"
    if avg_r <= random_avg:
        return "NO EDGE (does not beat random side)"
    if positive < needed:
        return f"UNSTABLE (positive in {positive} of {len(folds)} folds)"
    if ci_lo > 0:
        return "ADOPT (positive net of costs, stable across folds, 90% interval above zero)"
    return "PROMISING (positive and stable, but the 90% interval still includes zero; keep testing live)"
