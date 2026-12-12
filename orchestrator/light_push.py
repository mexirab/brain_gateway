"""Light Phone bridge: paired devices, owner approval, push wake-ups.

**Pairing.** A phone registers with ``POST /light/v1/device``. A new device id
(or one still pending from an earlier try) is approved only while the owner
has a pairing window open (``POST /api/light/pairing``, tailnet-only
API_TOKEN route that ``scripts/light_pair.py`` calls before it shows the QR),
and the window closes after the first approval. Registrations are serialised
(``_register_lock``) so two phones can't both take one window. Outside a window the device row is stored as
pending, the owner gets an inbox card (``light_pairing``) and every other
route answers 409 until it's approved (``scripts/light_pair.py --approve``).
So a leaked LIGHT_TOKEN alone opens nothing.

**Wake-ups.** A Light Phone III tool can't hold a connection open, so the
orchestrator wakes it through UnifiedPush (LightOS is the distributor) and the
tool then fetches ``GET /light/v1/sync``. The push carries nothing: Light's
push gateway drops payloads (they arrive as ``{}``) and has refused POSTs that
carry a Content-Type (light-sdk issue #243). So a wake is an empty POST with
no Content-Type, and all content travels over the authenticated /light/v1 API
— nothing about a reminder or a reply passes through Light's servers. Wakes
fire for every new inbox card (``inbox.notify``), for a chat reply that
missed its request (``light_chat`` / ``light_voice``, that phone only) and for
new messages that raise the unread count (``jobs_messages``, Jess apps only:
``is_jess_app``; for those, only the wake's time reaches Light: when messages
arrive, never what, from whom or how many). ``bgw_light_push_total`` counts
each by ``reason`` (``WAKE_REASONS``; anything else is ``other``). The
debounce below is per phone, shared by every reason.

Safety:
- The endpoint is a client-supplied URL the server POSTs to, so it goes
  through ``webpush_manager.endpoint_error`` with the hosts in
  ``LIGHT_PUSH_ALLOWED_HOSTS`` (https, port 443, no userinfo, both URL parsers
  agree on the host) and redirects are refused — no SSRF. Not allowed = the
  phone is registered without push (it polls), never refused.
- Debounced per device (``LIGHT_PUSH_MIN_INTERVAL_SECONDS``): a burst of cards
  is one wake plus at most one trailing wake, re-checked against the current
  endpoint before it's sent (the phone may have re-registered meanwhile).
- Never raises into delivery paths. Logs carry the matched allow-list entry,
  results and counts — never an endpoint URL (it is a capability).
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from orchestrator.config import settings
from orchestrator.metrics import (
    LIGHT_DEVICES,
    LIGHT_DEVICES_APPROVED,
    LIGHT_LAST_SEEN,
    LIGHT_PUSH_REASONS,
    LIGHT_PUSH_TOTAL,
)
from orchestrator.state_store import get_db

logger = logging.getLogger(__name__)

# Each Light tool pairs as its own device (Jess, Shopping, Workout, Pantry, Budget, Comms = 6),
# leaving room to re-pair one before removing the old row.
MAX_DEVICES = 8
MAX_PENDING = 2  # unapproved rows; the owner clears them with --remove / --approve
NEW_DEVICES_PER_HOUR = 3  # new device ids admitted (approved or pending) per hour
# A phone counts as reachable for reminder delivery if it synced this recently,
# has a working push endpoint and its last wake didn't fail. The tool syncs at
# least every 15 min (LightWork), so 2 h = several missed syncs.
REACHABLE_HOURS = 2
_SEND_TIMEOUT_SECONDS = 10
_NAME_RE = re.compile(r"^[\w .'-]{0,40}\Z")
_VERSION_RE = re.compile(r"^[0-9A-Za-z.+_-]{0,20}\Z")
# Which Light app a pairing is. Recorded on the device's first registration and
# never changed afterwards, so a leaked pairing of one app can't re-register as
# another; routes that only one app may call (budget, comms) check it with approved_tool().
# '' = an app from before the field (Jess ≤ 1.4, Shopping ≤ 1.1).
# comms = the Comms app (routes_light_messages.py: reads and sends messages as the owner).
TOOLS = frozenset({"jess", "shopping", "pantry", "workout", "budget", "comms"})
# Tools a pairing window never approves: such a device always waits for an explicit
# approve (light_pair.py --approve), whether it registers inside a window or not. Anyone
# with LIGHT_TOKEN (every pairing's QR holds it) could otherwise register one the moment
# the owner opens a window to pair something else, or park one for it.
LOCKED_TOOLS = frozenset({"budget", "comms"})
# A tool_mismatch WARNING at most once per device per this many seconds (a leaked
# pairing can re-register at the per-phone rate limit).
_MISMATCH_LOG_EVERY_S = 600
_mismatch_logged: Dict[str, float] = {}

# Why a wake was sent: bgw_light_push_total's reason label (pre-created in metrics.py).
WAKE_REASONS = frozenset(LIGHT_PUSH_REASONS)
# A device name ending in " - <Tool>": a single-purpose tool's pairing (Shopping, Pantry, …).
# Only tells apart pairings made before the tool field (tool ''): the Jess app's name has none.
_TOOL_NAME_RE = re.compile(r" - \w+\Z")

_last_sent: Dict[str, float] = {}
_trailing: set[str] = set()
_bg_tasks: set[asyncio.Task] = set()
_pairing_until: float = 0.0
# When a window was used, its original end: a second new device before then
# means someone raced the owner's phone (or the other way round).
_window_used_until: float = 0.0
_new_device_times: deque = deque()
_register_lock = threading.Lock()
_gauge_lock = threading.Lock()


def _now() -> str:
    return datetime.now().isoformat()


def allowed_hosts() -> Tuple[str, ...]:
    return tuple(h.strip().lower() for h in settings.light_push_allowed_hosts.split(",") if h.strip())


def push_endpoint_error(endpoint: Any) -> Optional[str]:
    """None when ``endpoint`` may be POSTed to, else an error code."""
    hosts = allowed_hosts()
    if not hosts:
        return "push_not_configured"
    from orchestrator.webpush_manager import endpoint_error

    return endpoint_error(endpoint, hosts)


def _push_label(endpoint: Optional[str]) -> str:
    """The allow-list entry an endpoint matched — safe to log, unlike the
    hostname (a per-device subdomain can be part of the capability)."""
    if not endpoint:
        return "none"
    host = (urlsplit(endpoint).hostname or "").lower()
    for entry in allowed_hosts():
        if (entry.startswith(".") and host.endswith(entry)) or host == entry:
            return entry
    return "unlisted"


# ---------------------------------------------------------------------------
# Pairing window
# ---------------------------------------------------------------------------


def open_pairing(seconds: Optional[int] = None) -> int:
    """Admit the next new device for ``seconds`` (default the setting). Returns
    the window length."""
    global _pairing_until
    seconds = int(seconds or settings.light_pairing_window_seconds)
    seconds = min(max(seconds, 60), 3600)
    _pairing_until = time.monotonic() + seconds
    logger.info("[LIGHT] Pairing window open for %ds", seconds)
    return seconds


def pairing_open() -> bool:
    return time.monotonic() < _pairing_until


def _take_pairing_slot() -> bool:
    """True once per window: the first new device inside it is approved.
    Call with ``_register_lock`` held."""
    global _pairing_until, _window_used_until
    if not pairing_open():
        return False
    _window_used_until = _pairing_until
    _pairing_until = 0.0
    return True


def _new_device_budget_ok(now: float) -> bool:
    """At most NEW_DEVICES_PER_HOUR new ids an hour (call with the lock held)."""
    while _new_device_times and _new_device_times[0] < now - 3600:
        _new_device_times.popleft()
    if len(_new_device_times) >= NEW_DEVICES_PER_HOUR:
        return False
    _new_device_times.append(now)
    return True


# ---------------------------------------------------------------------------
# Device registry (sync SQLite; callers use asyncio.to_thread)
# ---------------------------------------------------------------------------


def register_device(
    device_id: str, name: Any, app_version: Any, push_endpoint: Any, tool: Any = None
) -> Dict[str, Any]:
    """Create or update a paired phone.

    Returns ``{"device": row|None, "error": code|None, "push_error": code|None,
    "new_pending": bool, "suspicious": bool}``. A bad endpoint (or push not
    configured) still registers the phone, without push, and reports why in
    ``push_error``. ``suspicious``: a second new device arrived inside a
    window that another device had just used — one of them isn't the owner's.
    Limits (errors): ``too_many_devices`` (MAX_DEVICES rows),
    ``too_many_pending`` (MAX_PENDING unapproved rows),
    ``pairing_rate_limited`` (NEW_DEVICES_PER_HOUR new ids).

    ``tool`` (one of TOOLS, or None / "" from an older app) is stored only
    when the row is created. A known device that declares a different tool
    than the one stored is refused (``tool_mismatch``); one stored as ""
    stays "" whatever it declares later (re-pair to give it a tool), so an
    old pairing can't take on a tool-locked role.
    """
    name = name if isinstance(name, str) else ""
    app_version = app_version if isinstance(app_version, str) else ""
    if not _NAME_RE.fullmatch(name):
        return _refused("bad_name")
    if not _VERSION_RE.fullmatch(app_version):
        return _refused("bad_app_version")
    if tool in (None, ""):
        tool = ""
    elif not isinstance(tool, str) or tool not in TOOLS:
        return _refused("bad_tool")
    push_error = None
    if push_endpoint in (None, ""):
        endpoint, state = None, "none"
    else:
        push_error = push_endpoint_error(push_endpoint)
        endpoint, state = (None, "none") if push_error else (push_endpoint, "ok")
    now = _now()
    mono = time.monotonic()
    new_pending = suspicious = False
    # One registration at a time: the pairing slot and the device caps are
    # check-then-write, and registrations run in worker threads.
    with _register_lock, get_db() as conn:
        row = conn.execute("SELECT approved, tool FROM light_devices WHERE id = ?", (device_id,)).fetchone()
        if row is not None and row["tool"] and tool and tool != row["tool"]:
            if mono - _mismatch_logged.get(device_id, -_MISMATCH_LOG_EVERY_S) >= _MISMATCH_LOG_EVERY_S:
                _mismatch_logged[device_id] = mono
                # log-safe: random device id prefix and two names from the TOOLS allow-list
                logger.warning(
                    "[LIGHT] Device %s refused: registered as %s, declared %s", device_id[:8], row["tool"], tool
                )
            return _refused("tool_mismatch")
        if row is None:
            count = conn.execute("SELECT COUNT(*) FROM light_devices").fetchone()[0]
            if count >= MAX_DEVICES:
                return _refused("too_many_devices")
            if not pairing_open():
                pending = conn.execute("SELECT COUNT(*) FROM light_devices WHERE approved = 0").fetchone()[0]
                if pending >= MAX_PENDING:
                    return _refused("too_many_pending")
            if not _new_device_budget_ok(mono):
                return _refused("pairing_rate_limited")
        # A new id, or one still pending from an earlier try, is approved
        # by an open window (and closes it); a LOCKED_TOOLS app never is.
        if row is None:
            can_take = tool not in LOCKED_TOOLS
        else:
            can_take = not row["approved"] and row["tool"] not in LOCKED_TOOLS
        # A new locked app: the owner's own scan of the code this window's QR carries.
        new_locked = row is None and tool in LOCKED_TOOLS
        took_slot = can_take and _take_pairing_slot()
        approved = 1 if took_slot or (row is not None and row["approved"]) else 0
        new_pending = row is None and not approved
        suspicious = new_pending and mono < _window_used_until
        if new_locked:
            # A new locked app doesn't take the window, but ends it: the owner opened it for this
            # app, and left open it would quietly approve whoever registered next (anyone with the
            # token). A second new device right after gets the "two phones" card. A locked device
            # already waiting doesn't end it (one parked by a token holder could otherwise close
            # every window the owner opens); any new device could already take a window anyway.
            _take_pairing_slot()
        try:
            if row is None:
                # The only place a row (and its tool) is created.
                conn.execute(
                    "INSERT INTO light_devices (id, name, app_version, approved, push_endpoint, push_state,"
                    " created_at, last_seen_at, tool) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (device_id, name, app_version, approved, endpoint, state, now, now, tool),
                )
            else:
                # An existing row is updated in place, never re-created: if it was removed
                # meanwhile, nothing changes (and it can't come back approved with a new tool).
                # A new endpoint starts with no push history: the old one's 'gone' / 'timeout'
                # doesn't count against it. SET reads the row's old values.
                changed = conn.execute(
                    "UPDATE light_devices SET name = ?, app_version = ?, approved = ?,"
                    " last_push_result = CASE WHEN push_endpoint IS ? THEN last_push_result END,"
                    " last_push_at = CASE WHEN push_endpoint IS ? THEN last_push_at END,"
                    " push_endpoint = ?, push_state = ?, last_seen_at = ? WHERE id = ?",
                    (name, app_version, approved, endpoint, endpoint, endpoint, state, now, device_id),
                ).rowcount
                if not changed:
                    if took_slot:
                        open_pairing()
                    return _refused("not_registered")
        except Exception:
            if took_slot:
                open_pairing()  # the window wasn't used: give it back
            raise
    _refresh_gauges()
    device = get_device(device_id)
    if device is None:  # removed between the write and the read
        return _refused("not_registered")
    # log-safe: random device id prefix and the allow-list entry, not user content
    logger.info(
        "[LIGHT] Device %s registered (push %s, %s)",
        device_id[:8],
        _push_label(endpoint) if endpoint else (push_error or "none"),
        "approved" if device and device["approved"] else "pending approval",
    )
    return {
        "device": device,
        "error": None,
        "push_error": push_error,
        "new_pending": new_pending,
        "suspicious": suspicious,
    }


def _refused(code: str) -> Dict[str, Any]:
    return {"device": None, "error": code, "push_error": None, "new_pending": False, "suspicious": False}


def get_device(device_id: str) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM light_devices WHERE id = ?", (device_id,)).fetchone()
    return dict(row) if row else None


def approved_tool(device_id: str) -> str:
    """The app an approved pairing was registered as, in one read ("" = not approved, unknown,
    an older app or no such device). For routes only one app may call: checking approval and the
    tool in two reads would let a pairing removed and re-registered in between slip through."""
    with get_db() as conn:
        row = conn.execute("SELECT tool FROM light_devices WHERE id = ? AND approved = 1", (device_id,)).fetchone()
    return (row["tool"] or "") if row else ""


def is_jess_app(device: Dict[str, Any]) -> bool:
    """The Jess app itself, not a single-purpose tool: registered as ``jess``, or
    (paired before the tool field, Jess ≤ 1.4) a name without a `` - <Tool>`` suffix."""
    tool = device.get("tool") or ""
    if tool:
        return tool == "jess"
    return not _TOOL_NAME_RE.search(str(device.get("name") or ""))


def device_tool(device_id: str) -> str:
    """The app this pairing was registered as ("" = unknown / older app / no such device)."""
    with get_db() as conn:
        row = conn.execute("SELECT tool FROM light_devices WHERE id = ?", (device_id,)).fetchone()
    return (row["tool"] or "") if row else ""


def touch(device_id: str) -> Optional[str]:
    """Stamp last_seen_at. Returns None (not paired), "pending" or "approved".

    An approved phone's call re-reads the gauges from the table (one small
    query) rather than setting last-seen to now: a phone removed while its
    call was in flight can't leave a fresh last-seen behind, and a failed
    refresh is retried on the next call."""
    with get_db() as conn:
        row = conn.execute("SELECT approved FROM light_devices WHERE id = ?", (device_id,)).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE light_devices SET last_seen_at = ? WHERE id = ?", (_now(), device_id))
    if row["approved"]:
        _refresh_gauges()
        return "approved"
    return "pending"


# approve / clear-push / delete take _register_lock too: a registration reads a row and
# then updates it, and a removal in between must not be undone by it.


def approve_device(device_id: str) -> bool:
    with _register_lock, get_db() as conn:
        changed = conn.execute("UPDATE light_devices SET approved = 1 WHERE id = ?", (device_id,)).rowcount > 0
    _refresh_gauges()
    return changed


def clear_push(device_id: str) -> bool:
    with _register_lock, get_db() as conn:
        changed = (
            conn.execute(
                "UPDATE light_devices SET push_endpoint = NULL, push_state = 'none' WHERE id = ?", (device_id,)
            ).rowcount
            > 0
        )
    _refresh_gauges()
    return changed


def delete_device(device_id: str) -> bool:
    with _register_lock, get_db() as conn:
        deleted = conn.execute("DELETE FROM light_devices WHERE id = ?", (device_id,)).rowcount > 0
    _refresh_gauges()
    return deleted


def list_devices() -> List[Dict[str, Any]]:
    """Every phone (the endpoint as its allow-list entry — the URL is a capability)."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM light_devices ORDER BY created_at").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        endpoint = d.pop("push_endpoint")
        d["approved"] = bool(d["approved"])
        d["push_host"] = _push_label(endpoint) if endpoint else None
        out.append(d)
    return out


