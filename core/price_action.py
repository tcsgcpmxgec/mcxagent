"""Price-action patterns on closed bars. Plain arithmetic, no lookahead: the newest bar in `w` is the last CLOSED bar.

Each detector returns +1 (bullish), -1 (bearish) or 0. `price_action_read` lists which patterns are present on the
latest bar. All thresholds are named assumptions fixed in advance (they describe a pattern, they are not fitted).
Patterns are CONFIRMATION at the levels the engine already has; on their own they are weak.
"""

from __future__ import annotations

from typing import Any, Final

from core.levels import Level, swing_points

MIN_BODY_ATR: Final[float] = 0.30        # engulfing bar body at least this many ATR
PIN_MIN_RANGE_ATR: Final[float] = 0.50   # a pin bar must be a real bar, not noise
PIN_WICK_FRACTION: Final[float] = 0.60   # the long wick is at least this share of the bar's range
PIN_BODY_FRACTION: Final[float] = 0.30   # and the body at most this share
RETEST_LOOKBACK: Final[int] = 12         # bars in which a break and its retest must both happen
RETEST_NEAR_ATR: Final[float] = 0.25     # the retest must come within this many ATR of the level
BREAK_MARGIN_ATR: Final[float] = 0.10    # a "break" closes at least this far beyond the level
IMPULSE_BODY_ATR: Final[float] = 1.50    # a zone starts from a bar with a body this big ...
IMPULSE_VOLUME_X: Final[float] = 1.30    # ... on volume this many times the recent average
ZONE_LOOKBACK: Final[int] = 60
SWING_BARS: Final[int] = 150             # swings are read from this many recent bars only (speed)


def _f(b: dict[str, Any], k: str) -> float:
    return float(b[k])


def engulfing(w: list[dict[str, Any]], atr: float) -> int:
    if len(w) < 2 or atr <= 0:
        return 0
    p, c = w[-2], w[-1]
    po, pc, co, cc = _f(p, "open"), _f(p, "close"), _f(c, "open"), _f(c, "close")
    if abs(cc - co) < MIN_BODY_ATR * atr:
        return 0
    if pc < po and cc > co and co <= pc and cc >= po:
        return 1
    if pc > po and cc < co and co >= pc and cc <= po:
        return -1
    return 0


def pin_bar(c: dict[str, Any], atr: float) -> int:
    h, lo, o, cl = _f(c, "high"), _f(c, "low"), _f(c, "open"), _f(c, "close")
    rng = h - lo
    if atr <= 0 or rng < PIN_MIN_RANGE_ATR * atr:
        return 0
    body, lower, upper = abs(cl - o), min(o, cl) - lo, h - max(o, cl)
    pos = (cl - lo) / rng
    if lower >= PIN_WICK_FRACTION * rng and body <= PIN_BODY_FRACTION * rng and pos >= 0.6:
        return 1
    if upper >= PIN_WICK_FRACTION * rng and body <= PIN_BODY_FRACTION * rng and pos <= 0.4:
        return -1
    return 0


def inside_bar_break(w: list[dict[str, Any]]) -> int:
    if len(w) < 3:
        return 0
    mother, inside, cur = w[-3], w[-2], w[-1]
    mh, ml = _f(mother, "high"), _f(mother, "low")
    if not (_f(inside, "high") <= mh and _f(inside, "low") >= ml):
        return 0
    if _f(cur, "close") > mh:
        return 1
    if _f(cur, "close") < ml:
        return -1
    return 0


def push_sequence(w: list[dict[str, Any]]) -> int:
    """Three bars in a row pushing the same way, closes stepping and volume rising."""
    if len(w) < 3:
        return 0
    a, b, c = w[-3:]
    cl = [_f(x, "close") for x in (a, b, c)]
    op = [_f(x, "open") for x in (a, b, c)]
    vol = [float(x.get("volume", 0.0)) for x in (a, b, c)]
    if all(cl[i] > op[i] for i in range(3)) and cl[0] < cl[1] < cl[2] and vol[0] < vol[1] < vol[2]:
        return 1
    if all(cl[i] < op[i] for i in range(3)) and cl[0] > cl[1] > cl[2] and vol[0] < vol[1] < vol[2]:
        return -1
    return 0


def structure_shift(w: list[dict[str, Any]]) -> int:
    """The first close through the last swing against the prevailing structure (a change of character)."""
    if len(w) < 12:
        return 0
    pts = swing_points(w[-SWING_BARS:])
    highs = [p.price for p in pts if p.kind == "SWING_HIGH"]
    lows = [p.price for p in pts if p.kind == "SWING_LOW"]
    if len(highs) < 2 or len(lows) < 2:
        return 0
    prev_c, cur_c = _f(w[-2], "close"), _f(w[-1], "close")
    if highs[-1] > highs[-2] and lows[-1] > lows[-2] and prev_c >= lows[-1] and cur_c < lows[-1]:
        return -1   # uptrend structure broke its last higher low
    if highs[-1] < highs[-2] and lows[-1] < lows[-2] and prev_c <= highs[-1] and cur_c > highs[-1]:
        return 1    # downtrend structure broke its last lower high
    return 0


