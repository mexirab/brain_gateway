"""
Meal & Self-Care Nudges (F-008).

Monitors time since last meal, medication schedule, hydration, and movement.
Nudges via TTS at appropriate intervals. Gentle external signals, not nagging.
"""

import asyncio
import logging
import math
import re
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from orchestrator import shared
from orchestrator.metrics import SELFCARE_LOGGED
from orchestrator.reminder_manager import _announce_voice, _send_notification

logger = logging.getLogger(__name__)


@dataclass
class SelfCareState:
    last_meal_reported: Optional[datetime] = None
    last_hydration_nudge: Optional[datetime] = None
    last_movement_nudge: Optional[datetime] = None
    last_med_confirmation: Dict[str, datetime] = field(default_factory=dict)
    sitting_since: Optional[datetime] = None


# Module state (restored from DB on import)
_state = SelfCareState()


# Detail markers that identify a BROAD "took my meds" confirmation (vs. a single
# named med). These come from record_medication_logged's callers: the Telegram
# ✓ Done nudge ("telegram:medication nudge"), the routine bridge ("routine:meds"),
# grouped confirmations ("morning meds (...)"), and the bare default "medication".
# _restore_state uses this to decide whether to rebuild the generic "medication"
# gate that _check_meds reads first.
_BROAD_MED_MARKERS = ("medication", "meds", "nudge", "routine:")


def _is_broad_med_confirmation(label: str) -> bool:
    """True if a selfcare_log med `detail` was a window-wide confirmation rather
    than one named med — so restoring it should re-arm the generic gate."""
    return any(marker in label for marker in _BROAD_MED_MARKERS)


def _restore_state() -> None:
    """Restore selfcare state from persistent storage on startup."""
    try:
        from orchestrator.state_store import get_last_selfcare, get_selfcare_today

        last_meal = get_last_selfcare("meal")
        if last_meal:
            _state.last_meal_reported = last_meal
            logger.info(f"[SELFCARE] Restored last meal: {last_meal.strftime('%-I:%M %p')}")

        last_water = get_last_selfcare("water")
        if last_water:
            _state.last_hydration_nudge = last_water

        last_movement = get_last_selfcare("movement")
        if last_movement:
            _state.last_movement_nudge = last_movement
            _state.sitting_since = last_movement

        # Restore today's med confirmations. _check_meds gates FIRST on the
        # generic "medication" key (set by record_medication_logged — Telegram
        # ✓ Done taps, the routine bridge, grouped "morning meds" logs). Rebuilding
        # only per-label keys (the old behavior) left that generic gate empty, so
        # every restart re-fired an already-taken med nudge: the "I tapped Done but
        # the meds reminder keeps coming" bug, amplified by frequent deploys.
        #
        # KNOWN GAP: the generic gate only suppresses when its hour is <12
        # (morning) or >=17 (evening), so a broad confirmation logged 12:00–16:59
        # re-arms the key but matches neither window. Harmless in the default
        # 07:00/21:00 schedule (no window is open then); if meds `times` move into
        # that band the duplicate nudge can resurface — a _check_meds limitation to
        # revisit later (gate on the configured window start, not a fixed hour).
        try:
            from orchestrator.data_manager import get_medications

            _daily = get_medications().get("daily", {})
            configured_meds = {
                (m.get("name") or "").lower()
                for window in ("morning", "evening")
                for m in _daily.get(window, [])
                if m.get("name")
            }
        except Exception:
            configured_meds = set()

        today_meds = get_selfcare_today("medication")
        generic_ts: Optional[datetime] = None
        for entry in today_meds:
            med_name = (entry.get("detail") or "medication").lower()
            logged_at = datetime.fromisoformat(entry["logged_at"])
            _state.last_med_confirmation[med_name] = logged_at
            _expand_med_confirmation(med_name, logged_at)
            # Broad confirmations re-arm the generic gate; a single named-med log
            # ("I took my Guanfacine") must NOT, or it would wrongly suppress the
            # window's other meds. Guard on the configured med list so a future
            # drug whose NAME contains a marker (e.g. "meds") is still treated as
            # specific. Keep the latest dose for the window hour-check.
            if (
                med_name not in configured_meds
                and _is_broad_med_confirmation(med_name)
                and (generic_ts is None or logged_at > generic_ts)
            ):
                generic_ts = logged_at
        if generic_ts is not None:
            _state.last_med_confirmation["medication"] = generic_ts

        if today_meds:
            logger.info(
                "[SELFCARE] Restored %d med confirmation(s); generic gate armed=%s%s",
                len(today_meds),
                generic_ts is not None,
                f" (latest {generic_ts.strftime('%-I:%M %p')})" if generic_ts else "",
            )

    except Exception as e:
        logger.warning(f"[SELFCARE] Failed to restore state from DB: {e}")


# Called from orchestrator.py startup_event() after state_store.init_db()


def record_meal_logged(label: str = "a meal") -> None:
    """Advance the meal nudge gate.

    Called by both the selfcare_log tool and meal_manager.log_meal so
    either code path stops the "no meals logged today" scheduler nudge.
    Keeps _state.last_meal_reported (in-memory, read by _check_meals)
    in sync with the selfcare_log SQLite table (used to restore state
    on startup). Safe to call from sync contexts.
    """
    from orchestrator.state_store import save_selfcare_log

    _state.last_meal_reported = datetime.now()
    save_selfcare_log("meal", label)
    SELFCARE_LOGGED.labels(action="meal").inc()
    _resolve_inbox("meal")
    logger.info("[SELFCARE] Meal logged", extra={"component": "selfcare"})


def refresh_last_meal() -> None:
    """Recompute the meal nudge gate from selfcare_log (after a row was removed)."""
    from orchestrator.state_store import get_last_selfcare

    _state.last_meal_reported = get_last_selfcare("meal")