def _push_devices(device_id: Optional[str] = None, jess_only: bool = False) -> List[Dict[str, Any]]:
    sql = (
        "SELECT id, push_endpoint, name, tool FROM light_devices"
        " WHERE approved = 1 AND push_state = 'ok' AND push_endpoint IS NOT NULL"
    )
    params: tuple = ()
    if device_id:
        sql += " AND id = ?"
        params = (device_id,)
    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
    devices = [dict(r) for r in rows]
    return [d for d in devices if is_jess_app(d)] if jess_only else devices


def has_reachable_device() -> bool:
    """An approved phone with a working push endpoint that synced recently
    and whose last wake didn't fail.

    Reminder delivery counts the phone channel as delivered on this, like
    Web Push's ``has_subscribers`` — never for a silent or failing phone.
    """
    if not settings.light_enabled or not allowed_hosts():
        return False
    since = (datetime.now() - timedelta(hours=REACHABLE_HOURS)).isoformat()
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM light_devices WHERE approved = 1 AND push_state = 'ok' AND last_seen_at >= ?"
            " AND (last_push_result IS NULL OR last_push_result = 'ok') LIMIT 1",
            (since,),
        ).fetchone()
    return row is not None


def _refresh_gauges() -> None:
    """Set the device gauges from the table: push-capable phones, approved
    phones (push or not), and the newest approved last-seen.

    LightPhoneSilent reads the last two. Called at startup, on every approved
    phone's call (``touch``) and after every write that can change them
    (register, approve, clear push, remove, a 'gone' wake), so a restart, an
    approval or a removal moves the alert's inputs at once: an approved
    phone's earlier calls (while pending, or its registration) count as seen,
    and removing the newest phone falls back to the next one. 0 last-seen =
    no approved phone.

    The table is the only source: one query (one snapshot) under
    ``_gauge_lock``, and every caller has committed first, so the last
    refresh leaves the newest state; all three are set together or not at
    all. A failure keeps the old values until the next call, registration,
    approval, removal or restart (a removal of the last phone that fails to
    refresh is only healed by the next restart or pairing).
    """
    try:
        with _gauge_lock:
            with get_db() as conn:
                approved, push, last_seen = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(push_state = 'ok' AND push_endpoint IS NOT NULL), 0),"
                    " MAX(last_seen_at) FROM light_devices WHERE approved = 1"
                ).fetchone()
            seen = datetime.fromisoformat(last_seen).timestamp() if last_seen else 0
            LIGHT_DEVICES.set(push)
            LIGHT_DEVICES_APPROVED.set(approved)
            LIGHT_LAST_SEEN.set(seen)
    except Exception as e:  # noqa: BLE001 — a gauge must never break a write
        logger.warning("[LIGHT] Device gauge refresh failed: %s", type(e).__name__)


