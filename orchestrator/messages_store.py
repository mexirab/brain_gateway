"""The message store behind the Light Phone's Comms app (Phase 2).

One local SQLite file, separate from brain_state.db: ``MESSAGES_DB_PATH``
(default ``/app/data/messages/messages.db``). It holds the recent part of
conversations whose full history stays on the iPhone / Mac mini, so:

- it is short-lived: message bodies are kept ``MESSAGES_KEEP_DAYS`` (default
  14), a thread with no message for ``THREAD_IDLE_DAYS`` is deleted;
- it is never backed up: ``scripts/backup_state.py`` excludes
  ``data/app/messages/`` (store and key). Losing it loses a cache, nothing else.

**At rest.** Contact names, the source's chat id (it can hold a phone
number), senders and bodies are Fernet-encrypted with a key of their own
(``messages.key`` next to the DB, 0600, made on first use; not the auto_learn
key). Ids, timestamps, flags and counts stay plaintext so lists, limits and
unread counts work in SQL. ``secure_delete`` overwrites pruned rows.

**Ids.** A thread's id is ``HMAC-SHA256(id key, source, chat id)[:20]`` and a
message's dedupe key the same over its message id ``[:32]``. The id key is
derived from ``messages.key``, so the ids are opaque *and* can't be reversed by
trying every phone number (an unkeyed hash of ``iMessage;-;+1…`` could). No
phone number or chat id appears in a URL, a metric or a log line, and the
store keeps no plaintext copy of either. A new key means new ids, so a store
whose key went missing is wiped (it's a cache) rather than left half-readable.

**Outside text.** Names and bodies come from other people: control and
bidi-override characters are stripped on the way in, and they are only ever
display text (no model sees them in this slice).

**Dedupe.** Incoming messages: ``UNIQUE(msg_key)``. Replies from the phone:
``UNIQUE(thread_id, client_msg_id)``, so a retry never sends twice; a thread's
messages give the phone each reply's ``client_msg_id`` back. A reply's
own copy coming back through the poll is matched to the reply row (by the key
the send returned, or by text within ``RECONCILE_SECONDS`` if the send
timed out), never stored twice.

**Unread** = messages from others newer than the thread's ``last_read_at``.
Opening the thread on the phone marks it read here only (BlueBubbles can mark
an iMessage chat read only with its Private API, which stays off). A message
the owner sent from anywhere counts as having read the thread up to it.

**Muted** threads (the owner's exclusion list, set from the phone) stay in
the thread list and readable, flagged, but are never counted, and later never
triaged, bannered or put in a digest: muting decides what notifies, never
what the owner can see.

**Removed** threads ("Remove from Light" on the phone): the thread and its
messages are deleted here, and nothing else anywhere (the iPhone and the Mac
keep the conversation; BlueBubbles is never asked to delete). A
``msg_removed`` row (the opaque id and two times, no content) keeps what was
removed from coming back: an incoming message dated up to the newest one the
store had, or one of the owner's own dated up to ``ECHO_SKEW_SECONDS`` after
the removal (the echo of a reply just sent), is dropped (``removed``), except
the echo of a reply made after the conversation came back. Anything newer
brings the conversation back with only the new message (the owner's own:
read), muted if it was. The phone's ids of the replies removed with it are kept
too (``msg_removed_replies``): a late replay of one is answered not_found and
never sent, even once the thread is back. Both live ``MESSAGES_KEEP_DAYS`` + 1
day: after that everything they would drop is too old to store anyway. A
removal waits while a reply is still on its way (``remove_thread``). A new
store key wipes them too (the ids change), so a re-backfill can bring back the
last ``IMESSAGE_BACKFILL_HOURS``.

**Disappearing messages** (Signal; owner's choice 2026-12-12: honor the
timer). A message carries its chat's timer (``expire_seconds``); ``expires_at``
is when it goes. The owner's own messages and Light replies tick from sending;
someone else's from when the owner reads the thread (on the phone, by
answering, or on the iPhone: a read sync), Signal's own rule
(``_start_timers``). ``prune_expired`` deletes them every poll run; the
14-day cap applies as to everything. A message its author deleted for
everyone (``delete_message``) goes at once, and an edit replaces the stored
text (``replace_text``). iMessage items carry no timer: nothing changes for them.

Sync SQLite, called through ``asyncio.to_thread`` (same as ``inbox.py``).
Logs carry id prefixes and counts, never names, addresses or text.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import math
import os
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from typing import Any, Dict, Iterable, Iterator, List, Literal, Optional, Tuple

from orchestrator.config import settings

logger = logging.getLogger(__name__)

SOURCES = ("imessage", "signal", "whatsapp")
STATUSES = ("received", "sending", "sent", "failed")
THREAD_IDLE_DAYS = 90
RECONCILE_SECONDS = 600  # a timed-out reply's echo is matched by text this long
ECHO_SKEW_SECONDS = 120  # Jupiter's and the Mac's clocks; a reply made later than this can't be the echo
SEND_DEADLINE_SECONDS = 60  # routes_light_messages' send deadline
SENDING_EXPIRES_SECONDS = 900  # a reply still "sending" after this is shown as failed
MAX_BODY_CHARS = 4000  # longer incoming messages are cut (the phone shows a screenful)
MAX_NAME_CHARS = 80
PREVIEW_CHARS = 80
UNREADABLE = "[unreadable]"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS msg_threads (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    ref_enc TEXT NOT NULL,
    name_enc TEXT,
    is_group INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    last_at REAL NOT NULL DEFAULT 0,
    last_read_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expire_seconds INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS msg_threads_by_last ON msg_threads (muted, last_at DESC);

CREATE TABLE IF NOT EXISTS msg_messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES msg_threads(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    msg_key TEXT UNIQUE,
    from_me INTEGER NOT NULL,
    sender_enc TEXT,
    body_enc TEXT NOT NULL,
    at REAL NOT NULL,
    status TEXT NOT NULL,
    client_msg_id TEXT,
    expire_seconds INTEGER NOT NULL DEFAULT 0,
    expires_at REAL,
    UNIQUE (thread_id, client_msg_id)
);
CREATE INDEX IF NOT EXISTS msg_messages_by_thread ON msg_messages (thread_id, at);

-- One row, rewritten by write_probe: a live source checks the store takes writes before it
-- fetches anything it can't give back (Signal acknowledges what it hands over).
CREATE TABLE IF NOT EXISTS msg_write_probe (id INTEGER PRIMARY KEY CHECK (id = 1), at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS msg_cursors (
    source TEXT PRIMARY KEY,
    cursor TEXT NOT NULL,
    updated_at REAL NOT NULL
);

-- Threads the owner removed from the phone (remove_thread): no content, only what to drop,
-- whether it was muted, and the phone's ids of the replies removed with it (a late replay of
-- one must not send it again once the thread is back).
CREATE TABLE IF NOT EXISTS msg_removed (
    thread_id TEXT PRIMARY KEY,
    seen_until REAL NOT NULL,
    removed_at REAL NOT NULL,
    muted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS msg_removed_replies (
    thread_id TEXT NOT NULL,
    client_msg_id TEXT NOT NULL,
    removed_at REAL NOT NULL,
    PRIMARY KEY (thread_id, client_msg_id)
);
"""