def unrecord_meal_logged(label: str, since: str) -> bool:
    """Undo ``record_meal_logged(label)``: delete its row and recompute the
    meal nudge gate from what's left. False when nothing matched."""
    from orchestrator.state_store import delete_selfcare_log

    if delete_selfcare_log("meal", label, since) is None:
        return False
    refresh_last_meal()
    logger.info("[SELFCARE] Meal log removed", extra={"component": "selfcare"})
    return True


def record_medication_logged(label: str = "medication") -> None:
    """Advance the medication nudge gate.

    Public sync helper so other subsystems (routine_manager completing a
    meds step) can keep the selfcare state in sync without duplicating
    log_selfcare's branching. Sets the generic 'medication' key in addition
    to the label-keyed entry so _check_meds's primary gate fires regardless
    of whether _expand_med_confirmation can infer the window from the label
    (e.g. 'routine:meds' doesn't contain 'morning'/'evening').
    """
    from orchestrator.state_store import save_selfcare_log

    now = datetime.now()
    _state.last_med_confirmation[label.lower()] = now
    _state.last_med_confirmation["medication"] = now
    _expand_med_confirmation(label, now)
    save_selfcare_log("medication", label)
    SELFCARE_LOGGED.labels(action="medication").inc()
    _resolve_inbox("medication")
    logger.info("[SELFCARE] Med logged", extra={"component": "selfcare"})


def record_hydration_logged(label: str = "water") -> None:
    """Advance the hydration nudge gate."""
    from orchestrator.state_store import save_selfcare_log

    _state.last_hydration_nudge = datetime.now()
    save_selfcare_log("water", label)
    SELFCARE_LOGGED.labels(action="water").inc()
    _resolve_inbox("water")
    logger.info(f"[SELFCARE] Hydration logged ({label.split(':', 1)[0]})", extra={"component": "selfcare"})


def _advance_movement_clock(ts: datetime) -> None:
    """Move the sitting clock and the nudge gate forward to `ts`, never back."""
    if _state.sitting_since is None or ts > _state.sitting_since:
        _state.sitting_since = ts
    if _state.last_movement_nudge is None or ts > _state.last_movement_nudge:
        _state.last_movement_nudge = ts


def record_movement_logged(label: str = "movement", at: Optional[datetime] = None) -> None:
    """Advance the movement nudge gate (resets sitting_since too).

    Called by workout_manager.log_set so lifting a set counts as movement
    and suppresses the "you've been sitting for N minutes" nudge that
    would otherwise fire while the user is actively at the gym.

    `at` is when the movement happened, if earlier than now (phone sensor
    data arrives late); the default is now. The clock never moves backwards.
    """
    from orchestrator.state_store import save_selfcare_log

    _advance_movement_clock(at or datetime.now())
    save_selfcare_log("movement", label)
    SELFCARE_LOGGED.labels(action="movement").inc()
    _resolve_inbox("movement")
    logger.info(f"[SELFCARE] Movement logged ({label.split(':', 1)[0]})", extra={"component": "selfcare"})


# ---------------------------------------------------------------------------
# Movement seen by the phone (Home Assistant iPhone-app Apple Health sensors)
# ---------------------------------------------------------------------------
#
# The movement nudge only knew about movement someone LOGGED, so it nagged
# after the user had already been up and walking. When MOVEMENT_STEPS_ENTITY /
# MOVEMENT_STAND_ENTITY name HA sensors, every check_selfcare cycle (15 min)
# reads them: steps gained since the last read >= MOVEMENT_STEPS_THRESHOLD, or
# one more Apple Watch stand hour, counts as movement and resets the sitting
# clock. Both are "since local midnight" totals. Use the HA app's Apple Health
# steps sensor (HealthKit: phone + Watch); its plain pedometer "steps" sensor
# counts only steps taken with the phone in a pocket.
#
# The movement time is when HA received the phone's update (`last_changed`,
# held inside [baseline read, now]). iOS sends updates roughly hourly by day,
# so a walk can be credited up to an hour late, and a nudge can still land
# between a walk and the phone's report.
#
# Fail open toward nudging: a missing / unavailable / garbage reading is no
# evidence, so the timer behaves exactly as it did without this feature. A
# drop within a day (a dip, a deduplication, a bad value) is no evidence
# either, and keeps the higher baseline, so a dip-then-recovery can't fake a
# walk — until a second, different phone report confirms the lower count.
# Only a count that went DOWN on a later day is a new day's total (an HA
# restart overnight restores yesterday's value with a new last_changed; that
# is a carry-over, not new steps). A new day's steps were walked at an
# unknown time, so they never move the clock inside today's movement hours.
# Baselines are RAM-only: after a restart the first read only sets them.
# Never log the values (health data) or the entity ids (they carry the
# phone's name) — only the kind and the read result.

_MOVEMENT_ROW_MIN_GAP_S = 30 * 60  # at most one selfcare_log row per 30 min
# Plausibility caps for a since-midnight total; above = bad_value.
_MOVEMENT_MAX_VALUE = {"steps": 200_000.0, "stand": 24.0}


@dataclass
class _HealthMovementState:
    # kind -> (value, the day that value counts, when it was read)
    baseline: Dict[str, Tuple[float, date, datetime]] = field(default_factory=dict)
    last_result: Dict[str, str] = field(default_factory=dict)  # kind -> last read result
    drop_seen: Dict[str, datetime] = field(default_factory=dict)  # kind -> last_changed of an unconfirmed drop
    last_warned: Dict[str, Tuple[str, float]] = field(default_factory=dict)  # kind -> (result, monotonic)
    last_row: Optional[datetime] = None


_health = _HealthMovementState()


def _movement_sensors() -> List[Tuple[str, str]]:
    return [
        (kind, entity)
        for kind, entity in (("steps", shared.MOVEMENT_STEPS_ENTITY), ("stand", shared.MOVEMENT_STAND_ENTITY))
        if entity
    ]


def _parse_ha_time(raw: Any) -> Optional[Tuple[float, datetime]]:
    """HA's ISO timestamp (with offset) → (epoch seconds, local naive time).

    Local naive = the clock datetime.now() uses (the container's TZ). None
    for anything missing, naive, malformed or out of range.
    """
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            return None
        return dt.timestamp(), dt.astimezone().replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        return None


