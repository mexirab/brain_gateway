"""Light Phone bridge API.

``router`` — ``/light/v1/*``, for the "Jess" tool on a Light Phone III. Auth
runs before these handlers (``BearerAuthMiddleware`` → ``light_auth.check``):
LIGHT_TOKEN only, a valid ``X-Light-Device`` header, a per-device limit, 404
for everything while ``LIGHT_ENABLED`` is off. Every route but
``POST /device`` also needs the device registered *and approved* by the owner
(409 ``not_registered`` / ``not_approved``; see ``light_push`` → Pairing).

``admin_router`` — ``/api/light/*``, for the owner (API_TOKEN, tailnet only:
the edge guard 404s /api for light-edge traffic): open a pairing window,
list / approve / remove devices. ``scripts/light_pair.py`` drives it.

Everything reuses the gateway's own paths, attributed ``via="light"``:
- the inbox (reminders, selfcare nudges, briefings, finished media) and its
  Done / Snooze / Dismiss (``routes_inbox.card_*`` → ``reminder_actions``);
- reminders (``parse_time_expression`` / ``tool_set_reminder`` /
  ``tool_cancel_reminder`` — no LLM, works while Helios sleeps);
- chat (``light_chat`` → ``/v1/chat/completions``);
- HA shortcuts (``light_shortcuts`` → ``ha_guard`` → ``call_service``);
- find my phone (``light_ring``): ``/sync`` hands the Jess app an open ring
  request, ``POST /ring/ringing`` confirms the alert, ``POST /ring/found``
  closes it; the owner rings through ``/api/light/ring`` or ``find_phone``.

Errors are ``{"ok": false, "error": "<code>"}``. Logs carry ids and lengths.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.requests import ClientDisconnect

from orchestrator import (
    inbox,
    light_auth,
    light_chat,
    light_media,
    light_photo,
    light_push,
    light_ring,
    light_shortcuts,
)
from orchestrator.config import settings
from orchestrator.metrics import LIGHT_MEDIA_SERVED_TOTAL, LIGHT_PHOTO_UPLOADS_TOTAL, LIGHT_RING_EVENTS_TOTAL
from orchestrator.request_body import read_capped as _read_capped

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1")
admin_router = APIRouter(prefix="/api/light")

VIA = "light"
POLL_INTERVAL_S = 900  # the tool's LightWork backstop (LightOS minimum is 15 min)
_REMINDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_CLIENT_MSG_RE = re.compile(r"^[A-Za-z0-9-]{8,64}\Z")
_MAX_REMINDER_TEXT = 300
# The whole "when" must be one of the forms parse_time_expression reads (its
# own regexes aren't anchored, so "in 10 minutes <anything>" would pass and the
# rest would ride along). Hours/minutes capped so the offset can't overflow.
_WHEN_RE = re.compile(
    r"^(?:in\s+\d{1,4}\s*(?:minutes?|min|m)"
    r"|in\s+\d{1,3}\s*(?:hours?|h)"
    r"|(?:at\s+)?(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(?:am|pm)"
    r"|(?:at\s+)?(?:[01]?\d|2[0-3]):[0-5]\d)\Z"
)
_REMINDER_TARGETS = ("voice", "phone", "both")
# Message cards the phone doesn't get: the self-audit digest is an ops report
# built from logs, and it stays on the tailnet dashboard.
_HIDDEN_MESSAGE_REFS = frozenset({"self_audit"})

_ACTIONS = {
    "reminder": ["done", "snooze", "dismiss"],
    "selfcare": ["done", "dismiss"],
}

# At most one "a new phone wants to pair" card an hour (a token holder churning
# device ids must not flood the owner's dashboard and Web Push).
_PAIRING_CARD_INTERVAL = 3600
_last_pairing_card = -1e9

# Idempotency for POST /reminders: (device, client_msg_id) → (time, answer).
_reminder_answers: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_REMINDER_ANSWER_TTL = 3600


# The bad_tool INFO line: at most one a minute.
BAD_TOOL_LOG_EVERY_S = 60
_bad_tool_logged = [-BAD_TOOL_LOG_EVERY_S * 1.0]


def _err(code: str, status: int, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, **extra}, status_code=status)


def _device(request: Request) -> str:
    # Validated by light_auth.check before the route runs.
    return request.headers["x-light-device"]


async def _paired(request: Request) -> Optional[JSONResponse]:
    """None when the device is registered and approved (stamps it seen)."""
    state = await asyncio.to_thread(light_push.touch, _device(request))
    if state == "approved":
        return None
    return _err("not_approved" if state == "pending" else "not_registered", 409)


async def _json(request: Request) -> Optional[Dict[str, Any]]:
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _visible(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [i for i in items if not (i["kind"] == "message" and i.get("ref") in _HIDDEN_MESSAGE_REFS)]


def _open_cards() -> List[Dict[str, Any]]:
    """The cards the phone gets (blocking: call in a thread). A finished
    picture, video or song carries ``_media`` (``light_media.card_media``)
    while its file is still there and features.media is on."""
    items = _visible(inbox.list_pending())
    if light_media.enabled():
        for item in items:
            if item["kind"] not in ("media", "music"):
                continue
            try:
                item["_media"] = light_media.card_media(item["kind"], item.get("ref"))
            except Exception as e:  # noqa: BLE001 — an extra field must never break the phone's sync
                # (an unreadable media dir: EACCES, EIO). The card goes out without it.
                LIGHT_MEDIA_SERVED_TOTAL.labels(type="card", result="error").inc()
                logger.warning("[LIGHT] Card media lookup failed: %s", type(e).__name__)
    return items


def _card(item: Dict[str, Any]) -> Dict[str, Any]:
    card = {
        "id": item["id"],
        "kind": item["kind"],
        "text": item["text"],
        "created_at": item["created_at"],
        "actions": _ACTIONS.get(item["kind"], ["dismiss"]),
    }
    # {"type": "picture"|"video"|"song", "id": …}: GET /light/v1/media/{id} or
    # /light/v1/music/{id}. Older phones ignore it.
    if item.get("_media"):
        card["media"] = item["_media"]
    return card


def _banner(cards: List[Dict[str, Any]], replies: int) -> Optional[Dict[str, str]]:
    """The phone's single notification (LightOS allows one per tool).

    Same lock-screen rule as Web Push (``webpush_manager.lock_screen_text``):
    briefings and medication nudges never show their text; a chat reply
    never shows its text on the banner.
    """
    from orchestrator.webpush_manager import lock_screen_text

    if not cards and not replies:
        return None
    if cards:
        text = lock_screen_text(cards[0], settings.light_show_text)
        extra = len(cards) - 1 + replies
    else:
        text, extra = "Jess replied", replies - 1
    if extra > 0:
        text = f"{text[:180]} (+{extra} more)"
    return {"title": "Jess", "text": text}


# ---------------------------------------------------------------------------
# Device
# ---------------------------------------------------------------------------


@router.post("/device")
async def register_device(request: Request):
    body = await _json(request)
    if body is None:
        return _err("bad_body", 400)
    device_id = _device(request)
    outcome = await asyncio.to_thread(
        light_push.register_device,
        device_id,
        body.get("name", ""),
        body.get("app_version", ""),
        body.get("push_endpoint"),
        body.get("tool"),
    )
    if outcome["error"]:
        status = {
            "not_registered": 409,
            "tool_mismatch": 409,
            "too_many_pending": 429,
            "pairing_rate_limited": 429,
        }.get(outcome["error"], 400)
        if outcome["error"] == "bad_tool" and time.monotonic() - _bad_tool_logged[0] >= BAD_TOOL_LOG_EVERY_S:
            # An app name this Jupiter doesn't know (an app newer than this deploy). The declared
            # value comes from the internet: logged by code only, at most once a minute (fresh
            # device ids would get past a per-id limit).
            _bad_tool_logged[0] = time.monotonic()
            # log-safe: device id prefix (a random id, validated by light_auth) and a fixed code
            logger.info("[LIGHT] Device %s refused: bad_tool", device_id[:8])
        return _err(outcome["error"], status)
    device = outcome["device"]
    await _pairing_notice(device_id, outcome)
    answer = {
        "ok": True,
        "approved": bool(device["approved"]),
        "server_time": datetime.now().astimezone().isoformat(),
        "poll_interval_s": POLL_INTERVAL_S,
        "push": device["push_state"],
    }
    # What this Jupiter offers only once the owner approved the phone: a pending one (anyone
    # holding LIGHT_TOKEN can register) must not learn that messaging is on, or from where. The
    # phone stores features only from an approved answer.
    if device["approved"]:
        answer["features"] = await _features()
    if outcome["push_error"]:
        answer["push_error"] = outcome["push_error"]
    return JSONResponse(answer)


async def _features() -> Dict[str, Any]:
    """The ``features`` an approved phone gets from ``POST /device``."""
    shortcuts = await asyncio.to_thread(light_shortcuts.public_list)
    rooms = await asyncio.to_thread(light_shortcuts.load_rooms)
    return {
        "chat": True,
        "shortcuts": bool(shortcuts),
        # Room lights with on / off and brightness (the shortcuts file's rooms:).
        "rooms": bool(rooms),
        "reminders": True,
        "messaging": _messaging_on(),
        "sources": _message_sources(),
        # Off when they could never work: no calendar, or no STT / TTS configured.
        "today": settings.light_today_enabled and _calendar_configured(),
        "voice": settings.light_voice_enabled and _voice_configured(),
        # The phone's own meeting alerts follow the same rule as the banner.
        "show_text": settings.light_show_text,
        # The single-purpose tools: Shopping (routes_light_shopping) needs no flag.
        "shopping": True,
        # Find my phone (light_ring): the Jess app rings when /sync carries "ring".
        "ring": True,
        # What Jess made: pictures, videos, songs (routes_light_media).
        "media": light_media.enabled(),
        # Send Jess a photo from the phone's album (light_photo; needs vision).
        "photos": light_photo.enabled(),
        # The Budget app (routes_light_budget): view, and add a purchase.
        **_budget_features(),
        # The Workout tool (routes_light_workout): Jupiter's own workouts switch.
        "workout": bool(settings.workouts_enabled),
        # The Pantry tool's kitchen stock (routes_light_pantry), while Pantry is on.
        "pantry": _pantry_on(),
    }


def _budget_features() -> Dict[str, bool]:
    from orchestrator import routes_light_budget

    return routes_light_budget.features()


def _messaging_on() -> bool:
    from orchestrator import jobs_messages

    return jobs_messages.available()


def _message_sources() -> List[str]:
    from orchestrator import jobs_messages

    return jobs_messages.enabled_sources() if jobs_messages.available() else []


_unread_failing = False


async def _messages_unread() -> Optional[int]:
    """Unread messages in unmuted threads, or None when messaging is off or
    the store can't be read: a messages problem must never break the phone's
    /status and /sync (its reminders and replies ride on them)."""
    global _unread_failing
    from orchestrator import messages_store
    from orchestrator.log_config import exc_brief

    if not _messaging_on():
        return None
    try:
        count = await asyncio.to_thread(messages_store.unread_total)
    except Exception as e:  # noqa: BLE001
        if not _unread_failing:
            logger.warning("[LIGHT] Message store unreadable for the unread count: %s", exc_brief(e))
        _unread_failing = True
        return None
    if _unread_failing:
        logger.info("[LIGHT] Message store readable again")
    _unread_failing = False
    return count


def _calendar_configured() -> bool:
    from orchestrator import calendar_sources

    return calendar_sources.is_configured()


def _pantry_on() -> bool:
    from orchestrator import shared

    return bool(shared.PANTRY_ENABLED)


def _voice_configured() -> bool:
    from orchestrator import shared

    return bool(settings.stt_url) and shared.tts_backend is not None


async def _pairing_notice(device_id: str, outcome: Dict[str, Any]) -> None:
    """Tell the owner about a phone they may not have paired."""
    global _last_pairing_card
    if outcome["suspicious"]:
        # log-safe: random device id prefix, not user content
        logger.error("[LIGHT] Second new device %s right after a pairing window was used", device_id[:8])
        _last_pairing_card = time.monotonic()
        await inbox.post_message(
            "light_pairing",
            f"Two Light Phones tried to pair at once: a second one (device {device_id[:8]}) arrived right "
            "after another was approved. If only one is yours, check `python3 scripts/light_pair.py --list`, "
            "remove the other, and rotate LIGHT_TOKEN (docs/LIGHT_PHONE.md).",
        )
        return
    if not outcome["new_pending"]:
        return
    if time.monotonic() - _last_pairing_card < _PAIRING_CARD_INTERVAL:
        return
    _last_pairing_card = time.monotonic()
    # log-safe: random device id prefix, not user content
    logger.warning("[LIGHT] New device %s is waiting for approval (no pairing window open)", device_id[:8])
    tool = (outcome.get("device") or {}).get("tool") or "unknown"
    await inbox.post_message(
        "light_pairing",
        f"A Light Phone app ({tool}, device {device_id[:8]}) asked to pair while no pairing window was open. "
        f"If it was you, run on the server: python3 scripts/light_pair.py --approve {device_id[:8]}. "
        "If it wasn't, rotate LIGHT_TOKEN (docs/LIGHT_PHONE.md).",
    )


@router.delete("/device")
async def unpair(request: Request):
    """An approved phone forgets itself (reset / reinstall): frees its slot.
    A pending one can't: its row stays until the owner approves or removes it,
    so churning device ids can't dodge the device caps."""
    device = await asyncio.to_thread(light_push.get_device, _device(request))
    if device is None:
        return _err("not_registered", 409)
    if not device["approved"]:
        return _err("not_approved", 409)
    await asyncio.to_thread(light_push.delete_device, _device(request))
    return JSONResponse({"ok": True})


