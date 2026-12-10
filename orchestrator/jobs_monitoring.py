"""
Background jobs: temperature monitoring, ambient awareness, self-care nudges,
routine scaffolding triggers, progress summaries.
"""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from orchestrator import shared, state_store
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import TEMPERATURE_DELTA, TEMPERATURE_GAUGE
from orchestrator.reminder_manager import _announce_voice
from orchestrator.shared import profile

logger = logging.getLogger(__name__)


_missing_sensor_warned: set[str] = set()
# Hysteresis: alerts re-arm only after the closet cools this far below warning.
TEMP_CLEAR_MARGIN_F = 3.0


def _in_quiet_hours_now() -> bool:
    """The /settings quiet hours (selfcare_schedule.yaml), same rule as the selfcare nudges."""
    try:
        from orchestrator.selfcare_manager import _in_quiet_hours, _parse_time
        from orchestrator.selfcare_schedule import is_quiet_day, quiet_hours

        now = datetime.now(ZoneInfo(shared.TIMEZONE))
        if not is_quiet_day(now.isoweekday()):
            return False
        qh = quiet_hours()
        start = _parse_time(qh.get("start") or shared.QUIET_HOURS_START)
        end = _parse_time(qh.get("end") or shared.QUIET_HOURS_END)
        return _in_quiet_hours(now.time(), start, end)
    except Exception as e:
        logger.warning("[TEMP_ALERT] Quiet-hours check failed: %s", type(e).__name__)
        return False


async def check_closet_temperature() -> None:
    """Every 10 minutes: check closet temperature and alert if too hot.

    Thresholds come from the profile (``sensors.temperature.warning`` /
    ``.critical`` in user_profile.yaml, or CLOSET_TEMP_WARNING/_CRITICAL env
    overrides): one spoken alert per crossing, re-armed once the closet cools
    TEMP_CLEAR_MARGIN_F below the warning level. They used to be hard-coded at
    80/85/78, so the profile values were ignored.
    """
    from orchestrator.shared import HA_TOKEN, HA_URL

    try:
        resp = await shared._http.get(
            f"{HA_URL}/api/states/{profile.closet_temp_sensor}",
            headers={"Authorization": f"Bearer {HA_TOKEN}"},
            timeout=5.0,
        )
        if resp.status_code != 200:
            if resp.status_code == 404 and profile.closet_temp_sensor not in _missing_sensor_warned:
                # Once per process: a renamed/removed sensor otherwise made this
                # job a silent no-op every 10 min while startup claimed it ran.
                _missing_sensor_warned.add(profile.closet_temp_sensor)
                logger.warning(
                    "[TEMP] Closet sensor %s not found in Home Assistant — temperature alerts are off "
                    "(set sensors.temperature.closet in user_profile.yaml)",
                    profile.closet_temp_sensor,
                )
            return

        raw_state = resp.json().get("state")
        if raw_state in (None, "", "unknown", "unavailable"):
            # HA reports these while a sensor is offline/rebooting — routine,
            # not an error. Skip silently; this job runs every 10 minutes.
            return
        temp = float(raw_state)
        TEMPERATURE_GAUGE.labels(location="closet").set(temp)

        # Also grab ambient for delta tracking
        try:
            resp2 = await shared._http.get(
                f"{HA_URL}/api/states/{profile.ambient_temp_sensor}",
                headers={"Authorization": f"Bearer {HA_TOKEN}"},
                timeout=5.0,
            )
            if resp2.status_code == 200:
                raw_kitchen = resp2.json().get("state")
                if raw_kitchen not in (None, "", "unknown", "unavailable"):
                    kitchen_temp = float(raw_kitchen)
                    TEMPERATURE_GAUGE.labels(location="kitchen").set(kitchen_temp)
                    TEMPERATURE_DELTA.set(temp - kitchen_temp)
        except Exception:
            pass

        # Alert thresholds (only alert once per crossing, persisted via state_store).
        # A crossing counts as announced only if it was actually spoken: a
        # suppressed one (sleep mode, voice session) is retried next run.
        # Prometheus' ClosetTemperatureCritical pages as a second channel.
        warning, critical = profile.temp_warning, profile.temp_critical
        if critical < warning:  # swapped in the YAML/env: don't flap between bands
            critical = warning
        if temp >= critical and not state_store.is_notified("temp:closet_critical"):
            result = await _announce_voice(
                f"Warning! Server closet temperature is {temp:.0f} degrees. "
                f"That's dangerously hot. Check the ventilation or shut down non-essential nodes.",
                announcement_type="temperature",
            )
            if not (result or {}).get("suppressed"):
                # Both keys: cooling from critical through the warning band
                # mustn't add a "getting warm" announcement on top.
                state_store.mark_notified("temp:closet_critical")
                state_store.mark_notified("temp:closet_warning")
                logger.warning(f"[TEMP_ALERT] Closet at {temp}°F — URGENT alert sent")

        elif temp >= warning and not state_store.is_notified("temp:closet_warning"):
            if _in_quiet_hours_now():
                # Warning level waits for morning; only critical speaks at night.
                logger.info(f"[TEMP_ALERT] Closet at {temp}°F — warning held for quiet hours")
                return
            result = await _announce_voice(
                f"Heads up {profile.user_name}. The server closet is at {temp:.0f} degrees. "
                f"That's getting warm. You might want to check the airflow.",
                announcement_type="temperature",
            )
            if not (result or {}).get("suppressed"):
                state_store.mark_notified("temp:closet_warning")
                logger.warning(f"[TEMP_ALERT] Closet at {temp}°F — warning alert sent")

        elif temp < warning - TEMP_CLEAR_MARGIN_F:
            # Clear alerts when cooled down — allows re-alerting if it heats up again
            cleared = state_store.clear_notifications_by_prefix("temp:")
            if cleared:
                logger.info(f"[TEMP_ALERT] Closet cooled to {temp}°F — alerts cleared")

    except Exception as e:
        logger.error("[TEMP_ALERT] Error: %s at %s", exc_brief(e), exc_where(e))


