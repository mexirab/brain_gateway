"""Light Phone bridge: tap to talk to Jess, and hear her answer (the KITT box).

One job per voice turn, in RAM only (like ``light_chat``):

1. ``POST /light/v1/voice/turn``: the phone uploads a 16 kHz mono 16-bit WAV
   (``audio/wav``, ≤ ``LIGHT_VOICE_MAX_SECONDS``; the only /light route allowed
   a body over 16 KB, see ``max_body``) with ``X-Client-Msg-Id``. A retry with
   the same id returns the same job.
2. **transcribing**: Parakeet on Helios (``stt_client``). Helios asleep and
   ``HELIOS_WAKE_ENABLED`` → wake it (stage **waking**) and wait up to
   ``LIGHT_VOICE_STT_WAIT_SECONDS``. Nothing heard → ``empty``.
3. **thinking**: the words go through ``light_chat.start_turn(voice=True)``, so
   history, dedupe, the busy / rate limits and the brain-wake retry are the
   chat's own, and the chat route treats it as a spoken turn (``is_voice``).
4. **speaking**: the reply, made speakable (``voice_satellite.speakable``, no
   emoji), is split into sentence chunks (``audio_stream.split_for_tts``) and
   synthesized in order on Jupiter (``tts_backend``, ``current_reply_style``).
   Each segment is available as soon as it's ready, with a 0-255 loudness
   envelope at ``ENVELOPE_FPS`` for the phone's bars.
5. **done** (or **error** with a short code).

``POST /light/v1/voice/speak`` makes a speaking-only job from a chat reply the
phone already has (its chat job id): the phone never sends text to the TTS.

The phone polls ``GET /voice/jobs/{id}`` and fetches ``/audio/{n}``. If it
stopped polling (the screen closed), the finished reply still reaches it as a
normal chat reply in ``/sync``, with a wake. Audio and transcripts never touch
disk or logs (ids, lengths, durations and outcomes only).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import LIGHT_CHAT_TURNS_TOTAL, LIGHT_VOICE_STAGE_SECONDS, LIGHT_VOICE_TURNS_TOTAL

logger = logging.getLogger(__name__)

SAMPLE_RATES = (8000, 16000)  # what the phone may send (Parakeet resamples to 16 kHz)
MAX_RATE = 16000
MIN_SECONDS = 0.3
ENVELOPE_FPS = 50
RATE_LIMIT_JOBS = 6  # per device per minute (turns and "Hear it" together)
MAX_ACTIVE = 1  # per device
JOB_TTL_SECONDS = 600
MAX_JOBS = 20
MAX_AUDIO_BYTES = 32 * 1024 * 1024  # spoken segments kept across finished jobs, oldest dropped first
THINK_RELAY_SECONDS = 240  # two relay passes (180 s httpx timeout each) plus slack
POLL_GRACE_SECONDS = 15.0  # no poll for this long after done → the screen is gone: wake for /sync
_CLIENT_MSG_RE = re.compile(r"^[A-Za-z0-9-]{8,64}\Z")
_FINISHED = ("done", "empty", "error")
_EMOJI = re.compile("[\U0001f000-\U0001faff☀-➿️‍]+")

_jobs: Dict[str, Dict[str, Any]] = {}
_by_client_msg: Dict[Tuple[str, str], str] = {}
_times: Dict[str, Deque[float]] = {}
_uploading: set[str] = set()  # devices with a clip being read right now
_bg_tasks: set[asyncio.Task] = set()

# Words the phone shows when a stage fails (status "error").
_ERROR_TEXT = {
    "stt_down": "I couldn't wake my ears in time. Try again in a minute, or type it.",
    "tts_down": "I can't speak right now, so here it is in text.",
    "brain_error": "I couldn't get an answer just now. Try again in a minute.",
    "busy": "I'm still on your last one. Give me a moment.",
    "rate_limited": "That's a lot at once. Give me a minute.",
    "error": "Something went wrong on my side. Try again.",
    "photo_expired": "That photo isn't here any more. Attach it again.",
}


def max_body() -> int:
    """Largest accepted upload: the longest clip at the highest rate, plus header room."""
    return settings.light_voice_max_seconds * MAX_RATE * 2 + 4096


def _check_wav(data: bytes) -> Tuple[Optional[str], float, bytes]:
    """``(error_code, seconds, clean_wav)``: error None when it's a clip the phone may send.

    ``clean_wav`` is a fresh 44-byte PCM header plus the parsed samples, and it is
    the only thing forwarded to STT, never the upload itself: the STT server
    probes its input with ffmpeg, which reads RIFF chunks differently (a short
    first ``fmt `` with a codec tag, extra chunks), so the raw bytes could reach
    any audio decoder ffmpeg has, and a compressed payload could decode to far
    more than LIGHT_VOICE_MAX_SECONDS of audio.
    """
    from orchestrator.audio_stream import parse_wav

    wav = parse_wav(data)
    if wav is None:
        return "bad_audio", 0.0, b""
    if wav.channels != 1 or wav.bits != 16 or wav.rate not in SAMPLE_RATES:
        return "bad_audio_format", 0.0, b""
    seconds = len(wav.pcm) / (wav.rate * 2)
    if seconds < MIN_SECONDS:
        return "too_short", seconds, b""
    if seconds > settings.light_voice_max_seconds + 0.5:
        return "too_long", seconds, b""
    return None, seconds, _pcm16_wav(wav.pcm, wav.rate)


def _pcm16_wav(pcm: bytes, rate: int) -> bytes:
    """A canonical mono 16-bit PCM WAV: the 44-byte header and ``pcm``, nothing else."""
    import struct

    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(pcm))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
        + b"data"
        + struct.pack("<I", len(pcm))
    )
    return header + pcm


def envelope(data: bytes, fps: int = ENVELOPE_FPS) -> Tuple[List[int], int]:
    """``(levels 0-255 per 1/fps s, duration_ms)`` of a PCM WAV; ``([], 0)``
    for anything else. Normalized per segment, so quiet and loud voices both
    fill the bars; a square-root curve keeps soft syllables visible."""
    import numpy as np

    from orchestrator.audio_stream import parse_wav

    wav = parse_wav(data)
    if wav is None or wav.bits != 16 or not wav.pcm:
        return [], 0
    samples = np.frombuffer(wav.pcm, dtype="<i2").astype(np.float32)
    if wav.channels == 2:
        samples = samples.reshape(-1, 2).mean(axis=1)
    duration_ms = int(len(samples) * 1000 / wav.rate)
    frame = max(1, wav.rate // fps)
    n = len(samples) // frame
    if n == 0:
        return [0], duration_ms
    rms = np.sqrt(np.mean(samples[: n * frame].reshape(n, frame) ** 2, axis=1))
    ref = float(np.percentile(rms, 95))
    if ref < 1.0:  # silence
        return [0] * n, duration_ms
    levels = np.clip(np.sqrt(rms / ref), 0.0, 1.0) * 255.0
    return [int(v) for v in levels], duration_ms


def _safe_envelope(audio: bytes) -> Tuple[List[int], int]:
    """``envelope`` that can't fail a segment: no bars is better than no speech."""
    try:
        return envelope(audio)
    except Exception as e:  # noqa: BLE001
        logger.warning("[LIGHT] Envelope failed: %s", type(e).__name__)
        return [], 0