_cipher: Any = None
_id_key: bytes = b""
_wal_warned: Dict[str, float] = {}  # _truncate_wal's last WARNING per kind (monotonic)
_cipher_lock = threading.Lock()
_ready = False
_key_was_new = False


# ---------------------------------------------------------------------------
# Database + key
# ---------------------------------------------------------------------------


def _db_path() -> str:
    return settings.messages_db_path


def _key_path() -> str:
    return os.path.join(os.path.dirname(_db_path()) or ".", "messages.key")


@contextlib.contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    from orchestrator.db import get_db

    with get_db(_db_path(), foreign_keys=True) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        yield conn


def layout_ok(path: str) -> bool:
    """The store must sit in its own directory named ``messages``: backups
    skip that directory by name, and the store makes it 0700."""
    return os.path.isabs(path) and os.path.basename(os.path.dirname(os.path.normpath(path))) == "messages"


def init() -> None:
    """Create the store (0700 directory, 0600 files) and load or make its key.

    Refuses any path outside a ``messages`` directory (``layout_ok``), so it
    can never add its tables to, or chmod, another database. A new key with
    rows already in the store (the key file was lost) wipes them: their ids
    and ciphertext belong to the old key.
    """
    global _ready
    from orchestrator.db import init_db

    if not layout_ok(_db_path()):
        raise ValueError("MESSAGES_DB_PATH must be an absolute path inside a directory named messages")
    directory = os.path.dirname(_db_path())
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)
    init_db(_db_path(), SCHEMA_SQL, foreign_keys=True)
    with _db() as conn:
        _migrate(conn)
    for path in (_db_path(), _db_path() + "-wal", _db_path() + "-shm"):
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    _get_cipher()
    if _key_was_new:
        with _db() as conn:
            rows = conn.execute("SELECT COUNT(*) FROM msg_threads").fetchone()[0]
            removals = conn.execute("SELECT COUNT(*) FROM msg_removed").fetchone()[0]
            if rows or removals:
                conn.execute("DELETE FROM msg_messages")
                conn.execute("DELETE FROM msg_threads")
                conn.execute("DELETE FROM msg_cursors")
                # The old key's ids: they match nothing now.
                conn.execute("DELETE FROM msg_removed")
                conn.execute("DELETE FROM msg_removed_replies")
                logger.warning(
                    "[MESSAGES] New store key: wiped %d threads and %d removal records made with the old one"
                    " (refilled by the next poll)",
                    rows,
                    removals,
                )
    _ready = True


def _migrate(conn: sqlite3.Connection) -> None:
    """Columns added after a store may already exist on disk (``CREATE TABLE
    IF NOT EXISTS`` leaves an old table as it is): the disappearing-message
    timers (Signal). Then their index, which needs the column."""
    added = {
        "msg_threads": (("expire_seconds", "INTEGER NOT NULL DEFAULT 0"),),
        "msg_messages": (("expire_seconds", "INTEGER NOT NULL DEFAULT 0"), ("expires_at", "REAL")),
    }
    for table, columns in added.items():
        have = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS msg_messages_by_expiry ON msg_messages (expires_at) WHERE expires_at IS NOT NULL"
    )


def is_ready() -> bool:
    return _ready


def _write_key(path: str, key: bytes) -> None:
    """Write the key atomically (temp file + rename), 0600 from the start."""
    tmp = f"{path}.tmp-{uuid.uuid4().hex[:8]}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(key)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        with contextlib.suppress(OSError):  # make the rename itself durable
            dir_fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _get_cipher() -> Any:
    global _cipher, _id_key, _key_was_new
    if _cipher is not None:
        return _cipher
    from cryptography.fernet import Fernet

    with _cipher_lock:
        if _cipher is not None:
            return _cipher
        path = _key_path()
        key = b""
        if os.path.exists(path):
            with open(path, "rb") as f:
                key = f.read().strip()
        try:
            cipher = Fernet(key) if key else None
        except ValueError:
            logger.warning("[MESSAGES] Store key file is damaged; making a new one")
            cipher = None
        if cipher is None:
            key = Fernet.generate_key()
            _write_key(path, key)
            _key_was_new = True
            cipher = Fernet(key)
            logger.info("[MESSAGES] Made a new store key")
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        _id_key = hmac.new(key, b"jess-messages-ids-v1", hashlib.sha256).digest()
        _cipher = cipher
        return _cipher


def _enc(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return _get_cipher().encrypt(value.encode("utf-8")).decode("ascii")


def _dec(token: Optional[str]) -> Optional[str]:
    if token is None:
        return None
    try:
        return _get_cipher().decrypt(token.encode("ascii")).decode("utf-8")
    except Exception:  # noqa: BLE001 — a wrong key or a damaged row reads as unreadable
        return UNREADABLE


def _hash(*parts: str, n: int) -> str:
    _get_cipher()  # loads the id key
    return hmac.new(_id_key, "\x00".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()[:n]


def thread_id(source: str, ref: str) -> str:
    """The opaque id of a source's chat (keyed: not reversible to the chat id)."""
    return _hash("thread", source, ref, n=20)


def msg_key(source: str, source_msg_id: str) -> str:
    """The opaque dedupe key of a source's message."""
    return _hash("message", source, source_msg_id, n=32)


# C0 controls but newline and tab, DEL, C1 controls, and the bidi overrides /
# isolates that can make one name look like another.
_UNSAFE = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c\u200b\u2060-\u2064\ufeff]"
)
_LINE_SEPARATORS = re.compile("[\u2028\u2029]")