@router.delete("/device/push")
async def clear_push(request: Request):
    if err := await _paired(request):
        return err
    await asyncio.to_thread(light_push.clear_push, _device(request))
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# Status + sync
# ---------------------------------------------------------------------------


async def _brain_state() -> str:
    from orchestrator.model_manager import check_model_health

    try:
        return "awake" if await check_model_health() else "asleep"
    except Exception:  # noqa: BLE001
        return "asleep"


@router.get("/status")
async def status(request: Request):
    if err := await _paired(request):
        return err
    cards = _visible(await asyncio.to_thread(inbox.list_pending))
    return JSONResponse(
        {
            "ok": True,
            "brain": await _brain_state(),
            "pending": len(cards),
            "replies": light_chat.pending_replies(_device(request)),
            "messages_unread": await _messages_unread(),
        }
    )


@router.get("/sync")
async def sync(request: Request, ack: str = ""):
    """Everything the phone needs after a wake: open cards, chat replies it
    hasn't acked, the one banner to show (null = clear it), the unread
    messages count and, for the Jess app only (``_jess_extras``), ``dnd`` and
    the ring request while one is open. ``ack`` = comma-separated job ids the
    phone has shown since its last sync."""
    if err := await _paired(request):
        return err
    device_id = _device(request)
    ids = [j for j in ack.split(",")[:20] if _JOB_ID_RE.fullmatch(j)]
    if ids:
        light_chat.ack(device_id, ids)
    items = await asyncio.to_thread(_open_cards)
    replies = light_chat.unacked_replies(device_id)
    answer: Dict[str, Any] = {
        "ok": True,
        "cards": [_card(i) for i in items],
        "chat_replies": replies,
        "banner": _banner(items, len(replies)),
        "messages_unread": await _messages_unread(),
    }
    answer.update(await asyncio.to_thread(_jess_extras, device_id))
    return JSONResponse(answer)


