"""Light Phone bridge: the Comms app's routes (``/light/v1/messages/*``).

Auth is the bridge's own and runs first (``BearerAuthMiddleware`` →
``light_auth.check``: LIGHT_TOKEN only, a valid ``X-Light-Device``, the
per-device limit, 16 KB bodies, 404 for everything while ``LIGHT_ENABLED`` is
off). Every route here also needs the device approved
(``routes_light._paired``), registered as the Comms app (``_gate``: 403
``tool_not_allowed`` for any other pairing; ``messages_unread`` in
``/status`` and ``/sync`` stays a count for every device), and the message
store on (404 ``feature_off`` otherwise).

- ``GET /threads``: every thread by recent activity (``before`` pages), muted
  ones included and flagged (muting never hides a chat), and each source's
  health.
- ``GET /threads/{id}``: a thread and its newest messages, oldest first; a reply
  sent from the phone carries its ``client_msg_id`` (null on every other row).
- ``POST /threads/{id}/reply`` ``{client_msg_id, text, resend?}``: 202, sent in
  the background; the phone sees ``sending`` → ``sent`` / ``failed`` on the
  message. Only to a thread that already exists: the phone can't name a new
  recipient. A repeat of a ``client_msg_id`` Jupiter already has answers from
  that reply's row and sends nothing (an automatic replay can never make a
  second iMessage); only ``resend: true`` (the owner's "send again") sends a
  ``failed`` one, or one stuck in ``sending`` past 15 min, again.
- ``POST /threads/{id}/read``: read in Jess's store (not on the Mac: that needs
  BlueBubbles' Private API).
- ``POST /threads/{id}/mute`` ``{muted}``: the owner's exclusion list.
- ``POST /threads/{id}/remove``: "Remove from Light": Jupiter's copy of the
  conversation goes (``messages_store.remove_thread``); the iPhone and the Mac
  keep everything, BlueBubbles is never asked to delete. A newer message brings
  it back with only that message (the owner's own one only from 2 min after the
  removal: ``messages_store._removal_covers``). 409 ``reply_sending`` while a
  reply made in the last minute is still on its way.

``admin_router``: ``GET /api/messages/status`` (API_TOKEN, tailnet only; the
edge guard 404s /api for light-edge traffic): sources and counts, no content.

**No model can send a message.** No LLM tool calls a source's ``send``
(iMessage, Signal or WhatsApp): only a request from an approved phone does, so text from
someone else can't talk Jess into sending anything. A reply goes out through
its thread's own source (``_SENDERS``), with the same ``client_msg_id`` /
``resend`` rules for every source.

Logs: thread / message id prefixes, lengths, result codes. Never text, names
or addresses. The access log masks the thread id in these paths
(``log_config.StripQueryStringFilter``). Metric: ``bgw_light_tool_actions_total``
``{tool="comms"}``, one count per request (``_RESULTS``); the send itself is
``bgw_messages_sent_total``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, Iterator, Optional, Set, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from orchestrator import imessage_source, jobs_messages, light_push, messages_store, signal_source, whatsapp_source
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL, MESSAGES_SENT_TOTAL
from orchestrator.routes_light import _device, _err, _json, _paired

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1/messages")
admin_router = APIRouter(prefix="/api/messages")

_THREAD_ID_RE = re.compile(r"^[0-9a-f]{20}\Z")
_CLIENT_MSG_RE = re.compile(r"^[A-Za-z0-9-]{8,64}\Z")
TOOL = "comms"  # the only pairing these routes answer (light_push.TOOLS / LOCKED_TOOLS)
NOT_ALLOWED_LOG_EVERY_S = 600  # one tool_not_allowed WARNING per device per 10 min
REPLIES_PER_MINUTE = 10  # per phone
MAX_IN_FLIGHT = 2  # replies being sent at once, per phone
# Retry-After for a busy refusal: a send takes a few seconds. Without the header the phone holds
# every call for 30 s, and the Comms app sends a burst of replies typed offline one after another.
BUSY_RETRY_AFTER_S = 2

_reply_times: Dict[str, Deque[float]] = {}
_in_flight: Dict[str, Set[str]] = {}
_bg_tasks: Set[asyncio.Task] = set()
_not_allowed_logged: Dict[str, float] = {}


# bgw_light_tool_actions_total{tool="comms"} results per action (metrics.py pre-creates every
# pair): ok, an error code the phone got, or error (an exception: a 500). reply also has
# resent (a failed reply sent again on resend: true) and replay (answered from the reply's
# row: nothing sent).
_GATE_RESULTS = ("tool_not_allowed", "feature_off", "error")
_RESULTS: Dict[str, Tuple[str, ...]] = {
    "list": ("ok", "bad_page", *_GATE_RESULTS),
    "thread": ("ok", "bad_page", "not_found", *_GATE_RESULTS),
    "read": ("ok", "not_found", *_GATE_RESULTS),
    "mute": ("ok", "bad_body", "not_found", *_GATE_RESULTS),
    "remove": ("ok", "reply_sending", "not_found", *_GATE_RESULTS),
    "reply": (
        "ok",
        "resent",
        "replay",
        "busy",
        "rate_limited",
        "bad_body",
        "bad_client_msg_id",
        "empty_message",
        "message_too_long",
        "not_found",
        "source_off",
        *_GATE_RESULTS,
    ),
}


def _count(action: str, result: str) -> None:
    LIGHT_TOOL_ACTIONS_TOTAL.labels(tool=TOOL, action=action, result=result).inc()


def _refuse(action: str, code: str, status: int, **extra: Any) -> JSONResponse:
    _count(action, code)
    return _err(code, status, **extra)


@contextlib.contextmanager
def _counting_errors(action: str) -> Iterator[None]:
    """An exception (a store failure: FastAPI answers 500) counts as ``error``, then goes on up."""
    try:
        yield
    except Exception:
        _count(action, "error")
        raise


def _off(action: str) -> Optional[JSONResponse]:
    return None if jobs_messages.available() else _refuse(action, "feature_off", 404)


async def _gate(request: Request, action: str) -> Optional[JSONResponse]:
    """An approved device, and only the Comms app's own pairing (``light_push.approved_tool``,
    recorded on its first registration; a pairing window never approves it: LOCKED_TOOLS). Every
    other app's pairing (Jess, Shopping, …) gets 403 ``tool_not_allowed``, so a leaked token
    or a lost phone with only Shopping paired can't read or send messages. Then messages on."""
    if err := await _paired(request):
        return err
    device_id = _device(request)
    if await asyncio.to_thread(light_push.approved_tool, device_id) != TOOL:
        now = time.monotonic()
        if now - _not_allowed_logged.get(device_id, -NOT_ALLOWED_LOG_EVERY_S) >= NOT_ALLOWED_LOG_EVERY_S:
            _not_allowed_logged[device_id] = now
            # log-safe: random device id prefix and a fixed action name
            logger.warning("[MESSAGES] %s refused for %s: not the Comms app's pairing", action, device_id[:8])
        return _refuse(action, "tool_not_allowed", 403)
    return _off(action)


