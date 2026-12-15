"""Light Phone bridge: named Home Assistant shortcuts and room lights.

The phone never sends an entity or a service. It lists the shortcuts the
operator wrote in ``LIGHT_SHORTCUTS_PATH`` (YAML, on the data volume) and runs
one by id. Each call is still held to ``ha_guard.check_ha_call`` — the chat
tool's policy (listed domains, deny list, no device settings, allow-listed
services, no unlock / cover open) — so a shortcut can't do anything Jess
couldn't do from chat. Every entity is checked (guard + known to HA) before
the first call: a shortcut runs whole or not at all. Known to HA includes
its live state: HA answers 200 to a call on an ``unavailable`` entity and
does nothing, so a dead device fails the run (409 ``offline``) before any
call, and so does a dead room light (``ha_integration.dead_target``, path
``light``; an unreadable state goes ahead).

File format::

    shortcuts:
      - id: lights_off            # [a-z0-9_], ≤ 40
        label: All lights off     # what the phone shows, ≤ 40
        service: turn_off         # HA service (domain comes from the entity)
        entity_id: [light.living_room, light.bedroom]   # one id or a list (≤ 10)
      - id: heat_68
        label: Heat to 68
        service: set_temperature
        entity_id: climate.main
        data: {temperature: 68}

    rooms:                        # optional: lights with on / off and a brightness slider
      - id: office                # [a-z0-9_], ≤ 40
        label: Office             # ≤ 40
        entity_id: light.office   # one light (an HA light group for a whole room)

A room is still a fixed entity from this file: the phone sends only the room
id and ``{"on": true|false}`` or ``{"brightness": 0-100}`` (0 = off), and each
change goes through ``ha_guard.check_ha_call`` like a shortcut. The room list
carries each light's live state (on / off, brightness %), read from HA's state
cache (≤ 5 s old).

Re-read when the file changes (mtime + size). A bad entry is skipped and
logged (index + reason, never values); the rest still load. An unreadable
file (bad YAML, not UTF-8) means no shortcuts and no rooms until it's fixed.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import yaml

from orchestrator.config import settings
from orchestrator.metrics import HA_CALL_REFUSED, LIGHT_ROOM_CHANGES_TOTAL, LIGHT_SHORTCUT_RUNS_TOTAL

if TYPE_CHECKING:
    from orchestrator.ha_integration import HomeAssistantClient

logger = logging.getLogger(__name__)

MAX_SHORTCUTS = 30
MAX_ROOMS = 20
MAX_ENTITIES = 10
_ID_RE = re.compile(r"^[a-z0-9_]{1,40}\Z")
_SERVICE_RE = re.compile(r"^[a-z_]{1,64}\Z")
_ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]{1,128}\Z")
_ROOM_ENTITY_RE = re.compile(r"^light\.[a-z0-9_]{1,128}\Z")
# HA light states that mean "can't say": the room shows, without on / off.
_NO_STATE = {"unavailable", "unknown"}

_cache: Dict[str, Any] = {"key": None, "items": [], "rooms": []}
_cache_lock = threading.Lock()


async def _dead_states(ha_client: HomeAssistantClient, entity_ids: List[str]) -> List[str]:
    """HA's live "unavailable" / "missing" for each dead entity, read
    concurrently (each capped at ``LIVE_STATE_TIMEOUT_S``); live or unknowable
    ones are left out. ``dead_target`` doesn't raise; if it ever did, that
    entity counts as unknowable (go ahead), since run() / set_room() never raise."""
    states = await asyncio.gather(*(ha_client.dead_target(e, "light") for e in entity_ids), return_exceptions=True)
    return [s for s in states if isinstance(s, str) and s]


def _offline_reply(dead: List[str], what: str) -> Tuple[int, Dict[str, Any]]:
    """404 ``unknown_entity`` if a device is gone from HA, else 409
    ``offline``. ``what`` is the operator's label (never the HA entity: it
    doesn't go back over Funnel)."""
    if "missing" in dead:
        return 404, {"ok": False, "error": "unknown_entity", "message": "Home Assistant doesn't know that device."}
    return 409, {
        "ok": False,
        "error": "offline",
        "message": f"{what} is offline in Home Assistant right now. Nothing was changed.",
    }


def _entry_problem(entry: Any, seen: set) -> Optional[str]:
    if not isinstance(entry, dict):
        return "not a mapping"
    sid, label, service = entry.get("id"), entry.get("label"), entry.get("service")
    entities = entry.get("entity_id")
    if isinstance(entities, str):
        entities = [entities]
    data = entry.get("data")
    if not isinstance(sid, str) or not _ID_RE.fullmatch(sid):
        return "bad id"
    if sid in seen:
        return "duplicate id"
    if not isinstance(label, str) or not 0 < len(label.strip()) <= 40:
        return "bad label"
    if not isinstance(service, str) or not _SERVICE_RE.fullmatch(service):
        return "bad service"
    if (
        not isinstance(entities, list)
        or not 0 < len(entities) <= MAX_ENTITIES
        or not all(isinstance(e, str) and _ENTITY_RE.fullmatch(e) for e in entities)
    ):
        return "bad entity_id"
    if data is not None and not isinstance(data, dict):
        return "bad data"
    return None


