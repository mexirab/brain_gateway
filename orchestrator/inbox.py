"""Dashboard inbox: reminders + selfcare nudges waiting for a tap in /chat.

The self-hosted replacement for the Telegram Done/Snooze buttons. Every
delivered reminder and every selfcare nudge becomes one row in
``inbox_items``, and so do the informational system messages that used to be
Telegram-only (kind ``message``: morning/evening briefing digests and the
missed-reminder recap — Dismiss only, no Done/Snooze); the dashboard chat tray lists the unresolved ones and
resolves them through ``routes_inbox``. A finished ``make_media`` picture or
video is a card too (kind ``media``, ref = the media id the dashboard loads
from ``/api/media/{id}``; Dismiss only), and so is a finished ``make_music``
song (kind ``music``, ref = the song id behind ``/api/music/{id}``).

Resolution is shared across channels: an ack from ntfy/Pushover/Telegram
(``reminder_actions``) or a selfcare log from any path (voice, routine,
Telegram — ``selfcare_manager._resolve_inbox``) clears the card, so the tray
never shows something already dealt with elsewhere.

The add/resolve/list functions are sync SQLite (callers run add_* via
asyncio.to_thread and then call ``notify`` on the loop for Web Push).
Callers wrap them in try/except: a failed insert only costs the card, never
the reminder. Logs carry ids/kinds/lengths only.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from orchestrator.metrics import INBOX_ITEMS_TOTAL, INBOX_RESOLVED_TOTAL
from orchestrator.state_store import get_db

logger = logging.getLogger(__name__)

KINDS = ("reminder", "selfcare", "message", "media", "music")
SELFCARE_KINDS = ("medication", "meal", "water", "movement")
# Informational cards (kind "message"); the ref names which one. Each ref also
# picks the generic lock-screen text in webpush_manager — briefings carry med
# and calendar text, so a message body is never shown on a lock screen.
MESSAGE_REFS = (
    "morning_briefing",
    "evening_briefing",
    "missed_recap",
    "self_audit",
    "media_failed",
    "music_failed",
    "light_pairing",  # a new Light Phone asked to pair outside a pairing window
    "event_scout",  # the After 5 scout's weekly digest (event_scout.py)
)
RESOLUTIONS = ("done", "snoozed", "dismissed", "superseded")

# Cards older than this drop out of the tray: a day-old "drink water" isn't
# actionable. They stay in the table (unresolved) until pruned.
PENDING_WINDOW_HOURS = 24
KEEP_DAYS = 30
_MAX_TEXT = 500
# A briefing digest (weather + events + meds + parked item) runs longer than a
# reminder; the tray scrolls.
_MAX_MESSAGE_TEXT = 2000


def _now() -> str:
    return datetime.now().isoformat()


def _add(kind: str, ref: str, text: str) -> Dict[str, Any]:
    cap = _MAX_MESSAGE_TEXT if kind == "message" else _MAX_TEXT
    item = {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "ref": ref,
        "text": (text or "")[:cap],
        "created_at": _now(),
    }
    with get_db() as conn:
        conn.execute(
            "INSERT INTO inbox_items (id, kind, ref, text, created_at) VALUES (?, ?, ?, ?, ?)",
            (item["id"], kind, ref, item["text"], item["created_at"]),
        )
    INBOX_ITEMS_TOTAL.labels(kind=kind).inc()
    logger.info("[INBOX] Added %s item %s (%d chars)", kind, item["id"], len(item["text"]))
    return item


def notify(item: Optional[Dict[str, Any]]) -> None:
    """Web Push a new card to subscribed devices and wake paired Light Phones
    (they fetch the card over /light/v1). Fire-and-forget; call from the event
    loop (the add_* helpers run in a worker thread). Never raises."""
    if not item:
        return
    try:
        from orchestrator import webpush_manager

        webpush_manager.fire_inbox_push(item)
    except Exception as e:
        logger.warning("[INBOX] Web Push dispatch failed: %s", type(e).__name__)
    try:
        from orchestrator import light_push

        light_push.fire_wake("inbox")
    except Exception as e:
        logger.warning("[INBOX] Light Phone wake failed: %s", type(e).__name__)


def _resolve_where(where: str, params: tuple, kind: str, resolution: str, via: str) -> int:
    with get_db() as conn:
        cur = conn.execute(
            f"UPDATE inbox_items SET resolved_at = ?, resolution = ?, resolved_via = ? "
            f"WHERE resolved_at IS NULL AND {where}",
            (_now(), resolution, via, *params),
        )
        n = cur.rowcount
    if n:
        INBOX_RESOLVED_TOTAL.labels(kind=kind, resolution=resolution, via=via).inc(n)
    return n


def add_reminder_item(reminder_id: str, text: str) -> Dict[str, Any]:
    """A reminder was delivered. Replaces any older open card for the same
    reminder (a snoozed reminder coming back, or a retry) so it shows once."""
    _resolve_where("kind = 'reminder' AND ref = ?", (reminder_id,), "reminder", "superseded", "redelivered")
    return _add("reminder", reminder_id, text)


def add_selfcare_item(kind: str, text: str) -> Optional[Dict[str, Any]]:
    """A selfcare nudge fired. The newest nudge of a kind supersedes the old
    one — two "drink water" cards would be one too many."""
    if kind not in SELFCARE_KINDS:
        return None
    _resolve_where("kind = 'selfcare' AND ref = ?", (kind,), "selfcare", "superseded", "renudged")
    return _add("selfcare", kind, text)


def add_message_item(ref: str, text: str) -> Optional[Dict[str, Any]]:
    """An informational message (briefing digest, missed-reminder recap).
    Today's briefing supersedes yesterday's unread one of the same ref; a
    ``media_failed`` / ``music_failed`` card doesn't (each names its own failed job)."""
    if ref not in MESSAGE_REFS or not (text or "").strip():
        return None
    if ref not in ("media_failed", "music_failed"):
        _resolve_where("kind = 'message' AND ref = ?", (ref,), "message", "superseded", "renewed")
    return _add("message", ref, text)


