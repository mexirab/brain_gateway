"""WhatsApp for the Light Phone's Comms app, through GOWA (whatsmeow).

``whatsapp-api`` (compose service, profile ``whatsapp``) runs GOWA linked to
the owner's iPhone as a secondary device (a WhatsApp Web device), in the
device slot ``WHATSAPP_DEVICE_ID``. Its REST API takes basic auth
(``WHATSAPP_API_PASSWORD``) and sits on ``whatsapp-net`` with the orchestrator
alone, publishing no port (``WHATSAPP_API_URL``, checked by
``config._validate_whatsapp_config``).

- **Receive** (``handle_event``): GOWA pushes every event to the orchestrator's
  webhook (``whatsapp_hook``: network, peer and signature checked there). It
  has no other way to hand over messages. Events are stored as they come
  (one lock, so edits and deletes apply in order) through
  ``messages_store.ingest``; the counts wait for ``poll``. A store failure
  raises ``StoreFailed``: the webhook answers 503 and GOWA retries (for
  ~17 min), and the source reads down (``store_failed``) until a write works.
- **Catch-up** (``catch_up``): GOWA gives up on a delivery after its retries
  (the orchestrator down, or its store broken, for longer than that). Its own
  chat store (in RAM, wiped when whatsapp-api restarts) still has those
  messages. Jupiter keeps a "delivered through" mark (``THROUGH_KEY``),
  advanced only by healthy polls; at startup, and whenever GOWA's
  failed-delivery count rises, every chat active since that mark is read back
  (``GET /chats``, ``GET /chat/{jid}/messages``) and what's missing stored.
  A pass that runs out of time, or meets a failing chat, stays due and goes
  on from the same mark next run; storing a message never moves it. Message
  keys are the same either way (GOWA resolves hidden numbers the same way for
  both), so nothing is stored twice; a message whose disappearing timer has
  run out is never read back.
- **poll** (``jobs_messages``, every ``MESSAGES_POLL_SECONDS``): raises
  ``WhatsAppError`` while the device isn't linked, is banned, the store refuses
  WhatsApp's events, the webhook secret is refused, whatsapp-api is
  unreachable or the connection is down (``bgw_messages_source_up`` 0, alert
  ``MessagesSourceDown``); every ``CHECK_SECONDS`` (every minute while
  something is wrong) checks the device's status and GOWA's own metrics and
  refreshes names; hands over what the webhook stored (``unread`` drives the
  phone's wake in ``jobs_messages``).
- **First run**: history sync never reaches the webhook (GOWA writes it to its
  own chat store only), so there is no flood. The cursor holds when the device
  was first seen linked here; catch-up never reads anything older (that is
  history), and the usual ``_history_before`` rule stores late arrivals read.
- **Events** (GOWA's JSON: ``{event, device_id, device_jid, timestamp,
  payload}``): ``message`` (someone else's, or the owner's from the iPhone:
  ``is_from_me``), ``message.edited`` (the stored text is replaced),
  ``message.revoked`` (deleted for everyone by its author: the copy here
  goes; an admin deleting someone else's message is left to the iPhone, as for
  Signal), ``message.deleted`` (the owner deleted it for themself on the
  iPhone: it goes here too), ``message.ack`` (the owner read a chat on the
  iPhone: read here too), and device events (logged out, temporary ban,
  connected / disconnected). Threads are ``dm:<jid>`` or ``group:<jid>``
  (GOWA resolves WhatsApp's hidden-number ids to numbers where it can); a
  message's id is ``<author jid>:<WhatsApp id>`` (``me:<id>`` for the owner's),
  so only its author can edit or delete it (an edit or delete also tries the
  author's hidden-number id, in case the two were resolved differently).
  Edits and deletes that overtake their message wait for it (a delete always
  wins). Skipped: reactions, polls, status broadcasts and channels, calls,
  group events. Media is never downloaded (``[attachment]``).
- **Disappearing messages**: each message carries its timer (``expiration``);
  the store starts it as WhatsApp does and deletes on time. A thread remembers
  its timer, and a reply passes it explicitly (``duration``): GOWA's own memory
  of it lives in its RAM chat store. A group whose timer Jupiter hasn't seen
  from the owner leaves it to GOWA.
- **Names**: the name the owner gave the contact (synced from the iPhone's
  address book), else the number, else ``~`` and the person's self-chosen push
  name. Groups: the group's name. Read every ``CHECK_SECONDS``, and at once for
  an unknown sender (at most once a minute, before the event takes the lock).
- **Send**: ``POST /send/message`` with the chat's JID, the text, the thread's
  timer and the reply's row id as ``Idempotency-Key``: a "send again" of a
  reply whose first answer was lost gets GOWA's first answer instead of a
  second copy (while GOWA hasn't restarted: it remembers keys in memory for
  24 h). No sends while WhatsApp has the account under a temporary ban (kept
  across restarts).

No model sees messages, and no LLM tool can send one: only a reply from an
approved phone does (``routes_light_messages``).

Logs: counts, codes, id prefixes. Never a JID (it holds a phone number:
``redaction`` scrubs JIDs as a backstop), a name or text. Exceptions are
logged as their class (``exc_brief``).
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
import time
from datetime import UTC, datetime
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

import httpx

from orchestrator import messages_store, whatsapp_hook
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import (
    MESSAGES_CONTACT_LOOKUPS_TOTAL,
    MESSAGES_LAST_FRAME,
    MESSAGES_RECONNECTS_TOTAL,
    MESSAGES_SKIPPED_TOTAL,
)

logger = logging.getLogger(__name__)

SOURCE = "whatsapp"
ATTACHMENT = "[attachment]"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
SEND_TIMEOUT = httpx.Timeout(45.0, connect=5.0)  # GOWA's own send gives up first (504)
CHECK_TIMEOUT = httpx.Timeout(5.0, connect=3.0)  # the periodic check: never eats the run's budget
CHECK_SECONDS = 600  # status check + names + GOWA metrics, while all is well
RETRY_SECONDS = 60  # ... and this often while something is wrong (catch-up too)
INCONCLUSIVE_LIMIT = 3  # status checks in a row that prove nothing → check_failed
DISCONNECTED_GRACE = 300  # linked but not connected this long → disconnected (GOWA reconnects itself)
NAMES_RETRY_SECONDS = 60  # an unknown sender refreshes names at most this often
BACKFILL_HOURS = 48  # later arrivals: older than this (and the last progress) is history
PENDING_SECONDS = 600  # an edit or delete that arrived before its message waits this long
PENDING_MAX = 200
THROUGH_KEY = "whatsapp-through"  # msg_cursors: everything dated before this was delivered
THROUGH_LAG = 120  # the mark trails now by this (deliveries in flight, GOWA's retry spacing)
THROUGH_EVERY = 60  # ... and is written at most this often
DROP_LOOKBACK = 2400  # GOWA gave up: its first try was up to ~17 min before, seen up to 10 min after
CATCH_UP_MARGIN = 300  # catch-up reads this much before the mark (dedup drops repeats)
CATCH_UP_MAX_CHATS = 100
CATCH_UP_MAX_PAGES = 5  # per chat, 100 messages a page
BAN_KEY = "whatsapp-ban-until"  # msg_cursors: a temporary ban's end (epoch), across restarts
GOWA_KEY = "whatsapp-gowa-failures"  # msg_cursors: "<GOWA start>:<failed deliveries>", across restarts
CATCH_UP_CHAT_TRIES = 3  # passes a chat may fail before catch-up gives up on it (counted, lost)
ERROR_LOG_SECONDS = 600  # a failing store's ERROR at most this often
STORE_QUIET_SECONDS = 1200  # no new store failure this long (GOWA's retry window) + a probe: up again
PAGE = 100  # GOWA's largest page
LIST_PAGES = 30  # contacts / groups: at most 3,000 of each
LOCAL_FAILURES = frozenset({"unreachable", "timeout", "transport_error"})  # whatsapp-api itself
# GOWA's allowed disappearing timers (validations/send_validation.go): off, 24 h, 7 d, 90 d.
TIMERS = frozenset({0, 86400, 604800, 7776000})
# Media and other non-text message parts (event_message.go): shown as [attachment].
MEDIA_KEYS = (
    "image",
    "video",
    "audio",
    "document",
    "sticker",
    "video_note",
    "contact",
    "contacts_array",
    "location",
    "live_location",
    "album",
    "interactive_media",
    "list",
    "order",
    "template",
    "buttons",
    "product",
)
# Failures after which a send certainly did not go out; any other (a timeout, a
# 5xx, a dropped connection) may have.
DEFINITE_SEND_FAILURES = frozenset(
    {
        "unreachable",
        "bad_password",
        "http_3xx",
        "http_4xx",
        "send_failed",
        "not_linked",
        "disconnected",
        "banned",
        "timelock",
    }
)
_PERSON_RE = re.compile(r"^[0-9]{5,20}@(s\.whatsapp\.net|lid)\Z")
_GROUP_RE = re.compile(r"^[0-9][0-9-]{4,40}@g\.us\Z")
_MSG_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{4,128}\Z")


class WhatsAppError(Exception):
    """A WhatsApp call failed. ``code`` is safe to log and to show."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class StoreFailed(Exception):
    """The store refused an event: the webhook answers 503 and GOWA retries."""


