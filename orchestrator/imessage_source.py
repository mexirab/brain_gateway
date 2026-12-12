"""iMessage for the Light Phone's Comms app, through BlueBubbles Server.

BlueBubbles runs on the owner's always-on Mac mini, signed in to his Apple ID
in Messages, with its **Private API off** (no SIP changes). Plain send and
receive is all it can do then, and all this module asks of it. Jupiter only
ever calls out to the Mac (``BLUEBUBBLES_URL``, a private address:
``config.validate_messages_config``):

- **Poll** (``jobs_messages``, every ``MESSAGES_POLL_SECONDS``): BlueBubbles
  always sorts ``message/query`` by ``dateCreated`` (a client can't change
  it), while chat.db's ROWID is the only thing that grows with arrival. So the
  poll walks **ROWID windows**: ``message.ROWID > :lo AND message.ROWID <=
  :hi`` with ``hi - lo <= PAGE`` and ``limit = PAGE``, so each answer is the
  whole window whatever its date order, and the cursor moves to the highest
  ROWID stored. An empty window moves on only if a message exists past it
  (``_exists_after``), so a ROWID the Mac hasn't used yet is never skipped. A
  window that comes back full while wider than PAGE is retried narrower.
  Each window is stored and the cursor saved before the next one, so a slow
  Mac or a timeout keeps what was done; a run stops at its soft deadline and
  the next run goes on from there.
- **First run**: the newest ``BACKFILL_CAP`` messages of the last
  ``IMESSAGE_BACKFILL_HOURS`` (``sort: DESC``), marked read; the cursor starts
  at their highest ROWID.
- ``with: ["chat", "attachment"]``: BlueBubbles includes a message's
  attachment list only when asked (nothing is downloaded), and strips the
  U+FFFC placeholder from the text, so without it a photo with no caption
  would arrive as an empty message.
- **Send**: ``POST /api/v1/message/text {chatGuid, message, tempGuid,
  method: "apple-script"}``. BlueBubbles needs a tempGuid for AppleScript sends
  and answers with the sent message, whose guid lets the store fold the poll's
  echo into the reply row.
- **Names**: ``POST /api/v1/contact/query {addresses}`` (the Mac's Contacts).
  Hits and misses are cached in RAM, so an unknown number isn't asked about on
  every poll. Without a name the address is shown. Matching compares the
  whole number (a NANP ``1`` prefix aside), so a foreign number that shares
  the last 10 digits never takes a contact's name.

Why polling, not webhooks: BlueBubbles' webhooks carry no signature, so an
inbound endpoint would take anyone on the network at their word. Polling needs
no port on Jupiter.

Skipped: tapbacks (``associatedMessageGuid``), group events (``itemType`` ≠ 0)
and messages with neither text nor attachments (``bgw_messages_skipped_total``
counts each kind, so a change in BlueBubbles' answers shows). Marking a chat
read on the Mac needs the Private API, so read state lives in Jess's store.

Security: the server password travels as the ``guid`` query parameter (the
only way BlueBubbles takes it): httpx/httpcore never log URLs here
(``log_config.quiet_url_logging_libs``), the setting ends in ``_password`` so
``redaction`` scrubs it, its alphabet needs no URL encoding (config), proxy
variables are ignored (``trust_env=False``), redirects are refused, and
failures are logged as codes. Logs: counts, codes, id prefixes. Never text,
names, addresses or chat ids.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

from orchestrator import messages_store
from orchestrator.config import settings
from orchestrator.metrics import MESSAGES_CONTACT_LOOKUPS_TOTAL, MESSAGES_SKIPPED_TOTAL

logger = logging.getLogger(__name__)

SOURCE = "imessage"
PAGE = 100
MAX_WINDOW = 25_600  # widest ROWID window when stepping over a gap (deleted messages)
BACKFILL_CAP = 500
GROUP_STYLE = 43  # chat.style: 43 = group, 45 = one-to-one
NAME_TTL_SECONDS = 24 * 3600
NAME_RETRY_SECONDS = 600  # after a failed contact lookup
RENAME_SWEEP_SECONDS = 600  # how often threads still named by number are looked up again
MAX_LOOKUP = 50  # addresses per contact query
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
SEND_TIMEOUT = httpx.Timeout(45.0, connect=5.0)  # an AppleScript send waits for Messages
ATTACHMENT = "[attachment]"
WITH = ["chat", "attachment"]
_OBJECT_REPLACEMENT = "￼"  # where an attachment sits in the text (older servers keep it)
# Failures after which a send certainly did not go out; any other (timeout, a
# dropped connection mid-answer, a 5xx while Messages was sending) may have.
DEFINITE_SEND_FAILURES = frozenset({"unreachable", "bad_password", "throttled", "http_3xx", "http_4xx", "send_failed"})

# The window width carried from one run to the next: a slow Mac that only gets
# a window or two per run still crosses a wide gap in a few runs.
_carry_size = 0

# address → (expires monotonic, name or None)
_names: Dict[str, Tuple[float, Optional[str]]] = {}
_last_rename_sweep = -1e9
_lookups_failing = False


class BlueBubblesError(Exception):
    """A BlueBubbles call failed. ``code`` is safe to log and to show."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def configured() -> bool:
    return bool(
        settings.messages_enabled
        and settings.imessage_enabled
        and settings.bluebubbles_url
        and settings.bluebubbles_password
    )