def clean_text(value: Optional[str]) -> str:
    """Outside text as stored and shown: unsafe and invisible characters
    removed (zero-width joiners stay: emoji and some scripts need them), line /
    paragraph separators made newlines."""
    return unicodedata.normalize("NFC", _UNSAFE.sub("", _LINE_SEPARATORS.sub("\n", value or "")))


_OUTGOING_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_outgoing(value: str) -> str:
    """A reply as sent and stored, whatever its source: control characters
    (but newlines and tabs) removed, then ``clean_text`` (NFC), so the reply and
    an echo the source brings back compare equal."""
    return clean_text(_OUTGOING_CONTROL.sub("", value)).strip()


def _clip(value: Optional[str], limit: int) -> str:
    return clean_text(value).strip()[:limit]


def _sane_time(value: Any, now: float) -> float:
    """A message time that sorts and serializes: finite, not before 2001, not
    more than a day ahead (else now)."""
    try:
        at = float(value)
    except (TypeError, ValueError):
        return now
    return at if math.isfinite(at) and 978307200 <= at <= now + 86400 else now


# ---------------------------------------------------------------------------
# Ingest (pollers)
# ---------------------------------------------------------------------------


def ingest(source: str, items: Iterable[Dict[str, Any]], history_before: Optional[float] = None) -> Dict[str, int]:
    """Store messages a source returned. Each item: ``thread_ref``, ``thread_name``
    (or None), ``is_group``, ``msg_id``, ``from_me``, ``sender`` (or None),
    ``text``, ``at`` (epoch seconds).

    Messages older than MESSAGES_KEEP_DAYS aren't stored (``old``: history a
    source delivers late would otherwise sit on disk until the next prune and
    show as unread); messages older than ``history_before`` are stored read.

    Returns ``{"new", "incoming", "unread", "matched", "confirmed", "old",
    "removed", "revived"}``: rows added, how many of those came from someone
    else, how many of those raise the phone's unread count (``unread_total``:
    an unmuted thread, dated after what was read; late history stored read
    doesn't), echoes of the phone's own replies matched to their reply row
    (``confirmed``: of those, the ones not yet known as sent), old messages
    skipped, messages of a thread the owner removed that the removal covers
    (``_removal_covers``), skipped, and removed threads a newer message brought
    back.
    """
    out = {"new": 0, "incoming": 0, "unread": 0, "matched": 0, "confirmed": 0, "old": 0, "removed": 0, "revived": 0}
    now = time.time()
    oldest = now - settings.messages_keep_days * 86400
    with _db() as conn:
        # One write transaction from the start: a removal can't land between reading the
        # removals and storing (it would bring back what it just removed).
        conn.execute("BEGIN IMMEDIATE")
        removed = {
            r["thread_id"]: (r["seen_until"], r["removed_at"], bool(r["muted"]))
            for r in conn.execute("SELECT thread_id, seen_until, removed_at, muted FROM msg_removed")
        }
        for item in items:
            ref = str(item["thread_ref"])
            tid = thread_id(source, ref)
            at = _sane_time(item.get("at"), now)
            if at < oldest:
                out["old"] += 1
                continue
            from_me = bool(item["from_me"])
            body = _clip(item.get("text"), MAX_BODY_CHARS)
            key = msg_key(source, str(item["msg_id"]))
            if tid in removed and _removal_covers(removed[tid][:2], from_me, at):
                # Stays out, unless it's the echo of a reply made since the conversation came
                # back: that one is matched to its row like any echo (else "send again" on it
                # would send a second copy). A reply from before the removal went with it.
                known = conn.execute("SELECT 1 FROM msg_messages WHERE msg_key = ?", (key,)).fetchone()
                was = None if known or not from_me else _match_reply(conn, tid, key, body, at)
                if was:
                    _count_match(out, was, now)
                    conn.execute("UPDATE msg_threads SET last_at = MAX(last_at, ?) WHERE id = ?", (at, tid))
                elif not known:
                    out["removed"] += 1
                continue
            muted = tid in removed and removed[tid][2]  # a removed muted thread comes back muted
            if _upsert_thread(conn, source, tid, ref, item.get("thread_name"), bool(item.get("is_group")), now, muted):
                out["revived"] += tid in removed
            if conn.execute("SELECT 1 FROM msg_messages WHERE msg_key = ?", (key,)).fetchone():
                continue
            expire = _expire_seconds(item)
            if expire is not None and item.get("thread_timer", True):
                # The chat's current timer, from its newest message (a Light reply carries it).
                conn.execute(
                    "UPDATE msg_threads SET expire_seconds = ? WHERE id = ? AND last_at <= ?", (expire, tid, at)
                )
            if from_me and (was := _match_reply(conn, tid, key, body, at)):
                # The echo of a reply sent from the Light: it says nothing about
                # what the owner has read (a message from the other side may
                # still be on its way in this same poll).
                _count_match(out, was, now)
            else:
                # OR IGNORE: a backstop. Another connection's set_sent can't take
                # this key since the SELECT above (this transaction holds the write
                # lock); if the key is taken anyway, it's already stored.
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO msg_messages"
                    " (id, thread_id, source, msg_key, from_me, sender_enc, body_enc, at, status,"
                    " expire_seconds, expires_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex,
                        tid,
                        source,
                        key,
                        int(from_me),
                        None if from_me else _enc(_clip(item.get("sender"), MAX_NAME_CHARS) or None),
                        _enc(body),
                        at,
                        "sent" if from_me else "received",
                        expire or 0,
                        # The owner's own message: its timer runs from sending. Someone
                        # else's: from when it is read (_start_timers).
                        at + expire if from_me and expire else None,
                    ),
                ).rowcount
                if not inserted:
                    continue
                out["new"] += 1
                out["incoming"] += 0 if from_me else 1
                if from_me or (
                    history_before is not None and at < history_before and not _unread_before(conn, tid, at)
                ):
                    # Sent from the iPhone or the Mac (the owner has seen the
                    # thread up to here), or history that arrived late: read
                    # (but never at the cost of an older message still unread).
                    conn.execute("UPDATE msg_threads SET last_read_at = MAX(last_read_at, ?) WHERE id = ?", (at, tid))
                elif _counts_as_unread(conn, tid, at):
                    out["unread"] += 1
                if expire is not None:  # a source with timers (Signal): what is read now starts ticking
                    _start_timers(conn, tid, now)
            conn.execute("UPDATE msg_threads SET last_at = MAX(last_at, ?) WHERE id = ?", (at, tid))
    return out