def _speakable(reply: str) -> str:
    """Plain spoken text: ``voice_satellite.speakable`` (no links, URLs or markdown,
    capped at a sentence end near 1200 chars) without emoji."""
    from orchestrator.voice_satellite import speakable

    return speakable(_EMOJI.sub(" ", reply or ""))


def _prune() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    for job_id in [j for j, job in _jobs.items() if job["created"] < cutoff and job["status"] in _FINISHED]:
        _drop(job_id)
    for job_id in [j for j, job in _jobs.items() if job["status"] in _FINISHED][: max(0, len(_jobs) - MAX_JOBS)]:
        _drop(job_id)
    # Bound the stored speech too (≈3.5 MB per long reply), oldest finished first.
    total = sum(len(seg["audio"]) for job in _jobs.values() for seg in job["segments"])
    for job_id in [j for j, job in _jobs.items() if job["status"] in _FINISHED]:
        if total <= MAX_AUDIO_BYTES:
            break
        total -= sum(len(seg["audio"]) for seg in _jobs[job_id]["segments"])
        _drop(job_id)


def _drop(job_id: str) -> None:
    job = _jobs.pop(job_id)
    if job["client_msg_id"]:
        _by_client_msg.pop((job["device"], job["client_msg_id"]), None)


def _limited(device_id: str) -> Optional[str]:
    if sum(1 for j in _jobs.values() if j["device"] == device_id and j["status"] not in _FINISHED) >= MAX_ACTIVE:
        return "busy"
    now = time.monotonic()
    window = _times.setdefault(device_id, deque())
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= RATE_LIMIT_JOBS:
        return "rate_limited"
    window.append(now)
    return None