def _jess_extras(device_id: str) -> Dict[str, Any]:
    """What only the Jess app gets in /sync: ``dnd`` (Jess is muted: Do Not
    Disturb, i.e. sleep mode or a timed mute; the app then posts no
    new-message notification, so a check-in never buzzes at night) and, while
    one is open, ``ring`` (find my phone). A single-purpose tool can't ring,
    and a leaked pairing of one learns nothing about the owner's sleep. Never
    breaks a sync; if the device can't be read, neither is sent (the app then
    takes ``dnd`` as off)."""
    out: Dict[str, Any] = {}
    try:
        from orchestrator import shared

        device = light_push.get_device(device_id)
        if not device or not light_ring.is_jess_device(device):
            return out
        out["dnd"] = bool(shared.DND_ACTIVE)
        ring = light_ring.deliver(device)
        if ring:
            out["ring"] = ring
    except Exception as e:  # noqa: BLE001 — a ring must never break a sync
        LIGHT_RING_EVENTS_TOTAL.labels(event="error").inc()
        logger.warning("[LIGHT] Ring lookup failed: %s", type(e).__name__)
    return out


# ---------------------------------------------------------------------------
# Find my phone
# ---------------------------------------------------------------------------


async def _ring_answer(request: Request, step: Any) -> JSONResponse:
    """``{"id": "<16 hex>"}`` → ``step(id, device)``. An old or unknown id
    answers ``stale: true`` (the phone acts the same either way)."""
    if err := await _paired(request):
        return err
    ring_id = (await _json(request) or {}).get("id")
    if not light_ring.valid_id(ring_id):
        return _err("bad_id", 400)
    try:
        current = await asyncio.to_thread(step, ring_id, _device(request))
    except Exception as e:  # noqa: BLE001 — answer in the API's shape; the phone retries
        logger.error("[LIGHT] Ring update failed: %s", type(e).__name__)
        return _err("server_error", 503)
    return JSONResponse({"ok": True} if current else {"ok": True, "stale": True})


