"""Light Phone bridge: chat with Jess from the phone.

Same relay as the Telegram bot: the phone's message goes through the
orchestrator's own ``/v1/chat/completions`` (self-HTTP with API_TOKEN), so the
phone gets the identical Jess — mode router, fast path, tools, gates
(``ha_intent``, ``tool_intent``, ``ha_guard``). LIGHT_TOKEN never leaves the
/light surface; the relay uses API_TOKEN from inside the process.

The phone can't wait minutes on an open request, and Helios (the brain) is
usually asleep, so a turn is a job:

1. ``submit`` starts the job and waits up to ``LIGHT_CHAT_SYNC_SECONDS``.
   Answered in time → 200 with the reply. Otherwise → 202 with a job id.
2. If the chat route answers with the brain-asleep reply (``_routing.mode ==
   "brain_asleep"``) and says it dispatched a Helios wake
   (``_routing.helios_wake == "dispatched"``), the job waits for the brain
   (``check_model_health`` every 10 s, up to ``LIGHT_CHAT_WAKE_WAIT_SECONDS``)
   and re-sends the message once.
3. A reply that misses the window wakes that phone (``light_push``). Replies
   stay in ``GET /light/v1/sync`` until the phone acks them (``?ack=``), so a
   response lost on a flaky connection isn't a lost reply; a 200 answer or a
   ``/chat/jobs/{id}`` read that carried the reply counts as the ack. A retry
   with the same ``client_msg_id`` never runs the turn twice.

Voice turns (``light_voice``) start the same jobs with ``voice=True``: the
relay then carries ``X-Jess-Voice-Relay`` with a per-process token, and the
chat route treats the turn like any spoken one (``is_voice``: short spoken
replies, the voice tool set). Only this process knows the token, so no other
caller can flip a typed turn into a voice one.

A turn may carry one photo the phone uploaded first (``light_photo``, by
``photo_id``): the relay sends it as an ``image_url`` data-URL part, exactly
as the dashboard does, so vision describes it and ``make_media`` can start
from it. History keeps "[Shared a photo]" in its place (the dashboard's
marker), never the image: a later turn must not re-run vision on it. A
wake-and-retry re-sends the photo with the words.

Conversation history is RAM-only by design (like Telegram's): a rolling
window per device, cleared by ``POST /chat/new`` or a restart. Durable memory
lives in the gateway (memory palace, reminders, tasks), not in this transport.
A restart loses unfetched replies.

Logs carry ids, lengths and outcomes only — never message or reply text.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import logging
import re
import secrets
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple

import httpx

from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import LIGHT_CHAT_DURATION_SECONDS, LIGHT_CHAT_TURNS_TOTAL

logger = logging.getLogger(__name__)

RATE_LIMIT_TURNS = 10  # per device per minute
MAX_ACTIVE_TURNS = 2  # queued or running, per device
JOB_TTL_SECONDS = 3600
MAX_JOBS = 200
BRAIN_POLL_SECONDS = 10.0
_RELAY_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
_CLIENT_MSG_RE = re.compile(r"^[A-Za-z0-9-]{8,64}\Z")
_FINISHED = ("done", "error")

_ASLEEP_GAVE_UP = (
    "I couldn't wake my brain in time, so I didn't get to that. "
    "Your reminders and nudges are still running — try me again in a few minutes."
)
_RELAY_FAILED = "I couldn't reach the gateway just now. Try again in a minute."

# Marks a relay request as a voice turn (see the module docstring).
VOICE_RELAY_HEADER = "x-jess-voice-relay"
_VOICE_RELAY_TOKEN = secrets.token_hex(16)


def is_voice_relay(headers: Any) -> bool:
    """True when a chat request is this process's own voice-turn relay."""
    sent = headers.get(VOICE_RELAY_HEADER, "")
    # Bytes, not str: compare_digest raises on non-ASCII text (headers decode as latin-1).
    return bool(sent) and hmac.compare_digest(sent.encode("latin-1", "replace"), _VOICE_RELAY_TOKEN.encode())


_conversations: Dict[str, Dict[str, Any]] = {}
_jobs: Dict[str, Dict[str, Any]] = {}
_by_client_msg: Dict[Tuple[str, str], str] = {}
_device_locks: Dict[str, asyncio.Lock] = {}
_turn_times: Dict[str, Deque[float]] = {}
_bg_tasks: set[asyncio.Task] = set()


def _lock(device_id: str) -> asyncio.Lock:
    lock = _device_locks.get(device_id)
    if lock is None:
        lock = _device_locks[device_id] = asyncio.Lock()
    return lock


def _conversation(device_id: str) -> Dict[str, Any]:
    conv = _conversations.get(device_id)
    if conv is None or not conv["history"]:
        # A new conversation id whenever the history is empty, so auto_learn
        # extracts each conversation once (same rule as Telegram).
        conv = _conversations[device_id] = {"history": [], "started": int(time.time())}
    return conv