def _new_job(device_id: str, kind: str, client_msg_id: str = "") -> Dict[str, Any]:
    job = {
        "id": uuid.uuid4().hex,
        "device": device_id,
        "kind": kind,
        "client_msg_id": client_msg_id,
        "status": "queued",
        "stage": "transcribing" if kind == "turn" else "speaking",
        "transcript": None,
        "reply": None,
        "chat_job_id": None,
        "segments": [],
        "error": None,
        "created": time.time(),
        "last_poll": time.monotonic(),
        "speech_done": False,
        "read_finished": False,  # the phone has seen the finished job (its reply counts as acked)
        "result": None,  # metric label override (brain_error when the reply is an apology)
    }
    _jobs[job["id"]] = job
    if client_msg_id:
        _by_client_msg[(device_id, client_msg_id)] = job["id"]
    return job


def _spawn(job: Dict[str, Any], coro: Any) -> None:
    task = asyncio.create_task(_guarded(job, coro))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def _guarded(job: Dict[str, Any], coro: Any) -> None:
    try:
        await coro
    except Exception as e:  # noqa: BLE001 — a job must always end, or the phone waits forever
        # log-safe: random job id prefix and an exception class, not user content
        logger.error("[LIGHT] Voice job %s failed: %s at %s", job["id"][:8], exc_brief(e), exc_where(e))
        _fail(job, "error")
        if job["chat_job_id"]:
            _after_done(job)  # the chat reply exists: make sure it still reaches the phone


def _fail(job: Dict[str, Any], code: str, reason: str = "") -> None:
    job["status"], job["error"] = "error", code
    job["speech_done"] = True
    LIGHT_VOICE_TURNS_TOTAL.labels(kind=job["kind"], result=code).inc()
    _outcome(job, code, reason)


def _done(job: Dict[str, Any], status: str = "done") -> None:
    job["status"] = status
    job["stage"] = status
    job["speech_done"] = True
    result = job["result"] or status
    LIGHT_VOICE_TURNS_TOTAL.labels(kind=job["kind"], result=result).inc()
    _outcome(job, result)


def _outcome(job: Dict[str, Any], result: str, reason: str = "") -> None:
    """One line per job, so "my voice turn didn't work" can be traced by job id."""
    log = logger.info if result in ("done", "empty") else logger.warning
    # log-safe: random job id prefix, labels, a duration and a count, not user content
    log(
        "[LIGHT] Voice job %s (%s) ended %s%s after %.1f s, %d segment(s)",
        job["id"][:8],
        job["kind"],
        result,
        f" ({reason})" if reason else "",
        time.time() - job["created"],
        len(job["segments"]),
    )


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------