@router.post("/ring/ringing")
async def ring_ringing(request: Request):
    """The Jess app scheduled the alert: the phone is ringing."""
    return await _ring_answer(request, light_ring.rang)


@router.post("/ring/found")
async def ring_found(request: Request):
    """FOUND IT on the phone."""
    return await _ring_answer(request, light_ring.found)


# ---------------------------------------------------------------------------
# Inbox cards (same actions as the dashboard tray)
# ---------------------------------------------------------------------------


@router.get("/inbox")
async def list_cards(request: Request):
    if err := await _paired(request):
        return err
    items = await asyncio.to_thread(_open_cards)
    return JSONResponse({"ok": True, "items": [_card(i) for i in items]})


@router.post("/inbox/{item_id}/done")
async def card_done(item_id: str, request: Request):
    from orchestrator.routes_inbox import card_done as _done

    if err := await _paired(request):
        return err
    return await _done(item_id, VIA)


@router.post("/inbox/{item_id}/snooze")
async def card_snooze(item_id: str, request: Request):
    from orchestrator.routes_inbox import card_snooze as _snooze
    from orchestrator.routes_inbox import parse_snooze_minutes

    if err := await _paired(request):
        return err
    minutes, err = parse_snooze_minutes(await _json(request))
    if err:
        return err
    return await _snooze(item_id, minutes, VIA)


@router.post("/inbox/{item_id}/dismiss")
async def card_dismiss(item_id: str, request: Request):
    from orchestrator.routes_inbox import card_dismiss as _dismiss

    if err := await _paired(request):
        return err
    return await _dismiss(item_id, VIA)


# ---------------------------------------------------------------------------
# Reminders (no LLM: works while Helios sleeps)
# ---------------------------------------------------------------------------