def add_media_item(media_id: str, media_kind: str) -> Dict[str, Any]:
    """A make_media picture/video is ready. The text is fixed (never the
    prompt): it is also the lock-screen push text."""
    text = "Your video is ready" if media_kind == "video" else "Your picture is ready"
    return _add("media", media_id, text)


def add_music_item(music_id: str) -> Dict[str, Any]:
    """A make_music song is ready. Fixed text (never the style or the lyrics):
    it is also the lock-screen push text."""
    return _add("music", music_id, "Your song is ready")


async def post_message(ref: str, text: str, push: bool = True) -> Optional[Dict[str, Any]]:
    """Add a message card and (unless ``push`` is False) Web Push it. For
    async jobs; never raises."""
    try:
        item = await asyncio.to_thread(add_message_item, ref, text)
    except Exception as e:
        logger.warning("[INBOX] Message card %s failed: %s", ref, type(e).__name__)
        return None
    if push:
        notify(item)
    return item


def resolve_reminder(reminder_id: str, resolution: str, via: str) -> int:
    """Close the open card(s) for a reminder. Returns rows changed."""
    return _resolve_where("kind = 'reminder' AND ref = ?", (reminder_id,), "reminder", resolution, via)


def resolve_selfcare(kind: str, resolution: str, via: str) -> int:
    """Close the open card for a selfcare kind (logged some other way)."""
    return _resolve_where("kind = 'selfcare' AND ref = ?", (kind,), "selfcare", resolution, via)


def resolve_item(item_id: str, resolution: str, via: str) -> bool:
    item = get_item(item_id)
    if item is None:
        return False
    return _resolve_where("id = ?", (item_id,), item["kind"], resolution, via) > 0


def reopen_item(item_id: str) -> bool:
    """Undo a resolve (the action behind it failed), so the card can be retried."""
    with get_db() as conn:
        return (
            conn.execute(
                "UPDATE inbox_items SET resolved_at = NULL, resolution = NULL, resolved_via = NULL WHERE id = ?",
                (item_id,),
            ).rowcount
            > 0
        )


def get_item(item_id: str) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()
    return dict(row) if row else None


def list_pending(limit: int = 20) -> List[Dict[str, Any]]:
    """Unresolved cards from the last PENDING_WINDOW_HOURS, newest first."""
    since = (datetime.now() - timedelta(hours=PENDING_WINDOW_HOURS)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, kind, ref, text, created_at FROM inbox_items "
            "WHERE resolved_at IS NULL AND created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (since, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def cleanup_old(keep_days: int = KEEP_DAYS) -> int:
    cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat()
    with get_db() as conn:
        return conn.execute("DELETE FROM inbox_items WHERE created_at < ?", (cutoff,)).rowcount