def _note_read_result(kind: str, result: str, status: Optional[int] = None, error_type: str = "") -> None:
    """Count a read; log only when a sensor starts failing, fails a different
    way, or recovers (WARNING feeds the self-audit digest, so a dead sensor
    gets noticed without an alert). `error_type` is an exception class name only."""
    from orchestrator.metrics import MOVEMENT_HEALTH_READ

    MOVEMENT_HEALTH_READ.labels(kind=kind, result=result).inc()
    previous = _health.last_result.get(kind)
    _health.last_result[kind] = result
    last_warned = _health.last_warned.get(kind)
    # A sensor flapping the same way (e.g. HA timeouts) warns at most hourly.
    repeat = last_warned is not None and last_warned[0] == result and _time.monotonic() - last_warned[1] < 3600
    if result != "ok" and result != previous and not repeat:
        _health.last_warned[kind] = (result, _time.monotonic())
        hint = " (check MOVEMENT_STEPS_ENTITY / MOVEMENT_STAND_ENTITY)" if result == "not_found" else ""
        logger.warning(
            "[SELFCARE] Movement %s sensor read failing: %s%s%s%s — movement from the phone is off until it reads again",
            kind,
            result,
            f" http {status}" if status else "",
            f" ({error_type})" if error_type else "",
            hint,
        )
    elif result == "ok" and previous not in (None, "ok"):
        logger.info("[SELFCARE] Movement %s sensor reading again", kind)


def _parse_state_number(raw: Any) -> float:
    """An HA state string → float; NaN for anything else (HA sends strings)."""
    if not isinstance(raw, str):
        return math.nan
    try:
        return float(raw)
    except ValueError:
        return math.nan


async def _read_movement_sensor(kind: str, entity_id: str) -> Optional[Tuple[float, Optional[datetime]]]:
    """One HA state read → (value, last_changed as local naive time), or None.

    Talks to HA directly (like jobs_monitoring) rather than through
    ha_client.get_entity_state, so a failure never reaches a log with the
    entity id. Never raises, and never lets an exception's text (it holds the
    URL) reach a log.
    """
    from orchestrator.metrics import MOVEMENT_HEALTH_LAST_UPDATE

    try:
        resp = await shared._http.get(
            f"{shared.HA_URL}/api/states/{entity_id}",
            headers={"Authorization": f"Bearer {shared.HA_TOKEN}"},
            timeout=5.0,
        )
    except Exception as e:
        _note_read_result(kind, "unreachable", error_type=type(e).__name__)
        return None
    if resp.status_code != 200:
        _note_read_result(kind, "not_found" if resp.status_code == 404 else "http_error", resp.status_code)
        return None
    try:
        data = resp.json()
    except Exception:
        data = None
    if not isinstance(data, dict):
        _note_read_result(kind, "bad_value")
        return None

    raw_state = data.get("state")
    if raw_state in (None, "", "unknown", "unavailable"):
        _note_read_result(kind, "unavailable")
        return None
    value = _parse_state_number(raw_state)
    if not math.isfinite(value) or not 0 <= value <= _MOVEMENT_MAX_VALUE[kind]:
        _note_read_result(kind, "bad_value")
        return None

    # The age gauge tracks the phone's last REPORT (last_reported moves even
    # when the value didn't change), so "sat still for hours" doesn't look
    # like "the app stopped reporting". The movement time uses last_changed.
    for key in ("last_reported", "last_updated", "last_changed"):
        reported = _parse_ha_time(data.get(key))
        if reported is not None:
            if reported[0] <= _time.time() + 300:
                MOVEMENT_HEALTH_LAST_UPDATE.labels(kind=kind).set(reported[0])
            break
    changed = _parse_ha_time(data.get("last_changed"))
    _note_read_result(kind, "ok")
    return value, (changed[1] if changed else None)


async def _refresh_movement_from_health(now: datetime) -> None:
    """Reset the sitting clock if the phone's sensors show the user moved
    since the last check. Never raises out to check_selfcare (it wraps it)."""
    from orchestrator.metrics import MOVEMENT_AUTO_DETECTED, MOVEMENT_HEALTH_READ
    from orchestrator.selfcare_schedule import category_enabled

    sensors = _movement_sensors()
    if not sensors or not shared.HA_URL or not shared.HA_TOKEN:
        return
    if not category_enabled("movement"):
        return
    for kind, _entity in sensors:
        # Create the series at 0 so the first real increment isn't lost to increase().
        MOVEMENT_HEALTH_READ.labels(kind=kind, result="ok")
        MOVEMENT_AUTO_DETECTED.labels(source=kind)

    readings = await asyncio.gather(
        *(_read_movement_sensor(kind, entity) for kind, entity in sensors), return_exceptions=True
    )

    moved_at: Optional[datetime] = None
    moved_source = ""
    for (kind, _entity), reading in zip(sensors, readings, strict=True):
        if isinstance(reading, BaseException):
            # _read_movement_sensor never raises, so this is a bug; type only.
            logger.warning("[SELFCARE] Movement %s sensor read crashed (%s)", kind, type(reading).__name__)
            continue
        if reading is None:
            continue  # keep the old baseline; the next good read covers the gap
        step = _apply_movement_reading(kind, reading, now)
        if step is not None and (moved_at is None or step > moved_at):
            moved_at, moved_source = step, kind

    if moved_at is not None:
        _note_phone_movement(moved_at, moved_source, now)


