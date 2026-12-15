"""
Tests for orchestrator/vacation_mode.py and the paths it gates that have no
test file of their own: the _announce_voice gate, scheduled routines, focus
ambient audio and the sleep_mode "off" reply.

Reminder delivery, the wind-down rungs, the voice satellite and the
/api/config/vacation routes are covered next to their existing tests
(test_reminder_delivery.py, test_wind_down.py, test_voice_satellite.py,
test_routes_config.py).
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator import metrics, reminder_manager, shared, state_store, vacation_mode
from orchestrator.tests._helpers import metric_value

SINCE = "2026-12-02T21:30:00-06:00"


@pytest.fixture
def vacation_on(monkeypatch):
    monkeypatch.setattr(vacation_mode, "_since", SINCE)


# ---------------------------------------------------------------------------
# The switch: persistence, restore, failure
# ---------------------------------------------------------------------------


def test_off_by_default():
    assert vacation_mode.is_on() is False
    assert vacation_mode.status() == {"enabled": False, "since": None}


def test_turning_on_persists_and_reports_since(tmp_db):
    st = vacation_mode.set_enabled(True)

    assert st["enabled"] is True and st["since"]
    assert vacation_mode.is_on() is True
    assert state_store.get_app_state(vacation_mode.APP_STATE_KEY) == st["since"]
    assert metric_value(metrics.VACATION_MODE) == 1


def test_turning_on_again_keeps_the_original_time(tmp_db):
    first = vacation_mode.set_enabled(True)["since"]
    assert vacation_mode.set_enabled(True)["since"] == first


def test_turning_off_clears_the_saved_state(tmp_db):
    vacation_mode.set_enabled(True)
    st = vacation_mode.set_enabled(False)

    assert st == {"enabled": False, "since": None}
    assert state_store.get_app_state(vacation_mode.APP_STATE_KEY) is None
    assert metric_value(metrics.VACATION_MODE) == 0


def test_restore_survives_a_restart(tmp_db):
    """What a restart / deploy does: the saved state comes back on."""
    since = vacation_mode.set_enabled(True)["since"]
    vacation_mode._since = None  # the new process starts empty

    vacation_mode.restore()

    assert vacation_mode.status() == {"enabled": True, "since": since}
    assert metric_value(metrics.VACATION_MODE) == 1


def test_restore_with_nothing_saved_stays_off(tmp_db):
    vacation_mode.restore()
    assert vacation_mode.is_on() is False


def test_restore_unreadable_store_stays_off_and_logs(monkeypatch, caplog):
    def _boom(key):
        raise OSError("disk gone")

    monkeypatch.setattr(state_store, "get_app_state", _boom)
    with caplog.at_level(logging.ERROR, logger="orchestrator.vacation_mode"):
        vacation_mode.restore()

    assert vacation_mode.is_on() is False
    assert "Could not read the saved state (OSError)" in caplog.text


def test_failed_write_raises_and_changes_nothing(monkeypatch):
    """The switch must never show a state a restart would undo."""

    def _boom(key, value):
        raise OSError("read-only")

    monkeypatch.setattr(state_store, "set_app_state", _boom)
    with pytest.raises(OSError):
        vacation_mode.set_enabled(True)
    assert vacation_mode.is_on() is False


# ---------------------------------------------------------------------------
# _announce_voice: the one speaker path
# ---------------------------------------------------------------------------


def _suppressed(type_: str, reason: str) -> float:
    return metric_value(metrics.ANNOUNCE_SUPPRESSED_TOTAL, type=type_, reason=reason)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({}, id="proactive"),
        # The voice satellite's reply bypasses sleep mode (D4), not vacation mode.
        pytest.param({"ignore_dnd": True, "ignore_voice_session": True}, id="ignore-dnd"),
    ],
)
async def test_announce_refused_before_tts_or_ha(vacation_on, monkeypatch, kwargs):
    backend = MagicMock()
    backend.synthesize = AsyncMock()
    monkeypatch.setattr(shared, "tts_backend", backend, raising=False)
    http = MagicMock()
    http.post = AsyncMock()
    http.get = AsyncMock()
    monkeypatch.setattr(shared, "_http", http, raising=False)
    before = _suppressed("briefing", "vacation_mode")

    result = await reminder_manager._announce_voice("Good morning!", announcement_type="briefing", **kwargs)

    assert result == {"success": True, "suppressed": True, "reason": "vacation_mode"}
    backend.synthesize.assert_not_called()
    http.post.assert_not_called()
    http.get.assert_not_called()
    assert _suppressed("briefing", "vacation_mode") == before + 1


async def test_vacation_wins_over_sleep_mode(vacation_on, monkeypatch):
    monkeypatch.setattr(shared, "DND_ACTIVE", True)
    result = await reminder_manager._announce_voice("x", announcement_type="progress")
    assert result["reason"] == "vacation_mode"


async def test_sleep_mode_suppression_is_counted(monkeypatch):
    monkeypatch.setattr(shared, "DND_ACTIVE", True)
    before = _suppressed("progress", "dnd_active")

    result = await reminder_manager._announce_voice("x", announcement_type="progress")

    assert result["reason"] == "dnd_active"
    assert _suppressed("progress", "dnd_active") == before + 1


async def test_suppression_log_has_no_announcement_text(vacation_on, caplog):
    with caplog.at_level(logging.INFO, logger="orchestrator.reminder_manager"):
        await reminder_manager._announce_voice("Take the secret pills", announcement_type="reminder")
    assert "[VACATION] Suppressed announcement (reminder, 21 chars)" in caplog.text
    assert "secret" not in caplog.text


# ---------------------------------------------------------------------------
# Scheduled routines, focus audio, the sleep_mode reply
# ---------------------------------------------------------------------------


async def test_scheduled_routine_does_not_start(vacation_on):
    from orchestrator import jobs_monitoring

    with patch("orchestrator.routine_manager.start_routine", new_callable=AsyncMock) as start:
        await jobs_monitoring.trigger_routine("morning")
    start.assert_not_awaited()


async def test_scheduled_routine_starts_when_off():
    from orchestrator import jobs_monitoring

    with (
        patch("orchestrator.routine_manager._active_session", None),
        patch("orchestrator.routine_manager.start_routine", new_callable=AsyncMock, return_value="ok") as start,
    ):
        await jobs_monitoring.trigger_routine("morning")
    start.assert_awaited_once()


async def test_running_routine_fires_no_ha_action(vacation_on, monkeypatch):
    """A routine started from chat, or already running when the switch came
    on, doesn't switch lights on whoever is staying in the house."""
    from orchestrator import routine_manager

    ha = MagicMock()
    ha.call_service = AsyncMock()
    monkeypatch.setattr(shared, "DND_ACTIVE", False)
    monkeypatch.setattr(shared, "ha_client", ha)
    step = MagicMock(id="lights", ha_action={"entity_id": "light.bedroom", "service": "turn_on"})

    await routine_manager._fire_step_ha_action(step)

    ha.call_service.assert_not_called()


