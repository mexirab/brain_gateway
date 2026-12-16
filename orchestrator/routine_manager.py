"""
Context-Aware Routine Scaffolding (F-006).

Walks users through morning/evening routines step by step via TTS.
One step at a time, nudges on silence, adapts to calendar pressure.

Announcement types: a step or wrap-up that reads out a calendar event's title
(the first step when running late, a middle step with an event ahead, the
wrap-up's calendar summary) is announced as ``ROUTINE_EVENT``, and so is
everything the same session says after it (``_session_type``: the title stays
in the chat history the model reads, so an "okay" to a later plain step must
still be judged). Every other routine announcement (plain steps, nudges,
pause / resume / stop) is ``ROUTINE``. Anyone who sends an invite writes those
titles, so the write-tool gate (``tool_intent.UNTRUSTED_ANNOUNCEMENT_TYPES``)
judges a reply to a ``routine_event`` announcement, while "okay" / "took it"
after a plain step runs. Both speak, route and count the same
(``voice_style.ANNOUNCEMENT_TYPE_ALIASES``).
"""

import contextlib
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from orchestrator import shared
from orchestrator.metrics import (
    ROUTINE_AUTO_ENDED,
    ROUTINE_AUTO_SKIPPED,
    ROUTINE_COMPLETED,
    ROUTINE_STARTED,
    ROUTINE_STEPS_ADVANCED,
)
from orchestrator.reminder_manager import _announce_voice
from orchestrator.shared import profile

logger = logging.getLogger(__name__)

# Announcement types (module docstring): plain routine text, from the user's
# own routine config, vs routine text that carries a calendar event's title.
ROUTINE = "routine"
ROUTINE_EVENT = "routine_event"
# What _get_calendar_summary_text says when nothing is on: our words, no title.
_CLEAR_SCHEDULE = "Clear schedule ahead."

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class RoutineStep:
    id: str
    label: str
    est_minutes: int = 5
    skippable: bool = True
    ha_action: Optional[Dict[str, Any]] = None
    fallback_label: Optional[str] = None
    fallback_threshold_minutes: Optional[int] = None
    # Parsed but unused. A step announcement that ever speaks calendar text
    # must be typed ROUTINE_EVENT (module docstring), or the write-tool gate
    # trusts it.
    include_calendar_summary: bool = False
    calendar_days_ahead: int = 0


@dataclass
class RoutineSession:
    routine_id: str
    display_name: str
    started_at: datetime
    current_step_index: int = 0
    step_started_at: Optional[datetime] = None
    skipped_steps: List[str] = field(default_factory=list)
    completed_steps: List[str] = field(default_factory=list)
    paused: bool = False
    nudge_count: int = 0
    nudge_job_id: Optional[str] = None
    speaker: Optional[str] = None
    steps: List[RoutineStep] = field(default_factory=list)
    nudge_delay_minutes: int = 10
    # Per-routine overrides for the global ROUTINE_NUDGE_MAX / ROUTINE_AUTO_SKIP
    # env vars. None = fall back to the global default at fire time.
    nudge_max: Optional[int] = None
    auto_skip: Optional[bool] = None
    # Set once this session reads out a calendar title: everything it says
    # after is announced as ROUTINE_EVENT (_session_type).
    named_event: bool = False


# ---------------------------------------------------------------------------
# Module state
# ---------------------------------------------------------------------------

_active_session: Optional[RoutineSession] = None
_routines: Dict[str, Dict] = {}

# Nudge message templates (indexed by nudge count 1/2/3+)
_NUDGE_TEMPLATES = [
    "Still on {label}? No pressure, just checking.",
    "Still working on {label}? Take your time, or say 'skip'.",
    "I'll move past {label} soon unless you say otherwise.",
]


# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------


async def load_routines(yaml_path: str) -> None:
    """Load routine definitions from YAML. Called at startup."""
    global _routines
    try:
        import yaml

        with open(yaml_path) as f:
            data = yaml.safe_load(f) or {}
        _routines = data.get("routines", {}) if isinstance(data, dict) else None
        if not isinstance(_routines, dict):
            logger.warning("[ROUTINE] routines file has no 'routines' mapping; no routines loaded")
            _routines = {}
        count = len(_routines)
        logger.info(f"[ROUTINE] Loaded {count} routine(s) from {yaml_path}")
    except FileNotFoundError:
        logger.warning(f"[ROUTINE] Routines file not found: {yaml_path}")
        _routines = {}
    except Exception as e:
        logger.warning(f"[ROUTINE] Failed to load routines: {e}")
        _routines = {}