MAX_EXPIRE_SECONDS = 400 * 86400  # longer timers than Signal offers are garbage, not a timer


def _expire_seconds(item: Dict[str, Any]) -> Optional[int]:
    """A message's disappearing timer in seconds (0: none), or None when its
    source has no timers (iMessage items don't carry the key)."""
    if "expire_seconds" not in item:
        return None
    value = item["expire_seconds"]
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_EXPIRE_SECONDS:
        return 0
    return value


def _start_timers(conn: sqlite3.Connection, tid: str, now: float) -> None:
    """Disappearing messages from someone else start their timer once read
    (Signal's rule): every one in ``tid`` the owner has now read, not yet ticking."""
    conn.execute(
        "UPDATE msg_messages SET expires_at = ? + expire_seconds WHERE thread_id = ? AND from_me = 0"
        " AND expire_seconds > 0 AND expires_at IS NULL"
        " AND at <= (SELECT last_read_at FROM msg_threads WHERE id = ?)",
        (now, tid, tid),
    )


def _counts_as_unread(conn: sqlite3.Connection, tid: str, at: float) -> bool:
    """An incoming message just stored counts in ``unread_total`` (same test):
    its thread isn't muted and it's dated after what the owner has read."""
    row = conn.execute("SELECT muted, last_read_at FROM msg_threads WHERE id = ?", (tid,)).fetchone()
    return row is not None and not row["muted"] and at > row["last_read_at"]


def _count_match(out: Dict[str, int], was: Tuple[str, float], now: float) -> None:
    """An echo matched to its reply row (``_match_reply``). "confirmed" = a send
    that had given up (failed, or past its deadline) went out after all; one
    still in flight isn't."""
    out["matched"] += 1
    status, made_at = was
    if status == "failed" or (status == "sending" and now - made_at > SEND_DEADLINE_SECONDS):
        out["confirmed"] += 1


def _removal_covers(removal: Tuple[float, float], from_me: bool, at: float) -> bool:
    """A message of a removed thread that stays out: one from the other side
    dated up to the newest one the store had when it was removed (a copy of
    what was removed: a re-backfill, history arriving late), or one of the
    owner's own dated up to ECHO_SKEW_SECONDS after the removal (the echo of a
    reply sent just before; so one the owner sends from the iPhone in those
    2 min stays out too). Anything newer brings the thread back: from the other
    side unread, a message the phone never showed included; the owner's own,
    read. Known limit of a time cut-off: a message from the other side the
    phone never showed but dated at or before ``seen_until`` (delivered to the
    Mac late) stays out; the iPhone has it."""
    seen_until, removed_at = removal
    return at <= (removed_at + ECHO_SKEW_SECONDS if from_me else seen_until)


def _unread_before(conn: sqlite3.Connection, tid: str, at: float) -> bool:
    """The thread has an incoming message still unread that is older than ``at``."""
    return (
        conn.execute(
            "SELECT 1 FROM msg_messages m JOIN msg_threads t ON t.id = m.thread_id"
            " WHERE m.thread_id = ? AND m.from_me = 0 AND m.at > t.last_read_at AND m.at < ? LIMIT 1",
            (tid, at),
        ).fetchone()
        is not None
    )


def _upsert_thread(
    conn: sqlite3.Connection,
    source: str,
    tid: str,
    ref: str,
    name: Optional[str],
    is_group: bool,
    now: float,
    muted: bool = False,
) -> bool:
    """Create the thread (``muted``: only then) or refresh its ref, name and
    group flag. Returns True when it was created."""
    row = conn.execute("SELECT ref_enc, name_enc, is_group FROM msg_threads WHERE id = ?", (tid,)).fetchone()
    name = _clip(name, MAX_NAME_CHARS) or None
    if row is None:
        conn.execute(
            "INSERT INTO msg_threads (id, source, ref_enc, name_enc, is_group, muted, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tid, source, _enc(ref), _enc(name), int(is_group), int(muted), now),
        )
        return True
    if _dec(row["ref_enc"]) == UNREADABLE:
        conn.execute("UPDATE msg_threads SET ref_enc = ? WHERE id = ?", (_enc(ref), tid))
    stored = _dec(row["name_enc"]) if row["name_enc"] else None
    stored_is_name = bool(stored) and stored != UNREADABLE and not looks_like_address(stored)
    # Never replace a contact's name with a bare number (a contact lookup that
    # failed this time); a new real name, or a first name, is taken. One-to-one:
    # never a worse kind of name at all (a number for a profile name: name_rank).
    if (
        name
        and stored != name
        and not (stored_is_name and looks_like_address(name))
        and (is_group or source == "imessage" or name_rank(name) >= name_rank(stored))
    ):
        conn.execute("UPDATE msg_threads SET name_enc = ? WHERE id = ?", (_enc(name), tid))
    if bool(row["is_group"]) != is_group:
        conn.execute("UPDATE msg_threads SET is_group = ? WHERE id = ?", (int(is_group), tid))
    return False


def _match_reply(conn: sqlite3.Connection, tid: str, key: str, body: str, at: float) -> Optional[Tuple[str, float]]:
    """Attach an echo of the phone's own reply to its reply row (no second
    copy). Returns the row's ``(status before, time made)``, or None. Only a reply made within ECHO_SKEW_SECONDS after the echo's time can
    match, so the same words sent earlier from the iPhone stay their own row."""
    rows = conn.execute(
        "SELECT id, body_enc, at, status FROM msg_messages WHERE thread_id = ? AND from_me = 1 AND msg_key IS NULL"
        " AND status IN ('sending', 'failed', 'sent') AND at >= ? AND at <= ? ORDER BY at",
        (tid, at - RECONCILE_SECONDS, at + ECHO_SKEW_SECONDS),
    ).fetchall()
    for row in rows:
        if _dec(row["body_enc"]) == body:
            conn.execute("UPDATE msg_messages SET msg_key = ?, status = 'sent' WHERE id = ?", (key, row["id"]))
            return row["status"], row["at"]
    return None


def write_probe() -> None:
    """A real committed write (a WAL frame), so a full disk or a read-only
    store fails here, before a live source takes messages. Raises on failure."""
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO msg_write_probe (id, at) VALUES (1, ?)", (time.time(),))


def get_cursor(source: str) -> Optional[str]:
    with _db() as conn:
        row = conn.execute("SELECT cursor FROM msg_cursors WHERE source = ?", (source,)).fetchone()
    return row["cursor"] if row else None


