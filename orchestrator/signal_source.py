"""Signal for the Light Phone's Comms app, through signal-cli-rest-api.

``signal-api`` (compose service, profile ``signal``) runs signal-cli linked to
the owner's iPhone as a secondary device, in json-rpc mode with
``JSON_RPC_RECEIVE_MODE=manual``. The API has no authentication: it sits on
``signal-net`` with the orchestrator alone and publishes no port
(``SIGNAL_API_URL``, checked by ``config._validate_signal_config``).

- **Receive** (``listen_forever``, a forever task like the Telegram bot): one
  websocket to ``/v1/receive/<number>``. In manual mode signal-cli fetches from
  Signal only while it is attached; otherwise messages wait on Signal's server
  and arrive when it reconnects (a deploy loses nothing). The default mode
  (on-start) would drop what arrives while nobody listens. Frames are read
  promptly (the API drops frames past a 64-frame buffer for a slow reader) and
  stored in batches (``BATCH_SECONDS``) through ``messages_store.ingest``; the
  counts wait for ``poll``.
- **poll** (``jobs_messages``, every ``MESSAGES_POLL_SECONDS``): raises
  ``SignalError`` while the websocket is down (``bgw_messages_source_up`` 0,
  alert ``MessagesSourceDown``), every ``CHECK_SECONDS`` checks the account is
  still linked and refreshes names, and hands over what the listener stored
  (``unread`` drives the phone's wake in ``jobs_messages``).
- **First run** (no cursor): what queued on Signal's server before the first
  connection (between linking and switching Signal on) is stored read and
  counted ``backfill``: no unread, no wake. Later connections use iMessage's
  rule (``_history_before``): a backlog after an outage stays news.
- **Envelopes** (signal-cli's JSON, ``{account, envelope}``): a ``dataMessage``
  from someone else, a ``syncMessage.sentMessage`` (the owner, from the
  iPhone), ``readMessages`` (read on the iPhone: the thread is read here too),
  ``remoteDelete`` (deleted for everyone: the copy here goes), ``editMessage``
  (the stored text is replaced) and timer changes. Threads are ``dm:<ACI
  uuid>`` or ``group:<group id>`` (Signal often hides numbers); a message's id
  is ``<author uuid>:<sent timestamp ms>`` (``me:<ts>`` for the owner's), unique
  per Signal. Skipped: reactions (``tapback``), group updates and timer changes
  (``event``), empty and undecryptable ones; receipts, typing, calls and stories
  are ignored. Attachments are never downloaded (``[attachment]``).
- **Disappearing messages**: each item carries its timer; the store starts it
  as Signal does (``messages_store._start_timers``) and deletes on time.
- **Names**: the name the owner gave the contact (Signal nickname, else the
  address-book name synced from the iPhone), else the number, else ``~`` and the
  person's self-chosen profile name, so a stranger calling themselves "Mum" shows
  as "~Mum". Groups: the group's name (Comms marks groups). Contacts and groups
  come from the API, cached ``CHECK_SECONDS``; threads are renamed when a contact
  appears.
- **Send**: ``POST /v2/send`` to the thread's uuid or ``group.<base64(group
  id)>``. Answers ``me:<timestamp>``. signal-cli applies the chat's timer itself.

No model sees messages, and no LLM tool can send one: only a reply from an
approved phone does (``routes_light_messages``).

Logs: counts, codes, id prefixes. Never the number (it is in every URL here:
``websockets`` and httpx are quiet, ``redaction`` scrubs ``SIGNAL_NUMBER``),
uuids, group ids, names or text. Exceptions are logged as their class
(``exc_brief``): a message could echo a URL.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import json
import logging
import re
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

import httpx

from orchestrator import messages_store
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import (
    MESSAGES_CONTACT_LOOKUPS_TOTAL,
    MESSAGES_LAST_FRAME,
    MESSAGES_RECONNECTS_TOTAL,
    MESSAGES_SKIPPED_TOTAL,
)

logger = logging.getLogger(__name__)

SOURCE = "signal"
ATTACHMENT = "[attachment]"
NOTE_TO_SELF = "Note to Self"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
SEND_TIMEOUT = httpx.Timeout(30.0, connect=5.0)  # a send to a big group fans out
# A message JSON-escapes to up to 6x its size: 4 MiB keeps one long message from closing the
# socket (and losing what signal-api had in flight). 64 frames buffered at most (64 x 4 MiB).
MAX_FRAME_BYTES = 4 << 20
MAX_QUEUE = 64
BATCH_SECONDS = 0.5  # frames arriving this close together are stored in one transaction
BATCH_MAX = 100
BACKOFF_SECONDS = (2, 5, 10, 30, 60)
CHECK_SECONDS = 600  # account check + names refresh
INCONCLUSIVE_LIMIT = 3  # account checks in a row that prove nothing (a minute apart) → check_failed
STREAM_ERROR_LIMIT = 3  # the API's error frames in a row, no envelope between → stream_error
FLAPPING_DROPS = 3  # connections that were up and dropped within FLAPPING_WINDOW → flapping
FLAPPING_WINDOW = 600  # ... and it stays flapping until this long passes without a drop
STREAM_ERROR_WINDOW = 600  # error frames older than this no longer count
CHECK_TIMEOUT = httpx.Timeout(5.0, connect=3.0)  # the 10-minute check: never eats the run's budget
LOCAL_FAILURES = frozenset(
    {"unreachable", "timeout", "transport_error"}
)  # signal-api itself: the websocket's to report
DEVICES_OK_KEY = "signal-devices-ok"  # msg_cursors row: /v1/devices has worked here (kept across restarts)
STABLE_SECONDS = 60  # a connection that lasted this long starts the backoff over
ERROR_LOG_SECONDS = 600  # a listener bug is logged at most this often per reason
STOP_DRAIN_SECONDS = 3  # at shutdown: frames already received are stored first
NAMES_RETRY_SECONDS = 60  # an unknown sender refreshes names at most this often
BACKFILL_HOURS = 48  # later connections: older than this (and the last progress) is history
# Failures after which a send certainly did not go out; any other (a timeout, a
# 5xx, a dropped connection) may have.
DEFINITE_SEND_FAILURES = frozenset(
    {"unreachable", "throttled", "http_3xx", "http_4xx", "send_failed", "untrusted_identity", "not_linked"}
)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9+/=_-]{8,128}\Z")


class SignalError(Exception):
    """A Signal call failed. ``code`` is safe to log and to show."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# The listener's state, read by poll() and status().