def _parse_steps(step_defs: List[Dict]) -> List[RoutineStep]:
    """Parse step dicts from YAML into RoutineStep objects."""
    steps = []
    for s in step_defs:
        steps.append(
            RoutineStep(
                id=s.get("id", f"step_{len(steps)}"),
                label=s.get("label", "Next step"),
                est_minutes=s.get("est_minutes", 5),
                skippable=s.get("skippable", True),
                ha_action=s.get("ha_action"),
                fallback_label=s.get("fallback_label"),
                fallback_threshold_minutes=s.get("fallback_threshold_minutes"),
                include_calendar_summary=s.get("include_calendar_summary", False),
                calendar_days_ahead=s.get("calendar_days_ahead", 0),
            )
        )
    return steps


# ---------------------------------------------------------------------------
# Core session logic
# ---------------------------------------------------------------------------


async def start_routine(routine_id: str, triggered_by: str = "user") -> str:
    """Start a routine session. Returns TTS-friendly status."""
    global _active_session

    if _active_session is not None:
        return (
            f"There's already an active routine ({_active_session.display_name}). Say 'stop routine' to end it first."
        )

    routine_def = _routines.get(routine_id)
    if not routine_def:
        available = ", ".join(_routines.keys()) if _routines else "none configured"
        return f"Unknown routine '{routine_id}'. Available: {available}."

    # Don't interrupt focus sessions with scheduled triggers
    if triggered_by == "scheduled" and shared.current_focus_session.get("active"):
        logger.info(f"[ROUTINE] Skipping scheduled '{routine_id}' — focus session active")
        return f"Skipping scheduled {routine_id} routine — focus session is active."

    steps = _parse_steps(routine_def.get("steps", []))
    if not steps:
        return f"Routine '{routine_id}' has no steps defined."

    display_name = routine_def.get("display_name", routine_id.title())
    speaker = routine_def.get("speaker")
    nudge_delay = routine_def.get("nudge_delay_minutes", 10)
    nudge_max = routine_def.get("nudge_max")  # None → global fallback in _deliver_nudge
    auto_skip = routine_def.get("auto_skip")  # None → global fallback in _deliver_nudge

    _active_session = RoutineSession(
        routine_id=routine_id,
        display_name=display_name,
        started_at=datetime.now(),
        current_step_index=0,
        step_started_at=datetime.now(),
        speaker=speaker,
        steps=steps,
        nudge_delay_minutes=nudge_delay,
        nudge_max=nudge_max,
        auto_skip=auto_skip,
    )

    # Record context for interruption recovery (F-007)
    try:
        import asyncio as _asyncio

        from orchestrator import context_tracker as _ct

        _asyncio.ensure_future(_ct.record_context(description=f"{display_name} routine"))
    except Exception as e:
        logger.warning(f"[ROUTINE] Context tracking failed: {e}")

    # Get calendar context for time awareness
    buffer_minutes, next_event = await _get_calendar_buffer()

    # Announce first step
    step = steps[0]
    is_late = buffer_minutes is not None and buffer_minutes < 60
    announcement, kind = _build_step_announcement(
        step=step,
        buffer_minutes=buffer_minutes,
        next_event_title=next_event,
        is_first=True,
        is_last=len(steps) == 1,
        is_late=is_late,
        steps_remaining=len(steps),
    )
    await _announce_voice(announcement, speaker=speaker, announcement_type=_session_type(kind))

    # Fire HA action for first step
    await _fire_step_ha_action(step)

    # Schedule nudge
    _schedule_nudge(nudge_delay)

    ROUTINE_STARTED.labels(routine=routine_id, triggered_by=triggered_by).inc()
    logger.info(
        f"[ROUTINE] Started '{routine_id}' ({len(steps)} steps, triggered_by={triggered_by})",
        extra={"component": "routine"},
    )

    return announcement