def has_message(source: str, source_msg_id: str) -> bool:
    with _db() as conn:
        return (
            conn.execute("SELECT 1 FROM msg_messages WHERE msg_key = ?", (msg_key(source, source_msg_id),)).fetchone()
            is not None
        )


def cursor_updated_at(source: str) -> Optional[float]:
    """When a poll of ``source`` last moved its cursor (stored something or
    stepped over a gap; a caught-up poll doesn't write), or None."""
    with _db() as conn:
        row = conn.execute("SELECT updated_at FROM msg_cursors WHERE source = ?", (source,)).fetchone()
    return float(row["updated_at"]) if row else None


def reset_cursor(source: str) -> None:
    """Forget a source's cursor: its next poll is a first run (backfill)."""
    with _db() as conn:
        conn.execute("DELETE FROM msg_cursors WHERE source = ?", (source,))


def set_cursor(source: str, cursor: str) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT INTO msg_cursors (source, cursor, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(source) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
            (source, cursor, time.time()),
        )


def refs_without_names(source: str, limit: int = 50) -> List[Tuple[str, str]]:
    """``(thread_id, ref)`` of one-to-one threads whose name is still missing or
    equal to the raw ref (an address), for a contact lookup."""
    out: List[Tuple[str, str]] = []
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, ref_enc, name_enc FROM msg_threads WHERE source = ? AND is_group = 0"
            " ORDER BY last_at DESC LIMIT 500",
            (source,),
        ).fetchall()
    for row in rows:
        ref = _dec(row["ref_enc"])
        name = _dec(row["name_enc"]) if row["name_enc"] else None
        if ref and ref != UNREADABLE and (not name or name == ref or looks_like_address(name)):
            out.append((row["id"], ref))
            if len(out) >= limit:
                break
    return out


_PHONE_CHARS = frozenset("+0123456789 -().")


def looks_like_address(value: str) -> bool:
    """A phone number or an email address rather than a contact's name."""
    value = value.strip()
    return bool(value) and ("@" in value or (set(value) <= _PHONE_CHARS and any(c.isdigit() for c in value)))


PROFILE_NAME_MARK = "~"  # a self-chosen profile name (Signal), not one the owner gave


def clean_name(name: str) -> str:
    """A name as the store keeps it (``_clip``): compare with what it holds."""
    return _clip(name, MAX_NAME_CHARS)


def name_rank(name: Optional[str]) -> int:
    """How much a one-to-one thread's name says about who it is: 3 a name the
    owner gave (a contact), 2 an address (number, email), 1 a name the person
    chose for themselves (``~Name``: anyone can call themselves anything), 0 none."""
    name = (name or "").strip()
    if not name or name == UNREADABLE:
        return 0
    if name.startswith(PROFILE_NAME_MARK):
        return 1
    return 2 if looks_like_address(name) else 3


def thread_names(source: str, limit: int = 500) -> List[Tuple[str, str, Optional[str], bool]]:
    """``(thread_id, ref, name, is_group)`` of a source's most recent threads
    (readable ones only), for a rename sweep."""
    out: List[Tuple[str, str, Optional[str], bool]] = []
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, ref_enc, name_enc, is_group FROM msg_threads WHERE source = ? ORDER BY last_at DESC LIMIT ?",
            (source, limit),
        ).fetchall()
    for row in rows:
        ref = _dec(row["ref_enc"])
        if ref and ref != UNREADABLE:
            name = _dec(row["name_enc"]) if row["name_enc"] else None
            out.append((row["id"], ref, name, bool(row["is_group"])))
    return out


def set_thread_name(tid: str, name: str) -> None:
    with _db() as conn:
        conn.execute("UPDATE msg_threads SET name_enc = ? WHERE id = ?", (_enc(_clip(name, MAX_NAME_CHARS)), tid))


# ---------------------------------------------------------------------------
# Reads (the phone)
# ---------------------------------------------------------------------------


def _thread_view(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    last = conn.execute(
        "SELECT from_me, body_enc FROM msg_messages WHERE thread_id = ? ORDER BY at DESC LIMIT 1", (row["id"],)
    ).fetchone()
    unread = conn.execute(
        "SELECT COUNT(*) FROM msg_messages WHERE thread_id = ? AND from_me = 0 AND at > ?",
        (row["id"], row["last_read_at"]),
    ).fetchone()[0]
    preview = _dec(last["body_enc"]) if last else ""
    return {
        "id": row["id"],
        "source": row["source"],
        "name": _dec(row["name_enc"]) or ("Group" if row["is_group"] else "Unknown"),
        "is_group": bool(row["is_group"]),
        "muted": bool(row["muted"]),
        "unread": int(unread),
        "last_at": row["last_at"],
        "last_preview": (preview or "")[:PREVIEW_CHARS],
        "last_from_me": bool(last["from_me"]) if last else False,
    }


_CURSOR_RE = re.compile(r"^(\d{1,11}(?:\.\d{1,17})?):([0-9a-f]{20,32})\Z")


def make_cursor(at: float, row_id: str) -> str:
    """A page cursor: the last row's time and id (exact: ``repr`` round-trips)."""
    return f"{at!r}:{row_id}"


def parse_cursor(value: Optional[str]) -> Optional[Tuple[float, str]]:
    """``(at, id)`` from a cursor ``make_cursor`` made, or None when malformed."""
    match = _CURSOR_RE.fullmatch(value or "")
    if not match:
        return None
    return float(match.group(1)), match.group(2)


def list_threads(limit: int = 30, before: Optional[str] = None) -> Dict[str, Any]:
    """Every thread by recent activity, newest first, muted ones included
    (flagged): muting only keeps a thread out of the counts, never out of
    sight. ``before``: the previous page's ``next_before``."""
    limit = max(1, min(limit, 50))
    after = parse_cursor(before) if before else None
    at, row_id = after if after else (float("inf"), "")
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM msg_threads WHERE last_at > 0 AND (last_at < ? OR (last_at = ? AND id < ?))"
            " ORDER BY last_at DESC, id DESC LIMIT ?",
            (at, at, row_id, limit + 1),
        ).fetchall()
        items = [_thread_view(conn, r) for r in rows[:limit]]
    last = rows[limit - 1] if len(rows) > limit else None
    return {"items": items, "next_before": make_cursor(last["last_at"], last["id"]) if last else None}