class _OutOfTime(Exception):
    """A name lookup ran out of its time between pages: not a failure, tried again later."""


_lock = asyncio.Lock()  # one event stored at a time: edits / deletes after their message
_pending: Dict[str, int] = {}
# Device health: from events (instant) and the periodic check (backstop).
_device: Dict[str, Any] = {
    "linked": None,  # True / False / None (not known yet)
    "connected": None,
    "down_since": None,  # monotonic: linked but not connected since
    "ban_until": None,  # epoch: a temporary ban ends then
    "ban_loaded": False,  # ban_until read back from the store (after a restart)
    "check_error": None,  # not_linked | check_failed | a local failure code
    "inconclusive": 0,
    "last_check": float("-inf"),  # monotonic
    "event_at": float("-inf"),  # monotonic of the last device event (newer than a check's answer?)
    "last_event": None,  # monotonic of the last webhook event
    "gowa_failures": None,  # GOWA's failed deliveries, last seen
    "gowa_started": None,  # GOWA's process start time, last seen
    "metrics_ok": None,  # GOWA's /metrics readable at the last check (None: not read yet)
    "counter_missing_logged": False,  # its delivery counter absent (said once)
}
# The store's health for WhatsApp's events (monotonic): failing since a refusal, until a write works.
_store: Dict[str, Optional[float]] = {"failed_at": None, "ok_at": None, "logged_at": None}
# Catch-up: due at startup; ``since`` stays fixed until a pass completes; chats already read in it.
_catch_up: Dict[str, Any] = {
    "due": True,
    "since": None,  # epoch, fixed for the episode once computed
    "floor": None,  # epoch: start no later than this (GOWA gave up on older deliveries)
    "done": set(),
    "chat_failures": {},  # chat jid → passes it failed in this episode
    "given_up": 0,  # chats given up in this episode
    "failing": False,
    "last_try": float("-inf"),
}
_through_written = float("-inf")  # monotonic of the last THROUGH_KEY write
_own_jid: Optional[str] = None  # the linked account's JID (device_jid), for read receipts
# An edit or delete whose message isn't stored yet (GOWA sends events concurrently):
# msg_id → (kind, text or None, monotonic when it arrived)
_waiting: Dict[str, Tuple[str, Optional[str], float]] = {}
# Messages the store refused for good (counted lost): never read back by a catch-up. Message
# ids only (author + WhatsApp id), in memory, bounded.
_lost: Dict[str, float] = {}
LOST_MAX = 500
_contacts: Dict[str, Tuple[Optional[str], Optional[str]]] = {}  # jid → (owner's name, push name)
_groups: Dict[str, str] = {}  # group jid → name
_names_loaded_at = float("-inf")  # monotonic; -inf: never loaded
_names_tried_at = float("-inf")  # monotonic of the last lookup started (the once-a-minute throttle)
_names_failing = False


def configured() -> bool:
    return bool(
        settings.messages_enabled
        and settings.whatsapp_enabled
        and settings.whatsapp_api_url
        and settings.whatsapp_api_password
        and settings.whatsapp_webhook_secret
    )


def new_client() -> httpx.AsyncClient:
    # trust_env=False: an HTTP(S)_PROXY in the container must never see messages or numbers.
    return httpx.AsyncClient(
        timeout=TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        auth=("jess", settings.whatsapp_api_password),
        headers={"X-Device-Id": settings.whatsapp_device_id},
    )


def _url(path: str) -> str:
    return f"{settings.whatsapp_api_url.rstrip('/')}/{path}"


async def _call(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: Optional[httpx.Timeout] = None,
    refused: str = "http_4xx",
    raw: bool = False,
) -> Any:
    """One API call: GOWA's ``results`` (or the text, ``raw``). ``refused``: the
    code of a plain 400 (``send_failed`` for a send). GOWA's error codes are
    mapped, never its message (it can name a number)."""
    try:
        resp = await client.request(
            method, _url(path), json=body, params=params, headers=headers, timeout=timeout or TIMEOUT
        )
    except httpx.TimeoutException as e:
        raise WhatsAppError("timeout") from e
    except httpx.ConnectError as e:
        raise WhatsAppError("unreachable") from e
    except httpx.HTTPError as e:
        raise WhatsAppError("transport_error") from e
    if resp.status_code >= 300:
        raise WhatsAppError(_error_code(resp, refused))
    if raw:
        return resp.text
    try:
        data = resp.json()
    except ValueError as e:
        raise WhatsAppError("bad_response") from e
    return data.get("results") if isinstance(data, dict) else None


def _error_code(resp: httpx.Response, refused: str) -> str:
    try:
        code = str((resp.json() or {}).get("code") or "")
    except (ValueError, AttributeError):
        code = ""
    status = resp.status_code
    if status == 401:
        return "bad_password"  # WHATSAPP_API_PASSWORD doesn't match APP_BASIC_AUTH
    if code == "DEVICE_NOT_FOUND" or status == 404:
        # On a device call (status, send): no device slot (never created, or removed). GOWA's 404
        # for a missing slot carries no code we can rely on (seen on v10.2.0). Other calls (the
        # metrics read) never turn this into link state.
        return "not_linked"
    if code == "DEVICE_NOT_READY":
        return "disconnected"  # slot there, but not connected or not logged in
    if code == "WA_REACHOUT_TIMELOCK" or status == 429:
        return "timelock"
    if status == 504:
        return "timeout"
    if status == 400 or code in ("INVALID_JID", "VALIDATION_ERROR", "IDEMPOTENCY_KEY_REUSED"):
        return refused
    return f"http_{status // 100}xx"


# ---------------------------------------------------------------------------
# Events → store operations
# ---------------------------------------------------------------------------


