"""Light Phone bridge: the Messages screen (``/light/v1/messages/*``).

Auth is the bridge's own and runs first (``BearerAuthMiddleware`` →
``light_auth.check``: LIGHT_TOKEN only, a valid ``X-Light-Device``, the
per-device limit, 16 KB bodies, 404 for everything while ``LIGHT_ENABLED`` is
off). Every route here also needs the device approved
(``routes_light._paired``) and the message store on (404 ``feature_off``
otherwise, which the phone shows as "Off on Jupiter.").

- ``GET /threads``: unmuted threads newest first (``before`` pages), the muted
  ones on the first page, and each source's health.
- ``GET /threads/{id}``: a thread and its newest messages, oldest first.
- ``POST /threads/{id}/reply`` ``{client_msg_id, text}``: 202, sent in the
  background; the phone sees ``sending`` → ``sent`` / ``failed`` on the
  message. Only to a thread that already exists: the phone can't name a new
  recipient. A retry with the same ``client_msg_id`` never sends twice; a
  ``failed`` one is sent again.
- ``POST /threads/{id}/read``: read in Jess's store (not on the Mac: that needs
  BlueBubbles' Private API).
- ``POST /threads/{id}/mute`` ``{muted}``: the owner's exclusion list.

``admin_router``: ``GET /api/messages/status`` (API_TOKEN, tailnet only; the
edge guard 404s /api for light-edge traffic): sources and counts, no content.

**No model can send a message.** No LLM tool calls ``send``: only a request from
an approved phone does, so text from someone else can't talk Jess into
sending anything.

Logs: thread / message id prefixes, lengths, result codes. Never text, names
or addresses.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, Optional, Set

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from orchestrator import imessage_source, jobs_messages, messages_store
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import MESSAGES_SENT_TOTAL
from orchestrator.routes_light import _device, _err, _json, _paired

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1/messages")
admin_router = APIRouter(prefix="/api/messages")

_THREAD_ID_RE = re.compile(r"^[0-9a-f]{20}\Z")
_CLIENT_MSG_RE = re.compile(r"^[A-Za-z0-9-]{8,64}\Z")
REPLIES_PER_MINUTE = 10  # per phone
MAX_IN_FLIGHT = 2  # replies being sent at once, per phone

_reply_times: Dict[str, Deque[float]] = {}
_in_flight: Dict[str, Set[str]] = {}
_bg_tasks: Set[asyncio.Task] = set()


def _off() -> Optional[JSONResponse]:
    return None if jobs_messages.available() else _err("feature_off", 404)


def _page_args(limit: str, before: str) -> Optional[tuple]:
    """``(limit, before)`` from query strings, or None when malformed."""
    if not re.fullmatch(r"\d{1,2}", limit or "") or not 1 <= int(limit) <= 50:
        return None
    if not before:
        return int(limit), None
    try:
        value = float(before)
    except ValueError:
        return None
    if not 0 < value < 1e11:
        return None
    return int(limit), value


async def _thread_or_404(tid: str) -> Optional[Dict[str, Any]]:
    if not _THREAD_ID_RE.fullmatch(tid):
        return None
    return await asyncio.to_thread(messages_store.get_thread, tid)


def _public(thread: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in thread.items() if k != "ref"}


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


@router.get("/threads")
async def list_threads(request: Request, limit: str = "30", before: str = ""):
    if err := await _paired(request):
        return err
    if err := _off():
        return err
    args = _page_args(limit, before)
    if args is None:
        return _err("bad_page", 400)
    page = await asyncio.to_thread(messages_store.list_threads, *args)
    return JSONResponse({"ok": True, **page, "sources": jobs_messages.sources_status()})


@router.get("/threads/{tid}")
async def read_thread(tid: str, request: Request, limit: str = "30", before: str = ""):
    if err := await _paired(request):
        return err
    if err := _off():
        return err
    args = _page_args(limit, before)
    if args is None:
        return _err("bad_page", 400)
    thread = await _thread_or_404(tid)
    if thread is None:
        return _err("not_found", 404)
    page = await asyncio.to_thread(messages_store.thread_messages, tid, *args)
    return JSONResponse({"ok": True, "thread": _public(thread), **page})


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


@router.post("/threads/{tid}/read")
async def mark_read(tid: str, request: Request):
    if err := await _paired(request):
        return err
    if err := _off():
        return err
    if not _THREAD_ID_RE.fullmatch(tid) or not await asyncio.to_thread(messages_store.mark_read, tid):
        return _err("not_found", 404)
    return JSONResponse({"ok": True})


@router.post("/threads/{tid}/mute")
async def mute(tid: str, request: Request):
    if err := await _paired(request):
        return err
    if err := _off():
        return err
    body = await _json(request)
    if body is None or not isinstance(body.get("muted"), bool):
        return _err("bad_body", 400)
    if not _THREAD_ID_RE.fullmatch(tid) or not await asyncio.to_thread(messages_store.set_muted, tid, body["muted"]):
        return _err("not_found", 404)
    # log-safe: opaque thread id prefix and a flag, not user content
    logger.info("[MESSAGES] Thread %s %s from the phone", tid[:8], "muted" if body["muted"] else "unmuted")
    return JSONResponse({"ok": True, "muted": body["muted"]})


def _limited(device_id: str) -> Optional[str]:
    if len(_in_flight.get(device_id, ())) >= MAX_IN_FLIGHT:
        return "busy"
    now = time.monotonic()
    window = _reply_times.setdefault(device_id, deque())
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= REPLIES_PER_MINUTE:
        return "rate_limited"
    window.append(now)
    return None


@router.post("/threads/{tid}/reply")
async def reply(tid: str, request: Request):
    if err := await _paired(request):
        return err
    if err := _off():
        return err
    body = await _json(request)
    if body is None:
        return _err("bad_body", 400)
    client_msg_id, raw = body.get("client_msg_id"), body.get("text")
    if not isinstance(client_msg_id, str) or not _CLIENT_MSG_RE.fullmatch(client_msg_id):
        return _err("bad_client_msg_id", 400)
    if not isinstance(raw, str):
        return _err("empty_message", 400)
    outgoing = imessage_source.clean_outgoing(raw)
    if not outgoing:
        return _err("empty_message", 400)
    if len(outgoing) > settings.messages_reply_max_chars:
        return _err("message_too_long", 413, max_chars=settings.messages_reply_max_chars)
    thread = await _thread_or_404(tid)
    if thread is None:
        return _err("not_found", 404)
    if thread["source"] not in jobs_messages.enabled_sources():
        return _err("source_off", 409)
    if not thread["ref"] or thread["ref"] == messages_store.UNREADABLE:
        return _err("not_found", 404)

    device_id = _device(request)
    existing = await asyncio.to_thread(messages_store.get_outgoing, tid, client_msg_id)
    if existing is not None and existing["status"] != "failed":
        # A retry of a reply we already have: never send it twice.
        return JSONResponse({"ok": True, **existing}, status_code=200 if existing["status"] == "sent" else 202)
    if limited := _limited(device_id):
        MESSAGES_SENT_TOTAL.labels(source=thread["source"], result=limited).inc()
        return _err(limited, 429)
    if existing is None:
        row, created = await asyncio.to_thread(messages_store.add_outgoing, tid, client_msg_id, outgoing)
        if row is None:
            return _err("not_found", 404)
        if not created:  # a retry raced this one: it is already on its way
            return JSONResponse({"ok": True, **row}, status_code=202)
    else:
        if not await asyncio.to_thread(messages_store.retry_outgoing, tid, client_msg_id):
            return JSONResponse({"ok": True, **existing}, status_code=202)
        row = {"id": existing["id"], "status": "sending"}
    _in_flight.setdefault(device_id, set()).add(row["id"])
    task = asyncio.create_task(_send(device_id, row["id"], thread["source"], thread["ref"], outgoing))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    # log-safe: opaque thread / message id prefixes and a length, not user content
    logger.info("[MESSAGES] Reply %s to thread %s (%d chars)", row["id"][:8], tid[:8], len(outgoing))
    return JSONResponse({"ok": True, "id": row["id"], "status": "sending"}, status_code=202)


async def _send(device_id: str, message_id: str, source: str, ref: str, outgoing: str) -> None:
    """Hand a reply to its source and record the outcome. Never raises."""
    result = "error"
    try:
        async with imessage_source.new_client() as client:
            guid = await imessage_source.send(client, ref, outgoing, f"jess-{uuid.uuid4().hex}")
        await asyncio.to_thread(messages_store.set_sent, message_id, source, guid)
        result = "sent"
    except imessage_source.BlueBubblesError as e:
        result = e.code
        if e.code != "timeout":  # a timeout may still have gone out: the poll confirms it, or it expires
            await asyncio.to_thread(messages_store.set_failed, message_id)
    except Exception as e:  # noqa: BLE001
        # log-safe: random message id prefix and an exception class, not user content
        logger.error("[MESSAGES] Reply %s failed: %s at %s", message_id[:8], exc_brief(e), exc_where(e))
        await asyncio.to_thread(messages_store.set_failed, message_id)
    finally:
        _in_flight.get(device_id, set()).discard(message_id)
        MESSAGES_SENT_TOTAL.labels(source=source, result=result).inc()
    log = logger.info if result == "sent" else logger.warning
    # log-safe: random message id prefix, a source name and a result code, not user content
    log("[MESSAGES] Reply %s via %s: %s", message_id[:8], source, result)


# ---------------------------------------------------------------------------
# Owner status
# ---------------------------------------------------------------------------


@admin_router.get("/status")
async def status():
    if not settings.messages_enabled:
        return JSONResponse({"ok": True, "enabled": False})
    ready = messages_store.is_ready()
    return JSONResponse(
        {
            "ok": True,
            "enabled": True,
            "store_ready": ready,
            "sources": jobs_messages.sources_status(),
            "counts": await asyncio.to_thread(messages_store.counts) if ready else {},
            "unread": await asyncio.to_thread(messages_store.unread_total) if ready else 0,
            "keep_days": settings.messages_keep_days,
        }
    )


def reset_for_tests() -> None:
    _reply_times.clear()
    _in_flight.clear()