_conn: Dict[str, Any] = {"up": False, "reason": "connecting"}
# Health beyond "the websocket is open": consecutive inconclusive device checks, consecutive
# error frames, drops since the last poll, polls in a row with a drop, the last frame (monotonic).
_health: Dict[str, Any] = {
    "inconclusive": 0,
    "stream_errors": 0,
    "stream_error_at": None,  # monotonic of the last error frame
    "drops": deque(maxlen=FLAPPING_DROPS),  # monotonic times connections that were up dropped
    "last_frame": None,
    "devices_ok": None,  # None: not read from the store yet
}
_own_aci: Optional[str] = None  # the linked account's own uuid (from /v1/accounts)
_error_logged: Dict[str, float] = {}  # reason → monotonic of its last ERROR line
_ws: Any = None  # the open websocket, for a graceful stop
_stopping = False
_idle = asyncio.Event()  # set while the listener waits between connections
_pending: Dict[str, int] = {}
_last_check = float("-inf")  # monotonic
_check_error: Optional[str] = None
# Names: uuid → (the owner's name for them or None, number or None, profile name or None)
_contacts: Dict[str, Tuple[Optional[str], Optional[str], Optional[str]]] = {}
_groups: Dict[str, str] = {}  # group id → name
_names_loaded_at = float("-inf")  # monotonic; -inf: never loaded
_names_failing = False
_task: Optional[asyncio.Task] = None


def configured() -> bool:
    return bool(
        settings.messages_enabled and settings.signal_enabled and settings.signal_api_url and settings.signal_number
    )


def new_client() -> httpx.AsyncClient:
    # trust_env=False: an HTTP(S)_PROXY in the container must never see messages or the number.
    return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, trust_env=False)


def _number_path() -> str:
    return quote(settings.signal_number, safe="")


def _url(path: str) -> str:
    return f"{settings.signal_api_url.rstrip('/')}/{path}"


def _ws_url() -> str:
    parts = urlsplit(settings.signal_api_url)
    return f"ws://{parts.netloc}/v1/receive/{_number_path()}"


async def _call(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: Optional[httpx.Timeout] = None,
    refused: str = "http_4xx",
) -> Any:
    """One API call. ``refused``: the code of a plain 400 (``send_failed`` for a send)."""
    try:
        resp = await client.request(method, _url(path), json=body, timeout=timeout or TIMEOUT)
    except httpx.TimeoutException as e:
        raise SignalError("timeout") from e
    except httpx.ConnectError as e:
        raise SignalError("unreachable") from e
    except httpx.HTTPError as e:
        raise SignalError("transport_error") from e
    if resp.status_code in (401, 403):
        raise SignalError("not_linked")
    if resp.status_code == 429:
        raise SignalError("throttled")  # Signal's rate limit / captcha challenge
    if resp.status_code == 400:
        raise SignalError(_error_code(resp, refused))
    if resp.status_code >= 300:
        raise SignalError(f"http_{resp.status_code // 100}xx")
    if resp.status_code == 204 or not resp.content:
        return None
    try:
        return resp.json()
    except ValueError as e:
        raise SignalError("bad_response") from e


def _error_code(resp: httpx.Response, default: str) -> str:
    """A 400's ``{"error": ...}`` as a code. The text itself is never kept (it
    can name a recipient)."""
    try:
        text = str((resp.json() or {}).get("error") or "").lower()
    except (ValueError, AttributeError):
        text = ""
    if "untrusted" in text:
        return "untrusted_identity"
    if "authoriz" in text:  # Signal refused this device: unlinked from the iPhone
        return "not_linked"
    return default


# ---------------------------------------------------------------------------
# Envelopes → store operations
# ---------------------------------------------------------------------------


class _Batch:
    """What a batch of frames asks of the store."""

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []
        self.reads: List[str] = []
        self.deletes: List[str] = []
        self.edits: List[Tuple[str, str]] = []
        self.timers: List[Tuple[str, int]] = []
        self.names_stale = False