@router.get("/reminders")
async def list_reminders(request: Request):
    from orchestrator.state_store import get_pending_reminders

    if err := await _paired(request):
        return err
    rows = await asyncio.to_thread(get_pending_reminders)
    items = [
        {
            "id": r["id"],
            "text": r.get("text", ""),
            "trigger_time": r.get("trigger_time"),
            "snooze_count": r.get("snooze_count") or 0,
        }
        for r in rows[:30]
    ]
    return JSONResponse({"ok": True, "items": items})


def _remembered_answer(key: Tuple[str, str]) -> Optional[Dict[str, Any]]:
    now = time.monotonic()
    for k in [k for k, (t, _) in _reminder_answers.items() if now - t > _REMINDER_ANSWER_TTL]:
        _reminder_answers.pop(k, None)
    hit = _reminder_answers.get(key)
    return hit[1] if hit else None


@router.post("/reminders")
async def create_reminder(request: Request):
    from orchestrator.tool_handlers import tool_set_reminder

    if err := await _paired(request):
        return err
    body = await _json(request)
    if body is None:
        return _err("bad_body", 400)
    text, when = body.get("text"), body.get("when")
    target = body.get("target", "both")
    client_msg_id = body.get("client_msg_id")
    if not isinstance(text, str) or not 0 < len(text.strip()) <= _MAX_REMINDER_TEXT:
        return _err("bad_text", 400)
    if not isinstance(when, str) or not _WHEN_RE.fullmatch(when.strip().lower()):
        return _err("bad_when", 400, message="Try 'in 20 minutes', 'in 2 hours', 'at 3pm' or '15:30'.")
    if target not in _REMINDER_TARGETS:
        return _err("bad_target", 400)
    if client_msg_id is not None and not (isinstance(client_msg_id, str) and _CLIENT_MSG_RE.fullmatch(client_msg_id)):
        return _err("bad_client_msg_id", 400)
    key = (_device(request), client_msg_id) if client_msg_id else None
    if key and (previous := _remembered_answer(key)):
        return JSONResponse(previous)
    message = await tool_set_reminder(text.strip(), when.strip().lower(), target)
    answer = {"ok": True, "message": message}
    if key:
        _reminder_answers[key] = (time.monotonic(), answer)
    # log-safe: random device id prefix and a length, not user content
    logger.info("[LIGHT] Reminder set from %s (%d chars)", _device(request)[:8], len(text))
    return JSONResponse(answer)


@router.delete("/reminders/{reminder_id}")
async def cancel_reminder(reminder_id: str, request: Request):
    from orchestrator.state_store import get_reminder
    from orchestrator.tool_handlers import tool_cancel_reminder

    if err := await _paired(request):
        return err
    if not _REMINDER_ID_RE.fullmatch(reminder_id):
        return _err("bad_id", 400)
    row = await asyncio.to_thread(get_reminder, reminder_id)
    if row is None or row.get("status") != "pending":
        return _err("not_found", 404)
    await tool_cancel_reminder(reminder_id)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


@router.post("/chat")
async def chat(request: Request):
    if err := await _paired(request):
        return err
    body = await _json(request)
    if body is None:
        return _err("bad_body", 400)
    status_code, payload = await light_chat.submit(
        _device(request), body.get("client_msg_id"), body.get("message"), body.get("photo_id")
    )
    return JSONResponse(payload, status_code=status_code)


@router.get("/chat/jobs/{job_id}")
async def chat_job(job_id: str, request: Request):
    if err := await _paired(request):
        return err
    job = light_chat.get_job(_device(request), job_id)
    if job is None:
        return _err("not_found", 404)
    return JSONResponse({"ok": True, **light_chat.public_job(job)})


@router.get("/chat/history")
async def chat_history(request: Request):
    if err := await _paired(request):
        return err
    return JSONResponse({"ok": True, "items": light_chat.history(_device(request))})


@router.post("/chat/new")
async def chat_new(request: Request):
    if err := await _paired(request):
        return err
    light_chat.new_conversation(_device(request))
    return JSONResponse({"ok": True})


@router.post("/brain/wake")
async def brain_wake(request: Request):
    from orchestrator import helios_power

    if err := await _paired(request):
        return err
    result = await helios_power.wake_helios()
    if result.get("ok"):
        return JSONResponse({"ok": True, "result": result.get("skipped") or "dispatched"})
    return JSONResponse({"ok": False, "error": result.get("skipped") or "wake_failed"}, status_code=409)


# ---------------------------------------------------------------------------
# Home Assistant shortcuts
# ---------------------------------------------------------------------------


@router.get("/ha/shortcuts")
async def list_shortcuts(request: Request):
    if err := await _paired(request):
        return err
    return JSONResponse({"ok": True, "items": await asyncio.to_thread(light_shortcuts.public_list)})


@router.post("/ha/shortcuts/{shortcut_id}/run")
async def run_shortcut(shortcut_id: str, request: Request):
    if err := await _paired(request):
        return err
    status_code, payload = await light_shortcuts.run(shortcut_id)
    return JSONResponse(payload, status_code=status_code)