def new_client() -> httpx.AsyncClient:
    # trust_env=False: an HTTP(S)_PROXY in the container must never see the
    # password or the messages (same as media_maker / research_helper).
    return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, trust_env=False)


async def _call(
    client: httpx.AsyncClient, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: Any = None
) -> Dict[str, Any]:
    url = f"{settings.bluebubbles_url.rstrip('/')}/api/v1/{path}"
    try:
        resp = await client.request(
            method,
            url,
            params={"guid": settings.bluebubbles_password},
            json=body,
            timeout=timeout or TIMEOUT,
        )
    except httpx.TimeoutException as e:
        raise BlueBubblesError("timeout") from e
    except httpx.ConnectError as e:
        raise BlueBubblesError("unreachable") from e
    except httpx.HTTPError as e:
        raise BlueBubblesError("transport_error") from e
    if resp.status_code == 401:
        raise BlueBubblesError("bad_password")
    if resp.status_code == 429:
        raise BlueBubblesError("throttled")
    if resp.status_code >= 300:
        raise BlueBubblesError(f"http_{resp.status_code // 100}xx")
    try:
        data = resp.json()
    except ValueError as e:
        raise BlueBubblesError("bad_response") from e
    if not isinstance(data, dict):
        raise BlueBubblesError("bad_response")
    return data


async def ping(client: httpx.AsyncClient) -> bool:
    data = await _call(client, "GET", "ping")
    return data.get("data") == "pong"


# ---------------------------------------------------------------------------
# Messages → store items
# ---------------------------------------------------------------------------


def address_from_ref(ref: str) -> Optional[str]:
    """The other side's address of a one-to-one chat guid
    (``iMessage;-;+15551234567`` → ``+15551234567``)."""
    if ";-;" in ref:
        address = ref.split(";-;", 1)[1].strip()
        return address or None
    return None


def _text_of(message: Dict[str, Any]) -> Optional[str]:
    raw = message.get("text")
    words = raw.replace(_OBJECT_REPLACEMENT, " ").strip() if isinstance(raw, str) else ""
    has_attachments = bool(message.get("attachments"))
    if not words:
        return ATTACHMENT if has_attachments else None
    return f"{words} {ATTACHMENT}" if has_attachments else words


