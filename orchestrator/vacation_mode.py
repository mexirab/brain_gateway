"""Vacation mode: Jess stays up, but nothing she does reaches the house speakers.

For when the owner is away and someone else is in the house (2026-12: a house
sitter kept hearing briefings, the daily recap and nudges). One switch on the
dashboard Settings page → Vacation (``GET/PUT /api/config/vacation``).

While it is on:

- ``reminder_manager._announce_voice`` refuses every announcement first thing,
  with reason ``vacation_mode``, ``ignore_dnd`` included. That one function is
  the speaker path for every briefing, recap, nudge, reminder, routine step,
  focus check-in, calendar / temperature alert, welcome-home greeting, the
  voice satellite's replies and ``/api/announce``.
- Reminders go to the phone only (``deliver_reminder_job``), so nothing is held
  back to replay on the speakers on return.
- Scheduled routines don't start (their steps also fire ``ha_action`` lights),
  both wind-down rungs skip (scene + nudge), and a focus session starts no
  ambient audio.
- Voice satellite: a captured question ends silently before voice match,
  Helios, STT and the brain, so a guest's "Hey Jess" never wakes Helios or
  gets an answer.

It leaves alone: the phone channels (HA Companion, Web Push, ntfy, Pushover,
Telegram) and the dashboard inbox; the dashboard chat (its spoken replies play
in the browser, not on the house speakers); a ``home_assistant`` call someone
asks for in chat (play music, say) and ``/api/ha/command``; Home Assistant's
own automations; HA Assist (its replies are spoken by HA's own pipeline, if a
device uses Jess as its agent); the ATOM Echo's own wake beep and status tones.
Sleep mode still holds a reminder's phone push overnight. Things already
running when it's switched on (focus music, a routine) keep running, minus
their announcements and their ``ha_action`` lights.

Unlike sleep mode (``shared.DND_ACTIVE``), which the morning briefing lifts
every day, only the switch turns this off. The state lives in ``app_state``
(key ``vacation_mode``, value = when it was turned on), so restarts and deploys
keep it; ``restore()`` loads it at startup. If the store can't be read at
startup the mode stays off and the error is logged.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

APP_STATE_KEY = "vacation_mode"

# When it was turned on (ISO 8601, aware); None = off. The in-memory copy is
# what every announcement checks — no DB read per call.
_since: Optional[str] = None


def is_on() -> bool:
    return _since is not None


def status() -> Dict[str, Any]:
    return {"enabled": _since is not None, "since": _since}


def _set_gauge() -> None:
    try:
        from orchestrator.metrics import VACATION_MODE

        VACATION_MODE.set(1 if _since is not None else 0)
    except Exception:  # metrics must never break the switch
        logger.debug("[VACATION] gauge update failed", exc_info=True)


def set_enabled(enabled: bool) -> Dict[str, Any]:
    """Turn vacation mode on or off. Persists first: if the write fails this
    raises and the in-memory state is unchanged, so the switch never shows a
    state a restart would undo. Turning it on again keeps the original time."""
    global _since
    from orchestrator import shared, state_store

    if enabled:
        if _since is None:
            since = datetime.now(ZoneInfo(shared.TIMEZONE)).isoformat(timespec="seconds")
            state_store.set_app_state(APP_STATE_KEY, since)
            _since = since
            logger.info("[VACATION] Vacation mode ON — house speakers silenced")
    elif _since is not None:
        state_store.delete_app_state(APP_STATE_KEY)
        _since = None
        logger.info("[VACATION] Vacation mode OFF — announcements back on")
    _set_gauge()
    return status()


def restore() -> None:
    """Load the saved state at startup (orchestrator lifespan)."""
    global _since
    try:
        from orchestrator import state_store

        _since = state_store.get_app_state(APP_STATE_KEY) or None
    except Exception as e:
        logger.error("[VACATION] Could not read the saved state (%s) — vacation mode OFF", type(e).__name__)
        _since = None
    if _since is not None:
        logger.info("[VACATION] Restored vacation mode — house speakers silenced")
    _set_gauge()