def break_retest(w: list[dict[str, Any]], levels: list[Level], atr: float) -> tuple[int, str]:
    """A level was broken by a close, price came back to it, held, and the latest bar closes away from it again."""
    if len(w) < 4 or atr <= 0:
        return 0, ""
    cur = w[-1]
    price = _f(cur, "close")
    near, margin = RETEST_NEAR_ATR * atr, BREAK_MARGIN_ATR * atr
    start = max(1, len(w) - RETEST_LOOKBACK)
    best: tuple[float, int, str] | None = None
    for lv in levels:
        L = lv.price
        if abs(price - L) > 3 * atr:
            continue
        for side in (1, -1):
            beyond = (lambda x, s=side: x > L + margin if s == 1 else x < L - margin)
            if not (price > L + margin if side == 1 else price < L - margin) or not (
                _f(cur, "close") > _f(cur, "open") if side == 1 else _f(cur, "close") < _f(cur, "open")
            ):
                continue
            brk = next((i for i in range(start, len(w) - 1)
                        if beyond(_f(w[i], "close")) and (_f(w[i - 1], "close") <= L if side == 1 else _f(w[i - 1], "close") >= L)), None)
            if brk is None:
                continue
            held = any(
                (_f(w[j], "low") <= L + near and _f(w[j], "close") > L - margin) if side == 1
                else (_f(w[j], "high") >= L - near and _f(w[j], "close") < L + margin)
                for j in range(brk + 1, len(w))
            )
            if held:
                d = abs(price - L)
                if best is None or d < best[0]:
                    best = (d, side, lv.kind)
    return (best[1], best[2]) if best else (0, "")


def zone_touch(w: list[dict[str, Any]], atr: float) -> tuple[int, str]:
    """Latest bar returns to a demand (bullish) or supply (bearish) zone: the base bar before a strong, high-volume impulse."""
    if len(w) < 25 or atr <= 0:
        return 0, ""
    cur = w[-1]
    recent_vol = [float(b.get("volume", 0.0)) for b in w[-ZONE_LOOKBACK - 20:-1]]
    avg_vol = sum(recent_vol) / len(recent_vol) if recent_vol else 0.0
    for i in range(len(w) - 3, max(1, len(w) - ZONE_LOOKBACK), -1):   # newest impulse first
        imp, base = w[i], w[i - 1]
        body = _f(imp, "close") - _f(imp, "open")
        if abs(body) < IMPULSE_BODY_ATR * atr or avg_vol <= 0 or float(imp.get("volume", 0.0)) < IMPULSE_VOLUME_X * avg_vol:
            continue
        zl, zh = _f(base, "low"), _f(base, "high")
        later = w[i + 1:-1]
        if body > 0:
            if any(_f(b, "close") < zl for b in later):
                continue    # the demand zone was broken: invalid
            if _f(cur, "low") <= zh and _f(cur, "close") > zl and _f(cur, "close") > _f(cur, "open"):
                return 1, "demand zone"
        else:
            if any(_f(b, "close") > zh for b in later):
                continue
            if _f(cur, "high") >= zl and _f(cur, "close") < zh and _f(cur, "close") < _f(cur, "open"):
                return -1, "supply zone"
    return 0, ""


def price_action_read(w: list[dict[str, Any]], levels: list[Level], atr: float) -> dict[str, list[str]]:
    """Patterns present on the latest closed bar, split by direction."""
    bull: list[str] = []
    bear: list[str] = []

    def put(v: int, name: str) -> None:
        if v > 0:
            bull.append(name)
        elif v < 0:
            bear.append(name)

    if not w:
        return {"bullish": bull, "bearish": bear}
    put(engulfing(w, atr), "engulfing bar")
    put(pin_bar(w[-1], atr), "pin bar")
    put(inside_bar_break(w), "inside-bar break")
    put(push_sequence(w), "3-bar push on rising volume")
    put(structure_shift(w), "structure shift")
    v, kind = break_retest(w, levels, atr)
    put(v, f"break & retest of {kind}")
    v, name = zone_touch(w, atr)
    put(v, name)
    return {"bullish": bull, "bearish": bear}


def confirmation_block(direction: str, pa: dict[str, list[str]], min_confirmations: int) -> str:
    """'' when price action confirms the trade, otherwise the reason it does not."""
    mine, other = (pa["bullish"], pa["bearish"]) if direction == "LONG" else (pa["bearish"], pa["bullish"])
    if other:
        return f"price action argues against it ({', '.join(other)})"
    if len(mine) < min_confirmations:
        return f"no confirming pattern ({len(mine)}/{min_confirmations})"
    return ""