def to_items(messages: Iterable[Any]) -> List[Dict[str, Any]]:
    """BlueBubbles messages → ``messages_store.ingest`` items (names resolved later)."""
    items: List[Dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("associatedMessageGuid"):
            MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason="tapback").inc()
            continue
        if (m.get("itemType") or 0) != 0:
            MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason="event").inc()
            continue
        guid = m.get("guid")
        chats = m.get("chats")
        if not isinstance(guid, str) or not guid or not isinstance(chats, list) or not chats:
            MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason="malformed").inc()
            continue
        chat = chats[0] if isinstance(chats[0], dict) else {}
        ref = chat.get("guid")
        if not isinstance(ref, str) or not ref:
            MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason="malformed").inc()
            continue
        words = _text_of(m)
        if words is None:
            MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason="empty").inc()
            continue
        is_group = chat.get("style") == GROUP_STYLE or ";+;" in ref
        handle = m.get("handle") if isinstance(m.get("handle"), dict) else {}
        address = handle.get("address") if isinstance(handle.get("address"), str) else None
        from_me = bool(m.get("isFromMe"))
        created = m.get("dateCreated")
        at = created / 1000.0 if isinstance(created, (int, float)) and not isinstance(created, bool) else None
        group_name = chat.get("displayName") if isinstance(chat.get("displayName"), str) else None
        items.append(
            {
                "thread_ref": ref,
                "thread_name": (group_name or None) if is_group else (address_from_ref(ref) or address),
                "is_group": is_group,
                "msg_id": guid,
                "from_me": from_me,
                # One-to-one: the thread's name says who. A group: who said it.
                "sender": address if is_group and not from_me else None,
                "text": words,
                "at": at,  # the store makes a missing or absurd time "now"
            }
        )
    return items


# ---------------------------------------------------------------------------
# Contact names
# ---------------------------------------------------------------------------


def _norm(address: str) -> str:
    """A comparable form: an email lowercased; a North American number as its
    10 digits (``+1``, ``1`` + 10 or a bare 10); any other ``+`` number as
    ``+`` and all its digits, so ``+46 8 555 1234`` never equals a contact's
    ``(468) 555-1234``."""
    address = address.strip().lower()
    if "@" in address:
        return address
    digits = re.sub(r"\D", "", address)
    if not digits:
        return address
    if address.startswith("+"):
        return digits[1:] if digits.startswith("1") and len(digits) == 11 else "+" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return digits


def _contact_name(contact: Dict[str, Any]) -> Optional[str]:
    name = contact.get("displayName")
    if not isinstance(name, str) or not name.strip():
        parts = [contact.get(k) for k in ("firstName", "lastName")]
        name = " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
    return name.strip() or None