async def _transcribe(job: Dict[str, Any], audio: bytes) -> Optional[str]:
    """The transcript, or None after failing the job (``stt_down``)."""
    from orchestrator import helios_power, shared, stt_client

    started = time.monotonic()
    client = shared._http
    try:
        if not await stt_client.reachable(client):
            if not settings.helios_wake_enabled:
                _fail(job, "stt_down", "wake_off")
                return None
            job["stage"] = "waking"
            woke = await helios_power.wake_helios()
            if not woke.get("ok"):  # HA down, plug error: don't wait for a wake that never happened
                _fail(job, "stt_down", "wake_failed")
                return None
            if not await stt_client.wait_ready(client, settings.light_voice_stt_wait_seconds):
                _fail(job, "stt_down", "wake_timeout")
                return None
            job["stage"] = "transcribing"
        text = await stt_client.transcribe(client, audio, "voice.wav", "audio/wav")
    finally:
        LIGHT_VOICE_STAGE_SECONDS.labels(stage="transcribe").observe(time.monotonic() - started)
    if text is None:
        _fail(job, "stt_down", "stt_error")
        return None
    return text


async def _think(job: Dict[str, Any], text: str) -> Optional[str]:
    """Jess's reply to ``text`` via a voice chat turn, or None after failing the job."""
    from orchestrator import light_chat

    started = time.monotonic()
    job["stage"] = "thinking"
    _status, body, chat_job, _created = light_chat.start_turn(
        job["device"], job["id"], text[: settings.light_chat_max_chars], voice=True, photo_id=job.get("photo_id")
    )
    if chat_job is None:
        error = body.get("error")
        _fail(job, error if error in ("busy", "rate_limited", "photo_expired") else "brain_error")
        return None
    job["chat_job_id"] = chat_job["id"]
    # The chat job is bounded by its own timeouts (relay, brain wake); this ceiling
    # only stops a voice job from blocking the phone's next turn forever.
    ceiling = settings.light_chat_wake_wait_seconds + 2 * THINK_RELAY_SECONDS
    try:
        await asyncio.wait_for(chat_job["done_event"].wait(), timeout=ceiling)
    except TimeoutError:
        chat_job["waiting"] = False  # its reply, when it comes, wakes the phone like a late chat reply
        _fail(job, "brain_error", "chat_timeout")
        return None
    LIGHT_VOICE_STAGE_SECONDS.labels(stage="think").observe(time.monotonic() - started)
    LIGHT_CHAT_TURNS_TOTAL.labels(result=chat_job["result"] or "done").inc()
    if chat_job["result"] not in (None, "done"):
        job["result"] = "brain_error"
    # An error reply is an apology ("couldn't wake my brain"): still worth saying.
    job["reply"] = chat_job["reply"]
    return chat_job["reply"]


async def _speak(job: Dict[str, Any], reply: str) -> None:
    """Synthesize ``reply`` segment by segment; the phone plays each as it lands."""
    from orchestrator import shared
    from orchestrator.audio_stream import split_for_tts
    from orchestrator.voice_style import current_reply_style

    started = time.monotonic()
    job["stage"] = "speaking"
    backend = shared.tts_backend
    chunks = split_for_tts(_speakable(reply))
    if backend is None or not chunks:
        if backend is None:
            _fail(job, "tts_down")
        else:
            _done(job)
        return
    style = current_reply_style()
    media_type = getattr(backend, "audio_format", "audio/wav") or "audio/wav"
    try:
        for n, chunk in enumerate(chunks):
            audio = await backend.synthesize(chunk, style=style)
            levels, duration_ms = _safe_envelope(audio) if media_type == "audio/wav" else ([], 0)
            job["segments"].append(
                {"n": n, "audio": audio, "media_type": media_type, "envelope": levels, "duration_ms": duration_ms}
            )
    except Exception as e:  # noqa: BLE001 — the text reply still stands
        # log-safe: random job id prefix and an exception class + HTTP status, not user content
        logger.warning("[LIGHT] Voice job %s TTS failed: %s", job["id"][:8], exc_brief(e))
        if not job["segments"]:
            _fail(job, "tts_down")
            return
        job["result"] = "tts_down"  # spoke part of it: count it as a TTS failure
    finally:
        LIGHT_VOICE_STAGE_SECONDS.labels(stage="speak").observe(time.monotonic() - started)
    _done(job)