@router.get("/ha/rooms")
async def list_rooms(request: Request):
    if err := await _paired(request):
        return err
    return JSONResponse({"ok": True, "items": await light_shortcuts.public_rooms()})


@router.post("/ha/rooms/{room_id}")
async def set_room(room_id: str, request: Request):
    """Body: exactly one of ``{"on": true|false}`` or ``{"brightness": 0-100}``."""
    if err := await _paired(request):
        return err
    body = await _json(request)
    if body is None or len(body) != 1:
        return _err("bad_body", 400)
    on, brightness = body.get("on"), body.get("brightness")
    if "on" in body:
        if not isinstance(on, bool):
            return _err("bad_body", 400)
    elif "brightness" in body:
        # bool is an int in Python: refuse true / false as a brightness.
        if isinstance(brightness, bool) or not isinstance(brightness, int) or not 0 <= brightness <= 100:
            return _err("bad_brightness", 400)
    else:
        return _err("bad_body", 400)
    status_code, payload = await light_shortcuts.set_room(room_id, on, brightness)
    return JSONResponse(payload, status_code=status_code)


# ---------------------------------------------------------------------------
# Today (the merged calendar: home CalDAV + the work push from the iPhone)
# ---------------------------------------------------------------------------

# A Radicale read of the big Home calendar costs ~2 s whatever the window, and
# the phone re-reads Today on every open and after every sync (meeting alerts).
_TODAY_CACHE_TTL = 60.0
_today_cache: Dict[Tuple[str, int], Tuple[float, Dict[str, Any]]] = {}


def _today_event(ev: Any) -> Dict[str, Any]:
    from orchestrator import calendar_sources

    return {
        # Source-independent and stable across reads (title + start + all-day):
        # the phone keys its meeting alerts on it.
        "id": calendar_sources.alert_key(ev),
        "start": ev.start.isoformat(),
        "end": ev.end.isoformat() if ev.end else None,
        "all_day": bool(ev.all_day),
        "title": ev.title,
        "location": ev.location or None,
        "work": calendar_sources.event_label(ev) == "work",
    }


def _work_synced_minutes() -> Optional[int]:
    from orchestrator import calendar_sources

    phone = calendar_sources.health()["phone_sync"]
    return phone["age_minutes"] if phone["expected"] else None


@router.get("/today")
async def today(request: Request, days: str = "1"):
    """Events overlapping today (``days=2``: today and tomorrow), local time.

    Same merge as the dashboard and ``check_calendar``. ``unavailable`` names a
    source that couldn't be read, so a missing work calendar is never shown as
    a clear day; ``work_synced_minutes`` is the age of the iPhone's last work push.
    """
    from zoneinfo import ZoneInfo

    from orchestrator import calendar_sources, shared
    from orchestrator.calendar_types import SOURCE_LABELS

    if err := await _paired(request):
        return err
    if not settings.light_today_enabled:
        return _err("feature_off", 404)
    if days not in ("1", "2"):
        return _err("bad_days", 400)
    span = int(days)
    tz = ZoneInfo(shared.TIMEZONE)
    day = datetime.now(tz).date()
    key = (day.isoformat(), span)
    hit = _today_cache.get(key)
    if hit and time.monotonic() - hit[0] < _TODAY_CACHE_TTL:
        return JSONResponse({**hit[1], "work_synced_minutes": _work_synced_minutes()})
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    resp = await calendar_sources.get_events(start, start + timedelta(days=span))
    if not resp.success and not resp.failed_sources:
        return _err("not_configured", 503)
    answer = {
        "ok": True,
        "date": day.isoformat(),
        "days": span,
        "timezone": shared.TIMEZONE,
        "events": [_today_event(ev) for ev in resp.events],
        "unavailable": sorted({SOURCE_LABELS.get(s, s) for s in resp.failed_sources}),
    }
    if not resp.failed_sources:  # only complete answers are reused
        if len(_today_cache) > 8:
            _today_cache.clear()
        _today_cache[key] = (time.monotonic(), answer)
    # log-safe: random device id prefix and counts, never event text
    logger.info(
        "[LIGHT] Today for %s: %d events, %d sources unavailable",
        _device(request)[:8],
        len(answer["events"]),
        len(answer["unavailable"]),
    )
    return JSONResponse({**answer, "work_synced_minutes": _work_synced_minutes()})


# ---------------------------------------------------------------------------
# Voice (tap to talk, spoken replies: light_voice)
# ---------------------------------------------------------------------------

_WAV_TYPES = ("audio/wav", "audio/x-wav", "audio/wave")