def _room_problem(entry: Any, seen: set) -> Optional[str]:
    if not isinstance(entry, dict):
        return "not a mapping"
    rid, label, entity = entry.get("id"), entry.get("label"), entry.get("entity_id")
    if not isinstance(rid, str) or not _ID_RE.fullmatch(rid):
        return "bad id"
    if rid in seen:
        return "duplicate id"
    if not isinstance(label, str) or not 0 < len(label.strip()) <= 40:
        return "bad label"
    if not isinstance(entity, str) or not _ROOM_ENTITY_RE.fullmatch(entity):
        return "bad entity_id (one light.* id)"
    return None


def _parse_rooms(raw: Any) -> List[Dict[str, Any]]:
    entries = raw.get("rooms") if isinstance(raw, dict) else None
    if entries is None:
        return []
    if not isinstance(entries, list):
        logger.warning("[LIGHT] Shortcuts file: 'rooms' is not a list")
        return []
    rooms: List[Dict[str, Any]] = []
    seen: set = set()
    for index, entry in enumerate(entries[:MAX_ROOMS]):
        problem = _room_problem(entry, seen)
        if problem:
            logger.warning("[LIGHT] Room #%d skipped: %s", index, problem)
            continue
        seen.add(entry["id"])
        rooms.append({"id": entry["id"], "label": entry["label"].strip(), "entity_id": entry["entity_id"]})
    if len(entries) > MAX_ROOMS:
        logger.warning("[LIGHT] Only the first %d rooms are used", MAX_ROOMS)
    return rooms


def _parse(raw: Any) -> List[Dict[str, Any]]:
    entries = raw.get("shortcuts") if isinstance(raw, dict) else None
    if entries is None and isinstance(raw, dict) and raw and set(raw) <= {"rooms"}:
        return []  # a rooms-only file (a misspelt "shortcuts" key still warns)
    if not isinstance(entries, list):
        logger.warning("[LIGHT] Shortcuts file has no 'shortcuts' list")
        return []
    items: List[Dict[str, Any]] = []
    seen: set = set()
    for index, entry in enumerate(entries[:MAX_SHORTCUTS]):
        problem = _entry_problem(entry, seen)
        if problem:
            logger.warning("[LIGHT] Shortcut #%d skipped: %s", index, problem)
            continue
        entities = entry["entity_id"]
        seen.add(entry["id"])
        items.append(
            {
                "id": entry["id"],
                "label": entry["label"].strip(),
                "service": entry["service"],
                "entity_ids": [entities] if isinstance(entities, str) else list(entities),
                "data": entry.get("data") or {},
            }
        )
    if len(entries) > MAX_SHORTCUTS:
        logger.warning("[LIGHT] Only the first %d shortcuts are used", MAX_SHORTCUTS)
    return items


