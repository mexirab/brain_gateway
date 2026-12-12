"""Find my Light Phone: "Jess, ring my phone".

Nothing can reach a Light Phone tool directly (LightOS offers tools no push
yet) and the Light SDK has no location API, so "find" means "ring". The owner
asks Jess (``find_phone`` tool: house speaker, dashboard, Telegram) or the owner
route (``POST /api/light/ring``); Jupiter keeps one open ring request; the Jess
app picks it up on its next ``GET /light/v1/sync`` (its 15-minute LightWork
sync, or at once when Jess is opened), schedules an SDK alert, says so
(``POST /light/v1/ring/ringing``) and rings at alarm volume until FOUND IT
(``POST /light/v1/ring/found``).

- **One request for the household**, in the ``app_state`` KV so a deploy
  doesn't lose it: ``{id, requested_at, expires_at, sent_at, rang_at,
  found_at, stopped_at, expired}`` (UTC ISO). A new request replaces the old
  one (counted ``replaced``); its new id makes the phone ring again.
- **Sent is not rang.** ``sent_at``: a Jess app's ``/sync`` was handed the
  request. ``rang_at``: the app confirmed it scheduled the alert. An app
  older than the ring contract (Jess 1.2.3) syncs but never confirms, so it
  stays "sent" and Jess says so instead of claiming it rang.
- **Open for RING_MINUTES** (3 h: a still phone's sync gaps were measured up
  to 148 min in Doze). After that it's dropped, so a phone found by hand
  doesn't start ringing later.
- **The phone sounds for SOUND_MINUTES** after it confirms, then stays on its
  alert screen until FOUND IT. A request it already has can't be recalled:
  ``stop`` only keeps it from a phone that hasn't checked in yet.
- **Only the Jess app gets it** (``light_push.is_jess_app``). Each Light app
  pairs as its own device: a pairing stored with a tool is the Jess app only if
  that tool is ``jess``; one from before the tool field (tool '') is judged by
  its name, ``<model> - <Tool>`` for a single-purpose tool (jess-light
  ``Registration.name``), no tool part for Jess. Only those devices get the
  request in ``/sync``, and only their last check-in feeds the estimate. A
  routing convention, not a control: an old pairing's name is the phone's own,
  and every approved device is the owner's.
- **The estimate is rough:** the app checks in every POLL_MINUTES, LightOS can
  stretch that while the phone is idle, and a phone that is off or has no
  signal never does.
- Logs carry the first 8 characters of the random request / device ids, the
  event and the app version (``light_push._VERSION_RE``), nothing else.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional

from orchestrator import light_push
from orchestrator.metrics import LIGHT_RING_EVENTS_TOTAL
from orchestrator.state_store import get_app_state, set_app_state

logger = logging.getLogger(__name__)

KEY = "light_ring"
RING_MINUTES = 180
POLL_MINUTES = 15  # the Jess app's LightWork sync (LightOS minimum)
SOUND_MINUTES = 2  # the Jess app's RingScreen stops the sound after this
_ID_RE = re.compile(r"^[0-9a-f]{16}\Z")
_lock = threading.Lock()


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def is_jess_device(device: Dict[str, Any]) -> bool:
    """The Jess app itself, not a single-purpose tool (``light_push.is_jess_app``)."""
    return light_push.is_jess_app(device)


def _now() -> datetime:
    return datetime.now(UTC)


def _parse(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _minutes_since(when: datetime, now: datetime) -> int:
    return max(0, int((now - when).total_seconds() // 60))


def _load() -> Optional[Dict[str, Any]]:
    raw = get_app_state(KEY)
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    return record if isinstance(record, dict) and valid_id(record.get("id")) else None


def _save(record: Dict[str, Any]) -> None:
    set_app_state(KEY, json.dumps(record))


def _open(record: Optional[Dict[str, Any]], now: datetime) -> bool:
    if not record or record.get("found_at") or record.get("stopped_at"):
        return False
    expires = _parse(record.get("expires_at"))
    return expires is not None and now < expires


def _note_expired(record: Optional[Dict[str, Any]], now: datetime) -> None:
    """Count a request that ran out unfound, once (caller holds ``_lock``)."""
    if not record or record.get("found_at") or record.get("stopped_at") or record.get("expired"):
        return
    expires = _parse(record.get("expires_at"))
    if expires is None or now < expires:
        return
    record["expired"] = True
    _save(record)
    LIGHT_RING_EVENTS_TOTAL.labels(event="expired").inc()
    how = "rang, not found" if record.get("rang_at") else "sent, never rang" if record.get("sent_at") else "never sent"
    # log-safe: random request id prefix and a fixed outcome, not user content
    logger.info("[LIGHT] Ring %s expired %dm ago (%s)", record["id"][:8], _minutes_since(expires, now), how)


def _jess_devices() -> List[Dict[str, Any]]:
    return [d for d in light_push.list_devices() if d.get("approved") and is_jess_device(d)]


def _last_seen_minutes(devices: List[Dict[str, Any]]) -> Optional[int]:
    """Minutes since the newest of these devices called Jupiter, or None.
    light_push stamps naive local wall-clock time: read as local and compared
    in UTC, so a DST jump doesn't move it (the repeated autumn hour stays
    ambiguous)."""
    seen = [s for s in (d.get("last_seen_at") for d in devices) if s]
    if not seen:
        return None
    try:
        newest = max(datetime.fromisoformat(s).astimezone(UTC) for s in seen)
    except (TypeError, ValueError):
        return None
    return _minutes_since(newest, _now())


def last_seen_minutes() -> Optional[int]:
    """Minutes since the newest approved Jess device called Jupiter, or None."""
    return _last_seen_minutes(_jess_devices())


def has_phone() -> bool:
    """An approved Jess app to ring. A refusal is counted (``no_phone``)."""
    devices = _jess_devices()
    if devices:
        return True
    LIGHT_RING_EVENTS_TOTAL.labels(event="no_phone").inc()
    approved = sum(1 for d in light_push.list_devices() if d.get("approved"))
    # log-safe: a count; approved > 0 means no approved pairing is the Jess app (is_jess_device)
    logger.info("[LIGHT] Ring refused: no approved Jess app (%d approved devices)", approved)
    return False


def request(via: str, minutes: int = RING_MINUTES) -> Dict[str, Any]:
    """Open a new ring request (replacing any other) and return it. ``via``:
    tool | api, for the log. A request still open is counted ``replaced``,
    one that ran out ``expired``."""
    now = _now()
    record = {
        "id": secrets.token_hex(8),
        "requested_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=minutes)).isoformat(),
    }
    with _lock:
        old = _load()
        _note_expired(old, now)
        if _open(old, now):
            LIGHT_RING_EVENTS_TOTAL.labels(event="replaced").inc()
            # log-safe: random request id prefixes, not user content
            logger.info("[LIGHT] Ring %s replaced by %s", old["id"][:8], record["id"][:8])
        _save(record)
    LIGHT_RING_EVENTS_TOTAL.labels(event="requested").inc()
    # log-safe: random request id prefix and a fixed caller label, not user content
    logger.info("[LIGHT] Ring %s requested (via %s)", record["id"][:8], via if via in ("tool", "api") else "other")
    return record


def deliver(device: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """For a Jess app's ``/sync``: the open request (``{id, expires_at}``) or
    None. The first hand-out of a request is stamped ``sent`` and logged with
    the device and its app version."""
    now = _now()
    with _lock:
        record = _load()
        if not _open(record, now):
            _note_expired(record, now)
            return None
        if not record.get("sent_at"):
            record["sent_at"] = now.isoformat()
            _save(record)
            LIGHT_RING_EVENTS_TOTAL.labels(event="sent").inc()
            # log-safe: random request / device id prefixes and the app version (light_push._VERSION_RE)
            logger.info(
                "[LIGHT] Ring %s sent to device %s (app %s)",
                record["id"][:8],
                str(device.get("id", ""))[:8],
                device.get("app_version") or "?",
            )
    return {"id": record["id"], "expires_at": record["expires_at"]}


def _close(ring_id: str, field: str, event: str, device_id: str) -> bool:
    """Stamp ``field`` on the open request ``ring_id`` once. False (logged,
    counted ``<event>_stale``) for an old, unknown or closed id."""
    now = _now()
    newly = False
    with _lock:
        record = _load()
        current = bool(record) and record["id"] == ring_id and _open(record, now)
        if current and not record.get(field):
            record[field] = now.isoformat()
            _save(record)
            newly = True
    if not current:
        LIGHT_RING_EVENTS_TOTAL.labels(event=f"{event}_stale").inc()
        # log-safe: random request / device id prefixes, not user content
        logger.info("[LIGHT] Ring %s from device %s for a closed or unknown id %s", event, device_id[:8], ring_id[:8])
        return False
    if newly:  # a retried call isn't a second event
        LIGHT_RING_EVENTS_TOTAL.labels(event=event).inc()
        # log-safe: random request / device id prefixes, not user content
        logger.info("[LIGHT] Ring %s: %s (device %s)", ring_id[:8], event, device_id[:8])
    return True


def rang(ring_id: str, device_id: str) -> bool:
    """The Jess app scheduled the alert: it is ringing."""
    return _close(ring_id, "rang_at", "rang", device_id)


def found(ring_id: str, device_id: str) -> bool:
    """FOUND IT on the phone."""
    return _close(ring_id, "found_at", "found", device_id)


def stop() -> bool:
    """Cancel the open request. False when nothing was open."""
    now = _now()
    with _lock:
        record = _load()
        if not _open(record, now):
            return False
        record["stopped_at"] = now.isoformat()
        _save(record)
    LIGHT_RING_EVENTS_TOTAL.labels(event="stopped").inc()
    # log-safe: random request id prefix, not user content
    logger.info("[LIGHT] Ring %s stopped", record["id"][:8])
    return True


def status() -> Dict[str, Any]:
    """``state``: none | waiting (not sent yet) | sent (a Jess app got it, but
    never confirmed ringing) | rang (``sounding`` for its first SOUND_MINUTES,
    then on the alert screen) | found | stopped | expired, plus the record's
    times, ``<field>_minutes_ago`` for each, the Jess app's last check-in and
    the estimate (``eta_minutes``)."""
    now = _now()
    with _lock:
        record = _load()
        _note_expired(record, now)
    devices = _jess_devices()
    seen = _last_seen_minutes(devices)
    out: Dict[str, Any] = {
        "state": "none",
        "sounding": False,
        "has_phone": bool(devices),
        "last_seen_minutes": seen,
        "eta_minutes": None if seen is None else max(0, POLL_MINUTES - seen),
    }
    if not record:
        return out
    if record.get("found_at"):
        state = "found"
    elif record.get("stopped_at"):
        state = "stopped"
    elif not _open(record, now):
        state = "expired"
    elif record.get("rang_at"):
        state = "rang"
    elif record.get("sent_at"):
        state = "sent"
    else:
        state = "waiting"
    out["state"] = state
    out["id"] = record["id"]
    for field in ("requested_at", "expires_at", "sent_at", "rang_at", "found_at", "stopped_at"):
        when = _parse(record.get(field))
        if when is not None:
            out[field] = when.isoformat()
            if field != "expires_at":
                out[field[: -len("_at")] + "_minutes_ago"] = _minutes_since(when, now)
    rang_at = _parse(record.get("rang_at"))
    out["sounding"] = state == "rang" and rang_at is not None and now - rang_at < timedelta(minutes=SOUND_MINUTES)
    return out


def reset_for_tests() -> None:
    from orchestrator.state_store import delete_app_state

    delete_app_state(KEY)