def get_thread(tid: str) -> Optional[Dict[str, Any]]:
    """A thread's public view plus its decrypted ``ref`` (for sending), or None."""
    with _db() as conn:
        row = conn.execute("SELECT * FROM msg_threads WHERE id = ?", (tid,)).fetchone()
        if row is None:
            return None
        view = _thread_view(conn, row)
    view["ref"] = _dec(row["ref_enc"])
    return view


def thread_messages(tid: str, limit: int = 30, before: Optional[str] = None) -> Dict[str, Any]:
    """The newest ``limit`` messages before the cursor ``before``, oldest first.
    ``client_msg_id``: the phone's own id on a reply it sent (so it can send that
    one again under the right id, and drop a queued copy Jupiter already has);
    None on everything else (received, or sent from another device)."""
    limit = max(1, min(limit, 50))
    after = parse_cursor(before) if before else None
    at, row_id = after if after else (float("inf"), "")
    now = time.time()
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM msg_messages WHERE thread_id = ? AND (at < ? OR (at = ? AND id < ?))"
            " ORDER BY at DESC, id DESC LIMIT ?",
            (tid, at, at, row_id, limit + 1),
        ).fetchall()
    page = list(reversed(rows[:limit]))
    items = []
    for r in page:
        status = r["status"]
        if status == "sending" and now - r["at"] > SENDING_EXPIRES_SECONDS:
            status = "failed"
        items.append(
            {
                "id": r["id"],
                "from_me": bool(r["from_me"]),
                "sender": _dec(r["sender_enc"]) if r["sender_enc"] else None,
                "text": _dec(r["body_enc"]),
                "at": r["at"],
                "status": status,
                "client_msg_id": r["client_msg_id"] if r["from_me"] else None,
            }
        )
    oldest = page[0] if len(rows) > limit and page else None
    return {"items": items, "next_before": make_cursor(oldest["at"], oldest["id"]) if oldest else None}


def unread_total() -> int:
    """Unread messages across unmuted threads (Home's count)."""
    with _db() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM msg_messages m JOIN msg_threads t ON t.id = m.thread_id"
                " WHERE t.muted = 0 AND m.from_me = 0 AND m.at > t.last_read_at"
            ).fetchone()[0]
        )


def counts() -> Dict[str, Any]:
    """Per-source thread / message counts (owner status page, metrics)."""
    out: Dict[str, Any] = {}
    with _db() as conn:
        for row in conn.execute("SELECT source, COUNT(*) AS n FROM msg_threads GROUP BY source"):
            out.setdefault(row["source"], {"threads": 0, "messages": 0})["threads"] = row["n"]
        for row in conn.execute("SELECT source, COUNT(*) AS n FROM msg_messages GROUP BY source"):
            out.setdefault(row["source"], {"threads": 0, "messages": 0})["messages"] = row["n"]
    return out


# ---------------------------------------------------------------------------
# Writes (the phone)
# ---------------------------------------------------------------------------


def mark_read(tid: str) -> bool:
    with _db() as conn:
        found = (
            conn.execute(
                "UPDATE msg_threads SET last_read_at = MAX(last_read_at,"
                " COALESCE((SELECT MAX(at) FROM msg_messages WHERE thread_id = ? AND from_me = 0), 0)) WHERE id = ?",
                (tid, tid),
            ).rowcount
            > 0
        )
        if found:
            _start_timers(conn, tid, time.time())
        return found


def mark_all_read(source: str) -> int:
    """Every thread of a source read up to its newest message (after a backfill)."""
    with _db() as conn:
        changed = conn.execute(
            "UPDATE msg_threads SET last_read_at = MAX(last_read_at, last_at) WHERE source = ?", (source,)
        ).rowcount
        conn.execute(
            "UPDATE msg_messages SET expires_at = ? + expire_seconds WHERE source = ? AND from_me = 0"
            " AND expire_seconds > 0 AND expires_at IS NULL"
            " AND at <= (SELECT last_read_at FROM msg_threads t WHERE t.id = msg_messages.thread_id)",
            (time.time(), source),
        )
        return changed


def mark_read_upto(source: str, source_msg_ids: Iterable[str]) -> int:
    """The owner read these messages on another device (Signal's read sync from
    the iPhone): each one's thread is read up to it, and its timers start.
    Messages the store doesn't have are passed over. Returns threads changed."""
    now = time.time()
    changed = 0
    with _db() as conn:
        for source_msg_id in source_msg_ids:
            row = conn.execute(
                "SELECT thread_id, at FROM msg_messages WHERE msg_key = ?", (msg_key(source, source_msg_id),)
            ).fetchone()
            if row is None:
                continue
            changed += conn.execute(
                "UPDATE msg_threads SET last_read_at = ? WHERE id = ? AND last_read_at < ?",
                (row["at"], row["thread_id"], row["at"]),
            ).rowcount
            _start_timers(conn, row["thread_id"], now)
    return changed


def mark_thread_read_until(source: str, ref: str, at: float) -> int:
    """The owner read this chat on another device up to ``at`` (WhatsApp's own
    read receipt from the iPhone, which names messages but not their authors):
    the thread is read up to then, and its timers start. Never moves the read
    mark back. Returns threads changed (0: not stored)."""
    now = time.time()
    at = min(float(at), now)
    tid = thread_id(source, ref)
    with _db() as conn:
        changed = conn.execute(
            "UPDATE msg_threads SET last_read_at = ? WHERE id = ? AND last_read_at < ?", (at, tid, at)
        ).rowcount
        if changed:
            _start_timers(conn, tid, now)
    return changed


def thread_timer(source: str, ref: str) -> int:
    """A chat's current disappearing timer in seconds (0: none or unknown), for a reply."""
    with _db() as conn:
        row = conn.execute("SELECT expire_seconds FROM msg_threads WHERE id = ?", (thread_id(source, ref),)).fetchone()
    return int(row["expire_seconds"]) if row else 0


def set_thread_timer(source: str, ref: str, seconds: int) -> bool:
    """A chat's disappearing timer changed (a message with no text of its own):
    a Light reply carries it from now on. Only for a thread the store has."""
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 0 <= seconds <= MAX_EXPIRE_SECONDS:
        return False
    with _db() as conn:
        return (
            conn.execute(
                "UPDATE msg_threads SET expire_seconds = ? WHERE id = ?", (seconds, thread_id(source, ref))
            ).rowcount
            > 0
        )


