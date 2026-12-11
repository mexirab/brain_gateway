"""Number checks shared by every route that writes a logged set.

The dashboard (``routes_workout``) and the Light Phone Workout tool
(``routes_light_workout``) both use these, so the two can't drift apart. The
limits are where a value stops being a real workout and becomes data
corruption: 2000 lb, 1000 reps, an hour.
"""

from __future__ import annotations

import math
from typing import Any, Optional

MAX_WEIGHT_LBS = 2000.0
MAX_REPS = 1000
MAX_SECONDS = 3600
# Row ids: a value SQLite can't bind (>= 2**63) would otherwise be a 500.
MAX_ID = 2**62


class BadNumber(ValueError):
    pass


def opt_number(value: Any, lo: float, hi: float, *, integer: bool) -> Optional[float]:
    """None for missing/blank; else a finite number in [lo, hi] (whole when integer). Raises BadNumber."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise BadNumber
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError) as e:  # OverflowError: a 400-digit JSON int
        raise BadNumber from e
    if not math.isfinite(f) or not (lo <= f <= hi) or (integer and not f.is_integer()):
        raise BadNumber
    return f


def opt_id(value: Any) -> Optional[int]:
    """None for missing/blank; else a row id in 1..MAX_ID (SQLite integers are 64-bit). Raises BadNumber.

    Whole numbers only: a bool, 1.9, Infinity or a 400-digit number is refused, not truncated.
    """
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise BadNumber
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise BadNumber
        value = int(value)
    try:
        i = int(value)
    except (TypeError, ValueError, OverflowError) as e:
        raise BadNumber from e
    if not (0 < i < MAX_ID):
        raise BadNumber
    return i
