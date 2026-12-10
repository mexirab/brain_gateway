"""iMessage for the Light Phone's Messages screen, through BlueBubbles Server.

BlueBubbles runs on the owner's always-on Mac mini, signed in to his Apple ID
in Messages, with its **Private API off** (no SIP changes). Plain send and
receive is all it can do then, and all this module asks of it. Jupiter only
ever calls out to the Mac over the LAN (``BLUEBUBBLES_URL``, a private address:
``config.validate_messages_config``):

- **Poll** (every ``MESSAGES_POLL_SECONDS``, ``jobs_messages``):
  ``POST /api/v1/message/query`` with ``where message.ROWID > :startRowId``
  (BlueBubbles checks where-clauses against its own small grammar),
  ``with: ["chat"]``, ``sort: ASC``, 100 a page, paged by offset until a short
  page (at most ``MAX_PER_POLL`` a run). The cursor is the highest ROWID seen:
  chat.db's row id only grows, unlike ``dateCreated``. The first run reads the
  last ``IMESSAGE_BACKFILL_HOURS`` by date (``after``, epoch ms) instead, and
  that backfill starts out read.
- **Send**: ``POST /api/v1/message/text`` ``{chatGuid, message, tempGuid,
  method: "apple-script"}``. BlueBubbles needs a tempGuid for AppleScript sends
  and answers with the sent message, whose guid lets the store fold the poll's
  echo into the reply row.
- **Names**: ``POST /api/v1/contact/query {addresses}`` (the Mac's Contacts).
  Hits and misses are cached in RAM, so an unknown number isn't asked about on
  every poll. Without a name the address is shown.

Why polling, not webhooks: BlueBubbles' webhooks carry no signature, so an
inbound endpoint would take anyone on the network at their word. Polling needs
no port on Jupiter.

Skipped: tapbacks (``associatedMessageGuid``), group events (``itemType`` ≠ 0)
and messages with neither text nor attachments. Attachments are never
downloaded; they show as ``[attachment]``. Marking a chat read on the Mac
needs the Private API, so read state lives in Jess's store only.

Security: the server password travels as the ``guid`` query parameter (the
only way BlueBubbles takes it). httpx/httpcore never log URLs here
(``log_config.quiet_url_logging_libs``), the setting name ends in
``_password`` so ``redaction`` scrubs it from any log record, failures are
logged as codes (``BlueBubblesError.code``), and redirects are refused.
Logs: counts, codes, id prefixes. Never text, names, addresses or chat ids.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Optional

import httpx

from orchestrator import messages_store
from orchestrator.config import settings

logger = logging.getLogger(__name__)

SOURCE = "imessage"
PAGE = 100
MAX_PER_POLL = 1000
BACKFILL_CAP = 500
GROUP_STYLE = 43  # chat.style: 43 = group, 45 = one-to-one
NAME_TTL_SECONDS = 24 * 3600
NAME_RETRY_SECONDS = 600  # after a failed contact lookup
MAX_LOOKUP = 50  # addresses per contact query
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
SEND_TIMEOUT = httpx.Timeout(45.0, connect=5.0)  # an AppleScript send waits for Messages
ATTACHMENT = "[attachment]"
_OBJECT_REPLACEMENT = "\ufffc"  # where an attachment sits in the text

# address → (expires monotonic, name or None)
_names: Dict[str, tuple] = {}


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
    return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False)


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
    except httpx.HTTPError as e:
        raise BlueBubblesError("unreachable") from e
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
        if m.get("associatedMessageGuid") or (m.get("itemType") or 0) != 0:
            continue  # a tapback or a group event (rename, added, left)
        guid = m.get("guid")
        chats = m.get("chats")
        if not isinstance(guid, str) or not guid or not isinstance(chats, list) or not chats:
            continue
        chat = chats[0] if isinstance(chats[0], dict) else {}
        ref = chat.get("guid")
        if not isinstance(ref, str) or not ref:
            continue
        words = _text_of(m)
        if words is None:
            continue
        is_group = chat.get("style") == GROUP_STYLE or ";+;" in ref
        handle = m.get("handle") if isinstance(m.get("handle"), dict) else {}
        address = handle.get("address") if isinstance(handle.get("address"), str) else None
        from_me = bool(m.get("isFromMe"))
        created = m.get("dateCreated")
        at = created / 1000.0 if isinstance(created, (int, float)) and created > 0 else time.time()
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
                "at": at,
            }
        )
    return items


# ---------------------------------------------------------------------------
# Contact names
# ---------------------------------------------------------------------------


def _norm(address: str) -> str:
    """A comparable form: an email lowercased, a phone number's last 10 digits."""
    address = address.strip().lower()
    if "@" in address:
        return address
    digits = re.sub(r"\D", "", address)
    return digits[-10:] if len(digits) >= 7 else address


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
    """``address → contact name`` for the addresses the Mac's Contacts knows."""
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
        except BlueBubblesError as e:
            logger.debug("[MESSAGES] iMessage contact lookup failed: %s", e.code)
            for a in unknown:
                _names[a] = (now + NAME_RETRY_SECONDS, _names.get(a, (0, None))[1])
        if len(_names) > 5000:
            for stale in [a for a, (exp, _) in _names.items() if exp < now]:
                del _names[stale]
    return {a: _names[a][1] for a in wanted if a in _names and _names[a][1]}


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
    """Name one-to-one threads still shown as an address (a contact added since)."""
    pending = await asyncio.to_thread(messages_store.refs_without_names, SOURCE)
    by_address = {address_from_ref(ref): tid for tid, ref in pending if address_from_ref(ref)}
    if not by_address:
        return 0
    now = time.monotonic()
    due = [a for a in by_address if a not in _names or _names[a][0] < now]
    if not due:
        return 0
    names = await contact_names(client, due)
    for address, name in names.items():
        await asyncio.to_thread(messages_store.set_thread_name, by_address[address], name)
    return len(names)