# ---------------------------------------------------------------------------
# Ambient Awareness (F-010)
# ---------------------------------------------------------------------------


async def ambient_summary():
    """Announce brief ambient status summary via TTS."""
    try:
        # Respect quiet hours
        from datetime import time as _time

        from orchestrator.ambient_manager import build_ambient_summary_text

        tz = ZoneInfo(shared.TIMEZONE)
        now_tz = datetime.now(tz)
        quiet_start = _time(int(shared.QUIET_HOURS_START.split(":")[0]), int(shared.QUIET_HOURS_START.split(":")[1]))
        quiet_end = _time(int(shared.QUIET_HOURS_END.split(":")[0]), int(shared.QUIET_HOURS_END.split(":")[1]))
        current = now_tz.time()
        if quiet_start <= quiet_end:
            if quiet_start <= current <= quiet_end:
                return
        elif current >= quiet_start or current <= quiet_end:
            return

        summary = await build_ambient_summary_text()
        speaker = shared.AMBIENT_SPEAKER or None
        await _announce_voice(summary, speaker=speaker, announcement_type="ambient")
        logger.info("[AMBIENT] Summary announced")
    except Exception as e:
        logger.error(f"[AMBIENT] Summary failed: {e}")


async def update_ambient_led():
    """Update LED status indicator based on current state."""
    try:
        from orchestrator.ambient_manager import get_ambient_status, set_ambient_led

        status = await get_ambient_status()
        await set_ambient_led(status["led_color"])
    except Exception as e:
        logger.error(f"[AMBIENT] LED update failed: {e}")


# ---------------------------------------------------------------------------
# Self-Care Nudges (F-008)
# ---------------------------------------------------------------------------


async def check_selfcare():
    """Every 15 min: check meal, meds, hydration, movement."""
    try:
        from orchestrator.selfcare_manager import check_selfcare as _check

        await _check()
    except Exception as e:
        logger.error(f"[SELFCARE] Check failed: {e}")


# ---------------------------------------------------------------------------
# Routine Scaffolding (F-006)
# ---------------------------------------------------------------------------


async def trigger_routine(routine_id: str):
    """Called by APScheduler at routine trigger time."""
    try:
        from orchestrator import vacation_mode
        from orchestrator.routine_manager import _active_session, start_routine

        if vacation_mode.is_on():
            # Its steps speak and can fire ha_action lights: nobody to guide.
            logger.info(f"[ROUTINE] Skipping scheduled trigger for '{routine_id}' — vacation mode")
            return
        if _active_session is not None:
            logger.info(f"[ROUTINE] Skipping scheduled trigger for '{routine_id}' — session already active")
            return
        if shared.current_focus_session.get("active"):
            logger.info(f"[ROUTINE] Skipping scheduled trigger for '{routine_id}' — focus session active")
            return
        logger.info(f"[ROUTINE] Scheduled trigger: {routine_id}")
        result = await start_routine(routine_id, triggered_by="scheduled")
        logger.info(f"[ROUTINE] Started {routine_id} ({len(result)} chars)")
    except Exception as e:
        logger.error(f"[ROUTINE] Scheduled trigger failed for '{routine_id}': {e}")


async def daily_progress_summary():
    """Announce daily progress stats via TTS at configured time."""
    try:
        from orchestrator import progress_tracker

        summary = await progress_tracker.daily_summary()
        await _announce_voice(summary, announcement_type="progress")
        logger.info("[PROGRESS] Daily summary announced")
    except Exception as e:
        logger.error(f"[PROGRESS] Daily summary failed: {e}")


async def weekly_progress_digest():
    """Announce weekly progress digest via TTS."""
    try:
        from orchestrator import progress_tracker

        summary = await progress_tracker.weekly_summary()
        await _announce_voice(summary, announcement_type="progress")
        logger.info("[PROGRESS] Weekly digest announced")
    except Exception as e:
        logger.error(f"[PROGRESS] Weekly digest failed: {e}")


async def weekly_backlog_review():
    """Weekly nudge to review the open task backlog so it doesn't silently
    grow into a graveyard (the ADHD failure mode where captured tasks rot).
    Stays quiet when the list is empty."""
    try:
        from orchestrator import backlog_manager

        summary = backlog_manager.weekly_review_summary()
        if summary is None:
            logger.info("[BACKLOG] Weekly review: list empty, nothing to announce")
            return
        await _announce_voice(summary, announcement_type="ambient")
        logger.info("[BACKLOG] Weekly review announced")
    except Exception as e:
        logger.error(f"[BACKLOG] Weekly review failed: {e}")