async def advance_step(action: str = "done", *, log_step_selfcare: bool = True) -> str:
    """Handle routine actions: done, skip, pause, resume, stop, status.

    ``log_step_selfcare=False``: a done records no selfcare action for the
    step. The forward bridge (``selfcare_log`` → this) passes it when the
    step's own action is another than the one it logged — a meal log on a
    "Breakfast and meds" step must not record medication.
    """
    global _active_session

    if action in ("pause",):
        return await _pause_routine()
    if action in ("resume",):
        return await _resume_routine()
    if action in ("stop",):
        return await _stop_routine()
    if action in ("status", "what's next"):
        return await get_routine_status()

    if _active_session is None:
        return "No routine is active. Say 'start morning routine' or 'start evening routine'."

    if _active_session.paused:
        return "Routine is paused. Say 'resume routine' to continue."

    step = _active_session.steps[_active_session.current_step_index]

    if action == "skip":
        if not step.skippable:
            return f"Can't skip this one — {step.label} is important. Let me know when you're done."
        _active_session.skipped_steps.append(step.id)
        ROUTINE_STEPS_ADVANCED.labels(routine=_active_session.routine_id, action="skip").inc()
        logger.info(f"[ROUTINE] Skipped step: {step.id}", extra={"component": "routine"})
    else:
        # done / next / finished
        _active_session.completed_steps.append(step.id)
        ROUTINE_STEPS_ADVANCED.labels(routine=_active_session.routine_id, action="done").inc()
        logger.info(f"[ROUTINE] Completed step: {step.id}", extra={"component": "routine"})
        # Bridge: mark the corresponding selfcare gate so completing the
        # evening_meds step via routine_action("done") also suppresses the
        # scheduled selfcare nudge that would otherwise fire later. Reverse
        # direction of log_selfcare → advance_step.
        if log_step_selfcare:
            try:
                from orchestrator.selfcare_manager import mark_selfcare_from_routine_step

                mark_selfcare_from_routine_step(step)
            except Exception as e:
                # ERROR not warning: if this fires the selfcare/routine contract
                # has drifted — structural bug, needs to page. Matches the log
                # level on the reverse-direction bridge in selfcare_manager.
                logger.error(f"[ROUTINE] Selfcare bridge failed: {e}", exc_info=True)

    # Cancel current nudge
    _cancel_nudge()
    _active_session.nudge_count = 0

    # Move to next step
    _active_session.current_step_index += 1

    if _active_session.current_step_index >= len(_active_session.steps):
        return await _complete_routine()

    # Announce next step
    next_step = _active_session.steps[_active_session.current_step_index]
    _active_session.step_started_at = datetime.now()

    buffer_minutes, next_event = await _get_calendar_buffer()
    is_late = buffer_minutes is not None and buffer_minutes < 60
    is_last = _active_session.current_step_index == len(_active_session.steps) - 1
    steps_remaining = len(_active_session.steps) - _active_session.current_step_index

    announcement, kind = _build_step_announcement(
        step=next_step,
        buffer_minutes=buffer_minutes,
        next_event_title=next_event,
        is_first=False,
        is_last=is_last,
        is_late=is_late,
        steps_remaining=steps_remaining,
    )
    await _announce_voice(announcement, speaker=_active_session.speaker, announcement_type=_session_type(kind))

    # Fire HA action
    await _fire_step_ha_action(next_step)

    # Schedule nudge
    _schedule_nudge(_active_session.nudge_delay_minutes)

    return announcement


async def _pause_routine() -> str:
    global _active_session
    if _active_session is None:
        return "No routine is active."
    _active_session.paused = True
    _cancel_nudge()
    msg = "Routine paused. Say 'resume routine' when you're ready."
    await _announce_voice(msg, speaker=_active_session.speaker, announcement_type=_session_type(ROUTINE))
    return msg


async def _resume_routine() -> str:
    global _active_session
    if _active_session is None:
        return "No routine is active."
    if not _active_session.paused:
        return "Routine isn't paused."
    _active_session.paused = False
    step = _active_session.steps[_active_session.current_step_index]
    msg = f"Routine resumed. You're on: {step.label}. Let me know when you're done."
    await _announce_voice(msg, speaker=_active_session.speaker, announcement_type=_session_type(ROUTINE))
    _schedule_nudge(_active_session.nudge_delay_minutes)
    return msg


async def _stop_routine() -> str:
    global _active_session
    if _active_session is None:
        return "No routine is active."

    completed = len(_active_session.completed_steps)
    total = len(_active_session.steps)
    name = _active_session.display_name

    _cancel_nudge()

    # Record progress
    _record_routine_progress()

    msg = f"{name} stopped. {completed} of {total} steps done."
    await _announce_voice(msg, speaker=_active_session.speaker, announcement_type=_session_type(ROUTINE))

    _active_session = None
    return msg