def _page_args(limit: str, before: str) -> Optional[tuple]:
    """``(limit, before cursor or None)`` from query strings, or None when malformed."""
    if not re.fullmatch(r"\d{1,2}", limit or "") or not 1 <= int(limit) <= 50:
        return None
    if not before:
        return int(limit), None
    if messages_store.parse_cursor(before) is None:
        return None
    return int(limit), before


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
    with _counting_errors("list"):
        if err := await _gate(request, "list"):
            return err
        args = _page_args(limit, before)
        if args is None:
            return _refuse("list", "bad_page", 400)
        page = await asyncio.to_thread(messages_store.list_threads, *args)
        answer = JSONResponse({"ok": True, **page, "sources": jobs_messages.sources_status()})
        _count("list", "ok")  # last: a request counts once (ok, or error if building the answer raised)
        return answer


@router.get("/threads/{tid}")
async def read_thread(tid: str, request: Request, limit: str = "30", before: str = ""):
    with _counting_errors("thread"):
        if err := await _gate(request, "thread"):
            return err
        args = _page_args(limit, before)
        if args is None:
            return _refuse("thread", "bad_page", 400)
        thread = await _thread_or_404(tid)
        if thread is None:
            return _refuse("thread", "not_found", 404)
        page = await asyncio.to_thread(messages_store.thread_messages, tid, *args)
        answer = JSONResponse({"ok": True, "thread": _public(thread), **page})
        _count("thread", "ok")
        return answer


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


@router.post("/threads/{tid}/read")
async def mark_read(tid: str, request: Request):
    with _counting_errors("read"):
        if err := await _gate(request, "read"):
            return err
        if not _THREAD_ID_RE.fullmatch(tid) or not await asyncio.to_thread(messages_store.mark_read, tid):
            return _refuse("read", "not_found", 404)
        _count("read", "ok")
        return JSONResponse({"ok": True})