def _load_file() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(shortcuts, rooms), re-read when the file changes. Missing file = none.
    Blocking (stat + read): call it off the event loop."""
    path = settings.light_shortcuts_path
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return [], []
    except OSError as e:
        logger.warning("[LIGHT] Can't stat shortcuts file: %s", type(e).__name__)
        return [], []
    key = (path, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if _cache["key"] == key:
            return _cache["items"], _cache["rooms"]
        try:
            with open(path, encoding="utf-8") as f:
                raw = yaml.safe_load(f)
            items, rooms = _parse(raw), _parse_rooms(raw)
        except (OSError, ValueError, yaml.YAMLError) as e:  # ValueError: not UTF-8
            logger.warning("[LIGHT] Can't read shortcuts file: %s", type(e).__name__)
            items, rooms = [], []
        _cache.update(key=key, items=items, rooms=rooms)
        return items, rooms


def load() -> List[Dict[str, Any]]:
    """The shortcuts (blocking: call it off the event loop)."""
    return _load_file()[0]


def load_rooms() -> List[Dict[str, Any]]:
    """The rooms (blocking: call it off the event loop)."""
    return _load_file()[1]


def public_list() -> List[Dict[str, str]]:
    return [{"id": s["id"], "label": s["label"]} for s in load()]


def _find(shortcut_id: str) -> Optional[Dict[str, Any]]:
    return next((s for s in load() if s["id"] == shortcut_id), None)


def _find_room(room_id: str) -> Optional[Dict[str, Any]]:
    return next((r for r in load_rooms() if r["id"] == room_id), None)


def _room_state(entity: Any) -> Dict[str, Any]:
    """on / brightness (%) / dimmable from a cached HA entity; None = unknown."""
    if entity is None or entity.state in _NO_STATE:
        return {"on": None, "brightness": None, "dimmable": True}
    attrs = entity.attributes if isinstance(entity.attributes, dict) else {}
    modes = attrs.get("supported_color_modes")
    # Every color mode but onoff dims. No list (an old HA): let HA decide.
    dimmable = any(m != "onoff" for m in modes) if isinstance(modes, list) and modes else True
    on = entity.state == "on"
    raw = attrs.get("brightness")
    brightness = None
    if on and isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        # HA keeps 0-255; the phone shows 1-100 while on.
        brightness = max(1, min(100, round(raw * 100 / 255)))
    return {"on": on, "brightness": brightness, "dimmable": dimmable}


async def public_rooms() -> List[Dict[str, Any]]:
    """The rooms with each light's state from HA's cache (≤ 5 s old). HA
    unreachable or not configured: the rooms still list, with on = None."""
    from orchestrator.shared import ha_client

    rooms = await asyncio.to_thread(load_rooms)
    if not rooms:
        return []
    fresh = False
    if ha_client is not None and getattr(ha_client, "url", None):
        await ha_client.refresh_entities(max_age_seconds=5)
        fresh = bool(ha_client.last_refresh_ok)
    out = []
    for room in rooms:
        entity = ha_client.get_entity(room["entity_id"]) if fresh else None
        out.append({"id": room["id"], "label": room["label"], **_room_state(entity)})
    return out


async def set_room(room_id: Any, on: Optional[bool], brightness: Optional[int]) -> Tuple[int, Dict[str, Any]]:
    """Turn a room's light on / off, or set its brightness (1-100 %; 0 = off).
    Exactly one of ``on`` / ``brightness``: the route checks the types.
    Returns ``(http_status, body)``; never raises."""
    from orchestrator.ha_guard import check_ha_call
    from orchestrator.ha_registry import ensure_fresh
    from orchestrator.shared import ha_client

    if (on is None) == (brightness is None):
        return 400, {"ok": False, "error": "bad_body"}
    if brightness is not None:
        action = "off" if brightness == 0 else "dim"
    else:
        action = "on" if on else "off"
    room = None
    if isinstance(room_id, str) and _ID_RE.fullmatch(room_id):
        room = await asyncio.to_thread(_find_room, room_id)
    if room is None:
        LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result="unknown_room").inc()
        return 404, {"ok": False, "error": "unknown_room"}
    if ha_client is None or not getattr(ha_client, "url", None):
        LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result="config_error").inc()
        return 503, {"ok": False, "error": "ha_not_configured"}

    service = "turn_off" if action == "off" else "turn_on"
    data: Dict[str, Any] = {"brightness_pct": brightness} if action == "dim" else {}
    entity_id = room["entity_id"]
    await ensure_fresh(ha_client.url, ha_client.token)
    refusal, data = check_ha_call(entity_id, service, data)
    if refusal:
        HA_CALL_REFUSED.labels(path="light").inc()
        LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result="refused").inc()
        logger.warning("[LIGHT] Room %s refused by the HA guard", room_id)
        # Not the guard's text: it names the HA entity, which never goes back over Funnel.
        return 403, {"ok": False, "error": "refused", "message": "Jupiter won't change that light."}

    # HA answers 200 for an entity it doesn't have (see run()).
    if ha_client.get_entity(entity_id) is None:
        await ha_client.refresh_entities(max_age_seconds=5)
        if not ha_client.last_refresh_ok:
            LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result="ha_error").inc()
            return 502, {"ok": False, "error": "ha_error", "message": "Couldn't reach Home Assistant."}
        if ha_client.get_entity(entity_id) is None:
            LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result="unknown_entity").inc()
            logger.warning("[LIGHT] Room %s: Home Assistant doesn't know its light", room_id)
            return 404, {"ok": False, "error": "unknown_entity", "message": "Home Assistant doesn't know that light."}

    # HA also answers 200 for an `unavailable` light and does nothing.
    dead = await _dead_states(ha_client, [entity_id])
    if dead:
        status, body = _offline_reply(dead, f"{room['label']!r}")
        LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result=body["error"]).inc()
        logger.warning("[LIGHT] Room %s: %s not sent, its light is %s in HA", room_id, action, dead[0])
        return status, body

    try:
        result = await ha_client.call_service(entity_id, service, data)
        ok, reason = bool(result.success), result.reason
    except Exception as e:  # noqa: BLE001  (call_service catches its own; belt and braces)
        ok, reason = False, type(e).__name__
    if not ok:
        # result.reason is content-free (HTTP status / exception class); never log .message.
        logger.warning("[LIGHT] Room %s: %s failed: %s", room_id, action, reason)
        LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result="ha_error").inc()
        return 502, {"ok": False, "error": "ha_error", "message": f"Home Assistant didn't change {room['label']!r}."}
    LIGHT_ROOM_CHANGES_TOTAL.labels(action=action, result="ok").inc()
    logger.info("[LIGHT] Room %s: %s", room_id, action)
    # HA's state lags the call: the phone shows what it asked for.
    return 200, {"ok": True, "on": action != "off", "brightness": brightness if action == "dim" else None}


async def run(shortcut_id: str) -> Tuple[int, Dict[str, Any]]:
    """Run one shortcut. Returns ``(http_status, body)``; never raises."""
    from orchestrator.ha_guard import check_ha_call
    from orchestrator.ha_registry import ensure_fresh
    from orchestrator.shared import ha_client

    shortcut = None
    if isinstance(shortcut_id, str) and _ID_RE.fullmatch(shortcut_id):
        shortcut = await asyncio.to_thread(_find, shortcut_id)
    if shortcut is None:
        LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="unknown").inc()
        return 404, {"ok": False, "error": "unknown_shortcut"}
    if ha_client is None or not getattr(ha_client, "url", None):
        LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="config_error").inc()
        return 503, {"ok": False, "error": "ha_not_configured"}

    # Check every entity before touching any: the shortcut runs whole or not at all.
    await ensure_fresh(ha_client.url, ha_client.token)
    calls = []
    for entity_id in shortcut["entity_ids"]:
        refusal, data = check_ha_call(entity_id, shortcut["service"], dict(shortcut["data"]))
        if refusal:
            HA_CALL_REFUSED.labels(path="light").inc()
            LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="refused").inc()
            logger.warning("[LIGHT] Shortcut %s refused by the HA guard", shortcut_id)
            return 403, {"ok": False, "error": "refused", "message": refusal}
        calls.append((entity_id, data))

    # HA answers 200 for a service call on an entity it doesn't have, so a stale
    # id in the file would read as success. Same split as POST /api/ha/command.
    if any(ha_client.get_entity(e) is None for e, _ in calls):
        await ha_client.refresh_entities(max_age_seconds=5)
        if not ha_client.last_refresh_ok:
            LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="ha_error").inc()
            return 502, {"ok": False, "error": "ha_error", "message": "Couldn't reach Home Assistant."}
        missing = sum(1 for e, _ in calls if ha_client.get_entity(e) is None)
        if missing:
            LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="unknown_entity").inc()
            logger.warning("[LIGHT] Shortcut %s: %d unknown entities", shortcut_id, missing)
            return 404, {"ok": False, "error": "unknown_entity", "message": "Home Assistant doesn't know that device."}

    # HA also answers 200 for an `unavailable` entity and does nothing: read
    # every one's live state before the first call (whole or nothing).
    dead = await _dead_states(ha_client, [e for e, _ in calls])
    if dead:
        status, body = _offline_reply(dead, f"A device in {shortcut['label']!r}" if len(calls) > 1 else "That device")
        LIGHT_SHORTCUT_RUNS_TOTAL.labels(result=body["error"]).inc()
        logger.warning(
            "[LIGHT] Shortcut %s not run: %d of %d devices dead in HA (%s)",
            shortcut_id,
            len(dead),
            len(calls),
            ",".join(sorted(set(dead))),
        )
        return status, body

    failed = 0
    reason = ""
    for entity_id, data in calls:
        try:
            result = await ha_client.call_service(entity_id, shortcut["service"], data)
            ok = bool(result.success)
            reason = reason if ok else result.reason
        except Exception as e:  # noqa: BLE001
            logger.warning("[LIGHT] Shortcut %s call failed: %s", shortcut_id, type(e).__name__)
            ok = False
        failed += 0 if ok else 1
    if failed:
        LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="ha_error").inc()
        # result.reason is content-free (HTTP status / exception class); never log .message.
        logger.warning(
            "[LIGHT] Shortcut %s: %d of %d calls failed (%s)", shortcut_id, failed, len(calls), reason or "error"
        )
        return 502, {
            "ok": False,
            "error": "ha_error",
            "message": f"Home Assistant didn't finish {shortcut['label']!r} ({failed} of {len(calls)} failed).",
        }
    LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="ok").inc()
    logger.info("[LIGHT] Shortcut %s ran (%d calls)", shortcut_id, len(calls))
    return 200, {"ok": True, "message": f"Done: {shortcut['label']}"}


def reset_for_tests() -> None:
    with _cache_lock:
        _cache.update(key=None, items=[], rooms=[])