async def _complete_routine() -> str:
    """All steps done — announce completion and clean up."""
    global _active_session

    completed = len(_active_session.completed_steps)
    skipped = len(_active_session.skipped_steps)
    total = len(_active_session.steps)
    name = _active_session.display_name

    # Build calendar summary for completion
    cal_summary = ""
    with contextlib.suppress(Exception):
        cal_summary = await _get_calendar_summary_text(days_ahead=0)

    parts = [f"{name} done."]
    if completed == total:
        parts.append("All steps complete.")
    else:
        parts.append(f"{completed} done, {skipped} skipped.")

    if cal_summary:
        parts.append(cal_summary)
    # The summary names today's events unless it's our own "clear" line.
    kind = ROUTINE_EVENT if cal_summary and cal_summary != _CLEAR_SCHEDULE else ROUTINE

    parts.append("Have a good one.")
    msg = " ".join(parts)

    await _announce_voice(msg, speaker=_active_session.speaker, announcement_type=_session_type(kind))

    # Record progress
    _record_routine_progress()

    ROUTINE_COMPLETED.labels(routine=_active_session.routine_id).inc()
    logger.info(
        f"[ROUTINE] Completed '{_active_session.routine_id}' ({completed}/{total} done, {skipped} skipped)",
        extra={"component": "routine"},
    )

    _active_session = None
    return msg


def _session_type(kind: str) -> str:
    """The type to announce ``kind`` as in the active session: once the
    session has read out a calendar title (``ROUTINE_EVENT``), every later
    announcement is ``ROUTINE_EVENT`` too. The title stays in the chat history
    the model reads, and the write-tool gate only reads the announcements
    since the user's last message: a plain "Almost done. Last thing: …" after
    an injected title, answered "okay", must still be judged."""
    session = _active_session
    if session is None:
        return kind
    if kind == ROUTINE_EVENT:
        session.named_event = True
    return ROUTINE_EVENT if session.named_event else kind


def current_step() -> Optional[RoutineStep]:
    """The active session's current step; None with no active session, a
    paused one, or past the last step. Read by the write-tool gate
    (``tool_intent``): what a ``routine_action`` done would mark."""
    session = _active_session
    if session is None or session.paused or not 0 <= session.current_step_index < len(session.steps):
        return None
    return session.steps[session.current_step_index]


def current_step_labels() -> Tuple[str, ...]:
    """The labels the active session's current step may be announced with
    (its label, and its fallback label when it has one); () without a
    current step (``current_step``). Read by the write-tool gate
    (``tool_intent.TurnIntent.acknowledged``): a short ack answers a plain
    routine step only while that step is the current one."""
    step = current_step()
    if step is None:
        return ()
    return tuple(label for label in (step.label, step.fallback_label) if label)


def _record_routine_progress():
    """Record routine completion in progress tracker (F-005)."""
    if _active_session is None:
        return
    try:
        import asyncio

        from orchestrator import progress_tracker

        completed = len(_active_session.completed_steps)
        progress_tracker.record_event(
            "routine_done",
            {
                "routine_id": _active_session.routine_id,
                "steps_completed": completed,
                "steps_skipped": len(_active_session.skipped_steps),
            },
        )
        asyncio.ensure_future(progress_tracker.check_and_announce_streaks())
    except Exception as e:
        logger.warning(f"[ROUTINE] Progress tracking failed: {e}")


async def get_routine_status() -> str:
    """Get current routine status."""
    if _active_session is None:
        return "No routine is active. Say 'start morning routine' or 'start evening routine'."

    step = _active_session.steps[_active_session.current_step_index]
    idx = _active_session.current_step_index + 1
    total = len(_active_session.steps)
    completed = len(_active_session.completed_steps)
    status = "paused" if _active_session.paused else "active"

    return (
        f"{_active_session.display_name} ({status}): step {idx} of {total} — {step.label}. "
        f"{completed} steps done so far."
    )


# ---------------------------------------------------------------------------
# Step announcement building
# ---------------------------------------------------------------------------


def _greeting_word(hour: int) -> str:
    if 4 <= hour < 12:
        return "Morning"
    if 12 <= hour < 17:
        return "Afternoon"
    return "Evening"