@router.post("/threads/{tid}/mute")
async def mute(tid: str, request: Request):
    with _counting_errors("mute"):
        if err := await _gate(request, "mute"):
            return err
        body = await _json(request)
        if body is None or not isinstance(body.get("muted"), bool):
            return _refuse("mute", "bad_body", 400)
        muted = body["muted"]
        if not _THREAD_ID_RE.fullmatch(tid) or not await asyncio.to_thread(messages_store.set_muted, tid, muted):
            return _refuse("mute", "not_found", 404)
        _count("mute", "ok")
    # log-safe: opaque thread id prefix and a flag, not user content
    logger.info("[MESSAGES] Thread %s %s from the phone", tid[:8], "muted" if muted else "unmuted")
    return JSONResponse({"ok": True, "muted": muted})


@router.post("/threads/{tid}/remove")
async def remove(tid: str, request: Request):
    """The owner's "Remove from Light": only this store's copy goes, never the iPhone's or the Mac's."""
    with _counting_errors("remove"):
        if err := await _gate(request, "remove"):
            return err
        if not _THREAD_ID_RE.fullmatch(tid):
            return _refuse("remove", "not_found", 404)
        outcome, deleted = await asyncio.to_thread(messages_store.remove_thread, tid)
        if outcome == "not_found":
            return _refuse("remove", "not_found", 404)
        if outcome == "sending":
            return _refuse("remove", "reply_sending", 409)
        _count("remove", "ok")
    # No thread id prefix: it is stable per contact, and a removal is the owner choosing not to
    # keep that conversation here.
    # log-safe: a random device id prefix and a count, not user content
    logger.info("[MESSAGES] A conversation was removed from %s (%d messages deleted)", _device(request)[:8], deleted)
    try:
        await jobs_messages.refresh_gauges()  # bgw_messages_stored, else stale until the nightly prune
    except Exception as e:  # noqa: BLE001 — the removal is done; the counts catch up at the prune
        logger.warning("[MESSAGES] Store counts unavailable: %s", exc_brief(e))
    return JSONResponse({"ok": True})


def _claim(device_id: str) -> Tuple[Optional[str], str]:
    """Take one of the phone's in-flight slots and count the send, both before
    any await (concurrent requests can't all pass the check). Returns
    ``(refusal code, "")`` or ``(None, slot)``: release the slot with ``_release``."""
    slots = _in_flight.setdefault(device_id, set())
    if len(slots) >= MAX_IN_FLIGHT:
        return "busy", ""
    now = time.monotonic()
    window = _reply_times.setdefault(device_id, deque())
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= REPLIES_PER_MINUTE:
        return "rate_limited", ""
    window.append(now)
    slot = f"pending-{uuid.uuid4().hex}"  # until the reply row exists
    slots.add(slot)
    return None, slot


def _retry_after(device_id: str, refused: str) -> int:
    """Seconds until the phone's next reply can get through: a busy slot frees in a few seconds,
    the per-minute window when its oldest send turns a minute old."""
    if refused == "busy":
        return BUSY_RETRY_AFTER_S
    window = _reply_times.get(device_id)
    if not window:
        return 1
    return max(1, min(60, int(60 - (time.monotonic() - window[0])) + 1))


def _release(device_id: str, slot: str) -> None:
    _in_flight.get(device_id, set()).discard(slot)


async def _imessage_send(ref: str, outgoing: str, message_id: str) -> Optional[str]:
    async with imessage_source.new_client() as client:
        return await imessage_source.send(client, ref, outgoing, f"jess-{uuid.uuid4().hex}")


async def _signal_send(ref: str, outgoing: str, message_id: str) -> Optional[str]:
    async with signal_source.new_client() as client:
        return await signal_source.send(client, ref, outgoing)


async def _whatsapp_send(ref: str, outgoing: str, message_id: str) -> Optional[str]:
    # The reply's row id is GOWA's Idempotency-Key: "send again" after a lost answer
    # gets the first send's answer instead of a second copy (whatsapp_source.send).
    async with whatsapp_source.new_client() as client:
        return await whatsapp_source.send(client, ref, outgoing, message_id)


# source → coroutine(ref, text, reply row id) → the sent message's id (or None); raises
# the source's error with a ``code`` (``definite`` says it certainly didn't go out).
_SENDERS = {
    "imessage": (_imessage_send, imessage_source.BlueBubblesError, imessage_source.DEFINITE_SEND_FAILURES),
    "signal": (_signal_send, signal_source.SignalError, signal_source.DEFINITE_SEND_FAILURES),
    "whatsapp": (_whatsapp_send, whatsapp_source.WhatsAppError, whatsapp_source.DEFINITE_SEND_FAILURES),
}
SEND_DEADLINE_SECONDS = 60