class _Batch:
    """What one event asks of the store. Edits and deletes carry every key their
    message may be stored under (the author's number, then hidden-number id)."""

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []
        self.edits: List[Tuple[Tuple[str, ...], str]] = []
        self.deletes: List[Tuple[str, ...]] = []
        self.reads: List[Tuple[str, float]] = []  # (thread ref, read up to)


def _skip(reason: str, n: int = 1) -> None:
    if n > 0:
        MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason=reason).inc(n)


def _when(value: Any) -> Optional[float]:
    """GOWA's RFC 3339 timestamp as epoch seconds."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def _str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def thread_ref(chat: Any) -> Optional[str]:
    """``dm:<jid>`` / ``group:<jid>`` for a chat JID; None for anything else
    (status broadcasts, channels, broadcast lists, a malformed one)."""
    if not isinstance(chat, str):
        return None
    if _PERSON_RE.fullmatch(chat):
        return f"dm:{chat}"
    if _GROUP_RE.fullmatch(chat):
        return f"group:{chat}"
    return None


def _person(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _PERSON_RE.fullmatch(value) else None


def _msg_id(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _MSG_ID_RE.fullmatch(value) else None


def _text(payload: Dict[str, Any]) -> Optional[str]:
    words = _str(payload.get("body")) or ""
    extra = bool(payload.get("view_once")) or any(payload.get(k) for k in MEDIA_KEYS)
    if not words:
        return ATTACHMENT if extra else None
    return f"{words} {ATTACHMENT}" if extra else words


def _expire(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _item(
    *, ref: str, msg_id: str, from_me: bool, sender: Optional[str], text: str, at: float, expire: int, push: Any
) -> Dict[str, Any]:
    group = ref.startswith("group:")
    return {
        "thread_ref": ref,
        "thread_name": None,  # named in _name_items
        "is_group": group,
        "msg_id": msg_id,
        "from_me": from_me,
        "sender": None if from_me or not group else sender,  # a jid until _name_items
        "text": text,
        # The sender picks the timestamp: never later than now. The id keeps theirs.
        "at": min(at, time.time()),
        "expire_seconds": expire,
        # A group's timer is group state; a member's message can claim any value,
        # so it comes from the owner's own messages only (a Light reply copies it).
        "thread_timer": not group or from_me,
        "_push": None if from_me else _str(push),
    }


def _message(batch: _Batch, payload: Dict[str, Any]) -> None:
    if payload.get("poll") is not None:
        _skip("poll")
        return
    ref = thread_ref(payload.get("chat_id"))
    if ref is None:
        _skip("status" if isinstance(payload.get("chat_id"), str) else "malformed")
        return
    wa_id = _msg_id(payload.get("id"))
    at = _when(payload.get("timestamp"))
    if wa_id is None or at is None:
        _skip("malformed")
        return
    from_me = payload.get("is_from_me") is True
    author = "me" if from_me else _person(payload.get("from"))
    if author is None:
        _skip("malformed")
        return
    words = _text(payload)
    if words is None:
        _skip("empty")
        return
    batch.items.append(
        _item(
            ref=ref,
            msg_id=f"{author}:{wa_id}",
            from_me=from_me,
            sender=author,
            text=words,
            at=at,
            expire=_expire(payload.get("expiration")),
            push=payload.get("from_name"),
        )
    )


def _keys(payload: Dict[str, Any], wa_id: str) -> Tuple[str, ...]:
    """The keys an edit or revoke's target may be stored under: its author (the
    owner, or the sender's number as GOWA resolved it), then the sender's
    hidden-number id, in case GOWA resolved the two events differently. Both
    are server-authenticated ids of the same sender."""
    if payload.get("is_from_me") is True:
        return (f"me:{wa_id}",)
    keys = []
    for who in (_person(payload.get("from")), _person(payload.get("from_lid"))):
        if who and f"{who}:{wa_id}" not in keys:
            keys.append(f"{who}:{wa_id}")
    return tuple(keys)


def parse_event(batch: _Batch, event: Dict[str, Any]) -> None:
    """One message event into the batch. Never raises."""
    name, payload = event.get("event"), event.get("payload")
    if not isinstance(payload, dict):
        _skip("malformed")
        return
    if name == "message":
        _message(batch, payload)
    elif name == "message.edited":
        wa_id, text = _msg_id(payload.get("original_message_id")), _str(payload.get("body"))
        keys = _keys(payload, wa_id) if wa_id else ()
        if keys and text:
            batch.edits.append((keys, text))
        else:
            _skip("malformed")
    elif name == "message.revoked":
        wa_id = _msg_id(payload.get("revoked_message_id"))
        if payload.get("revoked_from_me") is not True:
            # An admin deleting someone else's message: Jupiter can't check the revoker is an
            # admin, so it keeps the message (the iPhone applies it).
            _skip("event")
        elif wa_id and (keys := _keys(payload, wa_id)):
            batch.deletes.append(keys)
        else:
            _skip("malformed")
    elif name == "message.deleted":
        # "Delete for me" on the owner's own devices (an app-state sync only they can send).
        # GOWA names the message's author only while its own chat store still has it (not after
        # whatsapp-api restarted): then it's an "event", and the copy here waits for the prune.
        wa_id = _msg_id(payload.get("deleted_message_id"))
        author = "me" if payload.get("was_from_me") is True else _person(payload.get("original_sender"))
        if wa_id and author:
            batch.deletes.append((f"{author}:{wa_id}",))
        else:
            _skip("event")
    elif name == "message.ack":
        # The owner read a chat on the iPhone: their own receipt ("read", or "read-self" with read
        # receipts off). Someone else reading the owner's message is ignored.
        ref = thread_ref(payload.get("chat_id"))
        at = _when(event.get("timestamp"))
        if (
            payload.get("receipt_type") in ("read", "read-self")
            and _own_jid
            and payload.get("from") == _own_jid
            and ref
            and at
        ):
            batch.reads.append((ref, min(at, time.time())))
    else:
        _skip("event")  # reactions and anything not asked for (WHATSAPP_WEBHOOK_EVENTS)


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


async def _pages(
    client: httpx.AsyncClient, path: str, deadline: Optional[float] = None, params: Optional[Dict[str, Any]] = None
) -> List[Any]:
    out: List[Any] = []
    for page in range(LIST_PAGES):
        if page and deadline is not None and time.monotonic() >= deadline:
            raise _OutOfTime()  # a partial list must not replace the names
        results = await _call(
            client, "GET", path, params={**(params or {}), "limit": PAGE, "offset": page * PAGE}, timeout=CHECK_TIMEOUT
        )
        data = results.get("data") if isinstance(results, dict) else None
        if not isinstance(data, list):
            break
        out.extend(data)
        meta = results.get("pagination")
        total = meta.get("total") if isinstance(meta, dict) else None
        # A short page is the last; a long one means the limit was ignored (all of it at once).
        if len(data) != PAGE or (isinstance(total, int) and len(out) >= total):
            break
    return out


async def refresh_names(client: httpx.AsyncClient, deadline: Optional[float] = None) -> bool:
    """Contacts (the owner's names for them, and push names) and groups.
    Never raises: a failed lookup keeps the old names (and shows numbers)."""
    global _names_loaded_at, _names_failing, _names_tried_at
    _names_tried_at = time.monotonic()
    previous, _names_loaded_at = _names_loaded_at, time.monotonic()
    try:
        contacts = await _pages(client, "user/my/contacts/detailed", deadline)
        groups = await _pages(client, "user/my/groups", deadline)
    except _OutOfTime:
        _names_loaded_at = previous  # due again next time; nothing counted or logged
        return False
    except WhatsAppError as e:
        MESSAGES_CONTACT_LOOKUPS_TOTAL.labels(source=SOURCE, result="error").inc()
        if not _names_failing:
            logger.warning("[MESSAGES] WhatsApp contact lookup failed (%s); threads show numbers", e.code)
        _names_failing = True
        return False
    fresh: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    for contact in contacts:
        if not isinstance(contact, dict):
            continue
        own = _str(contact.get("full_name")) or _str(contact.get("first_name"))
        push = _str(contact.get("push_name")) or _str(contact.get("business_name"))
        for jid in (_person(contact.get("jid")), _person(contact.get("lid"))):
            if jid:
                fresh[jid] = (own, push)
    fresh_groups = {
        g["jid"]: name
        for g in groups
        if isinstance(g, dict) and isinstance(g.get("jid"), str) and _GROUP_RE.fullmatch(g["jid"])
        if (name := _str(g.get("name")))
    }
    _contacts.clear()
    _contacts.update(fresh)
    _groups.clear()
    _groups.update(fresh_groups)
    MESSAGES_CONTACT_LOOKUPS_TOTAL.labels(source=SOURCE, result="ok").inc()
    if _names_failing:
        logger.info("[MESSAGES] WhatsApp contact lookups work again")
    _names_failing = False
    return True


def display_name(jid: str, push: Any = None) -> Optional[str]:
    """The owner's name for this person, else their number, else ``~`` + their
    self-chosen push name (anyone can call themselves anything there)."""
    own, known_push = _contacts.get(jid, (None, None))
    if own:
        return own
    user, _, server = jid.partition("@")
    if server == "s.whatsapp.net" and user.isdigit():
        return f"+{user}"
    push = known_push or _str(push)
    return f"{messages_store.PROFILE_NAME_MARK}{push}" if push else None


def _names_unknown(items: List[Dict[str, Any]]) -> bool:
    def unknown(jid: Optional[str]) -> bool:
        return bool(jid) and jid not in _contacts

    return any(
        (not i["is_group"] and unknown(i["thread_ref"].split(":", 1)[1]))
        or (i["is_group"] and (i["thread_ref"].split(":", 1)[1] not in _groups or unknown(i["sender"])))
        for i in items
    )


async def _refresh_for(items: List[Dict[str, Any]], deadline: Optional[float] = None) -> None:
    """Names for unknown senders: called before an event takes the lock, so a
    slow lookup never holds up the other deliveries. At most once a minute.
    ``deadline``: the caller's own (catch-up's soft deadline)."""
    if items and _names_unknown(items) and time.monotonic() - _names_tried_at >= NAMES_RETRY_SECONDS:
        # 4 s: inside GOWA's 15 s webhook timeout even when one call takes its full 5 s.
        limit = time.monotonic() + 4
        async with new_client() as client:
            await refresh_names(client, min(limit, deadline) if deadline is not None else limit)


def _name_items(items: List[Dict[str, Any]]) -> None:
    for i in items:
        push = i.pop("_push")
        jid = i["thread_ref"].split(":", 1)[1]
        if i["is_group"]:
            i["thread_name"] = _groups.get(jid)
            if i["sender"]:
                i["sender"] = display_name(i["sender"], push)
        else:
            i["thread_name"] = display_name(jid, push)


async def rename_threads() -> int:
    """Threads whose name changed since they were stored (a contact added or
    renamed on the iPhone, a group renamed). Only with names loaded."""
    if _names_loaded_at == float("-inf") or _names_failing:
        return 0
    named = 0
    for tid, ref, name, is_group in await asyncio.to_thread(messages_store.thread_names, SOURCE):
        kind, _, jid = ref.partition(":")
        if kind == "group":
            wanted = _groups.get(jid)
        elif kind == "dm" and jid in _contacts:
            wanted = display_name(jid)
        else:
            continue
        # One-to-one: never trade a better kind of name for a worse one.
        wanted = messages_store.clean_name(wanted) if wanted else None
        if (
            wanted
            and wanted != name
            and (is_group or messages_store.name_rank(wanted) >= messages_store.name_rank(name))
        ):
            await asyncio.to_thread(messages_store.set_thread_name, tid, wanted)
            named += 1
    return named


# ---------------------------------------------------------------------------
# Storing
# ---------------------------------------------------------------------------


def _history_before(last_progress: Optional[float]) -> float:
    cut = time.time() - BACKFILL_HOURS * 3600
    return min(cut, last_progress - 300) if last_progress else cut


def _add(counts: Dict[str, int]) -> None:
    for key, value in counts.items():
        _pending[key] = _pending.get(key, 0) + value


async def _first_run_before(earliest: Optional[float] = None) -> float:
    """When this device was first seen linked here (the cursor, written the
    first time; only called once it is linked: an event, or a catch-up, which
    runs only while linked). Catch-up never reads older, so history sync (from
    before linking, in GOWA's chat store) never comes in, and what is dated
    before it is stored read. ``earliest``: the first event's own messages,
    which are live (history never reaches the webhook), so they count as new."""
    cursor = await asyncio.to_thread(messages_store.get_cursor, SOURCE)
    if not (cursor and cursor.isdigit()):
        now = time.time()
        cursor = str(int(min(now, earliest) - 1 if earliest is not None else now))
        await asyncio.to_thread(messages_store.set_cursor, SOURCE, cursor)
    return float(cursor)


def _store_ok() -> None:
    if _store["failed_at"] is not None and (_store["ok_at"] or 0) < _store["failed_at"]:
        logger.info("[MESSAGES] WhatsApp: the store takes events again")
    _store["ok_at"] = time.monotonic()


def _store_failed(e: BaseException) -> StoreFailed:
    """Logged at most every ERROR_LOG_SECONDS while the store refuses (GOWA
    retries every event up to 20 times, and other events may still go in
    between: one line each would flood the log), then StoreFailed."""
    now = time.monotonic()
    if _store["logged_at"] is None or now - _store["logged_at"] >= ERROR_LOG_SECONDS:
        _store["logged_at"] = now
        logger.error(
            "[MESSAGES] WhatsApp: the store refused an event: %s at %s; GOWA retries it", exc_brief(e), exc_where(e)
        )
    _store["failed_at"] = now
    return StoreFailed()


def _wait(kind: str, keys: Tuple[str, ...], text: Optional[str]) -> None:
    """Remember an edit or delete until its message arrives, under every key the
    message may be stored under. A delete always wins: an edit that overtakes
    it never brings the text back."""
    now = time.monotonic()
    for k in [k for k, (_, _, t) in _waiting.items() if now - t > PENDING_SECONDS]:
        del _waiting[k]
    for key in keys:
        if kind == "edit" and key in _waiting and _waiting[key][0] == "delete":
            continue
        if key not in _waiting and len(_waiting) >= PENDING_MAX:
            _skip("waiting_full")
            return
        _waiting[key] = (kind, text, now)


async def _apply_waiting(items: List[Dict[str, Any]]) -> None:
    """Edits and deletes that arrived before their message, now it is stored."""
    for i in items:
        waiting = _waiting.pop(i["msg_id"], None)
        if waiting is None or time.monotonic() - waiting[2] > PENDING_SECONDS:
            continue
        kind, text, _ = waiting
        if kind == "edit" and text:
            _add({"edited": await asyncio.to_thread(messages_store.replace_text, SOURCE, i["msg_id"], text)})
        elif kind == "delete":
            _add({"deleted": await asyncio.to_thread(messages_store.delete_message, SOURCE, i["msg_id"])})


async def _edit(keys: Tuple[str, ...], text: str) -> None:
    for key in keys:
        if changed := await asyncio.to_thread(messages_store.replace_text, SOURCE, key, text):
            _add({"edited": changed})
            return
    if not any([await asyncio.to_thread(messages_store.has_message, SOURCE, key) for key in keys]):
        _wait("edit", keys, text)


async def _delete(keys: Tuple[str, ...]) -> None:
    for key in keys:
        if deleted := await asyncio.to_thread(messages_store.delete_message, SOURCE, key):
            _add({"deleted": deleted})
            return
    _wait("delete", keys, None)


async def apply_batch(batch: _Batch, first_run_before: float, history_before: float) -> None:
    """Store a parsed event (names already looked up). What is dated before
    ``first_run_before`` is history (read, no unread, no wake). Raises
    StoreFailed when the store refuses (the event is left as it was: GOWA
    sends it again)."""
    try:
        if batch.items:
            items = copy.deepcopy(batch.items)  # naming pops working keys: a retry starts from the original
            _name_items(items)
            old = [i for i in items if i["at"] < first_run_before]
            new = [i for i in items if i["at"] >= first_run_before]
            if old:
                result = await asyncio.to_thread(messages_store.ingest, SOURCE, old, first_run_before)
                _add(
                    {"backfill": result.get("new", 0), "removed": result.get("removed", 0), "old": result.get("old", 0)}
                )
            if new:
                _add(await asyncio.to_thread(messages_store.ingest, SOURCE, new, history_before))
            # The value stays the first-run time; saving it again moves updated_at (progress).
            await asyncio.to_thread(messages_store.set_cursor, SOURCE, str(int(first_run_before)))
            await _apply_waiting(items)
        for keys, text in batch.edits:
            await _edit(keys, text)
        for keys in batch.deletes:
            await _delete(keys)
        for ref, at in batch.reads:
            _add({"read": await asyncio.to_thread(messages_store.mark_thread_read_until, SOURCE, ref, at)})
    except Exception as e:  # noqa: BLE001 — a store failure: GOWA retries the event
        raise _store_failed(e) from e
    if batch.items:
        _store_ok()  # a message went in (a receipt or an unmatched edit proves nothing)


async def _cutoffs(earliest: Optional[float] = None) -> Tuple[float, float]:
    """(first_run_before, history_before), or StoreFailed (the store refused even to read)."""
    try:
        first_run_before = await _first_run_before(earliest)
        last_progress = await asyncio.to_thread(messages_store.cursor_updated_at, SOURCE)
    except Exception as e:  # noqa: BLE001
        raise _store_failed(e) from e
    return first_run_before, _history_before(last_progress)


async def handle_event(event: Dict[str, Any]) -> None:
    """One webhook event (already authenticated by ``whatsapp_hook``). Raises
    StoreFailed when the store refused it."""
    global _own_jid
    device_id = event.get("device_id")
    if device_id is not None and device_id != settings.whatsapp_device_id:
        _skip("malformed")  # another slot's event: not the linked account
        return
    _device["last_event"] = time.monotonic()
    MESSAGES_LAST_FRAME.labels(source=SOURCE).set(time.time())
    if (own := _person(event.get("device_jid"))) is not None:
        _own_jid = own
    name = event.get("event")
    if isinstance(name, str) and name.startswith("device."):
        await _device_event(name, event.get("payload") if isinstance(event.get("payload"), dict) else {})
        return
    batch = _Batch()
    parse_event(batch, event)
    if not (batch.items or batch.edits or batch.deletes or batch.reads):
        return
    await _refresh_for(batch.items)  # outside the lock: a slow lookup holds up no other delivery
    async with _lock:
        earliest = min((i["at"] for i in batch.items), default=None)
        first_run_before, history_before = await _cutoffs(earliest)
        await apply_batch(batch, first_run_before, history_before)


async def _device_event(name: str, payload: Dict[str, Any]) -> None:
    """Device events: the instant half of the health the periodic check backs up."""
    now = time.monotonic()
    _device["event_at"] = now
    if name == "device.logged_out":
        _device.update(linked=False, connected=False, down_since=None, check_error="not_linked")
        logger.warning("[MESSAGES] WhatsApp logged this device out (code %s): link it again", _code(payload))
    elif name == "device.temporary_ban":
        seconds = payload.get("expires_in_seconds")
        seconds = seconds if isinstance(seconds, int) and not isinstance(seconds, bool) and seconds > 0 else 3600
        _device["ban_until"] = time.time() + seconds
        logger.error(
            "[MESSAGES] WhatsApp temporarily banned this account (code %s) for %d min: no replies until it ends",
            _code(payload),
            seconds // 60,
        )
        try:  # kept across restarts: a restart mid-ban must not let replies through
            await asyncio.to_thread(messages_store.set_cursor, BAN_KEY, str(int(_device["ban_until"])))
        except Exception as e:  # noqa: BLE001 — the ban still holds in memory
            logger.warning("[MESSAGES] WhatsApp ban not saved: %s", exc_brief(e))
    elif name == "device.connected":
        _device.update(linked=True, connected=True, down_since=None)
        if _device["check_error"] == "not_linked":
            _device["check_error"] = None
    elif name == "device.disconnected":
        _device["connected"] = False
        if _device["down_since"] is None:
            _device["down_since"] = now
    elif name == "device.reachout_timelock":
        if payload.get("is_active") is True:
            logger.warning("[MESSAGES] WhatsApp restricts this account from starting new chats (a reach-out timelock)")


def _code(payload: Dict[str, Any]) -> str:
    code = payload.get("code")
    return str(code) if isinstance(code, int) and not isinstance(code, bool) else "?"


# ---------------------------------------------------------------------------
# Catch-up from GOWA's chat store
# ---------------------------------------------------------------------------


def _stored_item(row: Dict[str, Any], ref: str, timer: int, now: float) -> Optional[Dict[str, Any]]:
    """A row of GOWA's chat store as an item (the same key as its webhook
    event), or None (counted): calls and polls, malformed rows, and messages
    whose disappearing timer has run out (GOWA's chat store never deletes them)."""
    media = _str(row.get("media_type"))
    if media in ("call", "poll"):
        _skip(media)
        return None
    wa_id, at = _msg_id(row.get("id")), _when(row.get("timestamp"))
    from_me = row.get("is_from_me") is True
    author = "me" if from_me else _person(row.get("sender_jid"))
    words = _str(row.get("content")) or ""
    if media:
        words = f"{words} {ATTACHMENT}" if words else ATTACHMENT
    if wa_id is None or at is None or author is None or not words:
        _skip("malformed")
        return None
    if f"{author}:{wa_id}" in _lost:
        return None  # dropped by the webhook as lost (already counted): never again
    if timer and at + timer < now:
        _skip("expired")
        return None
    item = _item(
        ref=ref, msg_id=f"{author}:{wa_id}", from_me=from_me, sender=author, text=words, at=at, expire=timer, push=None
    )
    item["thread_timer"] = False  # the chat store's timer is its newest; never moves the thread's own
    return item


async def _catch_up_since() -> float:
    """Where a catch-up pass starts: fixed for the whole episode (until a pass
    completes). The delivered-through mark, never before linking."""
    if _catch_up["since"] is None:
        first_run_before, _ = await _cutoffs()
        try:
            through = await asyncio.to_thread(messages_store.get_cursor, THROUGH_KEY)
        except Exception as e:  # noqa: BLE001
            raise _store_failed(e) from e
        mark = float(through) if through and through.isdigit() else first_run_before
        start = mark - CATCH_UP_MARGIN
        if _catch_up["floor"] is not None:
            start = min(start, _catch_up["floor"])
        _catch_up["since"] = max(first_run_before, start)
    return _catch_up["since"]


async def catch_up(client: httpx.AsyncClient, soft_deadline: float) -> Tuple[int, bool]:
    """Read back from GOWA's chat store what the webhook never delivered:
    every chat active since the delivered-through mark, newest first.
    Returns (messages stored, finished). An unfinished pass (out of time, a
    chat that failed) goes on from the same mark next time, skipping the chats
    it already read. Raises WhatsAppError (GOWA's chat list unreachable) or
    StoreFailed."""
    first_run_before, history_before = await _cutoffs()
    since = max(await _catch_up_since(), first_run_before)
    start = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    chats = await _call(
        client, "GET", "chats", params={"limit": CATCH_UP_MAX_CHATS, "offset": 0}, timeout=CHECK_TIMEOUT
    )
    rows = chats.get("data") if isinstance(chats, dict) else None
    stored, finished = 0, True
    done: Set[str] = _catch_up["done"]
    for chat in rows if isinstance(rows, list) else []:
        if not isinstance(chat, dict):
            continue
        last = _when(chat.get("last_message_time"))
        if last is not None and last < since:
            break  # sorted by last activity: the rest are older
        ref = thread_ref(chat.get("jid"))
        if ref is None or chat["jid"] in done:
            continue
        if time.monotonic() >= soft_deadline:
            finished = False
            break
        failed_before = _store["failed_at"]
        try:
            items = await _chat_items(client, chat, ref, start, since, soft_deadline)
            if items is None:  # out of time mid-chat: read it whole next time
                finished = False
                break
            if items:
                await _refresh_for(items, soft_deadline)
                async with _lock:
                    before = _pending.get("new", 0)
                    await apply_batch(_batch_of(items), first_run_before, history_before)
                    stored += _pending.get("new", 0) - before
        except (WhatsAppError, StoreFailed) as e:
            refused = isinstance(e, StoreFailed)
            if refused:
                if not await _probe_ok():
                    raise  # the store itself refuses writes: end the pass (the source reads store_failed)
                # The store takes writes but not one of this chat's messages: that chat's problem,
                # not the store's (the failure apply_batch just marked is undone).
                _store["failed_at"] = failed_before
            failures = _catch_up["chat_failures"]
            failures[chat["jid"]] = failures.get(chat["jid"], 0) + 1
            if failures[chat["jid"]] < CATCH_UP_CHAT_TRIES:
                finished = False
                logger.debug(
                    "[MESSAGES] WhatsApp catch-up: a chat failed (%s)",
                    e.code if isinstance(e, WhatsAppError) else "store",
                )
                continue
            # It failed every pass: give up on it, so the pass finishes and the mark moves on.
            _skip("catch_up_refused" if refused else "catch_up_failed")
            _catch_up["given_up"] += 1
            logger.warning(
                "[MESSAGES] WhatsApp catch-up gave up on a chat after %d tries (%s)",
                failures[chat["jid"]],
                "the store refused one of its messages" if refused else "whatsapp-api didn't return it",
            )
        done.add(chat["jid"])
    if stored:
        logger.info("[MESSAGES] WhatsApp catch-up: %d messages the webhook never delivered", stored)
    return stored, finished


async def _chat_items(
    client: httpx.AsyncClient, chat: Dict[str, Any], ref: str, start: str, since: float, soft_deadline: float
) -> Optional[List[Dict[str, Any]]]:
    """One chat's messages since ``since`` (None: out of time before the last page)."""
    timer, now = _expire(chat.get("ephemeral_expiration")), time.time()
    items: List[Dict[str, Any]] = []
    for page in range(CATCH_UP_MAX_PAGES):
        if page and time.monotonic() >= soft_deadline:
            return None
        results = await _call(
            client,
            "GET",
            f"chat/{quote(chat['jid'], safe='@.')}/messages",
            params={"start_time": start, "limit": PAGE, "offset": page * PAGE},
            timeout=CHECK_TIMEOUT,
        )
        data = results.get("data") if isinstance(results, dict) else None
        if not isinstance(data, list):
            break
        for row in data:
            if isinstance(row, dict) and (item := _stored_item(row, ref, timer, now)) and item["at"] >= since:
                items.append(item)
        if len(data) < PAGE:
            break
    else:
        _skip("catch_up_cut")  # more than CATCH_UP_MAX_PAGES pages since the mark: the oldest stay out
    return items


def _batch_of(items: List[Dict[str, Any]]) -> _Batch:
    batch = _Batch()
    batch.items = items
    return batch


async def _advance_through() -> None:
    """While all is well (no catch-up due, nothing failing), everything dated
    before now - THROUGH_LAG has been delivered: move the mark there."""
    global _through_written
    now = time.monotonic()
    if now - _through_written < THROUGH_EVERY:
        return
    _through_written = now
    try:
        await asyncio.to_thread(messages_store.set_cursor, THROUGH_KEY, str(int(time.time() - THROUGH_LAG)))
    except Exception as e:  # noqa: BLE001 — the store's own failure shows elsewhere
        logger.debug("[MESSAGES] WhatsApp delivered-through mark not saved: %s", exc_brief(e))


async def _run_catch_up(client: httpx.AsyncClient, soft_deadline: float) -> int:
    """One catch-up pass if one is due (at most every RETRY_SECONDS while
    failing). Logs a failing catch-up once, and once when it works again."""
    _catch_up["last_try"] = time.monotonic()
    try:
        stored, finished = await catch_up(client, soft_deadline)
    except (WhatsAppError, StoreFailed) as e:
        code = e.code if isinstance(e, WhatsAppError) else "store_failed"
        if not _catch_up["failing"]:
            logger.warning("[MESSAGES] WhatsApp catch-up failed (%s); trying again every minute", code)
        _catch_up["failing"] = True
        return 0
    failed = sum(1 for jid, n in _catch_up["chat_failures"].items() if jid not in _catch_up["done"] and n)
    if not finished and failed:
        # Chats that failed (not just time running out): retry every minute, said once.
        if not _catch_up["failing"]:
            logger.warning("[MESSAGES] WhatsApp catch-up: %d chats failed; trying again every minute", failed)
        _catch_up["failing"] = True
        return stored
    if finished and _catch_up["given_up"]:
        logger.info("[MESSAGES] WhatsApp catch-up finished, %d chats given up", _catch_up["given_up"])
    elif _catch_up["failing"]:
        logger.info("[MESSAGES] WhatsApp catch-up works again")
    _catch_up["failing"] = False
    if finished:
        quiet = _store["failed_at"] is not None and time.monotonic() - _store["failed_at"] >= STORE_QUIET_SECONDS
        if _store_failing() and quiet and await _probe_ok():
            # No message to prove it (a quiet account, or one GOWA no longer holds), but nothing
            # failed for longer than GOWA retries and the store takes writes: up again.
            _store_ok()
        _catch_up.update(due=False, since=None, floor=None, done=set(), chat_failures={}, given_up=0)
    return stored


def _start_catch_up(floor: Optional[float] = None) -> None:
    """A gap to fill, from the delivered-through mark. ``floor``: start no later
    than this (GOWA gave up on deliveries the mark may already have moved past).
    A pass in progress widens to it and reads every chat again."""
    _catch_up["due"] = True
    if floor is None:
        return
    _catch_up["floor"] = floor if _catch_up["floor"] is None else min(_catch_up["floor"], floor)
    if _catch_up["since"] is not None and floor < _catch_up["since"]:
        _catch_up["since"] = floor
    _catch_up["done"] = set()  # newly dropped deliveries can be in chats already read


# ---------------------------------------------------------------------------
# Poll (health + counts) and the periodic check
# ---------------------------------------------------------------------------


_METRIC_RE = re.compile(r'^gowa_webhook_deliveries_total\{result="failure"\}\s+([0-9.eE+]+)\s*$', re.M)
_START_RE = re.compile(r"^process_start_time_seconds\s+([0-9.eE+]+)\s*$", re.M)


def _number(pattern: re.Pattern, text: str) -> Optional[float]:
    match = pattern.search(text)
    try:
        value = float(match.group(1)) if match else None
    except ValueError:
        return None
    return value if value is None or math.isfinite(value) else None


async def _gowa_metrics(text: str) -> None:
    """GOWA's own counters: a rise in failed webhook deliveries means events it
    gave up on (counted ``webhook_dropped``; a catch-up reads them back). Its
    counters start again when whatsapp-api restarts (start time changes): its
    retry queue, chat store and idempotency keys are gone then too (counted as
    a reconnect, ``gowa_restarted``). The last count is kept in the store, so
    deliveries dropped while the orchestrator was down count too."""
    failures = _number(_METRIC_RE, text) or 0.0
    started = _number(_START_RE, text)
    if _device["gowa_failures"] is None:  # first read since this process started: the saved one
        try:
            saved = await asyncio.to_thread(messages_store.get_cursor, GOWA_KEY)
        except Exception:  # noqa: BLE001
            saved = None
        start_s, _, count_s = (saved or "").partition(":")
        if start_s.isdigit() and count_s.isdigit():
            _device["gowa_started"], _device["gowa_failures"] = float(start_s), float(count_s)
    seen, seen_start = _device["gowa_failures"], _device["gowa_started"]
    restarted = seen_start is not None and started is not None and int(started) != int(seen_start)
    if restarted:
        MESSAGES_RECONNECTS_TOTAL.labels(source=SOURCE, reason="gowa_restarted").inc()
        logger.info("[MESSAGES] whatsapp-api restarted: its retry queue and chat store start empty")
        seen = 0.0  # the new process counts from 0
    # Deliveries arrived, so GOWA has counted them: a missing counter moved or was renamed (an image
    # bump). Dropped deliveries go unseen until whatsapp_source reads the new name.
    missing = "gowa_webhook_deliveries_total" not in text and _device["last_event"] is not None
    if missing and not _device["counter_missing_logged"]:
        logger.warning("[MESSAGES] WhatsApp: GOWA's delivery counter is missing from /metrics")
    _device["counter_missing_logged"] = missing
    if seen is not None and failures > seen:
        dropped = int(failures - seen)
        _skip("webhook_dropped", dropped)
        # log-safe: a count
        logger.warning("[MESSAGES] WhatsApp: GOWA gave up delivering %d events; reading them back", dropped)
        _start_catch_up(time.time() - DROP_LOOKBACK)
    if (failures, started) != (seen, seen_start) and started is not None:
        try:
            await asyncio.to_thread(messages_store.set_cursor, GOWA_KEY, f"{int(started)}:{int(failures)}")
        except Exception as e:  # noqa: BLE001 — kept in memory meanwhile
            logger.debug("[MESSAGES] GOWA's delivery count not saved: %s", exc_brief(e))
    _device["gowa_failures"], _device["gowa_started"] = failures, started


async def _check(client: httpx.AsyncClient) -> None:
    """The device's status, then GOWA's metrics. Keeps the verdict: not_linked
    sticks until linked again; a local failure (whatsapp-api down) until the
    next check works; anything else INCONCLUSIVE_LIMIT times in a row is
    check_failed. A device event that arrived while the check waited is newer
    than its answer, and wins."""
    started = time.monotonic()
    _device["last_check"] = started
    try:
        status = await _call(
            client, "GET", f"devices/{quote(settings.whatsapp_device_id, safe='')}/status", timeout=CHECK_TIMEOUT
        )
        if not isinstance(status, dict):
            raise WhatsAppError("bad_response")
    except WhatsAppError as e:
        if e.code == "not_linked":
            _device.update(linked=False, check_error="not_linked", inconclusive=0)
            return
        if e.code in LOCAL_FAILURES or e.code == "bad_password":
            _device["check_error"] = e.code
            return
        _device["inconclusive"] += 1
        if _device["inconclusive"] == 1:
            logger.warning("[MESSAGES] WhatsApp status check failed (%s); trying again every minute", e.code)
        if _device["inconclusive"] >= INCONCLUSIVE_LIMIT:
            _device["check_error"] = "check_failed"
        return
    if _device["event_at"] < started:
        linked, connected = status.get("is_logged_in") is True, status.get("is_connected") is True
        _device.update(linked=linked, connected=connected)
        _device["check_error"] = None if linked else "not_linked"
        if connected:
            _device["down_since"] = None
        elif linked and _device["down_since"] is None:
            _device["down_since"] = started
    elif _device["check_error"] != "not_linked":
        _device["check_error"] = None
    if _device["inconclusive"]:
        logger.info("[MESSAGES] WhatsApp status check works again")
    _device["inconclusive"] = 0
    try:  # its own try: the metrics never change link state
        text = await _call(client, "GET", "metrics", timeout=CHECK_TIMEOUT, raw=True)
    except WhatsAppError as e:
        if _device["metrics_ok"] is not False:
            logger.warning(
                "[MESSAGES] WhatsApp: GOWA's /metrics unreadable (%s): dropped deliveries go unseen until it is",
                e.code,
            )
        _device["metrics_ok"] = False
        return
    if _device["metrics_ok"] is False:
        logger.info("[MESSAGES] WhatsApp: GOWA's /metrics readable again")
    _device["metrics_ok"] = True
    await _gowa_metrics(text)


def _due() -> bool:
    wrong = _device["check_error"] or _device["inconclusive"] or _reason()
    return time.monotonic() - _device["last_check"] >= (RETRY_SECONDS if wrong else CHECK_SECONDS)


def count_lost(event: Optional[Dict[str, Any]] = None) -> None:
    """One webhook event the store kept refusing while it took others (the
    hook stopped GOWA's retries): lost, counted, said. The store takes writes
    (the hook's probe worked), so its failure is cleared, and a catch-up never
    reads the message back (it would only fail again)."""
    _skip("store_failed")
    logger.error("[MESSAGES] WhatsApp: an event the store kept refusing was dropped (lost; the iPhone has it)")
    batch = _Batch()
    if isinstance(event, dict):
        parse_event(batch, event)
    for item in batch.items:
        _lost[item["msg_id"]] = time.monotonic()
    while len(_lost) > LOST_MAX:
        _lost.pop(next(iter(_lost)))
    _store_ok()


async def _probe_ok() -> bool:
    try:
        await asyncio.to_thread(messages_store.write_probe)
    except Exception:  # noqa: BLE001
        return False
    return True


def _store_failing() -> bool:
    failed, ok = _store["failed_at"], _store["ok_at"]
    return failed is not None and (ok is None or ok < failed)


def _reason() -> Optional[str]:
    """Why the source is down right now, or None."""
    now = time.monotonic()
    if _device["check_error"] == "not_linked" or _device["linked"] is False:
        return "not_linked"
    if _device["ban_until"] and time.time() < _device["ban_until"]:
        return "banned"
    if _store_failing():
        return "store_failed"
    refused_at, ok_at = whatsapp_hook.refusal_state()
    if refused_at is not None and (ok_at is None or ok_at < refused_at):
        return "webhook_refused"  # sticky until a delivery is accepted: the secrets differ
    if _device["check_error"]:
        return _device["check_error"]
    if _device["down_since"] is not None and now - _device["down_since"] >= DISCONNECTED_GRACE:
        return "disconnected"
    return None


async def _load_ban() -> None:
    """A ban saved before a restart (once; tried again until the read works)."""
    if _device["ban_loaded"]:
        return
    try:
        value = await asyncio.to_thread(messages_store.get_cursor, BAN_KEY)
    except Exception:  # noqa: BLE001 — the store's own failure shows elsewhere
        return
    _device["ban_loaded"] = True
    if value and value.isdigit() and float(value) > time.time():
        _device["ban_until"] = max(_device["ban_until"] or 0.0, float(value))


async def poll(soft_deadline: Optional[float] = None) -> Dict[str, int]:
    """What the webhook stored since the last run. Raises WhatsAppError while
    the device isn't linked, is banned, the store refuses its events, our
    webhook secret is refused, or it is unreachable or can't be checked."""
    soft_deadline = soft_deadline if soft_deadline is not None else time.monotonic() + 20
    await _load_ban()
    if _store_failing() and not _catch_up["due"]:
        # No event may come to prove the store works again (GOWA gave up on its retries). A
        # probe write that works schedules a catch-up; only a real write, or a catch-up pass that
        # finishes, clears the failure (the probe's own table can work while messages don't).
        try:
            await asyncio.to_thread(messages_store.write_probe)
        except Exception:  # noqa: BLE001 — still failing: the reason below says so
            pass
        else:
            _start_catch_up()
    named = caught = 0
    names_due = _names_loaded_at == float("-inf") or time.monotonic() - _names_loaded_at >= CHECK_SECONDS
    catch_up_due = _catch_up["due"] and time.monotonic() - _catch_up["last_try"] >= (
        RETRY_SECONDS if _catch_up["failing"] else 0
    )
    if _due() or names_due or catch_up_due:
        async with new_client() as client:
            if _due():
                await _check(client)
            ready = _device["check_error"] is None and _device["linked"] is True
            if ready and catch_up_due and time.monotonic() < soft_deadline:
                caught = await _run_catch_up(client, soft_deadline)
            if ready and names_due and time.monotonic() < soft_deadline and await refresh_names(client, soft_deadline):
                named = await rename_threads()
    if reason := _reason():
        raise WhatsAppError(reason)
    if not _catch_up["due"] and _device["linked"] is True:
        await _advance_through()
    out = dict(_pending)
    _pending.clear()
    out["named"] = out.get("named", 0) + named
    if caught:
        out["caught_up"] = caught
    return out


def status() -> Dict[str, Any]:
    """The device in detail, for the owner's ``/api/messages/status`` (never
    the phone's): no content, no number."""
    now = time.monotonic()
    last = _device["last_event"]
    ban = _device["ban_until"]
    refused_at, _ = whatsapp_hook.refusal_state()
    return {
        "linked": _device["linked"],
        "connected": _device["connected"],
        "reason": _reason(),
        "last_event_age_s": int(now - last) if last is not None else None,
        "ban_ends_in_s": int(ban - time.time()) if ban and ban > time.time() else None,
        "store_failing": _store_failing(),
        "last_webhook_refused_age_s": int(now - refused_at) if refused_at is not None else None,
        "inconclusive_checks": _device["inconclusive"],
        "catch_up_due": _catch_up["due"],
        "catch_up_failing": _catch_up["failing"],
        "metrics_readable": _device["metrics_ok"],
        "waiting_edits_deletes": len(_waiting),
    }


# ---------------------------------------------------------------------------
# Send
# ---------------------------------------------------------------------------


def recipient(ref: str) -> str:
    """The chat JID of a thread ref. Raises WhatsAppError("send_failed") on a ref it can't name."""
    kind, _, jid = ref.partition(":")
    if (kind == "dm" and _PERSON_RE.fullmatch(jid)) or (kind == "group" and _GROUP_RE.fullmatch(jid)):
        return jid
    raise WhatsAppError("send_failed")


async def send(client: httpx.AsyncClient, ref: str, body: str, key: str) -> Optional[str]:
    """Send ``body`` to the thread ``ref``. ``key``: the reply's row id (GOWA's
    Idempotency-Key). Returns ``me:<id>`` (the message's id in the store).
    Raises WhatsAppError; a code outside ``DEFINITE_SEND_FAILURES`` means it
    may still have gone out."""
    to = recipient(ref)
    await _load_ban()  # a reply right after a restart, before the first poll
    if _device["ban_until"] and time.time() < _device["ban_until"]:
        raise WhatsAppError("banned")
    timer = await asyncio.to_thread(messages_store.thread_timer, SOURCE, ref)
    payload: Dict[str, Any] = {"phone": to, "message": body}
    if ref.startswith("group:") and timer == 0:
        # A group's timer is known here only from the owner's own messages: 0 may mean "not seen
        # yet", so GOWA's own (from members' messages and the history sync) applies.
        pass
    elif timer in TIMERS:
        payload["duration"] = timer  # explicit: GOWA's memory of a DM's timer can be stale
    else:
        # log-safe: a number of seconds
        logger.warning("[MESSAGES] WhatsApp reply: chat timer %ss isn't one GOWA sends; sent without one", timer)
    try:
        data = await _call(
            client,
            "POST",
            "send/message",
            body=payload,
            headers={"Idempotency-Key": key},
            timeout=SEND_TIMEOUT,
            refused="send_failed",
        )
    except WhatsAppError as e:
        if e.code == "bad_response":
            return None  # a 2xx whose body didn't parse: WhatsApp took it
        raise
    wa_id = _msg_id(data.get("message_id")) if isinstance(data, dict) else None
    return f"me:{wa_id}" if wa_id else None


def reset_for_tests() -> None:
    global _own_jid, _names_loaded_at, _names_failing, _lock, _through_written, _names_tried_at
    _pending.clear()
    _waiting.clear()
    _contacts.clear()
    _groups.clear()
    _device.update(
        linked=None,
        connected=None,
        down_since=None,
        ban_until=None,
        ban_loaded=False,
        check_error=None,
        inconclusive=0,
        last_check=float("-inf"),
        event_at=float("-inf"),
        last_event=None,
        gowa_failures=None,
        gowa_started=None,
        metrics_ok=None,
        counter_missing_logged=False,
    )
    _store.update(failed_at=None, ok_at=None, logged_at=None)
    _catch_up.update(
        due=True,
        since=None,
        floor=None,
        done=set(),
        chat_failures={},
        given_up=0,
        failing=False,
        last_try=float("-inf"),
    )
    _lost.clear()
    _through_written = float("-inf")
    _own_jid = None
    _names_loaded_at = float("-inf")
    _names_tried_at = float("-inf")
    _names_failing = False
    _lock = asyncio.Lock()
