"""
Work hours: when work tasks and projects come first.

Every backlog task and every active project has an area, ``work`` or
``personal`` (anything untagged is personal). The user sets workdays and a
start/end time in Settings → Work Hours (profile ``work:`` section). Inside
that window Jess surfaces work items ahead of personal ones; outside it,
personal items come first. Within one area the usual order holds (priority,
then oldest first), so this only ever moves whole groups.

Rules:
- Default window: Monday to Friday, 09:00 to 17:00, local wall-clock time
  (the container's TZ, like every other schedule in the orchestrator).
- An empty days list means "never work time": personal always first.
- The window must start before it ends on the same day; the Settings API
  refuses anything else. An overnight shift is a known limit. A hand-edited
  profile with an unusable start/end falls back to the default times.
- Medication triage is untouched: untaken meds still beat every task
  (DECISION HELPER in prompt_builder).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time
from typing import Any, Callable, Iterable, List, Optional, TypeVar

logger = logging.getLogger(__name__)

WORK = "work"
PERSONAL = "personal"
AREAS = (WORK, PERSONAL)

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_DAYS = ("mon", "tue", "wed", "thu", "fri")
DEFAULT_START = "09:00"
DEFAULT_END = "17:00"

# Words a person (or the model) might use for an area. Anything else is personal.
_AREA_ALIASES = {
    "work": WORK,
    "job": WORK,
    "office": WORK,
    "business": WORK,
    "personal": PERSONAL,
    "home": PERSONAL,
    "life": PERSONAL,
    "private": PERSONAL,
}

T = TypeVar("T")

# The last unusable start/end pair warned about: one warning per distinct bad
# window, not one per call (several per chat turn plus every task-list poll).
_warned_window: Optional[tuple] = None


def normalize_area(value: Any) -> str:
    """Map an area word to ``work`` / ``personal``. Unknown or empty → personal."""
    return _AREA_ALIASES.get(str(value or "").strip().lower(), PERSONAL)


def is_area(value: Any) -> bool:
    """True when ``value`` names an area outright (an alias counts)."""
    return str(value or "").strip().lower() in _AREA_ALIASES


def parse_hhmm(value: Any) -> Optional[time]:
    """``"09:30"`` → ``time(9, 30)``; anything else → None."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h < 24 and 0 <= m < 60):
        return None
    return time(h, m)


def window_problem(start: Any, end: Any) -> Optional[str]:
    """Why a start/end pair can't be a work window, or None when it can."""
    s, e = parse_hhmm(start), parse_hhmm(end)
    if s is None:
        return f"start '{start}' is not a HH:MM time"
    if e is None:
        return f"end '{end}' is not a HH:MM time"
    if s >= e:
        return "work hours must start before they end on the same day"
    return None


def current_settings() -> dict:
    """The work window as stored in the profile: ``{days, start, end}``."""
    from orchestrator.user_profile import get_profile

    p = get_profile()
    return {
        # Only real weekdays, in calendar order: what the Settings panel shows
        # is what it can save back (the API refuses anything else).
        "days": [d for d in WEEKDAYS if d in {str(x).strip().lower() for x in p.work_days}],
        "start": p.work_start,
        "end": p.work_end,
    }


def _window() -> tuple[set[str], time, time]:
    global _warned_window
    cfg = current_settings()
    days = set(cfg["days"])
    start, end = parse_hhmm(cfg["start"]), parse_hhmm(cfg["end"])
    if start is None or end is None or start >= end:
        pair = (cfg["start"], cfg["end"])
        if pair != _warned_window:
            _warned_window = pair
            logger.warning("[WORK_HOURS] Profile work window is unusable; using %s-%s", DEFAULT_START, DEFAULT_END)
        start, end = parse_hhmm(DEFAULT_START), parse_hhmm(DEFAULT_END)
    return days, start, end  # type: ignore[return-value]


def is_workday(day: date) -> bool:
    """True when ``day`` is one of the user's workdays."""
    days, _, _ = _window()
    return WEEKDAYS[day.weekday()] in days


def is_work_time(now: Optional[datetime] = None) -> bool:
    """True inside the work window (start inclusive, end exclusive)."""
    now = now or datetime.now()
    days, start, end = _window()
    if WEEKDAYS[now.weekday()] not in days:
        return False
    return start <= now.time() < end


def preferred_area(now: Optional[datetime] = None) -> str:
    """The area that goes first right now."""
    return WORK if is_work_time(now) else PERSONAL


def preferred_area_on(day: date) -> str:
    """The area that goes first on ``day`` as a whole (used when the evening
    briefing sets one thing aside for the next morning)."""
    return WORK if is_workday(day) else PERSONAL


def sort_by_area(items: Iterable[T], first: str, area_of: Callable[[T], Any]) -> List[T]:
    """Stable sort: items in area ``first`` ahead of the rest, order otherwise kept."""
    first = normalize_area(first)
    return sorted(items, key=lambda it: 0 if normalize_area(area_of(it)) == first else 1)