def init() -> None:
    """Startup: seed the device and last-seen gauges from the table (so the
    age-based LightPhoneSilent doesn't read "never seen" after every restart)."""
    _refresh_gauges()


def _set_push_result(device_id: str, endpoint: str, result: str) -> None:
    """Record a wake result — only against the endpoint it was sent to, so a
    410 from an old endpoint can't drop the one the phone just registered."""
    with get_db() as conn:
        if result == "gone":
            conn.execute(
                "UPDATE light_devices SET push_state = 'gone', last_push_at = ?, last_push_result = ?"
                " WHERE id = ? AND push_endpoint = ?",
                (_now(), result, device_id, endpoint),
            )
        else:
            conn.execute(
                "UPDATE light_devices SET last_push_at = ?, last_push_result = ? WHERE id = ? AND push_endpoint = ?",
                (_now(), result, device_id, endpoint),
            )
    if result == "gone":
        _refresh_gauges()


# ---------------------------------------------------------------------------
# Wake-ups
# ---------------------------------------------------------------------------


async def _post_wake(endpoint: str) -> str:
    """One empty POST. Returns the result label; never raises."""
    if push_endpoint_error(endpoint):
        # The allow-list changed since the phone registered.
        return "error"
    headers = {"TTL": str(settings.light_push_ttl_seconds), "Urgency": "high"}
    try:
        async with httpx.AsyncClient(timeout=_SEND_TIMEOUT_SECONDS, follow_redirects=False) as client:
            # content=b"" sends Content-Length: 0 and no Content-Type (#243).
            r = await client.post(endpoint, content=b"", headers=headers)
    except httpx.TimeoutException:
        return "timeout"
    except Exception as e:  # noqa: BLE001
        # Class only: the endpoint URL (a capability) can appear in the message.
        logger.debug("[LIGHT] Push request failed: %s", type(e).__name__)
        return "error"
    if 200 <= r.status_code < 300:
        return "ok"
    if r.status_code in (404, 410):
        return "gone"
    if 300 <= r.status_code < 400:
        return "redirect"
    return "http_4xx" if r.status_code < 500 else "http_5xx"


