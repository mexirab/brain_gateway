"""Sleep timer for speakers: "play rain in the bedroom for an hour" stops on its own.

Why: the owner is moving off Google's built-in sleep sounds, which stop after a
chosen time. Media presets (``media_presets.py``) play until stopped, so
without this a sleep sound runs all night.

How the model asks for one (home_assistant tool, ``tool_handlers``):
- ``media_player.play_media`` with ``data: {"preset": "Rain", "minutes": 60}``
  plays the preset, then stops that speaker 60 minutes later;
- the ``sleep_timer`` service (``data: {"minutes": N}``) sets or replaces a
  timer on whatever that speaker is already playing (music cast from a phone
  too). ``{"minutes": 0}`` cancels it and the sound keeps playing. Nothing is
  sent to Home Assistant for it: ``sleep_timer`` is ours, not an HA service,
  and ``ha_guard`` never lets it through on any other path. The tool handler
  holds the speaker to the guard's ``media_stop`` policy (listed domain, deny
  list, device settings) first.
``minutes`` is 1-480 (8 hours, a night) and never reaches HA: the handler takes
it out of ``data`` before the guard, which drops any other ``minutes`` from
play_media (``_MEDIA_DATA_KEYS``) on every path.

What ends a timer early (``speaker_changed``): any successful ``play_media``,
``media_stop`` or ``turn_off`` on that same entity through
``HomeAssistantClient.call_service`` or the HA fast path / NLP path. So a new
play replaces it (with ``minutes``, a new timer) or makes it plays-until-
stopped (without), and "stop the music" leaves nothing pending. ``media_pause``
keeps it, as Google's does: a stop on a paused speaker is harmless. Jess's
announcements (``reminder_manager`` posts play_media itself) don't touch it: a
Cast announcement replaces the sound, and the stop then finds an idle speaker.

When it fires (``_fire``): the speaker is held to the guard's ``media_stop``
policy again (still a ``media_player``, not denied, not a device setting; else
``refused``, nothing sent), then its live state is read. Playing, paused,
buffering, on, or unreadable → ``media_stop`` through the internal
``call_service``. Off / idle / standby → nothing to stop (a Cast
``media_stop`` with no session is an HA 500). Unavailable or missing → nothing
can be sent. HA's own "unknown" (HA restarting, or a Cast it isn't connected
to) gets one more look ``RETRY_AFTER_S`` later, then counts as unavailable. A
failed stop is retried once ``RETRY_AFTER_S`` later, unless a newer timer has
taken the speaker over by then. Like Google's sleep timer
it stops whatever plays on that speaker then, even something cast from a
phone since. Vacation mode and sleep mode (DND) never hold it back: both only
silence what Jess says, and a stop says nothing.

Persistence: every change writes the whole set to ``app_state`` (key
``media_sleep_timers``, JSON ``{entity_id: {"stop_at": ISO UTC, "minutes":
N}}``), so a restart or deploy keeps them. ``restore()`` (startup, before the
scheduler starts) re-arms future ones; one that came due while the
orchestrator was down fires now if it is at most ``LATE_STOP_MAX_S`` late,
else it is dropped (a long outage must not stop something started since). A
store error is logged and never fails the play: the timer still runs in
memory until a restart.

Logs carry entity ids, minutes and times only, never a preset name (the
schema and the tool result hold those). Counted on
``bgw_media_sleep_timer_total{event}`` (``metrics.py``).

Known limits: one timer per entity, not per speaker group member (a timer on
``media_player.bedroom_pair`` isn't ended by a stop on one of its speakers,
and the reverse); the model can't read how long is left (the reply at set time
says when it stops); a timer that fires while Jess is speaking on that speaker
(an 8-hour timer at 23:00 and the 07:00 briefing) cuts the announcement short;
a reminder's phone push still goes out.
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from apscheduler.jobstores.base import JobLookupError

from orchestrator.metrics import MEDIA_SLEEP_TIMER_TOTAL

logger = logging.getLogger(__name__)

# Our own service name on the home_assistant tool (never sent to HA).
SERVICE = "sleep_timer"
MIN_MINUTES = 1
MAX_MINUTES = 480
# HA services that end a pending timer on success (see the module docstring).
ENDS_TIMER = frozenset({"play_media", "media_stop", "turn_off"})
APP_STATE_KEY = "media_sleep_timers"
JOB_PREFIX = "media_sleep_"
# A timer that came due while the orchestrator was down (deploy ≈ 1-2 min)
# still fires up to this late; also each job's misfire_grace_time.
LATE_STOP_MAX_S = 30 * 60
RETRY_AFTER_S = 120
# States with something a media_stop can end. None (state unknowable) → try.
_STOPPABLE = frozenset({"playing", "paused", "buffering", "on"})
# Offline, gone (404) or HA's own "unknown" (a Cast it isn't connected to).
_DEAD = frozenset({"unavailable", "missing", "unknown"})

_MINUTES_HINT = f"minutes must be a whole number from {MIN_MINUTES} to {MAX_MINUTES} ({MAX_MINUTES // 60} hours)"


@dataclass(frozen=True)
class SleepTimer:
    entity_id: str
    stop_at: datetime  # aware, UTC
    minutes: int
    # A fired job checks it is still the current timer for its entity.
    token: str


_timers: Dict[str, SleepTimer] = {}


# ---------------------------------------------------------------------------
# Parsing the tool call
# ---------------------------------------------------------------------------


def parse_minutes(value: Any, *, allow_zero: bool) -> Tuple[Optional[int], Optional[str]]:
    """``(minutes, None)`` or ``(None, refusal)``. Takes an int, a whole float
    or a digit string ("30"): the model sends all three."""
    if isinstance(value, bool):
        minutes = None
    elif isinstance(value, int):
        minutes = value
    elif isinstance(value, float) and value.is_integer():
        minutes = int(value)
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdecimal() and len(value.strip()) <= 4:
        minutes = int(value.strip())
    else:
        minutes = None
    if minutes is not None and ((minutes == 0 and allow_zero) or MIN_MINUTES <= minutes <= MAX_MINUTES):
        return minutes, None
    zero = "; 0 cancels the sleep timer" if allow_zero else ""
    return None, (
        f"Failed: {_MINUTES_HINT}{zero}. Without minutes, play_media plays until stopped. Nothing was changed."
    )


def split_minutes(entity_id: Any, service: Any, data: Any) -> Tuple[Any, Optional[int], Optional[str]]:
    """Take ``minutes`` out of a media_player call's data, before the guard.

    Returns ``(data without minutes, minutes or None, refusal or None)``. Only
    play_media and ``sleep_timer`` take it; another media_player service with
    it is refused (HA would answer 400 on the extra key), pointing at
    sleep_timer. Other domains and non-dict data come back untouched."""
    if not (isinstance(entity_id, str) and entity_id.startswith("media_player.")):
        return data, None, None
    if not isinstance(data, dict):
        return data, None, (_needs_minutes() if service == SERVICE else None)
    data = dict(data)
    if "minutes" not in data:
        return data, None, (_needs_minutes() if service == SERVICE else None)
    raw = data.pop("minutes")
    if service == "play_media":
        if raw is None:
            return data, None, None
        minutes, refusal = parse_minutes(raw, allow_zero=False)
        return data, minutes, refusal
    if service == SERVICE:
        minutes, refusal = parse_minutes(raw, allow_zero=True)
        return data, minutes, refusal
    return (
        data,
        None,
        (
            "Failed: minutes only goes with play_media or sleep_timer. To stop what is playing later, call "
            'sleep_timer with data {"minutes": N}. Nothing was changed.'
        ),
    )


def _needs_minutes() -> str:
    return (
        f'Failed: sleep_timer needs data {{"minutes": N}} ({MIN_MINUTES}-{MAX_MINUTES}), or {{"minutes": 0}} '
        "to cancel it. Nothing was changed."
    )


# ---------------------------------------------------------------------------
# Timers
# ---------------------------------------------------------------------------


def pending(entity_id: str) -> Optional[SleepTimer]:
    return _timers.get(entity_id)


def _job_id(entity_id: str) -> str:
    return f"{JOB_PREFIX}{entity_id}"


def _local_hhmm(when: datetime) -> str:
    from orchestrator import shared

    return when.astimezone(ZoneInfo(shared.TIMEZONE)).strftime("%H:%M")


def _persist() -> None:
    """Write every pending timer. Logged, never raised: a store error must not
    fail the play (the timer still runs until a restart)."""
    from orchestrator import state_store

    try:
        if _timers:
            value = {t.entity_id: {"stop_at": t.stop_at.isoformat(), "minutes": t.minutes} for t in _timers.values()}
            state_store.set_app_state(APP_STATE_KEY, json.dumps(value, sort_keys=True))
        else:
            state_store.delete_app_state(APP_STATE_KEY)
    except Exception as e:
        logger.error("[MEDIA_TIMER] Couldn't save sleep timers (%s); they won't survive a restart", type(e).__name__)


def _arm(timer: SleepTimer, run_at: datetime, attempt: int = 1) -> None:
    """One job per entity. Running, ``replace_existing`` swaps it in place (a
    refused add keeps the old one). Before ``scheduler.start()`` (``restore``)
    add_job only queues, and remove_job / get_job see only the first queued
    job with an id (a cancel would miss the second): the old one goes first."""
    from orchestrator import shared

    if not shared.scheduler.running:
        _drop_job(timer.entity_id)
    shared.scheduler.add_job(
        _fire,
        trigger="date",
        run_date=run_at,
        args=[timer.entity_id, timer.token, attempt],
        id=_job_id(timer.entity_id),
        name="Media sleep timer",
        replace_existing=True,
        misfire_grace_time=LATE_STOP_MAX_S,
    )


def _drop_job(entity_id: str) -> None:
    from orchestrator import shared

    with contextlib.suppress(JobLookupError):  # already fired or never armed
        shared.scheduler.remove_job(_job_id(entity_id))


def set_timer(entity_id: str, minutes: int, *, now: Optional[datetime] = None) -> Tuple[SleepTimer, bool]:
    """Stop ``entity_id`` in ``minutes``, replacing any timer it had.
    Returns ``(timer, replaced)``. Raises if the scheduler refuses the job
    (nothing is then kept)."""
    now = now or datetime.now(UTC)
    replaced = entity_id in _timers
    timer = SleepTimer(entity_id, now + timedelta(minutes=minutes), minutes, uuid.uuid4().hex[:8])
    _arm(timer, timer.stop_at)
    _timers[entity_id] = timer
    _persist()
    MEDIA_SLEEP_TIMER_TOTAL.labels(event="scheduled").inc()
    logger.info(
        "[MEDIA_TIMER] Set: entity=%s minutes=%d stop_at=%s replaced=%s",
        entity_id,
        minutes,
        timer.stop_at.isoformat(timespec="seconds"),
        replaced,
    )
    return timer, replaced


def cancel(entity_id: str, *, reason: str) -> Optional[SleepTimer]:
    """Drop the speaker's pending timer. ``reason``: ``cancelled`` (the user
    asked) or ``superseded`` (a later play / stop / off). Returns the timer
    that was pending, or None."""
    timer = _timers.pop(entity_id, None)
    if timer is None:
        return None
    _drop_job(entity_id)
    _persist()
    MEDIA_SLEEP_TIMER_TOTAL.labels(event=reason).inc()
    logger.info("[MEDIA_TIMER] Ended early (%s): entity=%s minutes=%d", reason, entity_id, timer.minutes)
    return timer


def speaker_changed(entity_id: str, service: str) -> None:
    """A play_media / media_stop / turn_off on ``entity_id`` went through:
    end its pending timer. Cheap when there is none; never raises (it runs
    after a successful HA call)."""
    if service not in ENDS_TIMER or entity_id not in _timers:
        return
    try:
        cancel(entity_id, reason="superseded")
    except Exception as e:
        logger.error("[MEDIA_TIMER] Couldn't end the timer on %s (%s)", entity_id, type(e).__name__)


def _still_allowed(entity_id: str) -> bool:
    """What the guard holds a sleep_timer to (``media_stop``'s policy),
    checked again when it fires: a speaker, not denied, not a device setting."""
    from orchestrator.ha_guard import ha_device_setting, ha_tool_denied

    return entity_id.startswith("media_player.") and not ha_tool_denied(entity_id) and not ha_device_setting(entity_id)


def _retry(timer: SleepTimer, state: Optional[str], reason: str) -> bool:
    """Look again ``RETRY_AFTER_S`` from now (attempt 2). False when the
    scheduler won't take the job (shutting down mid-restart)."""
    try:
        _arm(timer, datetime.now(UTC) + timedelta(seconds=RETRY_AFTER_S), attempt=2)
    except Exception as e:
        logger.error("[MEDIA_TIMER] Couldn't re-arm the stop for %s (%s)", timer.entity_id, type(e).__name__)
        return False
    _timers[timer.entity_id] = timer
    MEDIA_SLEEP_TIMER_TOTAL.labels(event="retry").inc()
    # INFO: only the final failure belongs in the self-audit digest.
    logger.info(
        "[MEDIA_TIMER] Stop not done on %s (state=%s, %s); trying again in %ds",
        timer.entity_id,
        state,
        reason,
        RETRY_AFTER_S,
    )
    return True


async def _fire(entity_id: str, token: str, attempt: int = 1) -> None:
    """The scheduled stop. See the module docstring for each outcome."""
    from orchestrator import shared

    timer = _timers.get(entity_id)
    if timer is None or timer.token != token:
        return  # cancelled or replaced after this job was armed
    if not _still_allowed(entity_id):
        # Denied or made a device setting since it was set (or a restored
        # row that never was a speaker): the guard would refuse it now.
        _timers.pop(entity_id, None)
        _persist()
        MEDIA_SLEEP_TIMER_TOTAL.labels(event="refused").inc()
        logger.warning("[MEDIA_TIMER] Fired: entity=%s isn't a speaker chat may control now; not stopped", entity_id)
        return
    client = shared.ha_client
    state = await client.live_state(entity_id)
    if _timers.get(entity_id) is not timer:
        return  # cancelled, replaced or ended by a new play during the read
    if state == "unknown" and attempt == 1 and _retry(timer, state, "HA says unknown"):
        return  # HA restarting: a Cast reads "unknown" until it reconnects
    if state in _DEAD or (state is not None and state not in _STOPPABLE):
        _timers.pop(entity_id, None)
        _persist()
        event = "unavailable" if state in _DEAD else "idle"
        MEDIA_SLEEP_TIMER_TOTAL.labels(event=event).inc()
        logger.info("[MEDIA_TIMER] Fired: entity=%s state=%s, nothing to stop", entity_id, state)
        return
    # Out before the stop: its own media_stop must not end it as "superseded"
    # (call_service → speaker_changed).
    _timers.pop(entity_id, None)
    result = await client.call_service(entity_id, "media_stop", {})
    if result.success:
        _persist()
        MEDIA_SLEEP_TIMER_TOTAL.labels(event="stopped").inc()
        logger.info("[MEDIA_TIMER] Fired: entity=%s stopped after %d min", entity_id, timer.minutes)
        return
    reason = (result.details or {}).get("error", "unknown")
    if entity_id in _timers:
        # A newer timer was set while the stop was in flight: it owns the
        # speaker now and will stop it. Not a failure.
        _persist()
        logger.info("[MEDIA_TIMER] Stop failed on %s (%s); a newer timer has taken over", entity_id, reason)
        return
    if attempt == 1 and _retry(timer, state, reason):
        return
    _persist()
    MEDIA_SLEEP_TIMER_TOTAL.labels(event="failed").inc()
    logger.warning(
        "[MEDIA_TIMER] Stop failed on %s (state=%s, %s); the speaker may still be playing", entity_id, state, reason
    )


def restore(now: Optional[datetime] = None) -> Dict[str, int]:
    """Re-arm saved timers at startup (call before ``scheduler.start()``).
    Never raises: a bad store or entry is logged and skipped."""
    from orchestrator import state_store

    now = now or datetime.now(UTC)
    counts = {"restored": 0, "late": 0, "expired": 0}
    try:
        raw = state_store.get_app_state(APP_STATE_KEY)
        saved = json.loads(raw) if raw else {}
        if not isinstance(saved, dict):
            raise ValueError("not an object")
    except Exception as e:
        logger.error("[MEDIA_TIMER] Couldn't read saved sleep timers (%s); none restored", type(e).__name__)
        return counts
    from orchestrator.ha_guard import ENTITY_ID_RE

    for entity_id, entry in saved.items():
        try:
            if not (isinstance(entity_id, str) and ENTITY_ID_RE.fullmatch(entity_id)):
                raise ValueError("bad entity id")
            stop_at = datetime.fromisoformat(entry["stop_at"]).astimezone(UTC)
            minutes = int(entry["minutes"])
        except Exception as e:
            logger.warning("[MEDIA_TIMER] Skipping a saved timer (%s)", type(e).__name__)
            continue
        late = (now - stop_at).total_seconds()
        if late > LATE_STOP_MAX_S:
            MEDIA_SLEEP_TIMER_TOTAL.labels(event="expired").inc()
            logger.warning(
                "[MEDIA_TIMER] Dropped a timer that came due %d min ago while down: entity=%s",
                late // 60,
                entity_id,
            )
            counts["expired"] += 1
            continue
        timer = SleepTimer(entity_id, stop_at, minutes, uuid.uuid4().hex[:8])
        # Past due: fire soon, a few seconds apart.
        run_at = stop_at if late < 0 else now + timedelta(seconds=10 + 5 * counts["late"])
        try:
            _arm(timer, run_at)
        except Exception as e:
            logger.error("[MEDIA_TIMER] Couldn't re-arm the timer on %s (%s)", entity_id, type(e).__name__)
            continue
        _timers[entity_id] = timer
        counts["late" if late >= 0 else "restored"] += 1
        MEDIA_SLEEP_TIMER_TOTAL.labels(event="restored").inc()
    _persist()
    if any(counts.values()):
        logger.info(
            "[MEDIA_TIMER] Restore: %d re-armed, %d past due firing now, %d dropped",
            counts["restored"],
            counts["late"],
            counts["expired"],
        )
    return counts


# ---------------------------------------------------------------------------
# Tool replies (model-facing)
# ---------------------------------------------------------------------------


def set_reply(timer: SleepTimer, replaced: bool) -> str:
    when = _local_hhmm(timer.stop_at)
    again = " (this replaces the earlier sleep timer)" if replaced else ""
    return f"Sleep timer set: it stops at {when}, in {timer.minutes} min{again}."


def cancel_reply(label: str, timer: Optional[SleepTimer]) -> str:
    if timer is None:
        return f"There was no sleep timer on {label}. Nothing was changed."
    return f"Sleep timer on {label} cancelled; it keeps playing until stopped."


def ended_note(service: str) -> str:
    """Appended to a play / stop / off reply that ended a pending timer."""
    if service == "play_media":
        return "Its earlier sleep timer was cancelled: this plays until stopped."
    return "Its sleep timer was cancelled too."