async def _run_turn(job: Dict[str, Any], audio: bytes) -> None:
    job["status"] = "running"
    text = await _transcribe(job, audio)
    audio = b""  # noqa: F841 — the clip isn't needed past STT; don't hold ~1 MB per job
    if text is None:
        return
    if not text:
        _done(job, "empty")
        return
    job["transcript"] = text
    reply = await _think(job, text)
    if reply is None:
        return
    await _speak(job, reply)
    _after_done(job)


async def _run_speak(job: Dict[str, Any]) -> None:
    job["status"] = "running"
    await _speak(job, job["reply"])


def _after_done(job: Dict[str, Any]) -> None:
    """If the phone doesn't read the finished job within POLL_GRACE_SECONDS (the
    screen closed), its chat reply is still unacked in /sync: wake it to fetch that."""
    asyncio.get_running_loop().call_later(POLL_GRACE_SECONDS, _wake_if_unread, job["id"])


def _wake_if_unread(job_id: str) -> None:
    from orchestrator import light_push

    job = _jobs.get(job_id)
    if job is not None and not job["read_finished"]:
        light_push.fire_wake("chat_reply", job["device"])


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def start_turn(
    device_id: str, client_msg_id: Any, audio: bytes, photo_id: Optional[str] = None
) -> Tuple[int, Dict[str, Any]]:
    """Start a voice turn. Returns ``(http_status, body)``. ``photo_id``
    (``X-Light-Photo``): a photo this phone uploaded, sent to Jess with the
    words (``light_photo``; checked here, taken when the chat turn starts)."""
    if not isinstance(client_msg_id, str) or not _CLIENT_MSG_RE.fullmatch(client_msg_id):
        return 400, {"ok": False, "error": "bad_client_msg_id"}
    _prune()
    existing = _by_client_msg.get((device_id, client_msg_id))
    if existing and existing in _jobs:
        LIGHT_VOICE_TURNS_TOTAL.labels(kind="turn", result="duplicate").inc()
        return 202, {"ok": True, "job_id": existing}
    error, seconds, clean = _check_wav(audio)
    if error:
        LIGHT_VOICE_TURNS_TOTAL.labels(kind="turn", result="bad_audio").inc()
        return (413 if error == "too_long" else 400), {"ok": False, "error": error}
    if photo_id:
        from orchestrator import light_photo

        if not light_photo.exists(device_id, photo_id):
            light_photo.note_expired()
            return 404, {"ok": False, "error": "photo_expired"}
    if limited := _limited(device_id):
        LIGHT_VOICE_TURNS_TOTAL.labels(kind="turn", result=limited).inc()
        return 429, {"ok": False, "error": limited}
    job = _new_job(device_id, "turn", client_msg_id)
    job["photo_id"] = photo_id or None
    _spawn(job, _run_turn(job, clean))
    # log-safe: random job / device id prefixes and a duration, not user content
    logger.info(
        "[LIGHT] Voice turn %s from %s (%.1f s%s)", job["id"][:8], device_id[:8], seconds, ", photo" if photo_id else ""
    )
    return 202, {"ok": True, "job_id": job["id"]}