def _apply_movement_reading(kind: str, reading: Tuple[float, Optional[datetime]], now: datetime) -> Optional[datetime]:
    """Fold one good reading into the baseline; return when the user moved
    (if this reading shows movement), else None."""
    value, changed = reading
    base = _health.baseline.get(kind)
    if base is None:
        day = min(changed.date(), now.date()) if changed else now.date()
        _health.baseline[kind] = (value, day, now)  # first read: baseline only
        return None
    base_value, base_day, base_read = base
    # The day a since-midnight total belongs to: when the phone sent it, never
    # in the future. No timestamp: assume the baseline's day.
    value_day = min(changed.date(), now.date()) if changed else base_day

    new_day_total = False
    if value < base_value:
        if value_day > base_day:
            # The counter reset at midnight: a new day's total, every step of it new.
            gained, new_day_total = value, True
            _health.drop_seen.pop(kind, None)
            _health.baseline[kind] = (value, value_day, now)
        else:
            # A drop within a day — a dip, a HealthKit dedup, a bad report — is
            # no evidence and keeps the higher baseline, so a dip that recovers
            # can't fake a walk. A drop the phone confirms with a second,
            # different report is real (e.g. a baseline left too high): take it.
            first_drop = _health.drop_seen.get(kind)
            if changed is not None and first_drop is not None and changed != first_drop:
                _health.baseline[kind] = (value, max(value_day, base_day), now)
                _health.drop_seen.pop(kind, None)
                logger.info("[SELFCARE] Movement %s count went down and stayed down; using the lower count", kind)
            elif first_drop is None and changed is not None:
                _health.drop_seen[kind] = changed
            return None
    else:
        # Same or higher. On a later day with a value that didn't drop this is
        # a carry-over of the old total (HA restored the state after an
        # overnight restart, or a late report), not a new day: keep its day.
        gained = value - base_value
        _health.drop_seen.pop(kind, None)
        _health.baseline[kind] = (value, base_day, now)

    needed = shared.MOVEMENT_STEPS_THRESHOLD if kind == "steps" else 1
    if gained < needed:
        return None
    # When it happened: the sensor's last change, held between the baseline
    # read and now (a stale or odd timestamp can't move the clock outside the
    # window this reading covers).
    when = min(max(changed or now, base_read), now)
    if new_day_total:
        # Steps since midnight, walked at an unknown time. Reported before
        # today's movement hours start: credit them (the morning walk). Reported
        # inside them: they can't tell us the user moved within the window, so
        # no credit (no clock move, no row, no resolved nudge card).
        day_start = _movement_day_start(now)
        if day_start is not None and when > day_start:
            return None
    return when


def _note_phone_movement(moved_at: datetime, source: str, now: datetime) -> None:
    """Apply phone-detected movement to the nudge state."""
    from orchestrator.metrics import MOVEMENT_AUTO_DETECTED

    if _state.sitting_since is not None and moved_at <= _state.sitting_since:
        return  # a newer movement is already on record
    MOVEMENT_AUTO_DETECTED.labels(source=source).inc()
    if _health.last_row is not None and (now - _health.last_row).total_seconds() < _MOVEMENT_ROW_MIN_GAP_S:
        # Walking around keeps tripping the threshold; move the clock but
        # don't add a log row every 15 minutes.
        _advance_movement_clock(moved_at)
        return
    _health.last_row = now
    record_movement_logged(f"health:{source}", at=moved_at)


def record_selfcare(kind: str, label: str) -> bool:
    """Dispatch to the matching record_*_logged helper. False for an unknown kind.

    Shared by every one-tap Done path (reminder ack bridge, Telegram nudge
    button, dashboard inbox) so the kind → recorder mapping lives in one place.
    """
    recorder = {
        "medication": record_medication_logged,
        "meal": record_meal_logged,
        "water": record_hydration_logged,
        "movement": record_movement_logged,
    }.get(kind)
    if recorder is None:
        return False
    recorder(label)
    return True


def _resolve_inbox(kind: str) -> None:
    """Clear any pending dashboard inbox card for this selfcare kind — the user
    has logged it some other way (voice, Telegram, routine). Never raises."""
    try:
        from orchestrator import inbox

        inbox.resolve_selfcare(kind, resolution="done", via="logged")
    except Exception as e:
        logger.warning("[SELFCARE] Inbox resolve failed: %s", type(e).__name__)


def mark_selfcare_from_routine_step(step) -> None:
    """Update selfcare state when a routine step completes.

    The reverse direction of log_selfcare's routine bridge: when the user
    completes a step via routine_action("done"), keep selfcare state in
    sync so the scheduled selfcare nudge for that action doesn't fire
    later. Silent no-op for steps that don't map to any selfcare action.
    """
    action = _infer_selfcare_action(step)
    if action is None:
        return
    record_selfcare(action, f"routine:{getattr(step, 'id', '?')}")


def _infer_selfcare_action(step) -> Optional[str]:
    """Return the selfcare action a step corresponds to, or None."""
    if step is None:
        return None
    for action in _ACTION_KEYWORDS:
        if _step_matches_selfcare_action(step, action):
            return action
    return None


# ---------------------------------------------------------------------------
# Logging actions (tool handler)
# ---------------------------------------------------------------------------


async def log_selfcare(action: str, detail: Optional[str] = None) -> str:
    """Log a self-care action. Called by the selfcare_log tool.

    Persists to SQLite so state survives orchestrator restarts.
    """
    from orchestrator.state_store import save_selfcare_log

    now = datetime.now()

    if action == "meal":
        meal_type = detail or "a meal"
        record_meal_logged(meal_type)
        result = f"Logged — you had {meal_type}."

    elif action == "medication":
        med_name = detail or "medication"
        _state.last_med_confirmation[med_name.lower()] = now
        # Also mark individual meds if a group phrase like "morning meds" was used
        _expand_med_confirmation(med_name, now)
        # NOTE: intentionally does NOT set the generic "medication" key here —
        # preserves prior behavior where users logging individual meds ("I took
        # my Guanfacine") only suppress that specific med's nudge, not all
        # window meds. The routine bridge (record_medication_logged) DOES set
        # the generic key because routine step labels like 'routine:meds' can't
        # be mapped to a window by _expand_med_confirmation.
        save_selfcare_log("medication", med_name)
        SELFCARE_LOGGED.labels(action="medication").inc()
        next_sched = _get_next_med_schedule(med_name)
        logger.info("[SELFCARE] Med logged", extra={"component": "selfcare"})
        result = f"Logged. Next dose is {next_sched}." if next_sched else f"Logged — {med_name} taken."

    elif action == "water":
        _state.last_hydration_nudge = now
        save_selfcare_log("water", detail)
        SELFCARE_LOGGED.labels(action="water").inc()
        logger.info("[SELFCARE] Hydration logged", extra={"component": "selfcare"})
        result = "Logged — stay hydrated!"

    elif action == "movement":
        _state.last_movement_nudge = now
        _state.sitting_since = now
        save_selfcare_log("movement", detail)
        SELFCARE_LOGGED.labels(action="movement").inc()
        logger.info("[SELFCARE] Movement logged", extra={"component": "selfcare"})
        result = "Logged — nice to get moving."

    else:
        return f"Unknown action: {action}"

    # record_meal_logged already cleared a meal card; the other branches
    # write directly, so clear theirs here (idempotent either way).
    await asyncio.to_thread(_resolve_inbox, action)

    # Bridge: if an active routine is waiting on a step that matches this
    # selfcare action, advance it. Fire-and-forget so the routine's own TTS
    # doesn't piggyback on the tool response (would arrive before the user
    # hears "Logged — medication taken"). 2026-04-17: user logged meds via
    # selfcare_log at 21:15 but the evening routine stayed stuck on
    # evening_meds and nudged all night.
    asyncio.create_task(_maybe_advance_routine_for_action(action))
    return result