def _reason_label(reason: str) -> str:
    return reason if reason in WAKE_REASONS else "other"


async def _wake_device(device: Dict[str, Any], reason: str) -> None:
    device_id, endpoint = device["id"], device["push_endpoint"]
    interval = settings.light_push_min_interval_seconds
    wait = _last_sent.get(device_id, -1e9) + interval - time.monotonic()
    if wait > 0:
        if device_id in _trailing:
            LIGHT_PUSH_TOTAL.labels(reason=reason, result="debounced").inc()
            return
        # One trailing wake per window, so the last card of a burst isn't lost.
        _trailing.add(device_id)
        try:
            await asyncio.sleep(wait)
            # The phone may have re-registered (new endpoint) or gone meanwhile:
            # wake whatever endpoint it has now, never the one captured earlier.
            current = await asyncio.to_thread(get_device, device_id)
            if not current or not current["approved"] or current["push_state"] != "ok":
                LIGHT_PUSH_TOTAL.labels(reason=reason, result="stale").inc()
                return
            endpoint = current["push_endpoint"]
            _last_sent[device_id] = time.monotonic()
        finally:
            _trailing.discard(device_id)
    _last_sent[device_id] = time.monotonic()
    result = await _post_wake(endpoint)
    LIGHT_PUSH_TOTAL.labels(reason=reason, result=result).inc()
    try:
        await asyncio.to_thread(_set_push_result, device_id, endpoint, result)
    except Exception as e:  # noqa: BLE001
        logger.warning("[LIGHT] Push bookkeeping failed: %s", type(e).__name__)
    if result != "ok":
        # log-safe: random device id prefix and the allow-list entry, not user content
        logger.warning("[LIGHT] Wake for %s (%s): %s (%s)", device_id[:8], reason, result, _push_label(endpoint))