@router.post("/threads/{tid}/reply")
async def reply(tid: str, request: Request):
    with _counting_errors("reply"):
        answer, result = await _reply(tid, request)
        if result:  # None: _gate counted its own refusal, or _paired's isn't counted
            _count("reply", result)
        return answer


def _replayed(row: Dict[str, Any]) -> JSONResponse:
    """A reply Jupiter already has, answered as it stands (202 while it is on its way, else 200);
    nothing is sent. Every ``replay`` count logs this line."""
    # log-safe: random message id prefix and a status, not user content
    logger.info("[MESSAGES] Reply %s again from the phone: %s, nothing sent", row["id"][:8], row["status"])
    return JSONResponse({"ok": True, **row}, status_code=202 if row["status"] == "sending" else 200)


async def _reply(tid: str, request: Request) -> Tuple[JSONResponse, Optional[str]]:
    """The reply route's answer and its metric result (``_RESULTS["reply"]``)."""
    if err := await _gate(request, "reply"):
        return err, None
    body = await _json(request)
    if body is None or not isinstance(body.get("resend", False), bool):
        return _err("bad_body", 400), "bad_body"
    client_msg_id, raw, resend = body.get("client_msg_id"), body.get("text"), body.get("resend", False)
    if not isinstance(client_msg_id, str) or not _CLIENT_MSG_RE.fullmatch(client_msg_id):
        return _err("bad_client_msg_id", 400), "bad_client_msg_id"
    if not isinstance(raw, str):
        return _err("empty_message", 400), "empty_message"
    outgoing = messages_store.clean_outgoing(raw)
    if not outgoing:
        return _err("empty_message", 400), "empty_message"
    if len(outgoing) > settings.messages_reply_max_chars:
        return _err("message_too_long", 413, max_chars=settings.messages_reply_max_chars), "message_too_long"
    if not _THREAD_ID_RE.fullmatch(tid):
        return _err("not_found", 404), "not_found"
    existing = await asyncio.to_thread(messages_store.get_outgoing, tid, client_msg_id)
    if existing is not None and not (resend and existing["status"] == "failed"):
        # A reply Jupiter already has: never send it twice, and answer from its row whatever the
        # thread's state now (checked below only for a send). A failed one (or one stuck in
        # "sending" past 15 min, which reads as failed) goes out again only on resend: true, the
        # owner's "send again"; the phone's automatic replay of a queued reply never carries it.
        return _replayed(existing), "replay"
    thread = await asyncio.to_thread(messages_store.get_thread, tid)
    if thread is None:
        return _err("not_found", 404), "not_found"
    if thread["source"] not in jobs_messages.enabled_sources() or thread["source"] not in _SENDERS:
        return _err("source_off", 409), "source_off"
    if not thread["ref"] or thread["ref"] == messages_store.UNREADABLE:
        return _err("not_found", 404), "not_found"

    device_id = _device(request)
    refused, slot = _claim(device_id)
    if refused:
        MESSAGES_SENT_TOTAL.labels(source=thread["source"], result=refused).inc()
        answer = _err(refused, 429)
        answer.headers["Retry-After"] = str(_retry_after(device_id, refused))
        return answer, refused
    try:
        if existing is None:
            row, created = await asyncio.to_thread(messages_store.add_outgoing, tid, client_msg_id, outgoing)
            if row is None:
                _release(device_id, slot)
                return _err("not_found", 404), "not_found"
            if not created:  # a retry raced this one: it is already on its way
                _release(device_id, slot)
                return _replayed(row), "replay"
        else:
            # Send the text that was stored the first time, whatever this resend carries. Only a
            # failed or stale "sending" row goes back to sending (retry_outgoing): a resend replayed
            # after its answer was lost finds it sending or sent, and sends nothing.
            stored = await asyncio.to_thread(messages_store.retry_outgoing, tid, client_msg_id)
            if stored is None:  # not retryable after all (a racing resend, or its copy just came back)
                _release(device_id, slot)
                now_row = await asyncio.to_thread(messages_store.get_outgoing, tid, client_msg_id) or existing
                return _replayed(now_row), "replay"
            row, outgoing = {"id": existing["id"], "status": "sending"}, stored
    except BaseException:
        _release(device_id, slot)
        raise
    slots = _in_flight[device_id]
    slots.discard(slot)
    slots.add(row["id"])
    task = asyncio.create_task(_send(device_id, row["id"], thread["source"], thread["ref"], outgoing))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    resent = existing is not None
    # log-safe: opaque message id prefix and a length, not user content
    logger.info("[MESSAGES] Reply %s (%d chars)%s", row["id"][:8], len(outgoing), " sent again" if resent else "")
    return JSONResponse({"ok": True, "id": row["id"], "status": "sending"}, status_code=202), (
        "resent" if resent else "ok"
    )