@router.post("/voice/turn")
async def voice_turn(request: Request):
    """A tap-to-talk clip: 16 kHz mono 16-bit WAV, ``X-Client-Msg-Id``. 202 + job id."""
    from orchestrator import light_voice

    if err := await _paired(request):
        return err
    if not settings.light_voice_enabled:
        return _err("feature_off", 404)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() not in _WAV_TYPES:
        return _err("bad_content_type", 415)
    device_id, client_msg_id = _device(request), request.headers.get("x-client-msg-id")
    if job_id := light_voice.known_turn(device_id, client_msg_id):
        # A retry (flaky uplink): the same job, without reading the clip again.
        return JSONResponse({"ok": True, "job_id": job_id}, status_code=202)
    photo_id = request.headers.get("x-light-photo")
    if photo_id and not light_photo.exists(device_id, photo_id):
        # Before the (up to ~1 MB) clip is read; start_turn checks again.
        light_photo.note_expired()
        return _err("photo_expired", 404)
    # Refused before the (up to ~1 MB) body is read: a running turn, or another
    # upload from this phone still in flight, so slow uploads can't pile up.
    if light_voice.busy(device_id) or not light_voice.begin_upload(device_id):
        return _err("busy", 429)
    try:
        audio = await _read_capped(request, light_voice.max_body())
        if audio is None:
            return _err("too_large", 413)
        status_code, payload = light_voice.start_turn(device_id, client_msg_id, audio, photo_id=photo_id)
    except ClientDisconnect:
        # A flaky uplink dropped mid-upload: nothing to answer, nothing to log loudly.
        logger.debug("[LIGHT] Voice upload from %s interrupted", device_id[:8])  # log-safe: device id prefix
        return _err("upload_interrupted", 400)
    finally:
        light_voice.end_upload(device_id)
    return JSONResponse(payload, status_code=status_code)