async def wake_all(reason: str, device_id: Optional[str] = None, jess_only: bool = False) -> int:
    """Wake every approved phone with a push endpoint (or just ``device_id``;
    ``jess_only``: only Jess apps, ``is_jess_app``). Returns how many were tried."""
    if not settings.light_enabled:
        return 0
    label = _reason_label(reason)
    try:
        devices = await asyncio.to_thread(_push_devices, device_id, jess_only)
    except Exception as e:  # noqa: BLE001
        logger.warning("[LIGHT] Device lookup failed: %s", type(e).__name__)
        return 0
    if not devices:
        LIGHT_PUSH_TOTAL.labels(reason=label, result="no_devices").inc()
        return 0
    logger.debug("[LIGHT] Waking %d device(s) for %s", len(devices), label)
    results = await asyncio.gather(*(_wake_device(d, label) for d in devices), return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            LIGHT_PUSH_TOTAL.labels(reason=label, result="error").inc()
            logger.warning("[LIGHT] Wake task failed (%s): %s", label, type(r).__name__)
    return len(devices)


def fire_wake(reason: str, device_id: Optional[str] = None, jess_only: bool = False) -> None:
    """Fire-and-forget ``wake_all`` (call on the event loop). Never raises."""
    if not settings.light_enabled:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("[LIGHT] No running loop for a %s wake", _reason_label(reason))
        return
    task = asyncio.create_task(wake_all(reason, device_id, jess_only))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def reset_for_tests() -> None:
    global _pairing_until, _window_used_until
    _last_sent.clear()
    _trailing.clear()
    _new_device_times.clear()
    _mismatch_logged.clear()
    _pairing_until = 0.0
    _window_used_until = 0.0