# ---------------------------------------------------------------------------
# Periodic check (background job)
# ---------------------------------------------------------------------------


async def check_selfcare() -> None:
    """Called by APScheduler every 15 min. Delivers at most one nudge per cycle."""
    if not shared.SELFCARE_ENABLED:
        return

    now = datetime.now()
    tz = ZoneInfo(shared.TIMEZONE)
    now_tz = datetime.now(tz)

    # Apply daily reset BEFORE the is_home gate — otherwise a user who's away
    # past midnight (or an orchestrator restart during quiet hours) leaves the
    # figures stuck at yesterday's timestamps. get_selfcare_status() reads
    # those and surfaces e.g. "you've been sitting for 32 hours".
    _apply_daily_reset(now)

    # Movement the phone saw resets the sitting clock. Before every gate below
    # (away, quiet hours, focus, routine) so walking during them still counts
    # and the step baseline stays current.
    try:
        await _refresh_movement_from_health(now)
    except Exception as e:
        logger.warning("[SELFCARE] Movement sensor check failed (%s)", type(e).__name__)

    # Skip nudges when not home
    if shared.PRESENCE_ENABLED:
        try:
            from orchestrator.presence_tracker import get_presence

            if not get_presence().get("is_home", True):
                return
        except Exception:
            pass

    # Quiet hours check — pulled from data/selfcare_schedule.yaml so the
    # /settings page can edit them without a restart. Falls through to
    # shared.QUIET_HOURS_* defaults on missing/empty file.
    from orchestrator.selfcare_schedule import is_quiet_day, quiet_hours

    qh = quiet_hours()
    if is_quiet_day(now_tz.isoweekday()):
        quiet_start = _parse_time(qh.get("start") or shared.QUIET_HOURS_START)
        quiet_end = _parse_time(qh.get("end") or shared.QUIET_HOURS_END)
        if _in_quiet_hours(now_tz.time(), quiet_start, quiet_end):
            return

    # Don't nudge during active focus session (will nudge after)
    if shared.current_focus_session.get("active"):
        return

    # Don't nudge during active routine
    try:
        from orchestrator.routine_manager import _active_session

        if _active_session is not None:
            return
    except ImportError:
        pass

    # Priority order: meds > meals > movement > hydration (one per cycle).
    # The kind rides along so phone channels can offer a matching one-tap
    # log action (kind keys match the F-011 selfcare-bridge vocabulary).
    nudge, kind = _check_meds(now, now_tz), "medication"
    if not nudge:
        nudge, kind = _check_meals(now), "meal"
    if not nudge:
        nudge, kind = _check_movement(now), "movement"
    if not nudge:
        nudge, kind = _check_hydration(now), "water"

    if nudge:
        await _dispatch_nudge(kind, nudge)


async def _dispatch_nudge(kind: str, nudge: str) -> None:
    """Deliver one nudge across channels: TTS + HA companion push + Telegram +
    dashboard inbox (Web Push).

    Selfcare nudges never pass through deliver_reminder_job, so the reminder
    push channels (F-011 ntfy / F-013 Pushover / Telegram reminders) don't
    apply here — before this, a med nudge with no HA mobile service was
    voice-only and vanished whenever TTS was down (observed 2026-07-06:
    two silent ConnectError drops before the 07:50 nudge landed).
    """
    await _announce_voice(nudge, announcement_type="selfcare")
    await _send_notification(nudge)
    # Telegram mirror with a one-tap "✓ Done" that logs the action.
    # Fire-and-forget; kind-gated via TELEGRAM_SELFCARE_NUDGES.
    try:
        from orchestrator.telegram_bot import fire_selfcare_nudge

        fire_selfcare_nudge(kind, nudge)
    except Exception as tg_err:
        logger.warning(f"[SELFCARE] Telegram nudge dispatch failed: {tg_err}")
    # Dashboard inbox card with a one-tap Done (also fires Web Push).
    try:
        from orchestrator import inbox

        inbox.notify(await asyncio.to_thread(inbox.add_selfcare_item, kind, nudge))
    except Exception as inbox_err:
        logger.warning("[SELFCARE] Inbox add failed: %s", type(inbox_err).__name__)
    logger.info(f"[SELFCARE] Nudge ({kind}, {len(nudge)} chars)", extra={"component": "selfcare"})


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


# Window length after each configured meds time (the check cycle runs ~every
# 15 min). Split so the pre-config windows are preserved EXACTLY on defaults:
# morning was 07:00–10:00 (180 min), evening 20:00–22:00 (120 min).
_MED_MORNING_WINDOW_MINUTES = 180
_MED_EVENING_WINDOW_MINUTES = 120