def _build_step_announcement(
    step: RoutineStep,
    buffer_minutes: Optional[int],
    next_event_title: Optional[str],
    is_first: bool,
    is_last: bool,
    is_late: bool,
    steps_remaining: int,
) -> Tuple[str, str]:
    """Build a TTS-friendly step announcement. Returns (text, announcement
    type): ``ROUTINE_EVENT`` when the text names the next calendar event,
    else ``ROUTINE``."""
    name = profile.user_name
    label = step.label

    # Use fallback label if running late
    if (
        is_late
        and step.fallback_label
        and step.fallback_threshold_minutes
        and buffer_minutes is not None
        and buffer_minutes < step.fallback_threshold_minutes
    ):
        label = step.fallback_label

    if is_first:
        greet = _greeting_word(datetime.now().hour)
        if is_late and next_event_title:
            return (
                f"{greet}, {name}. You're running a bit behind — "
                f"{next_event_title} is coming up. "
                f"First up: {label}. That's the priority."
            ), ROUTINE_EVENT
        return f"{greet}, {name}. First up: {label}. Let me know when you're done.", ROUTINE

    if is_last:
        return f"Almost done. Last thing: {label}.", ROUTINE

    # Middle step. The event goes before "Next:", not after it: the write-tool
    # gate matches a chat turn to every recent announcement that contains it,
    # so a plain "Got it. Next: …" that is part of an earlier event version
    # would count as outside text (still possible when the title itself holds
    # those words: that only makes the plain step strict).
    prefix = "Got it."
    if buffer_minutes is not None and next_event_title:
        return f"{prefix} About {buffer_minutes} minutes until {next_event_title}. Next: {label}.", ROUTINE_EVENT

    return f"{prefix} Next: {label}.", ROUTINE


# ---------------------------------------------------------------------------
# Nudge scheduling
# ---------------------------------------------------------------------------


async def _deliver_nudge() -> None:
    """Called by APScheduler when nudge timer fires."""
    global _active_session
    if _active_session is None or _active_session.paused:
        return

    step = _active_session.steps[_active_session.current_step_index]
    _active_session.nudge_count += 1

    # Per-routine overrides take precedence; fall through to globals.
    nudge_max = _active_session.nudge_max if _active_session.nudge_max is not None else shared.ROUTINE_NUDGE_MAX
    auto_skip = _active_session.auto_skip if _active_session.auto_skip is not None else shared.ROUTINE_AUTO_SKIP

    if _active_session.nudge_count > nudge_max:
        # Preferred escape: auto-skip the stuck step (gated by setting + skippable).
        if auto_skip and step.skippable:
            ROUTINE_AUTO_SKIPPED.labels(routine=_active_session.routine_id, step=step.id).inc()
            logger.info(f"[ROUTINE] Auto-skipping step '{step.id}' after {nudge_max} nudges")
            await advance_step("skip")
            return
        # Safety net for non-skippable / auto-skip-off: end the whole routine
        # instead of nudging forever. The 2026-04-17 evening routine was stuck
        # on evening_meds (skippable=false) and nudged through the night —
        # user heard "I'll move past your evening meds" as the first thing
        # after quiet hours lifted.
        ROUTINE_AUTO_ENDED.labels(routine=_active_session.routine_id, step=step.id).inc()
        logger.warning(
            f"[ROUTINE] Auto-ending '{_active_session.routine_id}' — stuck on "
            f"step '{step.id}' (skippable={step.skippable}, "
            f"auto_skip={auto_skip}) after {nudge_max} nudges"
        )
        await advance_step("stop")
        return

    # Pick nudge template
    idx = min(_active_session.nudge_count - 1, len(_NUDGE_TEMPLATES) - 1)
    message = _NUDGE_TEMPLATES[idx].format(label=step.label)

    await _announce_voice(message, speaker=_active_session.speaker, announcement_type=_session_type(ROUTINE))
    logger.info(
        f"[ROUTINE] Nudge {_active_session.nudge_count} for step '{step.id}'",
        extra={"component": "routine"},
    )


def _schedule_nudge(delay_minutes: int) -> None:
    """Schedule a recurring nudge job for the current step."""
    global _active_session
    if _active_session is None:
        return

    job_id = f"routine_nudge_{datetime.now().strftime('%H%M%S')}"
    _active_session.nudge_job_id = job_id

    shared.scheduler.add_job(
        _deliver_nudge,
        trigger="interval",
        minutes=delay_minutes,
        id=job_id,
        name="Routine step nudge",
        replace_existing=True,
    )


def _cancel_nudge() -> None:
    """Cancel the current nudge job."""
    from apscheduler.jobstores.base import JobLookupError

    global _active_session
    if _active_session is None or not _active_session.nudge_job_id:
        return
    job_id = _active_session.nudge_job_id
    try:
        shared.scheduler.remove_job(job_id)
    except JobLookupError:
        # Expected when the job removed itself (auto-end path calls stop from
        # inside the nudge job body). Noise-free debug line, not a warning.
        logger.debug(f"[ROUTINE] Nudge job {job_id} already gone")
    _active_session.nudge_job_id = None