def _contact_addresses(contact: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for field in ("phoneNumbers", "emails", "addresses"):
        entries = contact.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            value = entry.get("address") if isinstance(entry, dict) else entry
            if isinstance(value, str) and value.strip():
                out.append(value)
    return out


async def contact_names(client: httpx.AsyncClient, addresses: Iterable[str]) -> Dict[str, str]:
    """``address → contact name`` for the addresses the Mac's Contacts knows.
    Never raises: a failed lookup shows addresses (and is retried later)."""
    global _lookups_failing
    now = time.monotonic()
    wanted = {a for a in addresses if a}
    unknown = [a for a in wanted if a not in _names or _names[a][0] < now][:MAX_LOOKUP]
    if unknown:
        try:
            data = await _call(client, "POST", "contact/query", {"addresses": unknown})
            found: Dict[str, str] = {}
            for contact in data.get("data") or []:
                if not isinstance(contact, dict):
                    continue
                name = _contact_name(contact)
                if name:
                    for value in _contact_addresses(contact):
                        found.setdefault(_norm(value), name)
            for a in unknown:
                _names[a] = (now + NAME_TTL_SECONDS, found.get(_norm(a)))
            MESSAGES_CONTACT_LOOKUPS_TOTAL.labels(source=SOURCE, result="ok").inc()
            if _lookups_failing:
                logger.info("[MESSAGES] iMessage contact lookups work again")
            _lookups_failing = False
        except BlueBubblesError as e:
            MESSAGES_CONTACT_LOOKUPS_TOTAL.labels(source=SOURCE, result="error").inc()
            if not _lookups_failing:
                # Usually BlueBubbles lost the Contacts permission: threads show numbers.
                logger.warning("[MESSAGES] iMessage contact lookup failed (%s); threads show addresses", e.code)
            _lookups_failing = True
            for a in unknown:
                _names[a] = (now + NAME_RETRY_SECONDS, _names.get(a, (0.0, None))[1])
        if len(_names) > 5000:
            for stale in [a for a, (exp, _) in _names.items() if exp < now]:
                del _names[stale]
    return {a: name for a in wanted if (name := _names.get(a, (0.0, None))[1])}


async def _name_items(client: httpx.AsyncClient, items: List[Dict[str, Any]]) -> None:
    addresses = {i["thread_name"] for i in items if not i["is_group"] and i["thread_name"]}
    addresses |= {i["sender"] for i in items if i["sender"]}
    if not addresses:
        return
    names = await contact_names(client, addresses)
    for i in items:
        if not i["is_group"] and i["thread_name"] in names:
            i["thread_name"] = names[i["thread_name"]]
        if i["sender"] in names:
            i["sender"] = names[i["sender"]]


async def _name_old_threads(client: httpx.AsyncClient) -> int:
    """Name one-to-one threads still shown as an address (a contact added
    since). At most every RENAME_SWEEP_SECONDS: it decrypts every such thread."""
    global _last_rename_sweep
    if time.monotonic() - _last_rename_sweep < RENAME_SWEEP_SECONDS:
        return 0
    _last_rename_sweep = time.monotonic()
    pending = await asyncio.to_thread(messages_store.refs_without_names, SOURCE)
    by_address: Dict[str, List[str]] = {}
    for tid, ref in pending:
        if address := address_from_ref(ref):
            by_address.setdefault(address, []).append(tid)  # iMessage;-;x and SMS;-;x: two threads
    if not by_address:
        return 0
    now = time.monotonic()
    due = [a for a in by_address if a not in _names or _names[a][0] < now]
    if not due:
        return 0
    names = await contact_names(client, due)
    named = 0
    for address, name in names.items():
        for tid in by_address[address]:
            await asyncio.to_thread(messages_store.set_thread_name, tid, name)
            named += 1
    return named


# ---------------------------------------------------------------------------
# Poll
# ---------------------------------------------------------------------------


CURSOR_CHECK_SECONDS = 600
REPLACED_SLACK_SECONDS = 900
_last_cursor_check = -1e9


async def _cursor_ahead(client: httpx.AsyncClient, cursor: int) -> Optional[float]:
    """Caught up, but is the cursor even on this database? A replaced Mac or
    a rebuilt chat.db starts its ROWIDs again, below the stored cursor, and
    every poll would find "nothing new" for ever. At most every
    CURSOR_CHECK_SECONDS. A replaced database looks like: the newest message
    has a lower ROWID than the cursor, a guid the store has never seen, and a
    date after the cursor last moved but not in the future (a Send Later
    message or a fast clock is dated ahead of when it was written: proves
    nothing). Returns when the cursor last moved (the re-backfill keeps what
    arrived after that unread), or None."""
    global _last_cursor_check
    if time.monotonic() - _last_cursor_check < CURSOR_CHECK_SECONDS:
        return None
    _last_cursor_check = time.monotonic()
    newest = await _page(client, {"sort": "DESC", "limit": 1})
    if not newest:
        return None
    rowid, created, guid = _rowid(newest[0]), newest[0].get("dateCreated"), newest[0].get("guid")
    saved_at = await asyncio.to_thread(messages_store.cursor_updated_at, SOURCE)
    if rowid is None or rowid >= cursor or not isinstance(created, (int, float)) or not saved_at:
        return None
    dated = created / 1000.0
    # 15 min of slack after the cursor moved (clock skew between Mac and Jupiter,
    # a sender's fast clock); a replaced database still shows within a few checks.
    if not saved_at + REPLACED_SLACK_SECONDS < dated <= time.time() + 60:
        return None
    if not isinstance(guid, str) or await asyncio.to_thread(messages_store.has_message, SOURCE, guid):
        return None  # a row we already have: same database
    logger.error(
        "[MESSAGES] iMessage cursor %d is past the Mac's newest row (%d): its Messages database was"
        " replaced; starting over with a backfill",
        cursor,
        rowid,
    )
    MESSAGES_SKIPPED_TOTAL.labels(source=SOURCE, reason="cursor_reset").inc()
    return saved_at


def _rowid(m: Dict[str, Any]) -> Optional[int]:
    rowid = m.get("originalROWID")
    return rowid if isinstance(rowid, int) and not isinstance(rowid, bool) else None


def _max_rowid(rows: Iterable[Dict[str, Any]]) -> Optional[int]:
    ids = [r for r in (_rowid(m) for m in rows) if r is not None]
    return max(ids) if ids else None


async def _page(client: httpx.AsyncClient, body: Dict[str, Any]) -> List[Dict[str, Any]]:
    data = await _call(client, "POST", "message/query", body)
    page = data.get("data")
    if not isinstance(page, list):
        raise BlueBubblesError("bad_response")
    rows = [m for m in page if isinstance(m, dict)]
    if rows and _max_rowid(rows) is None:
        # No row ids: the cursor could never move. Better loud than looping.
        raise BlueBubblesError("bad_response")
    return rows


async def _window(client: httpx.AsyncClient, lo: int, hi: int) -> List[Dict[str, Any]]:
    where = [
        {
            "statement": "message.ROWID > :startRowId AND message.ROWID <= :endRowId",
            "args": {"startRowId": lo, "endRowId": hi},
        }
    ]
    rows = await _page(client, {"with": WITH, "where": where, "sort": "ASC", "limit": PAGE})
    # Never trust the server to keep to the window: a BlueBubbles that ignored
    # `where` would hand back years-old history (and, filtered out, look like
    # an endless gap to step over). Rows outside it: refused, loudly.
    if any((r := _rowid(m)) is None or not lo < r <= hi for m in rows):
        raise BlueBubblesError("bad_response")
    return rows


async def _exists_after(client: httpx.AsyncClient, rowid: int) -> bool:
    where = [{"statement": "message.ROWID > :startRowId", "args": {"startRowId": rowid}}]
    rows = await _page(client, {"where": where, "limit": 1})
    if any((r := _rowid(m)) is None or r <= rowid for m in rows):
        raise BlueBubblesError("bad_response")  # `where` ignored: don't step anywhere
    return bool(rows)


async def _store(
    client: httpx.AsyncClient, rows: List[Dict[str, Any]], history_before: Optional[float]
) -> Dict[str, int]:
    items = to_items(rows)
    if not items:
        return {}
    await _name_items(client, items)
    return await asyncio.to_thread(messages_store.ingest, SOURCE, items, history_before)


def _history_before(last_progress: Optional[float]) -> float:
    """Messages dated before this are history arriving late (a Mac still
    syncing iCloud) and are stored read: older than the backfill window *and*
    than the last time a poll stored something, so the poller's own backlog
    after an outage (dated after that) stays unread."""
    cut = time.time() - settings.imessage_backfill_hours * 3600
    return min(cut, last_progress - 300) if last_progress else cut


async def _first_run(client: httpx.AsyncClient, read_before: Optional[float] = None) -> Dict[str, int]:
    """The newest messages of the backfill window; the cursor starts at their
    highest ROWID (or the newest message's, if none). A real first run marks
    everything read (history, not news). After a replaced database
    (``read_before`` = when the cursor last moved) only messages dated before
    that are history: what arrived since stays unread, and threads keep the
    read state they had."""
    after_ms = int((time.time() - settings.imessage_backfill_hours * 3600) * 1000)
    rows = await _page(client, {"with": WITH, "sort": "DESC", "after": after_ms, "limit": BACKFILL_CAP})
    cursor = _max_rowid(rows)
    if cursor is None:
        newest = await _page(client, {"sort": "DESC", "limit": 1})
        cursor = _max_rowid(newest) or 0
    result = await _store(client, rows, read_before)
    if read_before is None:
        await asyncio.to_thread(messages_store.mark_all_read, SOURCE)
    await asyncio.to_thread(messages_store.set_cursor, SOURCE, str(cursor))
    return {
        "fetched": len(rows),
        "new": 0,
        "incoming": 0,
        "unread": 0,  # history, not news: no wake (jobs_messages)
        "matched": 0,
        "removed": result.get("removed", 0),
        "revived": result.get("revived", 0),
        "backfill": result.get("new", 0),
    }


async def poll(client: httpx.AsyncClient, soft_deadline: Optional[float] = None) -> Dict[str, int]:
    """Fetch what's new since the cursor, window by window, and store it.

    ``soft_deadline`` (monotonic): no new window is started after it; what was
    stored so far is kept and the cursor saved, the next run goes on. Raises
    BlueBubblesError (progress up to the failing window is kept).
    """
    soft_deadline = soft_deadline if soft_deadline is not None else time.monotonic() + 20
    cursor = await asyncio.to_thread(messages_store.get_cursor, SOURCE)
    if not (cursor and cursor.isdigit()):
        out = await _first_run(client)
        out["named"] = await _name_old_threads(client)
        return out
    lo = int(cursor)
    saved = lo
    history_before = _history_before(await asyncio.to_thread(messages_store.cursor_updated_at, SOURCE))
    global _carry_size
    out = {
        "fetched": 0,
        "new": 0,
        "incoming": 0,
        "unread": 0,
        "matched": 0,
        "confirmed": 0,
        "old": 0,
        "removed": 0,
        "revived": 0,
        "backfill": 0,
    }
    size = _carry_size or PAGE
    try:
        first = True
        recheck = False
        # At least one window per run, and a pending re-read always happens
        # (else a slow Mac could leave a gap un-stepped for ever).
        while first or recheck or time.monotonic() < soft_deadline:
            first = False
            hi = lo + size
            rows = await _window(client, lo, hi)
            if len(rows) >= PAGE and size > PAGE:
                size = max(PAGE, size // 4)  # maybe incomplete: narrow and ask again
                continue
            if rows:
                result = await _store(client, rows, history_before)
                out["fetched"] += len(rows)
                for k in ("new", "incoming", "unread", "matched", "confirmed", "old", "removed", "revived"):
                    out[k] = out.get(k, 0) + result.get(k, 0)
                lo = max(lo, _max_rowid(rows) or lo)
                size, recheck = PAGE, False
            elif recheck:
                # Still empty after a row past hi was seen: a real gap (deleted
                # messages). Rows past hi existed before this read began, so
                # nothing new can land inside (lo, hi] any more: step over it.
                lo, size, recheck = hi, min(size * 4, MAX_WINDOW), False
            elif await _exists_after(client, hi):
                # The empty read and this one are two snapshots: rows may have
                # landed in the window in between. Read it once more first.
                recheck = True
                continue
            else:
                if (moved_at := await _cursor_ahead(client, lo)) is not None:
                    reset = await _first_run(client, read_before=moved_at)
                    out["backfill"] = reset["backfill"]
                    out["removed"] += reset["removed"]
                    out["revived"] += reset["revived"]
                    lo = saved = int(await asyncio.to_thread(messages_store.get_cursor, SOURCE) or 0)
                break  # caught up
            await asyncio.to_thread(messages_store.set_cursor, SOURCE, str(lo))
            saved = lo
    finally:
        _carry_size = size
        if lo != saved:  # a window was stored, then the next one failed
            await asyncio.to_thread(messages_store.set_cursor, SOURCE, str(lo))
    # The rename sweep only with time to spare: a slow contact lookup must not
    # turn a run that stored everything into a poll_timeout.
    out["named"] = await _name_old_threads(client) if time.monotonic() < soft_deadline else 0
    return out


# ---------------------------------------------------------------------------
# Send
# ---------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_outgoing(value: str) -> str:
    """The reply as sent and stored: control characters (but newlines and
    tabs) removed, then the store's own cleaning (``messages_store.clean_text``,
    NFC), so the reply and the echo the poll brings back compare equal."""
    return messages_store.clean_text(_CONTROL.sub("", value)).strip()


async def send(client: httpx.AsyncClient, ref: str, body: str, temp_guid: str) -> Optional[str]:
    """Send ``body`` to the chat ``ref``. Returns the sent message's guid when
    BlueBubbles reports it. Raises BlueBubblesError; a code outside
    ``DEFINITE_SEND_FAILURES`` means it may still have gone out."""
    data = await _call(
        client,
        "POST",
        "message/text",
        {"chatGuid": ref, "message": body, "tempGuid": temp_guid, "method": "apple-script"},
        timeout=SEND_TIMEOUT,
    )
    if data.get("error"):
        raise BlueBubblesError("send_failed")
    sent = data.get("data") if isinstance(data.get("data"), dict) else {}
    if sent.get("error"):
        raise BlueBubblesError("send_failed")
    guid = sent.get("guid")
    return guid if isinstance(guid, str) and guid else None


def reset_for_tests() -> None:
    global _last_rename_sweep, _lookups_failing, _last_cursor_check, _carry_size
    _carry_size = 0
    _names.clear()
    _last_rename_sweep = -1e9
    _last_cursor_check = -1e9
    _lookups_failing = False