# ---------------------------------------------------------------------------
# Poll + send
# ---------------------------------------------------------------------------


async def _query(client: httpx.AsyncClient, body: Dict[str, Any], cap: int) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    offset = 0
    while offset < cap:
        data = await _call(client, "POST", "message/query", {**body, "limit": PAGE, "offset": offset})
        page = data.get("data")
        if not isinstance(page, list):
            raise BlueBubblesError("bad_response")
        rows.extend(m for m in page if isinstance(m, dict))
        offset += len(page)
        if len(page) < PAGE:
            break
    return rows


def _max_rowid(rows: Iterable[Dict[str, Any]], start: Optional[int]) -> Optional[int]:
    best = start
    for m in rows:
        rowid = m.get("originalROWID")
        if isinstance(rowid, int) and not isinstance(rowid, bool) and (best is None or rowid > best):
            best = rowid
    return best


async def poll(client: httpx.AsyncClient) -> Dict[str, int]:
    """Fetch what's new since the cursor and store it. Raises BlueBubblesError."""
    cursor = await asyncio.to_thread(messages_store.get_cursor, SOURCE)
    start = int(cursor) if cursor and cursor.isdigit() else None
    first_run = start is None
    if first_run:
        after_ms = int((time.time() - settings.imessage_backfill_hours * 3600) * 1000)
        rows = await _query(client, {"with": ["chat"], "sort": "ASC", "after": after_ms}, BACKFILL_CAP)
    else:
        where = [{"statement": "message.ROWID > :startRowId", "args": {"startRowId": start}}]
        rows = await _query(client, {"with": ["chat"], "sort": "ASC", "where": where}, MAX_PER_POLL)
        if len(rows) >= MAX_PER_POLL:
            logger.warning("[MESSAGES] iMessage poll hit its cap (%d); the rest comes next poll", MAX_PER_POLL)
    new_cursor = _max_rowid(rows, start)
    if new_cursor is None:
        # First run and nothing in the backfill window: start after the newest message.
        data = await _call(client, "POST", "message/query", {"sort": "DESC", "limit": 1})
        newest = data.get("data") if isinstance(data.get("data"), list) else []
        new_cursor = _max_rowid(newest, None) or 0
    items = to_items(rows)
    if items:
        await _name_items(client, items)
    result = await asyncio.to_thread(messages_store.ingest, SOURCE, items) if items else {}
    if first_run:
        # History, not news: the backfill starts out read.
        await asyncio.to_thread(messages_store.mark_all_read, SOURCE)
    await asyncio.to_thread(messages_store.set_cursor, SOURCE, str(new_cursor))
    named = await _name_old_threads(client)
    return {
        "fetched": len(rows),
        "new": result.get("new", 0),
        "incoming": 0 if first_run else result.get("incoming", 0),
        "matched": result.get("matched", 0),
        "named": named,
    }


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_outgoing(value: str) -> str:
    """The reply as sent: control characters (but newlines and tabs) removed."""
    return _CONTROL.sub("", value).strip()


async def send(client: httpx.AsyncClient, ref: str, body: str, temp_guid: str) -> Optional[str]:
    """Send ``body`` to the chat ``ref``. Returns the sent message's guid when
    BlueBubbles reports it. Raises BlueBubblesError (``timeout``: it may still
    have gone out; the poll will tell)."""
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
    _names.clear()