def _med_window_starts() -> tuple[Optional[int], Optional[int]]:
    """(morning_start, evening_start) in minutes-since-midnight, from the
    configured meds times (Settings → Selfcare `categories.meds.times`) — NOT a
    hardcoded window. A time before noon opens the morning window, at/after noon
    the evening window; earliest wins. Falls back to ["07:00","20:00"] (the old
    hardcoded window starts) so on-defaults behavior is unchanged.

    NOTE: each half-day nudge exists only if a time in that half is configured —
    e.g. configuring only a morning time disables the evening nudge. This is a
    deliberate change from the old always-on 20:00 evening window.
    """
    from orchestrator.selfcare_schedule import category_times

    times = category_times("meds") or ["07:00", "20:00"]
    morning = evening = None
    for t in times:
        try:
            h, m = map(int, str(t).split(":"))
        except (ValueError, AttributeError):
            continue
        mins = h * 60 + m
        if h < 12:
            morning = mins if morning is None else min(morning, mins)
        else:
            evening = mins if evening is None else min(evening, mins)
    return morning, evening


_WEEKDAY_ABBRS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # index = datetime.weekday()


def _med_allowed_today(med: dict, now_tz: datetime) -> bool:
    """Whether `med` should be nudged today given its optional `days` list.

    `days` holds lowercase 3-letter ISO weekday abbrevs (mon..sun). Absence of
    `days` = every day (backward compatible — existing meds are unaffected).

    Fails OPEN: a malformed/empty `days` (typo, wrong type) is treated as "every
    day" and logged, so a data glitch never silently drops a med reminder — the
    safe failure for a safety-critical nudge is to remind, not to skip.
    """
    days = med.get("days")
    if not days:
        return True
    if not isinstance(days, (list, tuple)):
        logger.warning(f"[SELFCARE] a med has non-list days={days!r}; treating as every day")
        return True
    # Intersect with the canonical set so junk tokens are DROPPED, not enforced.
    # Critical: a hand-edited `days: [M-F]` / `[weekdays]` normalizes to {} here and
    # must fail OPEN. Without the intersection, non-empty junk ("wee") would never
    # match today and silently suppress the med every day, while _fmt_days / the
    # frontend / normalize_days all show it as "every day" — the exact display-vs-
    # enforcement split (silent med drop) this whole change exists to kill.
    allowed = {str(d).strip().lower()[:3] for d in days if str(d).strip()} & set(_WEEKDAY_ABBRS)
    if not allowed:
        logger.warning(f"[SELFCARE] a med has no recognizable weekday in days={days!r}; treating as every day")
        return True
    # Index-based, not strftime("%a"): a non-English LC_TIME would make "%a"
    # return e.g. "sam"/"дом" and NEVER match the canonical mon..sun set, silently
    # dropping every restricted med every day (fail CLOSED). weekday() is locale-free.
    today = _WEEKDAY_ABBRS[now_tz.weekday()]
    return today in allowed


def _check_meds(now: datetime, now_tz: datetime) -> Optional[str]:
    """Check if any medication is due and not confirmed.

    Windows are driven by `category_times("meds")` (settings-page editable), so
    changing the meds time actually takes effect — previously the 7–10 / 20–22
    windows were hardcoded and ignored the schedule.
    """
    from orchestrator.selfcare_schedule import category_enabled

    if not category_enabled("meds"):
        return None

    try:
        from orchestrator.data_manager import get_medications

        meds_data = get_medications()
        daily = meds_data.get("daily", {})

        now_min = now_tz.hour * 60 + now_tz.minute
        morning_start, evening_start = _med_window_starts()

        # Generic "medication" confirmation covers meds in the current window.
        # De-dup thresholds (morning hour<12 / evening hour>=17) are unchanged so
        # an afternoon log can't suppress the evening nudge.
        generic = _state.last_med_confirmation.get("medication")

        # Modulo-1440 so a late-evening configured time whose window crosses
        # midnight still matches (times are user-editable now).
        if morning_start is not None and (now_min - morning_start) % 1440 < _MED_MORNING_WINDOW_MINUTES:
            if generic and generic.date() == now.date() and generic.hour < 12:
                return None  # generic morning confirmation
            for med in daily.get("morning", []):
                med_name = med.get("name", "")
                if not med_name:
                    continue
                if not _med_allowed_today(med, now_tz):
                    continue  # e.g. a Mon–Fri stimulant on a weekend
                last = _state.last_med_confirmation.get(med_name.lower())
                if last and last.date() == now.date() and last.hour < 12:
                    continue  # confirmed this morning
                return f"Hey, did you take your {med_name}?"

        if evening_start is not None and (now_min - evening_start) % 1440 < _MED_EVENING_WINDOW_MINUTES:
            if generic and generic.date() == now.date() and generic.hour >= 17:
                return None  # generic evening confirmation
            for med in daily.get("evening", []):
                med_name = med.get("name", "")
                if not med_name:
                    continue
                if not _med_allowed_today(med, now_tz):
                    continue  # e.g. a Mon–Fri stimulant on a weekend
                last = _state.last_med_confirmation.get(med_name.lower())
                if last and last.date() == now.date() and last.hour >= 17:
                    continue  # confirmed this evening
                return f"Hey, did you take your {med_name}?"

    except Exception as e:
        logger.warning(f"[SELFCARE] Med check failed: {e}")

    return None


def _within_active_hours(category: str, now: datetime) -> bool:
    """True if the category's active_hours window covers `now`. Missing
    window = always active."""
    from orchestrator.selfcare_schedule import category_active_hours

    start_s, end_s = category_active_hours(category)
    if not start_s or not end_s:
        return True
    try:
        start = _parse_time(start_s)
        end = _parse_time(end_s)
    except Exception:
        return True
    current = now.time()
    if start <= end:
        return start <= current <= end
    # Wraps midnight
    return current >= start or current <= end


