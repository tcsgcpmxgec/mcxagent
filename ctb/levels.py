"""Key price levels & wick-cluster analysis from *The Candlestick Trading Bible*.

Builds actionable levels strictly from already-closed bars BEFORE the current signal bar:
  1. Wick-cluster S&R: repeated wick touches within ``cluster_tol_atr * ATR`` with bodies closing inside
     (book p.58-59, 63, 103 & ``docs/analysis/2026-11-17_20_book_reading.md``).
  2. Role-reversal levels: broken resistance cluster becomes support (and broken support becomes resistance)
     once a full body closes decisively beyond it (book p.59, 67, 93, 98, 114).
  3. Supply & Demand zones: origin base of fast impulsive departures (book p.130-131).
  4. Higher-timeframe levels: prior-day H/L/C and confirmed 1H swings (book p.70-75).

Also provides:
  - ``opposing_cluster_ahead``: blocks entering directly into an opposing wick cluster
    (the primary failure mode identified on 17-20 Nov live trades).
  - ``next_target_level``: selects the next opposing key level for >= 2:1 R:R checks (book p.93, 133-134, 163).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from cmv.bars import Bar
from ctb.config import CtbConfig
from ctb.patterns import bar_body, bar_range, lower_wick, upper_wick
from ctb.structure import HtfContext, MarketStructure


@dataclass(frozen=True, slots=True)
class KeyLevel:
    price: float
    zone_low: float
    zone_high: float
    side: str              # SUPPORT | RESISTANCE
    touches: int
    role_reversed: bool
    source: str            # WICK_CLUSTER | ROLE_REVERSAL | SUPPLY_DEMAND | HTF | SWING


def _cluster_points(points: list[tuple[int, float]], tol: float, min_touches: int) -> list[tuple[float, float, float, int, int]]:
    """Group wick prices within ``tol`` into clusters -> (mid, lo, hi, touches, last_idx)."""
    if not points:
        return []
    ordered = sorted(points, key=lambda x: x[1])
    groups: list[list[tuple[int, float]]] = [[ordered[0]]]
    for idx, px in ordered[1:]:
        g = groups[-1]
        if px - g[0][1] <= tol:
            g.append((idx, px))
        else:
            groups.append([(idx, px)])
    out: list[tuple[float, float, float, int, int]] = []
    for g in groups:
        # Require distinct bars (not counted twice) and at least min_touches
        if len(g) >= min_touches:
            vals = [p for _, p in g]
            out.append((sum(vals) / len(vals), min(vals), max(vals), len(g), max(i for i, _ in g)))
    return out


def build_levels(
    bars15: Sequence[Bar],
    atr_val: float,
    htf: HtfContext,
    struct: MarketStructure,
    cfg: CtbConfig,
) -> list[KeyLevel]:
    """Build established key levels using bars BEFORE ``bars15[-1]`` (zero look-ahead)."""
    if len(bars15) < 5 or atr_val <= 0:
        return []
    hist = bars15[-min(len(bars15), cfg.level_lookback_bars + 1):-1]
    cur_close = bars15[-2].c  # reference before current bar closes
    tol = max(2.0, cfg.cluster_tol_atr * atr_val)
    levels: list[KeyLevel] = []

    # 1. Wick clusters (support from lower wicks, resistance from upper wicks)
    # Count only meaningful rejection wicks (>= 25% of bar range) or local bar extrema
    # so normal trending candle noses are never misclassified as S&R clusters.
    low_pts: list[tuple[int, float]] = []
    high_pts: list[tuple[int, float]] = []
    n_hist = len(hist)
    for i, b in enumerate(hist):
        rng = bar_range(b)
        if rng <= 0:
            continue
        is_loc_lo = (i > 0 and b.l <= hist[i - 1].l) and (i + 1 < n_hist and b.l <= hist[i + 1].l)
        is_loc_hi = (i > 0 and b.h >= hist[i - 1].h) and (i + 1 < n_hist and b.h >= hist[i + 1].h)
        if lower_wick(b) >= 0.25 * rng or is_loc_lo:
            low_pts.append((i, b.l))
        if upper_wick(b) >= 0.25 * rng or is_loc_hi:
            high_pts.append((i, b.h))

    for mid, lo, hi, touches, last_i in _cluster_points(low_pts, tol, cfg.cluster_min_touches):
        # Check role reversal: was this support cluster decisively broken downward by a full body?
        broken_down = any(
            b.c < lo - 0.15 * atr_val and bar_body(b) >= 0.45 * max(bar_range(b), 1e-6)
            for b in hist[last_i + 1:]
        )
        if broken_down and cur_close < mid:
            levels.append(KeyLevel(mid, lo, hi, "RESISTANCE", touches, True, "ROLE_REVERSAL"))
        else:
            side = "SUPPORT" if cur_close >= lo - tol else "RESISTANCE"
            levels.append(KeyLevel(mid, lo, hi, side, touches, side == "RESISTANCE", "WICK_CLUSTER"))

    for mid, lo, hi, touches, last_i in _cluster_points(high_pts, tol, cfg.cluster_min_touches):
        # Check role reversal: was this resistance cluster decisively broken upward by a full body?
        broken_up = any(
            b.c > hi + 0.15 * atr_val and bar_body(b) >= 0.45 * max(bar_range(b), 1e-6)
            for b in hist[last_i + 1:]
        )
        if broken_up and cur_close > mid:
            levels.append(KeyLevel(mid, lo, hi, "SUPPORT", touches, True, "ROLE_REVERSAL"))
        else:
            side = "RESISTANCE" if cur_close <= hi + tol else "SUPPORT"
            levels.append(KeyLevel(mid, lo, hi, side, touches, side == "SUPPORT", "WICK_CLUSTER"))

    # 2. Supply & Demand zones (book p.130-131): base bar before a rapid >= 1.5 ATR departure body
    for i in range(max(0, len(hist) - 48), len(hist) - 1):
        base, dep = hist[i], hist[i + 1]
        dep_body = bar_body(dep)
        if dep_body >= 1.4 * atr_val and bar_range(dep) > 0 and dep_body / bar_range(dep) >= 0.60:
            if dep.c > dep.o and cur_close > base.h:
                # Demand zone (unmitigated or retested from above)
                levels.append(KeyLevel((base.l + base.h) / 2.0, base.l, base.h, "SUPPORT", 2, False, "SUPPLY_DEMAND"))
            elif dep.c < dep.o and cur_close < base.l:
                levels.append(KeyLevel((base.l + base.h) / 2.0, base.l, base.h, "RESISTANCE", 2, False, "SUPPLY_DEMAND"))

    # 3. Confirmed swing levels (book p.58-59: prior swing point acts as S&R)
    for sw in struct.swings[-6:]:
        if sw.index >= len(hist):
            continue
        if sw.kind == "HIGH":
            role_rev = cur_close > sw.price + 0.15 * atr_val
            levels.append(
                KeyLevel(
                    sw.price,
                    sw.price - 0.2 * atr_val,
                    sw.price + 0.2 * atr_val,
                    "SUPPORT" if role_rev else "RESISTANCE",
                    2,
                    role_rev,
                    "ROLE_REVERSAL" if role_rev else "SWING",
                )
            )
        else:
            role_rev = cur_close < sw.price - 0.15 * atr_val
            levels.append(
                KeyLevel(
                    sw.price,
                    sw.price - 0.2 * atr_val,
                    sw.price + 0.2 * atr_val,
                    "RESISTANCE" if role_rev else "SUPPORT",
                    2,
                    role_rev,
                    "ROLE_REVERSAL" if role_rev else "SWING",
                )
            )

    # 4. Higher-timeframe levels (prior day H/L/C + 1H swings, book p.70-75)
    for px, _lbl in htf.major_levels:
        side = "SUPPORT" if cur_close >= px else "RESISTANCE"
        levels.append(KeyLevel(px, px - 0.25 * atr_val, px + 0.25 * atr_val, side, 3, False, "HTF"))

    return levels


def matching_levels(
    side: str,
    zone_low: float,
    zone_high: float,
    levels: Sequence[KeyLevel],
    atr_val: float,
    cfg: CtbConfig,
) -> list[KeyLevel]:
    """Return all key levels on the right side (SUPPORT for LONG, RESISTANCE for SHORT) touched by the signal."""
    want = "SUPPORT" if side == "LONG" else "RESISTANCE"
    pad = cfg.level_proximity_atr * atr_val
    hits: list[KeyLevel] = []
    for lv in levels:
        if lv.side != want:
            continue
        if lv.zone_low - pad <= zone_high and lv.zone_high + pad >= zone_low:
            hits.append(lv)
    return hits


def opposing_cluster_ahead(
    side: str,
    entry: float,
    risk: float,
    levels: Sequence[KeyLevel],
) -> KeyLevel | None:
    """Detect a strong opposing wick cluster sitting immediately in front of ``entry`` (< 1.0 x risk)."""
    opp = "RESISTANCE" if side == "LONG" else "SUPPORT"
    for lv in levels:
        if lv.side != opp or lv.touches < 3:
            continue
        if lv.source not in ("WICK_CLUSTER", "HTF", "ROLE_REVERSAL"):
            continue
        dist = (lv.zone_low - entry) if side == "LONG" else (entry - lv.zone_high)
        if 0.0 <= dist < risk:
            return lv
    return None


def next_target_level(
    side: str,
    entry: float,
    risk: float,
    levels: Sequence[KeyLevel],
    struct: MarketStructure,
    cfg: CtbConfig,
) -> tuple[float, float, str]:
    """Find target price from the next opposing key level (book p.93, 133-134, 163).

    Returns ``(target_price, rr, target_source)``.
    If an established opposing level sits closer than ``min_rr * risk``, returns that level's
    price and its ``rr < min_rr`` so the caller skips the trade (insufficient room to next S&R).
    """
    sgn = 1.0 if side == "LONG" else -1.0
    opp = "RESISTANCE" if side == "LONG" else "SUPPORT"

    # In a range trade, the opposite range edge is the natural target (book p.104, 160)
    if struct.regime == "RANGE" and struct.range_low is not None and struct.range_high is not None:
        edge = struct.range_high if side == "LONG" else struct.range_low
        reward = sgn * (edge - entry)
        if reward > 0:
            return (round(edge, 2), reward / risk, "RANGE_EDGE")

    candidates: list[tuple[float, KeyLevel]] = []
    for lv in levels:
        if lv.side != opp:
            continue
        if lv.touches < 2 and lv.source not in ("HTF", "ROLE_REVERSAL"):
            continue
        px = lv.zone_low if side == "LONG" else lv.zone_high
        dist = sgn * (px - entry)
        if dist >= 0.5 * risk:
            candidates.append((dist, lv))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        nearest_dist, nearest_lv = candidates[0]
        nearest_rr = nearest_dist / risk
        # If a major opposing barrier sits closer than min_rr, report it honestly so the trade is skipped
        if nearest_rr < cfg.min_rr and (nearest_lv.touches >= 3 or nearest_lv.source in ("HTF", "ROLE_REVERSAL")):
            px = nearest_lv.zone_low if side == "LONG" else nearest_lv.zone_high
            return (round(px, 2), nearest_rr, f"BLOCKED_BY_{nearest_lv.source}")
        # Otherwise pick the nearest opposing level that gives >= min_rr (capped at 4R)
        for dist, lv in candidates:
            rr = dist / risk
            if cfg.min_rr <= rr <= 4.0:
                px = lv.zone_low if side == "LONG" else lv.zone_high
                return (round(px, 2), rr, lv.source)

    # Open sky (no opposing level between min_rr and 4R): use default_rr
    tgt = round(entry + sgn * cfg.default_rr * risk, 2)
    return (tgt, cfg.default_rr, f"DEFAULT_{cfg.default_rr:.1f}R")


# ---------------------------------------------------------------- liquidity sweep of a wick cluster (owner 21 Nov 2026)
# Research switches, all OFF by default (ctb.config sweep_*); nothing above this line uses them.


@dataclass(frozen=True, slots=True)
class Sweep:
    side: str          # LONG: equal lows swept and closed back above / SHORT: equal highs swept and closed back below
    pool_lo: float
    pool_hi: float
    touches: int
    extreme: float     # lowest low (LONG) / highest high (SHORT) from the sweep candle to now
    sweep_idx: int     # index of the sweep candle in the bars passed in


def _wick_points(hist: Sequence[Bar]) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """The same wick-touch points as build_levels: rejection wick >= 25% of range, or a 3-bar local extreme."""
    low_pts: list[tuple[int, float]] = []
    high_pts: list[tuple[int, float]] = []
    n_hist = len(hist)
    for i, b in enumerate(hist):
        rng = bar_range(b)
        if rng <= 0:
            continue
        is_loc_lo = (i > 0 and b.l <= hist[i - 1].l) and (i + 1 < n_hist and b.l <= hist[i + 1].l)
        is_loc_hi = (i > 0 and b.h >= hist[i - 1].h) and (i + 1 < n_hist and b.h >= hist[i + 1].h)
        if lower_wick(b) >= 0.25 * rng or is_loc_lo:
            low_pts.append((i, b.l))
        if upper_wick(b) >= 0.25 * rng or is_loc_hi:
            high_pts.append((i, b.h))
    return low_pts, high_pts


def intact_pools(hist: Sequence[Bar], atr_val: float, cfg: CtbConfig) -> list[tuple[str, float, float, int]]:
    """CTB wick clusters (>= cluster_min_touches) not traded through since their last touch: (LOW|HIGH, lo, hi, touches)."""
    if len(hist) < 3 or atr_val <= 0:
        return []
    tol = max(2.0, cfg.cluster_tol_atr * atr_val)
    low_pts, high_pts = _wick_points(hist)
    out: list[tuple[str, float, float, int]] = []
    for _mid, lo, hi, touches, last_i in _cluster_points(low_pts, tol, cfg.cluster_min_touches):
        if all(b.l >= lo for b in hist[last_i + 1:]):
            out.append(("LOW", lo, hi, touches))
    for _mid, lo, hi, touches, last_i in _cluster_points(high_pts, tol, cfg.cluster_min_touches):
        if all(b.h <= hi for b in hist[last_i + 1:]):
            out.append(("HIGH", lo, hi, touches))
    return out


def find_sweep_reclaims(bars15: Sequence[Bar], atr_val: float, cfg: CtbConfig) -> list[Sweep]:
    """Sweep-and-reclaims completed by the close of ``bars15[-1]``: a candle m (the last one or up to
    ``sweep_reclaim_bars`` before it) traded beyond an intact cluster built from the bars BEFORE m, and the last
    candle is the first close back inside (beyond the cluster's outer edge). Zero look-ahead."""
    n = len(bars15)
    if n < 6 or atr_val <= 0:
        return []
    cur = bars15[-1]
    found: dict[tuple[str, float], Sweep] = {}
    for m in range(max(1, n - 1 - cfg.sweep_reclaim_bars), n):
        hist = bars15[max(0, m - cfg.level_lookback_bars):m]
        if len(hist) < 5:
            continue
        sw = bars15[m]
        for kind, lo, hi, touches in intact_pools(hist, atr_val, cfg):
            if kind == "LOW":
                if sw.l >= lo or cur.c <= lo or any(bars15[j].c > lo for j in range(m, n - 1)):
                    continue
                s = Sweep("LONG", lo, hi, touches, min(b.l for b in bars15[m:]), m)
            else:
                if sw.h <= hi or cur.c >= hi or any(bars15[j].c < hi for j in range(m, n - 1)):
                    continue
                s = Sweep("SHORT", lo, hi, touches, max(b.h for b in bars15[m:]), m)
            found.setdefault((s.side, round(lo if kind == "LOW" else hi, 1)), s)
    return list(found.values())


def pool_stop(side: str, stop: float, levels: Sequence[KeyLevel], atr_val: float, cfg: CtbConfig) -> float:
    """sweep_stop: a stop sitting just inside a same-side wick cluster (its outer edge < sweep_pool_near_atr x ATR
    inside the stop) moves past that edge by 1 + sweep_pool_buf_atr x ATR. Otherwise unchanged."""
    sgn = 1.0 if side == "LONG" else -1.0
    best = stop
    for lv in levels:
        if lv.source != "WICK_CLUSTER":
            continue
        edge = lv.zone_low if sgn > 0 else lv.zone_high
        if 0.0 <= sgn * (edge - stop) <= cfg.sweep_pool_near_atr * atr_val:
            new = edge - sgn * (1.0 + cfg.sweep_pool_buf_atr * atr_val)
            best = min(best, new) if sgn > 0 else max(best, new)
    return round(best, 2)