# ---------------------------------------------------------------------------
# HA actions
# ---------------------------------------------------------------------------


async def _fire_step_ha_action(step: RoutineStep) -> None:
    """Fire Home Assistant action for a step (e.g., turn on lights)."""
    if not step.ha_action:
        return
    # Same rule as the wind-down dim rung: a scheduled routine can start while
    # the user is still asleep under sleep_mode, and lights would wake them.
    if shared.DND_ACTIVE:
        logger.info("[ROUTINE] DND active — skipping HA action for step %s", step.id)
        return
    # A routine started from chat, or already running when vacation mode came
    # on: don't switch lights on whoever is staying in the house.
    from orchestrator import vacation_mode

    if vacation_mode.is_on():
        logger.info("[ROUTINE] Vacation mode — skipping HA action for step %s", step.id)
        return
    try:
        entity_id = step.ha_action.get("entity_id", "")
        service = step.ha_action.get("service", "")
        data = step.ha_action.get("data", {})
        if entity_id and service:
            # check_live: HA answers 200 for an `unavailable` entity and does
            # nothing, which would log here as a done HA action.
            result = await shared.ha_client.call_service(entity_id, service, data, check_live="routine")
            if result.success:
                logger.info(f"[ROUTINE] HA action: {service} on {entity_id}", extra={"component": "routine"})
            elif result.dead_state:
                logger.warning(
                    "[ROUTINE] HA action skipped for step %s (%s): %s is %s in HA",
                    step.id,
                    service,
                    entity_id,
                    result.dead_state,
                )
            else:
                logger.warning("[ROUTINE] HA action failed for step %s (%s): %s", step.id, service, result.reason)
    except Exception as e:
        logger.warning(f"[ROUTINE] HA action error: {e}", exc_info=True)


# ---------------------------------------------------------------------------
# Calendar awareness
# ---------------------------------------------------------------------------


async def _get_calendar_buffer() -> tuple:
    """Get minutes until next calendar event. Returns (minutes, title) or (None, None)."""
    try:
        from zoneinfo import ZoneInfo

        from orchestrator.calendar_sources import get_calendar

        client = get_calendar(http_client=shared._http)
        if not client.is_configured:
            return (None, None)

        response = await client.get_upcoming(hours_ahead=4)
        if not response.success or not response.events:
            return (None, None)

        tz = ZoneInfo(shared.TIMEZONE)
        now = datetime.now(tz)
        for event in response.events:
            if event.all_day:
                continue
            minutes = int((event.start - now).total_seconds() / 60)
            if minutes > 0:
                return (minutes, event.title)

        return (None, None)
    except Exception as e:
        logger.warning(f"[ROUTINE] Calendar buffer check failed: {e}")
        return (None, None)


async def _get_calendar_summary_text(days_ahead: int = 0) -> str:
    """Get a brief calendar summary for step announcements."""
    try:
        from orchestrator.calendar_sources import get_calendar

        client = get_calendar(http_client=shared._http)
        if not client.is_configured:
            return ""

        hours = 12 if days_ahead == 0 else 36
        response = await client.get_upcoming(hours_ahead=hours)
        if not response.success or not response.events:
            return _CLEAR_SCHEDULE

        events = [e for e in response.events if not e.all_day][:3]
        if not events:
            return _CLEAR_SCHEDULE

        parts = []
        for e in events:
            time_str = e.start.strftime("%-I:%M %p") if hasattr(e.start, "strftime") else str(e.start)
            parts.append(f"{e.title} at {time_str}")

        return ", ".join(parts) + "."
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Prompt context injection
# ---------------------------------------------------------------------------


def get_active_routine_context() -> str:
    """Return active routine context for system prompt injection."""
    if _active_session is None:
        return ""

    step = _active_session.steps[_active_session.current_step_index]
    idx = _active_session.current_step_index + 1
    total = len(_active_session.steps)
    status = "PAUSED" if _active_session.paused else "ACTIVE"

    return (
        f"ACTIVE ROUTINE: {_active_session.display_name} ({status}, step {idx}/{total})\n"
        f'Current step: {step.label} — user can say "done", "skip", "pause routine", or "how am I on time"\n'
        f"When user says done/next/finished/skip during a routine, use the routine_action tool."
    )