def _check_meals(now: datetime) -> Optional[str]:
    """Check if it's been too long since last meal."""
    from orchestrator.selfcare_schedule import category_enabled, category_interval_minutes

    if not category_enabled("meals"):
        return None
    if not _within_active_hours("meals", now):
        return None

    meal_minutes = category_interval_minutes("meals", shared.MEAL_NUDGE_HOURS * 60)
    meal_hours = meal_minutes / 60.0

    if _state.last_meal_reported is None:
        # No meal logged today — nudge after 12pm
        if now.hour >= 12:
            return f"It's {now.strftime('%-I:%M %p')} and no meals logged today. Grab something — even a snack."
        return None

    hours_since = (now - _state.last_meal_reported).total_seconds() / 3600
    if hours_since >= meal_hours:
        last_str = _state.last_meal_reported.strftime("%-I:%M %p")
        hour = now.hour
        if hour < 14:
            suggestion = f"Lunch time! You had something around {last_str} — what sounds good for lunch?"
        elif hour < 17:
            suggestion = f"Afternoon snack? Last meal was around {last_str}."
        else:
            suggestion = f"Dinner time! Last meal was around {last_str}."
        return suggestion

    return None


def _check_hydration(now: datetime) -> Optional[str]:
    """Check if hydration nudge is due."""
    from orchestrator.selfcare_schedule import category_enabled, category_interval_minutes, load_schedule

    if not category_enabled("water"):
        return None
    if not _within_active_hours("water", now):
        return None

    interval = category_interval_minutes("water", shared.HYDRATION_INTERVAL)
    if _state.last_hydration_nudge is None:
        _state.last_hydration_nudge = now
        return None

    minutes_since = (now - _state.last_hydration_nudge).total_seconds() / 60
    if minutes_since >= interval:
        _state.last_hydration_nudge = now
        msg = (load_schedule()["categories"].get("water", {}).get("message_template") or "").strip()
        return msg or "Water check. Take a few sips."

    return None


def _movement_day_start(now: datetime) -> Optional[datetime]:
    """Start of the movement category's current active-hours window (today's
    09:00 by default — still ahead of `now` before 09:00), or None when no
    window is set. A window that wraps midnight counts from its last start."""
    from orchestrator.selfcare_schedule import category_active_hours

    start_s, end_s = category_active_hours("movement")
    if not start_s or not end_s:
        return None  # same rule as _within_active_hours: no full window = always active
    try:
        start = _parse_time(start_s)
        end = _parse_time(end_s)
    except Exception:
        return None
    day_start = datetime.combine(now.date(), start)
    if start > end and day_start > now:
        day_start -= timedelta(days=1)  # e.g. 22:00-06:00 at 02:00 → last night's 22:00
    return day_start


def _sitting_start(now: datetime) -> datetime:
    """When the current sitting stretch counts from.

    Time before the movement hours start doesn't count. The midnight reset
    (_apply_daily_reset) parks sitting_since at ~00:00, so the first nudge
    of the day used to say ~540 minutes at 09:00 — sleep counted as sitting.
    Before the window opens this is in the future (callers clamp to 0).
    """
    since = _state.sitting_since or now
    day_start = _movement_day_start(now)
    if day_start is not None and since < day_start:
        return day_start
    return since


def _check_movement(now: datetime) -> Optional[str]:
    """Check if movement nudge is due."""
    from orchestrator.selfcare_schedule import category_enabled, category_interval_minutes

    if not category_enabled("movement"):
        return None
    if not _within_active_hours("movement", now):
        return None

    interval = category_interval_minutes("movement", shared.MOVEMENT_INTERVAL)
    if _state.sitting_since is None:
        _state.sitting_since = now
        return None

    minutes_sitting = (now - _sitting_start(now)).total_seconds() / 60
    if minutes_sitting >= interval and (
        _state.last_movement_nudge is None or (now - _state.last_movement_nudge).total_seconds() / 60 >= interval
    ):
        _state.last_movement_nudge = now
        return f"You've been sitting for about {int(minutes_sitting)} minutes. Stand up and stretch."

    return None


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def _apply_daily_reset(now: datetime) -> None:
    """Zero out overnight-accumulating selfcare state at midnight rollover.

    Clears `last_meal_reported` entirely (so "last meal" becomes "no meals
    logged today" after midnight instead of surfacing a yesterday timestamp).
    Rolls forward sitting_since / hydration / movement timestamps to `now`
    so their ticker restarts at 0 each day instead of carrying overnight
    hours. Safe to call from sync or async contexts; idempotent within a
    single day.
    """
    if _state.sitting_since and _state.sitting_since.date() < now.date():
        _state.sitting_since = now
    if _state.last_hydration_nudge and _state.last_hydration_nudge.date() < now.date():
        _state.last_hydration_nudge = now
    if _state.last_movement_nudge and _state.last_movement_nudge.date() < now.date():
        _state.last_movement_nudge = now
    if _state.last_meal_reported and _state.last_meal_reported.date() < now.date():
        logger.debug("[SELFCARE] Daily reset: clearing last_meal_reported from yesterday")
        _state.last_meal_reported = None


async def get_selfcare_status() -> Dict[str, Any]:
    """Get current self-care status for API or tool."""
    now = datetime.now()
    # Defensive: apply daily reset on read too, so stale overnight values never
    # leak into displayed figures even if the nudge loop has been paused.
    _apply_daily_reset(now)
    status = {}

    if _state.last_meal_reported:
        hours = (now - _state.last_meal_reported).total_seconds() / 3600
        status["last_meal"] = {"time": _state.last_meal_reported.strftime("%-I:%M %p"), "hours_ago": round(hours, 1)}
    else:
        status["last_meal"] = None

    status["meds_confirmed_today"] = {
        name: ts.strftime("%-I:%M %p") for name, ts in _state.last_med_confirmation.items() if ts.date() == now.date()
    }

    if _state.sitting_since:
        minutes = max(0.0, (now - _sitting_start(now)).total_seconds() / 60)
        status["sitting_minutes"] = int(minutes)
    else:
        status["sitting_minutes"] = None

    return status