def new_conversation(device_id: str) -> None:
    _conversations.pop(device_id, None)


def history(device_id: str) -> List[Dict[str, str]]:
    conv = _conversations.get(device_id)
    return list(conv["history"]) if conv else []


def active_jobs() -> int:
    """Jobs still queued, running or waiting for the brain (all devices)."""
    return sum(1 for job in _jobs.values() if job["status"] not in _FINISHED)


def unread_replies() -> int:
    """Finished replies no phone has acked yet (all devices)."""
    return sum(1 for job in _jobs.values() if job["status"] in _FINISHED and not job["acked"])


def _prune_jobs() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    for job_id in [j for j, job in _jobs.items() if job["created"] < cutoff and job["status"] in _FINISHED]:
        job = _jobs.pop(job_id)
        _by_client_msg.pop((job["device"], job["client_msg_id"]), None)
    # Over the cap: drop the oldest finished jobs only (unfinished ones are
    # bounded by MAX_ACTIVE_TURNS per device and must keep their reply).
    for job_id in [j for j, job in _jobs.items() if job["status"] in _FINISHED][: max(0, len(_jobs) - MAX_JOBS)]:
        job = _jobs.pop(job_id)
        _by_client_msg.pop((job["device"], job["client_msg_id"]), None)


def _rate_limited(device_id: str) -> bool:
    now = time.monotonic()
    window = _turn_times.setdefault(device_id, deque())
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= RATE_LIMIT_TURNS:
        return True
    window.append(now)
    return False


def public_job(job: Dict[str, Any]) -> Dict[str, Any]:
    out = {"job_id": job["id"], "status": job["status"]}
    if job["status"] in _FINISHED:
        out["reply"] = job["reply"]
    return out


def get_job(device_id: str, job_id: str) -> Optional[Dict[str, Any]]:
    """A job of this device (another device's id reads as unknown). Reading
    a finished job counts as the phone's ack."""
    job = _jobs.get(job_id)
    if job is None or job["device"] != device_id:
        return None
    if job["status"] in _FINISHED:
        job["acked"] = True
    return job


def unacked_replies(device_id: str) -> List[Dict[str, Any]]:
    """Finished replies the phone hasn't acked yet (oldest first)."""
    return [
        public_job(job)
        for job in _jobs.values()
        if job["device"] == device_id and job["status"] in _FINISHED and not job["acked"]
    ]


def ack(device_id: str, job_ids: Iterable[str]) -> int:
    """Mark replies seen. Unknown ids and other devices' jobs are ignored."""
    n = 0
    for job_id in job_ids:
        job = _jobs.get(job_id)
        if job and job["device"] == device_id and job["status"] in _FINISHED and not job["acked"]:
            job["acked"] = True
            n += 1
    return n


def pending_replies(device_id: str) -> int:
    return len(unacked_replies(device_id))


PHOTO_MARKER = "[Shared a photo]"