async def _send(device_id: str, message_id: str, source: str, ref: str, outgoing: str) -> None:
    """Hand a reply to its source and record the outcome. Never raises.

    A definite failure marks it ``failed`` (the phone offers a retry). Anything
    else (a timeout, a connection dropped mid-answer, a 5xx while it was
    sending) leaves it ``sending``: it may have gone out. iMessage: the poll's
    copy confirms it. Signal: no copy ever comes back (signal-cli doesn't
    receive its own sends; any 2xx already counts as sent), so after 15 min it
    reads as failed and "send again" may deliver a second copy (a known limit,
    docs/MESSAGES.md). WhatsApp: no copy comes back either (GOWA doesn't send
    its own sends back), but the reply's row id is GOWA's Idempotency-Key, so
    "send again" after a lost answer gets the first send's answer, not a
    second copy (unless whatsapp-api restarted in between). Either way "tap to
    retry" never sends while it is still ``sending``.
    """
    send, error_type, definite = _SENDERS[source]
    result = "error"
    try:
        guid = await asyncio.wait_for(send(ref, outgoing, message_id), timeout=SEND_DEADLINE_SECONDS)
        await asyncio.to_thread(messages_store.set_sent, message_id, source, guid)
        result = "sent"
    except error_type as e:
        result = e.code
        if e.code in definite:
            await _mark_failed(message_id)
    except TimeoutError:
        result = "timeout"
    except Exception as e:  # noqa: BLE001
        # log-safe: random message id prefix and an exception class, not user content
        logger.error("[MESSAGES] Reply %s failed: %s at %s", message_id[:8], exc_brief(e), exc_where(e))
    finally:
        _release(device_id, message_id)
        MESSAGES_SENT_TOTAL.labels(source=source, result=result).inc()
    log = logger.info if result == "sent" else logger.warning
    # log-safe: random message id prefix, a source name and a result code, not user content
    log("[MESSAGES] Reply %s via %s: %s", message_id[:8], source, result)


async def _mark_failed(message_id: str) -> None:
    try:
        await asyncio.to_thread(messages_store.set_failed, message_id)
    except Exception as e:  # noqa: BLE001
        # log-safe: random message id prefix and an exception class, not user content
        logger.error("[MESSAGES] Reply %s not marked failed: %s", message_id[:8], exc_brief(e))


# ---------------------------------------------------------------------------
# Owner status
# ---------------------------------------------------------------------------


@admin_router.get("/status")
async def status():
    """Owner diagnostics: works even when the store doesn't (``store_error``)."""
    if not settings.messages_enabled:
        return JSONResponse({"ok": True, "enabled": False, "store_ready": messages_store.is_ready()})
    ready = messages_store.is_ready()
    answer: Dict[str, Any] = {
        "ok": True,
        "enabled": True,
        "store_ready": ready,
        "config_problems": settings.messages_config_problems,
        "light_enabled": settings.light_enabled,
        "sources": jobs_messages.sources_status(),
        "keep_days": settings.messages_keep_days,
    }
    if "signal" in answer["sources"]:
        # The listener in detail (connected for, last frame, account check): owner only, never the phone.
        answer["sources"]["signal"]["listener"] = signal_source.status()
    if "whatsapp" in answer["sources"]:
        # The device in detail (linked, connected, last event, ban, webhook refusals): owner only.
        answer["sources"]["whatsapp"]["device"] = whatsapp_source.status()
    if ready:
        try:
            answer["counts"] = await asyncio.to_thread(messages_store.counts)
            answer["unread"] = await asyncio.to_thread(messages_store.unread_total)
        except Exception as e:  # noqa: BLE001 — the page the runbooks point at must answer
            answer["store_error"] = exc_brief(e)
    return JSONResponse(answer)


def reset_for_tests() -> None:
    _reply_times.clear()
    _in_flight.clear()
    _not_allowed_logged.clear()