@pytest.mark.parametrize("source", ["lofi", "coffee_shop", "endel"])
async def test_focus_starts_no_ambient_audio(vacation_on, source):
    from orchestrator import focus_manager

    ha = MagicMock()
    ha.call_service = AsyncMock()
    with (
        patch.object(focus_manager, "ha_client", ha),
        patch.object(focus_manager, "FOCUS_AUDIO_LOFI_URL", "https://example.invalid/lofi"),
        patch.object(focus_manager, "FOCUS_AUDIO_COFFEE_URL", "https://example.invalid/cafe"),
        patch.object(focus_manager, "get_endel_focus_url", AsyncMock(return_value="https://example.invalid/e")),
    ):
        started = await focus_manager._start_audio_for_source(source, "media_player.office", 25, "focus")

    assert started == focus_manager.AudioStart(False)
    ha.call_service.assert_not_called()


async def test_sleep_mode_off_says_vacation_mode_still_holds(vacation_on, monkeypatch):
    from orchestrator import tool_handlers

    monkeypatch.setattr(shared, "DND_ACTIVE", True)
    with (
        patch("orchestrator.state_store.clear_notification_flag"),
        patch.object(shared, "scheduler", MagicMock()),
    ):
        reply = await tool_handlers._reg_sleep_mode({"action": "off"})

    assert shared.DND_ACTIVE is False
    assert "vacation mode is still on" in reply
    assert "Announcements are back on" not in reply


async def test_sleep_mode_off_reply_unchanged_without_vacation(monkeypatch):
    from orchestrator import tool_handlers

    monkeypatch.setattr(shared, "DND_ACTIVE", True)  # restored after the test
    with (
        patch("orchestrator.state_store.clear_notification_flag"),
        patch.object(shared, "scheduler", MagicMock()),
    ):
        reply = await tool_handlers._reg_sleep_mode({"action": "off"})
    assert reply == "Unmuted! Announcements are back on."