def _user_content(text: str, photo: Optional[bytes]) -> Any:
    """The phone's turn as the chat route takes it: plain text, or (with a
    photo) the dashboard's shape, ``[text part?, image_url part]``."""
    if not photo:
        return text
    url = "data:image/jpeg;base64," + base64.b64encode(photo).decode("ascii")
    parts: List[Dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    return [*parts, {"type": "image_url", "image_url": {"url": url}}]


def _history_text(text: str, photo: Optional[bytes]) -> str:
    if not photo:
        return text
    return f"{PHOTO_MARKER} {text}" if text else PHOTO_MARKER


async def _relay(
    device_id: str, text: str, voice: bool = False, photo: Optional[bytes] = None
) -> Tuple[str, str, Optional[str]]:
    """One pass through /v1/chat/completions. Returns ``(reply, mode,
    helios_wake)``; mode is the chat route's ``_routing.mode`` or ``"error"``."""
    conv = _conversation(device_id)
    messages = [*conv["history"], {"role": "user", "content": _user_content(text, photo)}]
    conversation_id = f"light:{device_id[:8]}:{conv['started']}"
    headers = {"Authorization": f"Bearer {settings.api_token}"}
    if voice:
        headers[VOICE_RELAY_HEADER] = _VOICE_RELAY_TOKEN
    try:
        async with httpx.AsyncClient(timeout=_RELAY_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.light_self_url.rstrip('/')}/v1/chat/completions",
                headers=headers,
                json={"messages": messages, "stream": False, "conversation_id": conversation_id},
            )
        if resp.status_code != 200:
            logger.error("[LIGHT] Chat route returned %s", resp.status_code)
            return _RELAY_FAILED, "error", None
        data = resp.json()
        reply = (data.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        routing = data.get("_routing") or {}
        mode = str(routing.get("mode") or "ok")
        wake = routing.get("helios_wake")
    except httpx.TimeoutException:
        logger.error("[LIGHT] Chat route timed out")
        return "That took too long. Give it a minute and ask me again.", "error", None
    except Exception as e:  # noqa: BLE001
        # Class only: the relay request carried API_TOKEN.
        logger.error("[LIGHT] Chat relay failed: %s at %s", exc_brief(e), exc_where(e))
        return _RELAY_FAILED, "error", None
    return reply or "(no reply)", mode, wake if isinstance(wake, str) else None


async def _wait_for_brain(timeout_s: float) -> bool:
    from orchestrator.model_manager import check_model_health

    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if await check_model_health():
                return True
        except Exception as e:  # noqa: BLE001
            logger.debug("[LIGHT] Brain probe failed: %s", type(e).__name__)
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(BRAIN_POLL_SECONDS)


def _finish(job: Dict[str, Any], result: str) -> None:
    """Hand the outcome to whoever answers the phone: the waiting request
    (it counts it), or a push wake for a late reply."""
    from orchestrator import light_push

    job["result"] = result
    job["done_event"].set()
    if job["waiting"] and not job["wake_on_done"]:
        return
    if not job["waiting"]:
        LIGHT_CHAT_TURNS_TOTAL.labels(result="late" if result == "done" else result).inc()
        # log-safe: random job id prefix, outcome label and a length, not user content
        logger.info("[LIGHT] Late reply for job %s (%s, %d chars)", job["id"][:8], result, len(job["reply"] or ""))
    light_push.fire_wake("chat_reply", job["device"])


async def _run(job: Dict[str, Any], text: str) -> None:
    try:
        await _run_turn(job, text)
    except Exception as e:  # noqa: BLE001 — a job must always end, or the phone waits forever
        # log-safe: random job id prefix and an exception class, not user content
        logger.error("[LIGHT] Chat job %s failed: %s at %s", job["id"][:8], exc_brief(e), exc_where(e))
        job["reply"], job["status"] = _RELAY_FAILED, "error"
        LIGHT_CHAT_DURATION_SECONDS.observe(time.time() - job["created"])
        _finish(job, "error")
    finally:
        job["photo"] = None  # the job outlives the turn by an hour: don't keep the picture


async def _run_turn(job: Dict[str, Any], text: str) -> None:
    device_id = job["device"]
    started = time.monotonic()
    result = "done"
    async with _lock(device_id):
        job["status"] = "running"
        photo = job["photo"]
        reply, mode, wake = await _relay(device_id, text, job["voice"], photo)
        if mode == "brain_asleep" and wake == "dispatched":
            job["status"] = "waking"
            if await _wait_for_brain(settings.light_chat_wake_wait_seconds):
                job["status"] = "running"
                reply, mode, _ = await _relay(device_id, text, job["voice"], photo)
            else:
                reply, mode, result = _ASLEEP_GAVE_UP, "error", "asleep_timeout"
        if mode == "brain_asleep":
            result = "asleep"  # wake off or failed: the asleep reply is the answer
        elif mode == "error":
            result = "error" if result == "done" else result
        else:
            conv = _conversation(device_id)
            conv["history"].extend(
                [{"role": "user", "content": _history_text(text, photo)}, {"role": "assistant", "content": reply}]
            )
            cap = settings.light_chat_history_turns
            if len(conv["history"]) > cap:
                del conv["history"][: len(conv["history"]) - cap]
        job["reply"] = reply
        job["status"] = "error" if mode == "error" else "done"
        if photo and result != "done":
            # No answer (brain asleep, relay error): the reply says try again, so the
            # same photo_id must still work.
            from orchestrator import light_photo

            light_photo.restore(device_id, job["photo_id"], photo, job["photo_created"])
    LIGHT_CHAT_DURATION_SECONDS.observe(time.monotonic() - started)
    _finish(job, result)


def start_turn(
    device_id: str, client_msg_id: Any, text: Any, *, voice: bool = False, photo_id: Any = None
) -> Tuple[int, Dict[str, Any], Optional[Dict[str, Any]], bool]:
    """Validate, dedupe and start a chat turn without waiting for it.

    Returns ``(http_status, body, job, created)``: ``job`` is the new or
    already-known job, or None when the turn was refused (``body`` says why);
    ``created`` is True only for a job started by this call. ``submit`` waits on
    top of this; a voice turn (``light_voice``) watches the job itself.
    ``photo_id``: a photo this phone uploaded (``light_photo``); the message may
    then be empty. It is taken (used once) only once the turn starts, so a
    retry or a refused turn leaves it in place.
    """
    if not isinstance(client_msg_id, str) or not _CLIENT_MSG_RE.fullmatch(client_msg_id):
        return 400, {"ok": False, "error": "bad_client_msg_id"}, None, False
    if photo_id is not None and not isinstance(photo_id, str):
        return 400, {"ok": False, "error": "bad_photo_id"}, None, False
    if text is None and photo_id:
        text = ""
    if not isinstance(text, str) or (not text.strip() and not photo_id):
        return 400, {"ok": False, "error": "empty_message"}, None, False
    if len(text) > settings.light_chat_max_chars:
        return (
            413,
            {"ok": False, "error": "message_too_long", "max_chars": settings.light_chat_max_chars},
            None,
            False,
        )

    _prune_jobs()
    existing = _by_client_msg.get((device_id, client_msg_id))
    if existing and existing in _jobs:
        # A retry of a message we already have (flaky cellular): never run it twice.
        LIGHT_CHAT_TURNS_TOTAL.labels(result="duplicate").inc()
        job = _jobs[existing]
        if job["status"] in _FINISHED:
            job["acked"] = True
            return 200, {"ok": True, **public_job(job)}, job, False
        # The first request may be dead (client timeout): make sure the reply
        # still wakes the phone when it's ready.
        job["wake_on_done"] = True
        note = "waking" if job["status"] == "waking" else "working"
        return 202, {"ok": True, **public_job(job), "note": note}, job, False
    if sum(1 for j in _jobs.values() if j["device"] == device_id and j["status"] not in _FINISHED) >= (
        MAX_ACTIVE_TURNS
    ):
        LIGHT_CHAT_TURNS_TOTAL.labels(result="busy").inc()
        return 429, {"ok": False, "error": "busy"}, None, False
    photo: Optional[bytes] = None
    if photo_id:
        from orchestrator import light_photo

        if not light_photo.exists(device_id, photo_id):
            light_photo.note_expired()
            return 404, {"ok": False, "error": "photo_expired"}, None, False
    if _rate_limited(device_id):
        LIGHT_CHAT_TURNS_TOTAL.labels(result="rate_limited").inc()
        return 429, {"ok": False, "error": "rate_limited"}, None, False
    photo_created = 0.0
    if photo_id:
        taken = light_photo.take(device_id, photo_id)
        if taken is None:  # expired between the check and now
            return 404, {"ok": False, "error": "photo_expired"}, None, False
        photo, photo_created = taken

    job = {
        "id": uuid.uuid4().hex,
        "device": device_id,
        "client_msg_id": client_msg_id,
        "status": "queued",
        "reply": None,
        "created": time.time(),
        "acked": False,
        "waiting": True,
        "wake_on_done": False,
        "result": None,
        "voice": voice,
        "photo": photo,
        "photo_id": photo_id if photo else None,
        "photo_created": photo_created,
        "done_event": asyncio.Event(),
    }
    _jobs[job["id"]] = job
    _by_client_msg[(device_id, client_msg_id)] = job["id"]
    task = asyncio.create_task(_run(job, text.strip()))
    job["task"] = task
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    # log-safe: random job / device id prefixes, a length and flags, not user content
    logger.info(
        "[LIGHT] Chat job %s from %s (%d chars%s%s)",
        job["id"][:8],
        device_id[:8],
        len(text),
        ", voice" if voice else "",
        ", photo" if photo else "",
    )
    return 202, {"ok": True, **public_job(job)}, job, True


def job_status(job_id: Optional[str]) -> Optional[str]:
    """A chat job's status ("queued", "running", "waking", "done", "error"), or None."""
    job = _jobs.get(job_id) if job_id else None
    return job["status"] if job else None


async def submit(device_id: str, client_msg_id: Any, text: Any, photo_id: Any = None) -> Tuple[int, Dict[str, Any]]:
    """Start a chat turn and wait up to LIGHT_CHAT_SYNC_SECONDS. Returns ``(http_status, body)``."""
    status, body, job, created = start_turn(device_id, client_msg_id, text, photo_id=photo_id)
    if not created:
        return status, body
    task = job["task"]
    try:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=settings.light_chat_sync_seconds)
    except asyncio.CancelledError:
        # The phone hung up: the reply has to come with a wake instead.
        job["waiting"] = False
        if task.done():
            _finish(job, job["result"] or "done")
        raise
    if task.done():
        # A retry came in while we waited: this request's client may be gone
        # (uvicorn doesn't cancel a handler on disconnect), so the reply stays
        # in /sync until the phone acks it there.
        if not job["wake_on_done"]:
            job["acked"] = True
        LIGHT_CHAT_TURNS_TOTAL.labels(result=job["result"] or "done").inc()
        return 200, {"ok": True, **public_job(job)}
    job["waiting"] = False
    note = "waking" if job["status"] == "waking" else "working"
    return 202, {"ok": True, **public_job(job), "note": note}


def reset_for_tests() -> None:
    _conversations.clear()
    _jobs.clear()
    _by_client_msg.clear()
    _device_locks.clear()
    _turn_times.clear()
