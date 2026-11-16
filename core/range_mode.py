"""Range mode: when the trend read is NEUTRAL, trade the bounce off the nearest *significant* level.

Plain arithmetic, no I/O. Levels within CLUSTER_ATR x ATR of the zone's first level are merged (no chaining, so a zone is never wider than that), so a handful of
2-3 point micro swings become one level. A swing level counts only if it is a cluster of >= 2 swings or
shares a cluster with a structural level (prior day, pivots, value area, VWAP, session / opening range).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from core.candles import check_entry
from core.levels import Level
from core.trade_plan import PlanRejection, plan_fixed

CLUSTER_ATR: Final[float] = 0.5      # ASSUMPTION: levels within half an ATR are one level
OPENING_RANGE_BARS: Final[int] = 6


@dataclass(frozen=True, slots=True)
class Zone:
    low: float
    high: float
    touches: int
    structural: bool

    @property
    def mid(self) -> float:
        return (self.low + self.high) / 2.0


def significant_zones(levels: list[Level], session: list[dict[str, Any]], atr: float) -> list[Zone]:
    pts: list[tuple[float, bool]] = [(lv.price, not lv.kind.startswith("SWING")) for lv in levels]
    if session:
        pts.append((max(float(r["high"]) for r in session), True))
        pts.append((min(float(r["low"]) for r in session), True))
        opening = session[:OPENING_RANGE_BARS]
        if len(session) > OPENING_RANGE_BARS:
            pts.append((max(float(r["high"]) for r in opening), True))
            pts.append((min(float(r["low"]) for r in opening), True))
    pts.sort(key=lambda p: p[0])
    gap = CLUSTER_ATR * atr
    zones: list[Zone] = []
    group: list[tuple[float, bool]] = []
    for p in pts:
        if group and p[0] - group[0][0] > gap:
            zones.append(_zone(group))
            group = []
        group.append(p)
    if group:
        zones.append(_zone(group))
    return [z for z in zones if z.structural or z.touches >= 2]


def _zone(group: list[tuple[float, bool]]) -> Zone:
    prices = [g[0] for g in group]
    return Zone(min(prices), max(prices), len(group), any(g[1] for g in group))


def range_setup(
    close: float, bar: dict[str, Any], atr: float, levels: list[Level], session: list[dict[str, Any]], *,
    vwap: float | None, near_atr: float, buffer_atr: float, target_points: float,
    min_stop_points: float, max_stop_points: float, min_rr: float, max_extension_atr: float,
    min_reward_points: float = 0.0,
) -> tuple[str | None, Any, str]:
    """(side, TradePlan, "") for a valid bounce, else (None, None, reason)."""
    if atr <= 0:
        return None, None, "ATR is not positive"
    zones = significant_zones(levels, session, atr)
    below = [z for z in zones if z.high < close]
    above = [z for z in zones if z.low > close]
    sup = max(below, key=lambda z: z.high) if below else None
    res = min(above, key=lambda z: z.low) if above else None
    low, high = float(bar["low"]), float(bar["high"])
    near = near_atr * atr
    side = None
    if sup is not None and low <= sup.high + near and (res is None or close - sup.high <= res.low - close):
        side = "LONG"
    if res is not None and high >= res.low - near and (sup is None or res.low - close < close - sup.high):
        side = "SHORT"
    if side is None:
        return None, None, "range: price is not at a significant level"
    ok, why, _ = check_entry(side, bar, atr=atr, support=sup.high if sup else None,
                             resistance=res.low if res else None, vwap=vwap, max_extension_atr=max_extension_atr)
    if not ok:
        return None, None, f"range: candle filter: {why}"
    if side == "LONG":
        risk = close - (sup.low - buffer_atr * atr)
        room = (res.low - close) if res is not None else target_points
    else:
        risk = (res.high + buffer_atr * atr) - close
        room = (close - sup.high) if sup is not None else target_points
    risk = max(risk, min_stop_points)
    if max_stop_points > 0 and risk > max_stop_points:
        return None, None, f"range: stop {risk:.0f} pts is over the {max_stop_points:.0f} pt cap"
    reward = min(target_points, room)
    if reward < min_reward_points:
        return None, None, f"range: only {reward:.0f} pts of room to the next zone (round-trip cost needs at least {min_reward_points:.0f})"
    plan = plan_fixed(side, close, risk, reward, min_rr=min_rr, label="RANGE_BOUNCE")
    if isinstance(plan, PlanRejection):
        return None, None, f"range: {plan.reason}"
    return side, plan, ""


def zone_levels(levels: list[Level], session: list[dict[str, Any]], atr: float) -> list[Level]:
    """Significant zones as plain levels (zone middle), for stop / target placement."""
    return [Level(round(z.mid, 4), "ZONE") for z in significant_zones(levels, session, atr)]