def evening_meds_status() -> Optional[Dict[str, Any]]:
    """Evening medication adherence for the evening shutdown ritual.

    Returns None when the meds category is disabled or no evening meds are
    scheduled. Otherwise {'names': [...], 'confirmed': bool} using the same
    semantics as _check_meds: a generic 'medication' confirmation today at
    hour >= 17 covers everything; else every individual evening med must
    have its own confirmation today at hour >= 17.
    """
    from orchestrator.selfcare_schedule import category_enabled

    if not category_enabled("meds"):
        return None

    try:
        from orchestrator.data_manager import get_medications

        evening_meds = get_medications().get("daily", {}).get("evening", [])
    except Exception as e:
        logger.warning(f"[SELFCARE] Evening meds lookup failed: {e}")
        return None

    # Honor per-med `days`: a Mon–Fri evening med must not surface in the
    # weekend shutdown ritual (else Jess nags for a med she said is weekends-off).
    # Use tz-aware now (like _check_meds) so the weekday/date gate can't drift a day
    # if the container TZ ever diverges from the configured timezone.
    now = datetime.now(ZoneInfo(shared.TIMEZONE))
    names = [med.get("name", "") for med in evening_meds if med.get("name") and _med_allowed_today(med, now)]
    if not names:
        return None

    today = now.date()
    generic = _state.last_med_confirmation.get("medication")
    if generic and generic.date() == today and generic.hour >= 17:
        return {"names": names, "confirmed": True}

    for name in names:
        last = _state.last_med_confirmation.get(name.lower())
        if not (last and last.date() == today and last.hour >= 17):
            return {"names": names, "confirmed": False}
    return {"names": names, "confirmed": True}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _expand_med_confirmation(detail: str, when: datetime) -> None:
    """If detail is a group phrase (e.g. 'morning meds'), also confirm each
    individual medication in that schedule window.  Also handles detail strings
    that mention specific meds by name (e.g. 'morning meds (Vyvanse, Wellbutrin)')."""
    try:
        from orchestrator.data_manager import get_medications

        meds_data = get_medications()
        daily = meds_data.get("daily", {})
        detail_lower = detail.lower()

        # "morning meds" → confirm all morning meds; same for "evening meds"
        for window in ("morning", "evening"):
            if window in detail_lower and "med" in detail_lower:
                for med in daily.get(window, []):
                    name = med.get("name", "").lower()
                    if name:
                        _state.last_med_confirmation[name] = when

        # Also check if any individual med name appears in the detail string
        for window_meds in daily.values():
            if not isinstance(window_meds, list):
                continue
            for med in window_meds:
                name = med.get("name", "").lower()
                if name and name in detail_lower:
                    _state.last_med_confirmation[name] = when

    except Exception:
        pass


def _get_next_med_schedule(med_name: str) -> Optional[str]:
    """Determine the next medication schedule for a given med."""
    try:
        from orchestrator.data_manager import get_medications

        meds_data = get_medications()
        daily = meds_data.get("daily", {})

        for sched, meds in daily.items():
            for med in meds:
                if med.get("name", "").lower() == med_name.lower():
                    if sched == "morning":
                        return "evening"
                    elif sched == "evening":
                        return "tomorrow morning"
    except Exception:
        pass
    return None


def _parse_time(time_str: str) -> time:
    """Parse HH:MM string to time object."""
    try:
        h, m = map(int, time_str.split(":"))
        return time(h, m)
    except Exception:
        return time(22, 0)


def _in_quiet_hours(current: time, start: time, end: time) -> bool:
    """Check if current time is within quiet hours (handles midnight wrap)."""
    if start <= end:
        return start <= current <= end
    # Wraps midnight (e.g., 22:00 to 07:00)
    return current >= start or current <= end


# ---------------------------------------------------------------------------
# Routine bridge (F-006 selfcare → routine advancement)
# ---------------------------------------------------------------------------


# Word-boundary matching — "med" alone would false-match "premeditated",
# "stretch goals review", etc. Explicit words keep the bridge tight.
ACTION_KEYWORDS: Dict[str, tuple] = {
    "medication": ("meds", "medication", "medications", "pill", "pills"),
    "meal": ("meal", "breakfast", "lunch", "dinner", "eat", "snack"),
    "water": ("water", "hydrate", "hydration", "drink"),
    "movement": ("movement", "stretch", "walk", "exercise", "move"),
}
# Back-compat alias — internal callers still import the private name.
_ACTION_KEYWORDS = ACTION_KEYWORDS


def _step_matches_selfcare_action(step, action: str) -> bool:
    """Does an active routine step correspond to this selfcare action?

    Matches on id OR label via word-boundary regex (case-insensitive).
    """
    if step is None:
        return False
    keywords = _ACTION_KEYWORDS.get(action)
    if not keywords:
        return False
    sid = (getattr(step, "id", "") or "").lower()
    label = (getattr(step, "label", "") or "").lower()
    haystack = f"{sid} {label}"
    return any(re.search(rf"\b{re.escape(k)}\b", haystack) for k in keywords)


async def _maybe_advance_routine_for_action(action: str) -> None:
    """Advance the active routine if its current step matches `action`."""
    try:
        from orchestrator.routine_manager import _active_session, advance_step

        if _active_session is None:
            return
        idx = _active_session.current_step_index
        if idx >= len(_active_session.steps):
            return
        step = _active_session.steps[idx]
        if not _step_matches_selfcare_action(step, action):
            return
        logger.info(
            f"[SELFCARE] Advancing routine step '{step.id}' — '{action}' logged",
            extra={"component": "selfcare"},
        )
        # The step's own action is recorded only when it is the one logged: a
        # meal log on "Breakfast and meds" (whose action reads as medication)
        # must not record a dose. When it is, the step's record also sets the
        # generic medication key that clears the meds nudge.
        await advance_step("done", log_step_selfcare=_infer_selfcare_action(step) == action)
    except Exception as e:
        # ERROR (not warning): if this fires, the bridge is structurally
        # broken — either the import path changed or the session shape did.
        # Either way it needs to be visible on dashboards, not buried.
        logger.error(f"[SELFCARE] Routine bridge failed: {e}", exc_info=True)