def start_speak(device_id: str, chat_job_id: Any) -> Tuple[int, Dict[str, Any]]:
    """Speak a chat reply this phone already has. Returns ``(http_status, body)``."""
    from orchestrator import light_chat

    if not isinstance(chat_job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", chat_job_id):
        return 400, {"ok": False, "error": "bad_job_id"}
    _prune()
    chat_job = light_chat.get_job(device_id, chat_job_id)
    if chat_job is None or chat_job["status"] != "done" or not chat_job["reply"]:
        return 404, {"ok": False, "error": "unknown_job"}
    if limited := _limited(device_id):
        LIGHT_VOICE_TURNS_TOTAL.labels(kind="speak", result=limited).inc()
        return 429, {"ok": False, "error": limited}
    job = _new_job(device_id, "speak")
    job["reply"], job["chat_job_id"] = chat_job["reply"], chat_job_id
    _spawn(job, _run_speak(job))
    # log-safe: random job / device id prefixes, not user content
    logger.info("[LIGHT] Speak job %s from %s", job["id"][:8], device_id[:8])
    return 202, {"ok": True, "job_id": job["id"]}


def get_job(device_id: str, job_id: str) -> Optional[Dict[str, Any]]:
    """The public view of this device's job (another device's id reads as
    unknown). Reading a finished turn acks its chat reply."""
    from orchestrator import light_chat

    _prune()
    job = _jobs.get(job_id)
    if job is None or job["device"] != device_id:
        return None
    job["last_poll"] = time.monotonic()
    if job["status"] in _FINISHED:
        job["read_finished"] = True
        if job["kind"] == "turn" and job["chat_job_id"]:
            light_chat.ack(device_id, [job["chat_job_id"]])
    stage = job["stage"]
    if stage == "thinking" and light_chat.job_status(job["chat_job_id"]) == "waking":
        stage = "waking"  # the brain is being woken for this turn
    out: Dict[str, Any] = {
        "ok": True,
        "job_id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "stage": stage,
        "transcript": job["transcript"],
        "reply": job["reply"],
        "chat_job_id": job["chat_job_id"],
        "segments": [{k: s[k] for k in ("n", "duration_ms", "envelope", "media_type")} for s in job["segments"]],
        "speech_done": job["speech_done"],
    }
    if job["status"] == "error":
        out["error"] = job["error"]
        out["message"] = _ERROR_TEXT.get(job["error"], _ERROR_TEXT["error"])
    return out


def segment_audio(device_id: str, job_id: str, n: int) -> Optional[Tuple[bytes, str]]:
    """``(audio, media_type)`` of segment ``n`` of this device's job, if ready."""
    job = _jobs.get(job_id)
    if job is None or job["device"] != device_id or not 0 <= n < len(job["segments"]):
        return None
    job["last_poll"] = time.monotonic()
    seg = job["segments"][n]
    return seg["audio"], seg["media_type"]


def known_turn(device_id: str, client_msg_id: Any) -> Optional[str]:
    """The job id of a turn this device already sent with ``client_msg_id`` (a retry)."""
    if not isinstance(client_msg_id, str):
        return None
    job_id = _by_client_msg.get((device_id, client_msg_id))
    return job_id if job_id in _jobs else None


def begin_upload(device_id: str) -> bool:
    """Claim the device's one upload slot before reading a clip (False: one is in
    flight). Uploads that start together can't all read ~1 MB bodies in parallel."""
    if device_id in _uploading:
        return False
    _uploading.add(device_id)
    return True


def end_upload(device_id: str) -> None:
    _uploading.discard(device_id)


def busy(device_id: str) -> bool:
    """This device already has a voice job running (checked before reading an upload)."""
    return any(j["device"] == device_id and j["status"] not in _FINISHED for j in _jobs.values())


def active_jobs() -> int:
    return sum(1 for job in _jobs.values() if job["status"] not in _FINISHED)


def reset_for_tests() -> None:
    _jobs.clear()
    _by_client_msg.clear()
    _times.clear()
    _uploading.clear()