def delete_message(source: str, source_msg_id: str) -> int:
    """Its author deleted it for everyone (Signal's remote delete): Jupiter's
    copy goes too (overwritten: ``secure_delete``). The key includes the
    author, so nobody else's delete can match it. Returns rows deleted."""
    with _db() as conn:
        deleted = conn.execute("DELETE FROM msg_messages WHERE msg_key = ?", (msg_key(source, source_msg_id),)).rowcount
    if deleted:
        _truncate_wal("a deleted message")
    return deleted


def replace_text(source: str, source_msg_id: str, text: str) -> int:
    """Its author edited it (Signal): the stored text becomes the new one.
    Returns rows changed (0: not stored, nothing to do)."""
    body = _clip(text, MAX_BODY_CHARS)
    if not body:
        return 0
    with _db() as conn:
        changed = conn.execute(
            "UPDATE msg_messages SET body_enc = ? WHERE msg_key = ?", (_enc(body), msg_key(source, source_msg_id))
        ).rowcount
    if changed:
        _truncate_wal("an edited message")  # the old text must not linger in the WAL
    return changed


def prune_expired() -> Dict[str, int]:
    """Disappearing messages whose timer ran out (Signal): deleted now, not at
    the nightly prune. Every poll run; cheap (a partial index). Returns the
    rows deleted per source."""
    now = time.time()
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        due = {
            row["source"]: row["n"]
            for row in conn.execute(
                "SELECT source, COUNT(*) AS n FROM msg_messages WHERE expires_at IS NOT NULL AND expires_at <= ?"
                " GROUP BY source",
                (now,),
            )
        }
        if due:
            conn.execute("DELETE FROM msg_messages WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
    if due:
        _truncate_wal("expired messages")
    return due


def set_muted(tid: str, muted: bool) -> bool:
    with _db() as conn:
        return conn.execute("UPDATE msg_threads SET muted = ? WHERE id = ?", (int(muted), tid)).rowcount > 0


def remove_thread(tid: str) -> Tuple[Literal["removed", "not_found", "sending"], int]:
    """The owner's "Remove from Light": delete the thread and its messages here
    (the iPhone and the Mac keep them) and record the removal (``msg_removed``,
    see ``_removal_covers``). Returns ``(outcome, messages deleted)``:
    ``removed``, ``not_found``, or ``sending``: a reply made less than
    SEND_DEADLINE_SECONDS ago is still on its way, so the owner first sees
    whether it went (nothing is deleted). One past its deadline doesn't hold
    the removal up: its outcome is unclear for up to 15 min, and its echo is
    dropped if the Mac dates it up to ECHO_SKEW_SECONDS after the removal (one
    that goes out later brings the thread back, read, with only that reply).
    The phone's ids of the thread's replies are kept (``msg_removed_replies``),
    so a late replay of one is never sent, even once the thread is back.

    One write transaction (``BEGIN IMMEDIATE``, like ``add_outgoing`` and
    ``ingest``), so a reply or a poll lands wholly before or after it."""
    now = time.time()
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        thread = conn.execute("SELECT muted FROM msg_threads WHERE id = ?", (tid,)).fetchone()
        if thread is None:
            return "not_found", 0
        if conn.execute(
            "SELECT 1 FROM msg_messages WHERE thread_id = ? AND from_me = 1 AND status = 'sending'"
            " AND msg_key IS NULL AND at > ? LIMIT 1",
            (tid, now - SEND_DEADLINE_SECONDS),
        ).fetchone():
            return "sending", 0
        seen_until = conn.execute(
            "SELECT COALESCE(MAX(at), 0) FROM msg_messages WHERE thread_id = ? AND from_me = 0", (tid,)
        ).fetchone()[0]
        conn.execute(
            "INSERT OR IGNORE INTO msg_removed_replies (thread_id, client_msg_id, removed_at)"
            " SELECT thread_id, client_msg_id, ? FROM msg_messages WHERE thread_id = ? AND client_msg_id IS NOT NULL",
            (now, tid),
        )
        deleted = conn.execute("DELETE FROM msg_messages WHERE thread_id = ?", (tid,)).rowcount
        conn.execute("DELETE FROM msg_threads WHERE id = ?", (tid,))
        # Removed again after coming back: the newer cut-offs win (MAX: a clock step back can't
        # let older copies in), and the mute it has now.
        conn.execute(
            "INSERT INTO msg_removed (thread_id, seen_until, removed_at, muted) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(thread_id) DO UPDATE SET seen_until = MAX(seen_until, excluded.seen_until),"
            " removed_at = MAX(removed_at, excluded.removed_at), muted = excluded.muted",
            (tid, seen_until, now, thread["muted"]),
        )
    _truncate_wal("a removal")
    return "removed", deleted


def _truncate_wal(after: str) -> bool:
    """Deleted ciphertext must not linger in the WAL file either: copy it back
    and truncate it. Best effort: a connection still reading holds it (up to the
    5 s busy timeout), then a WARNING, and the nightly prune tries again.
    Returns whether it was done."""
    with _db() as conn:
        busy, log, done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy or (log > 0 and done < log):
        # At most one WARNING per kind every 10 min (expiries can come every poll run).
        now = time.monotonic()
        level = logging.WARNING if now - _wal_warned.get(after, float("-inf")) >= 600 else logging.DEBUG
        if level == logging.WARNING:
            _wal_warned[after] = now
        # log-safe: a fixed phrase and page counts, no content
        logger.log(level, "[MESSAGES] WAL not truncated after %s (%d of %d pages; database busy)", after, done, log)
        return False
    return True


def add_outgoing(tid: str, client_msg_id: str, text: str) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Store a reply before it is sent. Returns ``(row, created)``; a retry with
    the same ``client_msg_id`` returns the first row and ``created=False``.
    ``(None, False)`` when the thread doesn't exist (pruned or removed
    meanwhile), or the reply was removed with it (``msg_removed_replies``)."""
    now = time.time()
    with _db() as conn:
        # One write transaction: a removal (remove_thread) lands wholly before or after it.
        conn.execute("BEGIN IMMEDIATE")
        thread = conn.execute("SELECT source FROM msg_threads WHERE id = ?", (tid,)).fetchone()
        if thread is None:
            return None, False
        if conn.execute(
            "SELECT 1 FROM msg_removed_replies WHERE thread_id = ? AND client_msg_id = ?", (tid, client_msg_id)
        ).fetchone():
            # A reply removed with its conversation, replayed after the conversation came back:
            # Jupiter may already have sent it, so never again (the phone drops it as not_found).
            return None, False
        source = thread["source"]
        cur = conn.execute(
            "INSERT OR IGNORE INTO msg_messages"
            " (id, thread_id, source, from_me, body_enc, at, status, client_msg_id, expire_seconds)"
            " VALUES (?, ?, ?, 1, ?, ?, 'sending', ?, (SELECT expire_seconds FROM msg_threads WHERE id = ?))",
            (uuid.uuid4().hex, tid, source, _enc(text), now, client_msg_id, tid),
        )
        created = cur.rowcount > 0
        row = conn.execute(
            "SELECT id, status, at FROM msg_messages WHERE thread_id = ? AND client_msg_id = ?", (tid, client_msg_id)
        ).fetchone()
        if created:
            # Answering means the owner read what the phone showed: up to the
            # newest stored message from the other side, not "now" (one still in
            # flight to the next poll must stay unread).
            conn.execute(
                "UPDATE msg_threads SET last_at = MAX(last_at, ?), last_read_at = MAX(last_read_at, COALESCE("
                "(SELECT MAX(at) FROM msg_messages WHERE thread_id = ? AND from_me = 0), 0)) WHERE id = ?",
                (now, tid, tid),
            )
            _start_timers(conn, tid, now)
    status = row["status"]
    if status == "sending" and now - row["at"] > SENDING_EXPIRES_SECONDS:
        status = "failed"
    return {"id": row["id"], "status": status}, created


def get_outgoing(tid: str, client_msg_id: str) -> Optional[Dict[str, Any]]:
    """``{id, status}`` of a reply the phone already sent with this id, or None.
    A reply stuck in ``sending`` past SENDING_EXPIRES_SECONDS reads as failed."""
    with _db() as conn:
        row = conn.execute(
            "SELECT id, status, at FROM msg_messages WHERE thread_id = ? AND client_msg_id = ?", (tid, client_msg_id)
        ).fetchone()
    if row is None:
        return None
    status = row["status"]
    if status == "sending" and time.time() - row["at"] > SENDING_EXPIRES_SECONDS:
        status = "failed"
    return {"id": row["id"], "status": status}


def retry_outgoing(tid: str, client_msg_id: str) -> Optional[str]:
    """A failed reply the owner sends again (same client_msg_id, ``resend: true``):
    back to sending. Only a ``failed`` one, or one still ``sending`` past
    SENDING_EXPIRES_SECONDS: a resend the phone replays after losing the answer
    finds it sending or sent and changes nothing (no second copy). Returns the
    stored text (what is sent again, whatever the retry carried), or None when
    it isn't retryable (already sent, in flight, or its text can't be read: then
    it stays as it was)."""
    now = time.time()
    with _db() as conn:
        row = conn.execute(
            "SELECT body_enc FROM msg_messages WHERE thread_id = ? AND client_msg_id = ?", (tid, client_msg_id)
        ).fetchone()
        body = _dec(row["body_enc"]) if row else None
        if body is None or body == UNREADABLE:
            return None
        changed = conn.execute(
            "UPDATE msg_messages SET status = 'sending', at = ? WHERE thread_id = ? AND client_msg_id = ?"
            " AND msg_key IS NULL AND (status = 'failed' OR (status = 'sending' AND at < ?))",
            (now, tid, client_msg_id, now - SENDING_EXPIRES_SECONDS),
        ).rowcount
    return body if changed else None


def set_sent(message_id: str, source: str, source_msg_id: Optional[str]) -> None:
    """The source accepted a reply. With its message id, an echo the poll
    already stored for it is folded into this row. A reply in a chat with a
    disappearing timer starts ticking now."""
    with _db() as conn:
        conn.execute(
            "UPDATE msg_messages SET expires_at = ? + expire_seconds WHERE id = ? AND expire_seconds > 0"
            " AND expires_at IS NULL",
            (time.time(), message_id),
        )
        if not source_msg_id:
            conn.execute("UPDATE msg_messages SET status = 'sent' WHERE id = ? AND msg_key IS NULL", (message_id,))
            return
        key = msg_key(source, source_msg_id)
        current = conn.execute("SELECT msg_key FROM msg_messages WHERE id = ?", (message_id,)).fetchone()
        if current is None or current["msg_key"] == key:
            return
        conn.execute("DELETE FROM msg_messages WHERE msg_key = ? AND id != ? AND from_me = 1", (key, message_id))
        conn.execute("UPDATE msg_messages SET msg_key = ?, status = 'sent' WHERE id = ?", (key, message_id))


def set_failed(message_id: str) -> None:
    with _db() as conn:
        conn.execute(
            "UPDATE msg_messages SET status = 'failed' WHERE id = ? AND status = 'sending' AND msg_key IS NULL",
            (message_id,),
        )


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def prune(keep_days: Optional[int] = None) -> Dict[str, int]:
    """Drop message bodies older than ``keep_days`` and threads idle for
    THREAD_IDLE_DAYS, and forget removals older than ``keep_days`` + 1 day
    (everything they would drop is older than ``keep_days`` by then: ``ingest``
    skips it as old). Returns the counts removed (messages, threads)."""
    keep_days = keep_days or settings.messages_keep_days
    now = time.time()
    with _db() as conn:
        messages = conn.execute("DELETE FROM msg_messages WHERE at < ?", (now - keep_days * 86400,)).rowcount
        threads = conn.execute(
            "DELETE FROM msg_threads WHERE last_at < ? AND created_at < ?",
            (now - THREAD_IDLE_DAYS * 86400, now - THREAD_IDLE_DAYS * 86400),
        ).rowcount
        removals_kept = max(keep_days, settings.messages_keep_days) + 1  # ingest's "old" uses the setting
        cut = now - removals_kept * 86400
        conn.execute("DELETE FROM msg_removed WHERE removed_at < ?", (cut,))
        conn.execute("DELETE FROM msg_removed_replies WHERE removed_at < ?", (cut,))
    # Every night, not only after deleting something here: a removal's checkpoint that found the
    # database busy left its pages in the WAL.
    _truncate_wal("the prune")
    if messages or threads:
        logger.info("[MESSAGES] Pruned %d messages, %d idle threads", messages, threads)
    return {"messages": messages, "threads": threads}


def reset_for_tests() -> None:
    global _cipher, _id_key, _ready, _key_was_new
    _wal_warned.clear()
    _cipher = None
    _id_key = b""
    _ready = False
    _key_was_new = False
