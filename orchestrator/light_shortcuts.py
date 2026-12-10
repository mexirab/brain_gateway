"""Light Phone bridge: named Home Assistant shortcuts.

The phone never sends an entity or a service. It lists the shortcuts the
operator wrote in ``LIGHT_SHORTCUTS_PATH`` (YAML, on the data volume) and runs
one by id. Each call is still held to ``ha_guard.check_ha_call`` — the chat
tool's policy (listed domains, deny list, no device settings, allow-listed
services, no unlock / cover open) — so a shortcut can't do anything Jess
couldn't do from chat. Every entity is checked (guard + known to HA) before
the first call: a shortcut runs whole or not at all.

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

Re-read when the file changes (mtime + size). A bad entry is skipped and
logged (index + reason, never values); the rest still load. An unreadable
file (bad YAML, not UTF-8) means no shortcuts until it's fixed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

import yaml

from orchestrator.config import settings
from orchestrator.metrics import HA_CALL_REFUSED, LIGHT_SHORTCUT_RUNS_TOTAL

logger = logging.getLogger(__name__)

MAX_SHORTCUTS = 30
MAX_ENTITIES = 10
_ID_RE = re.compile(r"^[a-z0-9_]{1,40}\Z")
_SERVICE_RE = re.compile(r"^[a-z_]{1,64}\Z")
_ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]{1,128}\Z")

_cache: Dict[str, Any] = {"key": None, "items": []}
_cache_lock = threading.Lock()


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


def _parse(raw: Any) -> List[Dict[str, Any]]:
    entries = raw.get("shortcuts") if isinstance(raw, dict) else None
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


def load() -> List[Dict[str, Any]]:
    """The shortcuts, re-read when the file changes. Missing file = none.
    Blocking (stat + read): call it off the event loop."""
    path = settings.light_shortcuts_path
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.warning("[LIGHT] Can't stat shortcuts file: %s", type(e).__name__)
        return []
    key = (path, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if _cache["key"] == key:
            return _cache["items"]
        try:
            with open(path, encoding="utf-8") as f:
                items = _parse(yaml.safe_load(f))
        except (OSError, ValueError, yaml.YAMLError) as e:  # ValueError: not UTF-8
            logger.warning("[LIGHT] Can't read shortcuts file: %s", type(e).__name__)
            items = []
        _cache.update(key=key, items=items)
        return items


def public_list() -> List[Dict[str, str]]:
    return [{"id": s["id"], "label": s["label"]} for s in load()]


def _find(shortcut_id: str) -> Optional[Dict[str, Any]]:
    return next((s for s in load() if s["id"] == shortcut_id), None)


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

    failed = 0
    for entity_id, data in calls:
        try:
            result = await ha_client.call_service(entity_id, shortcut["service"], data)
            ok = bool(result.success)
        except Exception as e:  # noqa: BLE001
            logger.warning("[LIGHT] Shortcut %s call failed: %s", shortcut_id, type(e).__name__)
            ok = False
        failed += 0 if ok else 1
    if failed:
        LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="ha_error").inc()
        logger.warning("[LIGHT] Shortcut %s: %d of %d calls failed", shortcut_id, failed, len(calls))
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
        _cache.update(key=None, items=[])
