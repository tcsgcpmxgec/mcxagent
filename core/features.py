"""Feature switches so each engine concept can be turned off (for comparison and for safety).

Read at call time from the environment, e.g. FEATURE_STRUCTURE_PLAN=false.
"""

from __future__ import annotations

import os


def enabled(name: str, default: bool = True) -> bool:
    raw = os.getenv(f"FEATURE_{name}", "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def structure_plan() -> bool:
    """Stop beyond the nearest structural level, target at the nearest opposing level."""
    return enabled("STRUCTURE_PLAN", True)