_JPEG_TYPES = ("image/jpeg", "image/jpg")
# At most two photo decodes at once, whatever the number of phones (each up to
# ~60 MB and a core while it runs). Per event loop: one under uvicorn.
_PHOTO_DECODES = 2
_photo_slots: Optional[Tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = None


def _decode_slots() -> asyncio.Semaphore:
    global _photo_slots
    loop = asyncio.get_running_loop()
    if _photo_slots is None or _photo_slots[0] is not loop:
        _photo_slots = (loop, asyncio.Semaphore(_PHOTO_DECODES))
    return _photo_slots[1]


@router.post("/photos")
async def photo_upload(request: Request):
    """One JPEG from the phone's album, ``X-Client-Msg-Id``. 200 ``{photo_id}``:
    the next chat (``photo_id``) or voice turn (``X-Light-Photo``) sends it to
    Jess (light_photo)."""

    def refused(result: str, code: str, status: int) -> JSONResponse:
        LIGHT_PHOTO_UPLOADS_TOTAL.labels(result=result).inc()
        return _err(code, status)

    if err := await _paired(request):
        return err
    if not light_photo.enabled():
        return refused("feature_off", "feature_off", 404)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() not in _JPEG_TYPES:
        return refused("bad_content_type", "bad_content_type", 415)
    device_id, client_msg_id = _device(request), request.headers.get("x-client-msg-id")
    if not light_photo.valid_client_msg_id(client_msg_id):
        return refused("bad_request", "bad_client_msg_id", 400)
    if photo_id := light_photo.known(device_id, client_msg_id):
        # A retry (flaky uplink): the same photo, without reading the body again.
        LIGHT_PHOTO_UPLOADS_TOTAL.labels(result="duplicate").inc()
        return JSONResponse({"ok": True, "photo_id": photo_id})
    # Refused before the (up to LIGHT_PHOTO_MAX_BYTES) body is read.
    if light_photo.limited(device_id):
        return refused("rate_limited", "rate_limited", 429)
    if not light_photo.begin_upload(device_id):
        return refused("busy", "busy", 429)
    try:
        raw = await _read_capped(request, settings.light_photo_max_bytes)
        if raw is None:
            return refused("too_large", "too_large", 413)
        try:
            async with _decode_slots():
                jpeg, (width, height) = await asyncio.to_thread(light_photo.prepare, raw)
        except ValueError as e:
            # log-safe: a fixed reason code, an exception class and a random device id prefix
            logger.info(
                "[LIGHT] Photo from %s refused: %s (%s)",
                device_id[:8],
                e.args[0] if e.args else "bad_image",
                type(e.__cause__).__name__ if e.__cause__ else "-",
            )
            return refused("bad_image", "bad_image", 400)
        photo_id = light_photo.store(device_id, client_msg_id, jpeg)
    except ClientDisconnect:
        # A flaky uplink dropped mid-upload: nothing to answer, nothing to log loudly.
        logger.debug("[LIGHT] Photo upload from %s interrupted", device_id[:8])  # log-safe: device id prefix
        return refused("interrupted", "upload_interrupted", 400)
    finally:
        light_photo.end_upload(device_id)
    LIGHT_PHOTO_UPLOADS_TOTAL.labels(result="ok").inc()
    # log-safe: random photo / device id prefixes and sizes, never pixels
    logger.info(
        "[LIGHT] Photo %s from %s (%d KB in, %d KB kept, %dx%d)",
        photo_id[:8],
        device_id[:8],
        len(raw) // 1024,
        len(jpeg) // 1024,
        width,
        height,
    )
    return JSONResponse({"ok": True, "photo_id": photo_id})


@router.post("/voice/speak")
async def voice_speak(request: Request):
    """Speak a chat reply this phone already has: ``{"chat_job_id": ...}``."""
    from orchestrator import light_voice

    if err := await _paired(request):
        return err
    if not settings.light_voice_enabled:
        return _err("feature_off", 404)
    body = await _json(request)
    if body is None:
        return _err("bad_body", 400)
    status_code, payload = light_voice.start_speak(_device(request), body.get("chat_job_id"))
    return JSONResponse(payload, status_code=status_code)


@router.get("/voice/jobs/{job_id}")
async def voice_job(job_id: str, request: Request):
    from orchestrator import light_voice

    if err := await _paired(request):
        return err
    if not _JOB_ID_RE.fullmatch(job_id):
        return _err("unknown_job", 404)
    job = light_voice.get_job(_device(request), job_id)
    return JSONResponse(job) if job else _err("unknown_job", 404)


@router.get("/voice/jobs/{job_id}/audio/{n}")
async def voice_audio(job_id: str, n: str, request: Request):
    from orchestrator import light_voice

    if err := await _paired(request):
        return err
    if not _JOB_ID_RE.fullmatch(job_id) or not re.fullmatch(r"\d{1,3}", n):
        return _err("unknown_job", 404)
    found = light_voice.segment_audio(_device(request), job_id, int(n))
    if found is None:
        return _err("not_ready", 404)
    audio, media_type = found
    return Response(content=audio, media_type=media_type, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Owner admin (/api/light/*, API_TOKEN, tailnet only)
# ---------------------------------------------------------------------------


def _admin_off() -> Optional[JSONResponse]:
    return None if settings.light_enabled else _err("light_disabled", 409)


@admin_router.post("/pairing")
async def open_pairing(request: Request):
    """Admit the next new phone for LIGHT_PAIRING_WINDOW_SECONDS (or
    ``{"seconds": n}``, 60–3600). Closes after the first approval."""
    if err := _admin_off():
        return err
    if settings.light_previous_token:
        # A rotation is in progress: whoever holds the old token could race the
        # window. Re-pairing a phone that's already approved needs no window.
        return _err("previous_token_set", 409)
    body = await _json(request) or {}
    seconds = body.get("seconds")
    seconds = seconds if isinstance(seconds, int) and not isinstance(seconds, bool) else None
    return JSONResponse({"ok": True, "seconds": light_push.open_pairing(seconds)})


@admin_router.get("/devices")
async def list_devices():
    return JSONResponse(
        {
            "ok": True,
            "pairing_open": light_push.pairing_open(),
            "devices": await asyncio.to_thread(light_push.list_devices),
        }
    )


@admin_router.get("/ring")
async def ring_status():
    """Find my phone: the current ring request and the phone's last check-in."""
    if err := _admin_off():
        return err
    return JSONResponse({"ok": True, **await asyncio.to_thread(light_ring.status)})


@admin_router.post("/ring")
async def ring_action(request: Request):
    """``{"action": "ring"}`` rings the Jess app at its next check-in (open
    ``light_ring.RING_MINUTES``); ``{"action": "stop"}`` cancels it. For a
    dashboard button (an HA button would need API_TOKEN in HA: every /api
    route)."""
    if err := _admin_off():
        return err
    action = (await _json(request) or {}).get("action")
    if action == "stop":
        stopped = await asyncio.to_thread(light_ring.stop)
        return JSONResponse({"ok": True, "stopped": stopped})
    if action != "ring":
        return _err("bad_action", 400)
    if not await asyncio.to_thread(light_ring.has_phone):
        return _err("no_phone", 409)
    await asyncio.to_thread(light_ring.request, "api")
    return JSONResponse({"ok": True, **await asyncio.to_thread(light_ring.status)})


@admin_router.post("/devices/{device_id}/approve")
async def approve_device(device_id: str):
    if not light_auth.valid_device_id(device_id):
        return _err("bad_id", 400)
    if not await asyncio.to_thread(light_push.approve_device, device_id):
        return _err("not_found", 404)
    # log-safe: random device id prefix, not user content
    logger.info("[LIGHT] Device %s approved by the owner", device_id[:8])
    return JSONResponse({"ok": True})


@admin_router.delete("/devices/{device_id}")
async def remove_device(device_id: str):
    if not light_auth.valid_device_id(device_id):
        return _err("bad_id", 400)
    if not await asyncio.to_thread(light_push.delete_device, device_id):
        return _err("not_found", 404)
    # log-safe: random device id prefix, not user content
    logger.info("[LIGHT] Device %s removed by the owner", device_id[:8])
    return JSONResponse({"ok": True})


def reset_for_tests() -> None:
    global _last_pairing_card, _unread_failing
    _unread_failing = False
    _reminder_answers.clear()
    _today_cache.clear()
    _last_pairing_card = -1e9