def _skip(reason: str) -> None:
    MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason=reason).inc()


def _ms(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _expire(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _group_id(dm: Dict[str, Any]) -> Optional[str]:
    info = dm.get("groupInfo")
    gid = info.get("groupId") if isinstance(info, dict) else None
    return gid if isinstance(gid, str) and _GROUP_ID_RE.fullmatch(gid) else None


def _uuid(value: Any) -> Optional[str]:
    return value.lower() if isinstance(value, str) and _UUID_RE.fullmatch(value.lower()) else None


def _text(dm: Dict[str, Any]) -> Optional[str]:
    raw = dm.get("message")
    words = raw.strip() if isinstance(raw, str) else ""
    extra = bool(dm.get("attachments") or dm.get("sticker") or dm.get("contacts") or dm.get("viewOnce"))
    if not words:
        return ATTACHMENT if extra else None
    return f"{words} {ATTACHMENT}" if extra else words


def _data(
    batch: _Batch, dm: Dict[str, Any], *, author: str, peer: Optional[str], from_me: bool, env: Dict[str, Any]
) -> None:
    """One data message (someone else's, or the owner's from the iPhone) into the batch.
    ``author``: the message id's author part (a uuid, or "me"). ``peer``: the
    one-to-one thread's uuid (unused for a group)."""
    if dm.get("reaction"):
        _skip("tapback")
        return
    delete = dm.get("remoteDelete")
    if isinstance(delete, dict):
        # targetTimestamp since signal-cli 0.14.10; "timestamp" before (still sent, deprecated).
        if target := _ms(delete.get("targetTimestamp")) or _ms(delete.get("timestamp")):
            batch.deletes.append(f"{author}:{target}")
        return
    if dm.get("adminDelete"):
        # A group admin deleting someone else's message: Jupiter can't check the sender is an
        # admin, so it keeps the message (the iPhone applies it).
        _skip("event")
        return
    gid = _group_id(dm)
    if gid is None and peer is None:
        _skip("malformed")
        return
    ref = f"group:{gid}" if gid else f"dm:{peer}"
    if dm.get("isExpirationUpdate"):
        # A group's timer is group state; a member's message can claim any value, so a group's
        # timer comes from the owner's own messages only (a Light reply copies it).
        if not gid or from_me:
            batch.timers.append((ref, _expire(dm.get("expiresInSeconds"))))
        _skip("event")
        return
    words = _text(dm)
    if words is None:
        info = dm.get("groupInfo")
        _skip("event" if isinstance(info, dict) and info.get("type") == "UPDATE" else "empty")
        return
    ts = _ms(dm.get("timestamp")) or _ms(env.get("timestamp"))
    if ts is None:
        _skip("malformed")
        return
    info = dm.get("groupInfo") if isinstance(dm.get("groupInfo"), dict) else {}
    group_name = info.get("groupName") if isinstance(info.get("groupName"), str) else None
    batch.items.append(
        {
            "thread_ref": ref,
            "thread_name": group_name if gid else None,  # one-to-one: named in _name_items
            "is_group": gid is not None,
            "msg_id": f"{author}:{ts}",
            "from_me": from_me,
            "sender": None if from_me or not gid else author,  # a uuid until _name_items
            "text": words,
            # The sender picks the timestamp: never later than now (a message dated a day ahead
            # would read the thread a day ahead). The id keeps theirs: reads, edits and deletes
            # name it.
            "at": min(ts / 1000.0, time.time()),
            "expire_seconds": _expire(dm.get("expiresInSeconds")),
            "thread_timer": not gid or from_me,
            "_peer": peer,
            "_profile": env.get("sourceName") if not from_me else None,
            "_number": env.get("sourceNumber") if not from_me else None,
        }
    )


def _edit(batch: _Batch, edit: Dict[str, Any], author: str) -> None:
    target = _ms(edit.get("targetSentTimestamp"))
    dm = edit.get("dataMessage")
    words = _text(dm) if isinstance(dm, dict) else None
    if target and words:
        batch.edits.append((f"{author}:{target}", words))


def parse_frame(batch: _Batch, raw: Any) -> None:
    """One websocket frame (``{account, envelope}``) into the batch. Never raises."""
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        _skip("malformed")
        return
    if not isinstance(frame, dict):
        _skip("malformed")
        return
    env = frame.get("envelope")
    if not isinstance(env, dict):
        if "error" in frame:
            _skip("stream_error")  # the API's own error frame (text never kept)
            _health["stream_errors"] += 1
            _health["stream_error_at"] = time.monotonic()
        else:
            _skip("malformed")
        return
    _health["stream_errors"] = 0
    if frame.get("account") not in (None, settings.signal_number):
        _skip("malformed")  # the API filters by account; anything else is not ours
        return
    if frame.get("exception"):
        _skip("undecryptable")
        return
    sender = _uuid(env.get("sourceUuid"))
    if isinstance(env.get("dataMessage"), dict):
        if sender is None:
            _skip("malformed")
            return
        _data(batch, env["dataMessage"], author=sender, peer=sender, from_me=False, env=env)
    elif isinstance(env.get("editMessage"), dict) and sender:
        _edit(batch, env["editMessage"], sender)
    elif isinstance(env.get("syncMessage"), dict):
        # Only the owner's own devices send sync messages (signal-cli parses them only from its
        # account): checked again here, or a stranger could write "your" messages and reads.
        if env.get("sourceNumber") != settings.signal_number and not (_own_aci and sender == _own_aci):
            _skip("malformed")
            return
        _sync(batch, env["syncMessage"], env)
    # receiptMessage, typingMessage, callMessage, storyMessage: nothing to store.


def _sync(batch: _Batch, sync: Dict[str, Any], env: Dict[str, Any]) -> None:
    """The owner's other devices (the iPhone): sent messages, reads, syncs."""
    sent = sync.get("sentMessage")
    if isinstance(sent, dict):
        if isinstance(sent.get("editMessage"), dict):
            _edit(batch, sent["editMessage"], "me")
        else:
            peer = _uuid(sent.get("destinationUuid"))
            _data(batch, sent, author="me", peer=peer, from_me=True, env=env)
            if peer and peer == _uuid(env.get("sourceUuid")) and batch.items and batch.items[-1]["_peer"] == peer:
                batch.items[-1]["_self"] = True  # Signal's "Note to Self"
    reads = sync.get("readMessages")
    if isinstance(reads, list):
        for read in reads:
            if isinstance(read, dict) and (who := _uuid(read.get("senderUuid"))) and (ts := _ms(read.get("timestamp"))):
                batch.reads.append(f"{who}:{ts}")
    if sync.get("type") in ("CONTACTS_SYNC", "GROUPS_SYNC"):
        batch.names_stale = True


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _contact_entry(contact: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    nick = contact.get("nickname") if isinstance(contact.get("nickname"), dict) else {}
    own = _str(nick.get("name")) or _str(contact.get("name")) or _str(contact.get("given_name"))
    profile = contact.get("profile") if isinstance(contact.get("profile"), dict) else {}
    profile_name = _str(contact.get("profile_name")) or _str(
        " ".join(p for p in (_str(profile.get("given_name")), _str(profile.get("lastname"))) if p)
    )
    return own, _str(contact.get("number")), profile_name


async def refresh_names(client: httpx.AsyncClient) -> bool:
    """Contacts (with every known recipient's profile) and groups from the API.
    Never raises: a failed lookup keeps the old names (and shows numbers)."""
    global _names_loaded_at, _names_failing
    _names_loaded_at = time.monotonic()
    try:
        contacts = await _call(
            client, "GET", f"v1/contacts/{_number_path()}?all_recipients=true", timeout=CHECK_TIMEOUT
        )
        groups = await _call(client, "GET", f"v1/groups/{_number_path()}", timeout=CHECK_TIMEOUT)
    except SignalError as e:
        MESSAGES_CONTACT_LOOKUPS_TOTAL.labels(source=SOURCE, result="error").inc()
        if not _names_failing:
            logger.warning("[MESSAGES] Signal contact lookup failed (%s); threads show numbers", e.code)
        _names_failing = True
        return False
    fresh: Dict[str, Tuple[Optional[str], Optional[str], Optional[str]]] = {}
    for contact in contacts if isinstance(contacts, list) else []:
        if isinstance(contact, dict) and (who := _uuid(contact.get("uuid"))):
            fresh[who] = _contact_entry(contact)
    fresh_groups = {}
    for group in groups if isinstance(groups, list) else []:
        if isinstance(group, dict) and isinstance(group.get("internal_id"), str) and (name := _str(group.get("name"))):
            fresh_groups[group["internal_id"]] = name
    _contacts.clear()
    _contacts.update(fresh)
    _groups.clear()
    _groups.update(fresh_groups)
    MESSAGES_CONTACT_LOOKUPS_TOTAL.labels(source=SOURCE, result="ok").inc()
    if _names_failing:
        logger.info("[MESSAGES] Signal contact lookups work again")
    _names_failing = False
    return True


def display_name(uuid: str, number: Any = None, profile: Any = None) -> Optional[str]:
    """The owner's name for this person, else their number, else ``~`` + their
    self-chosen profile name (anyone can call themselves anything there)."""
    own, known_number, known_profile = _contacts.get(uuid, (None, None, None))
    if own:
        return own
    number = known_number or _str(number)
    if number:
        return number
    profile = known_profile or _str(profile)
    return f"~{profile}" if profile else None


async def _name_items(items: List[Dict[str, Any]]) -> None:
    unknown = any(i["_peer"] and i["_peer"] not in _contacts for i in items) or any(
        i["sender"] and i["sender"] not in _contacts for i in items
    )
    if unknown and time.monotonic() - _names_loaded_at >= NAMES_RETRY_SECONDS:
        async with new_client() as client:  # only when a lookup runs (a client costs an SSL context)
            await refresh_names(client)
    for i in items:
        peer, profile, number = i.pop("_peer"), i.pop("_profile"), i.pop("_number")
        if i.pop("_self", False):
            i["thread_name"] = NOTE_TO_SELF
        elif i["is_group"]:
            gid = i["thread_ref"].split(":", 1)[1]
            i["thread_name"] = _groups.get(gid) or i["thread_name"]
            if i["sender"]:
                i["sender"] = display_name(i["sender"], number, profile)
        elif peer:
            i["thread_name"] = display_name(peer, number if not i["from_me"] else None, profile)


async def rename_threads() -> int:
    """Threads whose name changed since they were stored (a contact added or
    renamed on the iPhone, a group renamed). Only with names loaded."""
    if _names_loaded_at == float("-inf") or _names_failing:
        return 0
    named = 0
    for tid, ref, name, is_group in await asyncio.to_thread(messages_store.thread_names, SOURCE):
        kind, _, key = ref.partition(":")
        if kind == "group":
            wanted = _groups.get(key)
        elif kind == "dm" and key in _contacts and name != NOTE_TO_SELF:
            wanted = display_name(key)
        else:
            continue
        # One-to-one: never trade a better kind of name for a worse one (a contact's
        # name for a number, a number for a profile name).
        wanted = messages_store.clean_name(wanted) if wanted else None  # as stored: else renamed every sweep
        if (
            wanted
            and wanted != name
            and (is_group or messages_store.name_rank(wanted) >= messages_store.name_rank(name))
        ):
            await asyncio.to_thread(messages_store.set_thread_name, tid, wanted)
            named += 1
    return named


# ---------------------------------------------------------------------------
# Listener
# ---------------------------------------------------------------------------


def _history_before(last_progress: Optional[float]) -> float:
    cut = time.time() - BACKFILL_HOURS * 3600
    return min(cut, last_progress - 300) if last_progress else cut


def _add(counts: Dict[str, int]) -> None:
    for key, value in counts.items():
        _pending[key] = _pending.get(key, 0) + value


def parse_batch(frames: List[Any]) -> _Batch:
    """A batch of frames as store operations (counted once, never retried)."""
    batch = _Batch()
    for raw in frames:
        try:
            parse_frame(batch, raw)
        except Exception as e:  # noqa: BLE001 — one odd frame must not cost the batch
            _skip("malformed")
            logger.warning("[MESSAGES] Signal frame not understood: %s", exc_brief(e))
    return batch


async def handle_batch(frames: List[Any], first_run_before: Optional[float], history_before: float) -> None:
    """Parse and store a batch of frames (see ``apply_batch``)."""
    await apply_batch(parse_batch(frames), first_run_before, history_before)


async def apply_batch(batch: _Batch, first_run_before: Optional[float], history_before: float) -> None:
    """Store a parsed batch. ``first_run_before``: when Jupiter first connected
    (the cursor); what is dated before it is backfill (read, no unread, no
    wake). Raises only on a store failure (the batch is then left as it was,
    so it can be tried again)."""
    global _names_loaded_at
    if batch.items:
        items_in = copy.deepcopy(batch.items)  # naming pops working keys: a retry starts from the original
        await _name_items(items_in)
        if first_run_before is not None:
            old = [i for i in items_in if i["at"] < first_run_before]
            items = [i for i in items_in if i["at"] >= first_run_before]
            if old:
                result = await asyncio.to_thread(messages_store.ingest, SOURCE, old, first_run_before)
                _add(
                    {"backfill": result.get("new", 0), "removed": result.get("removed", 0), "old": result.get("old", 0)}
                )
        else:
            items = items_in
        if items:
            result = await asyncio.to_thread(messages_store.ingest, SOURCE, items, history_before)
            _add(result)
        # The value stays the first connection's time; saving it again moves updated_at (progress).
        cursor = str(int(first_run_before if first_run_before is not None else time.time()))
        await asyncio.to_thread(messages_store.set_cursor, SOURCE, cursor)
    for ref, seconds in batch.timers:
        await asyncio.to_thread(messages_store.set_thread_timer, SOURCE, ref, seconds)
    for key, text in batch.edits:
        _add({"edited": await asyncio.to_thread(messages_store.replace_text, SOURCE, key, text)})
    for key in batch.deletes:
        _add({"deleted": await asyncio.to_thread(messages_store.delete_message, SOURCE, key)})
    if batch.reads:
        _add({"read": await asyncio.to_thread(messages_store.mark_read_upto, SOURCE, batch.reads)})
    if batch.names_stale:  # the iPhone sent new contacts or groups: the next poll reads them
        _names_loaded_at = float("-inf")


def _set_down(reason: str) -> None:
    _conn.update(up=False, reason=reason)


def _reason(exc: BaseException) -> str:
    from websockets.exceptions import ConnectionClosed, InvalidHandshake

    if isinstance(exc, _StoreFailed):
        return "store_failed"
    if isinstance(exc, ConnectionClosed):
        return "disconnected"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(exc, InvalidHandshake):
        return "bad_response"
    if isinstance(exc, OSError):
        return "unreachable"
    return "error"


async def _receive(ws: Any) -> List[Any]:
    """The next frame, then whatever follows within BATCH_SECONDS (≤ BATCH_MAX)."""
    frames = [await ws.recv()]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + BATCH_SECONDS
    while len(frames) < BATCH_MAX and (left := deadline - loop.time()) > 0:
        try:
            frames.append(await asyncio.wait_for(ws.recv(), left))  # cancelling recv() loses nothing
        except TimeoutError:
            break
        except Exception:  # noqa: BLE001 — closed mid-batch: store what came; the next recv() raises it
            break
    return frames


class _StoreFailed(Exception):
    """The store refused a batch twice: the connection is closed on purpose, so
    what follows waits on Signal's server until the store works again."""


STORE_RETRY_SECONDS = 2


async def _store_ready() -> Tuple[float, float]:
    """Before the websocket opens: the store takes a real write (else
    _StoreFailed: nothing is fetched, the messages wait on Signal's server),
    and the session's cut-offs. The first connection ever writes its time as
    the cursor, so what is dated before it is backfill in every session, a
    reconnect during the first backlog included."""
    try:
        await asyncio.to_thread(messages_store.write_probe)
        cursor = await asyncio.to_thread(messages_store.get_cursor, SOURCE)
        if not (cursor and cursor.isdigit()):
            cursor = str(int(time.time()))
            await asyncio.to_thread(messages_store.set_cursor, SOURCE, cursor)
        last_progress = await asyncio.to_thread(messages_store.cursor_updated_at, SOURCE)
    except Exception as e:  # noqa: BLE001
        _log_store_failure(e, frames=0)
        raise _StoreFailed() from e
    return float(cursor), _history_before(last_progress)


def _log_store_failure(e: BaseException, frames: int) -> None:
    """One ERROR per 10 min: while the store is broken the listener retries every minute."""
    now = time.monotonic()
    if now - _error_logged.get("store_failed", float("-inf")) < ERROR_LOG_SECONDS:
        return
    _error_logged["store_failed"] = now
    logger.error(
        "[MESSAGES] Signal: the store refused %s: %s at %s; receiving paused until it works",
        f"{frames} frames (lost)" if frames else "a write",
        exc_brief(e),
        exc_where(e),
    )


async def _session(ws: Any, first_run_before: float, history_before: float) -> None:
    """One connection: store frames until it closes (raises ConnectionClosed),
    or until the store refuses a batch twice (raises _StoreFailed; the next
    connection waits for ``_store_ready``)."""
    while True:
        frames = await _receive(ws)
        _health["last_frame"] = time.monotonic()
        MESSAGES_LAST_FRAME.labels(source=SOURCE).set(time.time())
        batch = parse_batch(frames)
        for attempt in (1, 2):
            try:
                await apply_batch(batch, first_run_before, history_before)
                break
            except Exception as e:  # noqa: BLE001 — a store failure: once more, then stop receiving
                if attempt == 1:
                    await asyncio.sleep(STORE_RETRY_SECONDS)
                    continue
                # signal-cli already acknowledged these to Signal: they are lost. Counted and loud;
                # closing the connection keeps everything after them waiting on Signal's server.
                MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason="store_failed").inc(len(frames))
                _error_logged.pop("store_failed", None)  # always say when frames were lost
                _log_store_failure(e, frames=len(frames))
                raise _StoreFailed() from e


async def listen_forever() -> None:
    """Keep the websocket to signal-api open while the orchestrator runs.
    Reconnects with backoff (from the start again only after a connection that
    lasted ``STABLE_SECONDS``); never raises but cancellation."""
    from websockets.asyncio.client import connect

    attempt = 0
    while not _stopping:
        _idle.clear()
        try:
            await _connect_once(connect)
        except asyncio.CancelledError:
            _set_down("stopped")
            raise
        except Exception as e:  # noqa: BLE001 — the listener must outlive any failure
            reason = _reason(e)
            _set_down("stopped" if _stopping else reason)
            if not _stopping:
                if "connected_at" in _conn:  # a connection that was up dropped (not a failed attempt)
                    _health["drops"].append(time.monotonic())
                MESSAGES_RECONNECTS_TOTAL.labels(source=SOURCE, reason=reason).inc()
                if reason == "error":  # a Jupiter-side bug: where it happened, at most every 10 min
                    now = time.monotonic()
                    if now - _error_logged.get(reason, float("-inf")) >= ERROR_LOG_SECONDS:
                        _error_logged[reason] = now
                        logger.error("[MESSAGES] Signal listener failed: %s at %s", exc_brief(e), exc_where(e))
        lasted = time.monotonic() - _conn.pop("connected_at", time.monotonic())
        if lasted >= STABLE_SECONDS:
            attempt = 0
        delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
        attempt += 1
        _idle.set()
        try:
            await _sleep(delay)
        except asyncio.CancelledError:
            _set_down("stopped")
            raise


_sleep = asyncio.sleep  # the backoff's wait (tests replace it)


async def _connect_once(connect: Any) -> None:
    """One connection, until it closes (``_session`` raises then). The store is
    checked first: with it broken nothing is fetched."""
    global _ws
    first_run_before, history_before = await _store_ready()
    async with connect(
        _ws_url(),
        max_size=MAX_FRAME_BYTES,
        max_queue=MAX_QUEUE,
        open_timeout=10,
        close_timeout=2,
        ping_interval=30,
        ping_timeout=30,
        proxy=None,  # never through an HTTP(S)_PROXY from the environment
    ) as ws:
        _ws = ws
        _conn.update(up=True, reason=None, connected_at=time.monotonic())
        _health["stream_errors"] = 0  # a new connection starts clean
        try:
            await _session(ws, first_run_before, history_before)
        finally:
            _ws = None


def _log_exit(task: asyncio.Task) -> None:
    """The listener never ends on its own: if it does, it's a bug. Logged once
    (with where), and ``poll`` starts it again."""
    if task.cancelled():
        return
    now = time.monotonic()
    if now - _error_logged.get("exit", float("-inf")) < ERROR_LOG_SECONDS:
        return  # one that dies right after every restart: once per 10 min
    _error_logged["exit"] = now
    exc = task.exception()
    if exc is not None:
        logger.error("[MESSAGES] Signal listener stopped: %s at %s", exc_brief(exc), exc_where(exc))
    elif not _stopping:
        logger.error("[MESSAGES] Signal listener ended on its own")


def start() -> asyncio.Task:
    """Start the listener (call on the event loop). Idempotent."""
    global _task, _stopping
    if _task is None or _task.done():
        _stopping = False
        _task = asyncio.create_task(listen_forever(), name="signal-listener")
        _task.add_done_callback(_log_exit)
    return _task


async def stop() -> None:
    """At shutdown: close the websocket (signal-api stops fetching; what isn't
    fetched waits on Signal's server), store the frames already received, then
    end the task."""
    global _task, _stopping
    task, _task = _task, None
    if task is None:
        return
    _stopping = True
    ws = _ws
    if ws is not None and not task.done():
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(), STOP_DRAIN_SECONDS)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(_idle.wait(), STOP_DRAIN_SECONDS)
    task.cancel()
    # gather: the task's own cancellation is its result; one aimed at this caller still propagates.
    await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Poll (health + counts) and the account check
# ---------------------------------------------------------------------------


async def _check_account(client: httpx.AsyncClient) -> None:
    """The account is in signal-cli's config (``/v1/accounts``) and Signal
    still knows this device (``/v1/devices``: refused once the iPhone unlinks
    Jupiter). Raises SignalError: ``not_linked``, or another code (proves
    nothing on its own; ``poll`` counts those in a row)."""
    global _own_aci
    accounts = await _call(client, "GET", "v1/accounts", timeout=CHECK_TIMEOUT)
    if not isinstance(accounts, list):
        raise SignalError("bad_response")
    mine = [a for a in accounts if isinstance(a, dict) and a.get("number") == settings.signal_number]
    if not mine and settings.signal_number not in accounts:
        raise SignalError("not_linked")
    if mine and (aci := _uuid(mine[0].get("aci"))):
        _own_aci = aci
    if _health["devices_ok"] is None:
        _health["devices_ok"] = await asyncio.to_thread(messages_store.get_cursor, DEVICES_OK_KEY) == "1"
    try:
        await _call(client, "GET", f"v1/devices/{_number_path()}", timeout=CHECK_TIMEOUT)
    except SignalError as e:
        # Until it has worked once here (remembered in the store, so a restart can't hide an
        # outdated signal-cli), a failing device list may just be unsupported for a linked
        # device: then only not_linked counts.
        if e.code == "not_linked":
            raise
        if _health["devices_ok"]:
            # /v1/accounts just answered, so signal-api is alive: a device list that fails or hangs
            # means signal-cli can't get an answer from Signal. Never a "local" failure.
            raise SignalError(f"devices_{e.code}") from e
        logger.debug("[MESSAGES] Signal device check unavailable (%s)", e.code)
        return
    if not _health["devices_ok"]:
        _health["devices_ok"] = True
        await asyncio.to_thread(messages_store.set_cursor, DEVICES_OK_KEY, "1")


async def _account_check(client: httpx.AsyncClient) -> None:
    """Run the check and keep its verdict: ``not_linked`` sticks until the next
    check; other failures keep what was known, retry in a minute, and after
    INCONCLUSIVE_LIMIT in a row become ``check_failed`` (signal-cli can't talk
    to Signal, often because it is too old for it now)."""
    global _last_check, _check_error
    now = time.monotonic()
    _last_check = now
    try:
        await _check_account(client)
    except SignalError as e:
        if e.code == "not_linked":
            _check_error, _health["inconclusive"] = "not_linked", 0
            return
        _last_check = now - CHECK_SECONDS + 60
        if e.code in LOCAL_FAILURES:
            return  # signal-api itself down or slow: the websocket reports that; proves nothing about Signal
        _health["inconclusive"] += 1
        if _health["inconclusive"] == 1:
            logger.warning("[MESSAGES] Signal account check failed (%s); trying again every minute", e.code)
        if _health["inconclusive"] >= INCONCLUSIVE_LIMIT and _check_error != "not_linked":
            _check_error = "check_failed"  # a known not_linked stays: relinking, not an image bump, fixes it
        return
    if _health["inconclusive"] or _check_error:
        logger.info("[MESSAGES] Signal account check works again")
    _check_error, _health["inconclusive"] = None, 0


async def poll(soft_deadline: Optional[float] = None) -> Dict[str, int]:
    """What the listener stored since the last run. Raises SignalError while
    the websocket is down, dropping every run, only sending errors, or the
    account isn't linked (or can't be checked)."""
    soft_deadline = soft_deadline if soft_deadline is not None else time.monotonic() + 20
    if _task is not None and _task.done():
        start()  # it died (a bug, logged by _log_exit): run it again
        raise SignalError("error")
    named = 0
    check_due = time.monotonic() - _last_check >= CHECK_SECONDS
    names_due = _names_loaded_at == float("-inf") or time.monotonic() - _names_loaded_at >= CHECK_SECONDS
    if check_due or names_due:
        async with new_client() as client:
            if check_due:
                await _account_check(client)
            # Names only with time to spare: a slow API must not turn a healthy poll into poll_timeout.
            if (
                names_due
                and _check_error != "not_linked"
                and time.monotonic() < soft_deadline
                and await refresh_names(client)
            ):
                named = await rename_threads()
    now = time.monotonic()
    if _check_error == "not_linked":
        raise SignalError(_check_error)
    if not _conn["up"]:
        raise SignalError(_conn["reason"] or "disconnected")
    if _check_error:
        raise SignalError(_check_error)
    drops = _health["drops"]
    if len(drops) >= FLAPPING_DROPS and drops[-1] - drops[0] <= FLAPPING_WINDOW and now - drops[-1] < FLAPPING_WINDOW:
        # Several drops close together, and the last within the window: down until it holds for
        # FLAPPING_WINDOW, so a steady flap reads as one long outage (one log line, the alert).
        raise SignalError("flapping")
    errors_recent = _health["stream_error_at"] is not None and now - _health["stream_error_at"] < STREAM_ERROR_WINDOW
    if _health["stream_errors"] >= STREAM_ERROR_LIMIT and errors_recent:
        raise SignalError("stream_error")  # open, but the API only sends errors
    out = dict(_pending)
    _pending.clear()
    out["named"] = out.get("named", 0) + named
    return out


def status() -> Dict[str, Any]:
    """The listener in detail, for the owner's ``/api/messages/status``
    (never the phone's): no content, no number."""
    now = time.monotonic()
    connected_at = _conn.get("connected_at")
    last = _health["last_frame"]
    return {
        "connected": bool(_conn.get("up")),
        "reason": _conn.get("reason"),
        "connected_for_s": int(now - connected_at) if _conn.get("up") and connected_at else None,
        "last_frame_age_s": int(now - last) if last is not None else None,
        "account_check": _check_error or "ok",
        "inconclusive_checks": _health["inconclusive"],
        "error_frames_in_a_row": _health["stream_errors"],
        "drops_last_10_min": sum(1 for t in _health["drops"] if now - t < FLAPPING_WINDOW),
    }


# ---------------------------------------------------------------------------
# Send
# ---------------------------------------------------------------------------


def recipient(ref: str) -> str:
    """The API's recipient for a thread ref: the uuid, or ``group.`` + base64 of
    the group id. Raises SignalError("send_failed") on a ref it can't name."""
    kind, _, key = ref.partition(":")
    if kind == "dm" and _UUID_RE.fullmatch(key):
        return key
    if kind == "group" and _GROUP_ID_RE.fullmatch(key):
        return "group." + base64.b64encode(key.encode("ascii")).decode("ascii")
    raise SignalError("send_failed")


async def send(client: httpx.AsyncClient, ref: str, body: str) -> Optional[str]:
    """Send ``body`` to the thread ``ref``. Returns ``me:<timestamp>`` (the
    message's id in the store). Raises SignalError; a code outside
    ``DEFINITE_SEND_FAILURES`` means it may still have gone out."""
    to = recipient(ref)
    try:
        data = await _call(
            client,
            "POST",
            "v2/send",
            {"number": settings.signal_number, "recipients": [to], "message": body, "text_mode": "normal"},
            timeout=SEND_TIMEOUT,
            refused="send_failed",
        )
    except SignalError as e:
        if e.code == "bad_response":
            return None  # a 2xx whose body didn't parse: Signal took it
        raise
    answer = data[0] if isinstance(data, list) and data else data
    if not isinstance(answer, dict):
        return None  # a 2xx with an unexpected body: Signal took it
    errors = answer.get("errors")
    failed = errors.get("recipients") if isinstance(errors, dict) else None
    if isinstance(failed, list) and failed:
        if not ref.startswith("group:"):
            raise SignalError("send_failed")  # the one recipient refused
        # log-safe: a count only
        logger.warning("[MESSAGES] Signal group reply reached all but %d members", len(failed))
    ts = answer.get("timestamp")
    ts = str(ts) if isinstance(ts, (int, str)) and not isinstance(ts, bool) else ""
    return f"me:{ts}" if ts.isdigit() else None


def reset_for_tests() -> None:
    global _last_check, _check_error, _names_loaded_at, _names_failing, _task, _ws, _stopping, _idle, _own_aci
    _conn.clear()
    _conn.update(up=False, reason="connecting")
    _pending.clear()
    _contacts.clear()
    _groups.clear()
    _last_check = float("-inf")
    _check_error = None
    _names_loaded_at = float("-inf")
    _names_failing = False
    _task = None
    _ws = None
    _stopping = False
    _idle = asyncio.Event()
    _health.update(
        inconclusive=0,
        stream_errors=0,
        stream_error_at=None,
        drops=deque(maxlen=FLAPPING_DROPS),
        last_frame=None,
        devices_ok=None,
    )
    _own_aci = None
    _error_logged.clear()
