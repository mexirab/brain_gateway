"""Light Phone: see what Jess made (``light_media``).

- ``GET /light/v1/media`` — pictures, videos and songs still on Jupiter,
  newest first: ``{ok, items: [{id, type, created_at}]}`` (at most 20; no
  prompts).
- ``GET /light/v1/media/{id}`` — a picture (as a phone-sized JPEG) or a video
  (the stored MP4).
- ``GET /light/v1/music/{id}`` — a song (the stored MP3).

Same gate as every Light route: LIGHT_TOKEN + device header in the
middleware, then ``_paired`` (409), then ``features.media`` (404
``feature_off``). Files go out ``private, no-store`` + ``nosniff``, as
``/api/media`` sends them: a picture can be adult content and shouldn't stay
in any cache. Logs carry a type, a size and a device id prefix.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from orchestrator import light_media, media_maker, music_maker
from orchestrator.metrics import LIGHT_MEDIA_SERVED_TOTAL
from orchestrator.routes_light import _device, _err, _paired

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1")

_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
# FileResponse parses Range on the event loop, and a header of many ranges costs
# O(n²) (seconds for a few hundred KB, and the edge passes headers up to 1 MB).
# The phone never asks for more than one range (a seek), so only that is served.
_MAX_RANGE_CHARS = 64
# Two pictures re-encoded at once at most (each ~100 ms of CPU and ~10 MB), per
# event loop (one under uvicorn; TestClient makes one per request). Soft: a
# request cancelled mid-encode frees its slot while the thread finishes, bounded
# by the per-device limit (120 a minute).
_ENCODE_SLOTS = 2
_encode_slots: Optional[Tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = None


def _slots() -> asyncio.Semaphore:
    global _encode_slots
    loop = asyncio.get_running_loop()
    if _encode_slots is None or _encode_slots[0] is not loop:
        _encode_slots = (loop, asyncio.Semaphore(_ENCODE_SLOTS))
    return _encode_slots[1]


def _count(kind: str, result: str) -> None:
    LIGHT_MEDIA_SERVED_TOTAL.labels(type=kind, result=result).inc()


def _bad_range(request: Request) -> bool:
    value = request.headers.get("range")
    return value is not None and ("," in value or len(value) > _MAX_RANGE_CHARS)


def _sent(kind: str, size: int, request: Request) -> None:
    _count(kind, "ok")
    # log-safe: a media type, a byte count and a random device id prefix, not user content
    logger.info("[LIGHT] Sent a %s (%d bytes) to device %s", kind, size, _device(request)[:8])


async def _stored_file(kind: str, gone_label: str, path: Path, media_type: str, request: Request) -> Response:
    """A video or song as stored: one Range at most, one stat (handed to
    FileResponse), 404 when the file went away since the row check (the daily
    prune)."""
    if _bad_range(request):
        _count(kind, "bad_range")
        return _err("bad_range", 416)
    try:
        st = await asyncio.to_thread(os.stat, path)
    except OSError:
        _count(gone_label, "not_found")
        return _err("not_found", 404)
    if st.st_size > light_media.MAX_SEND_BYTES:
        _count(kind, "too_big")
        return _err("too_big", 404)
    _sent(kind, st.st_size, request)
    return FileResponse(path, media_type=media_type, headers=_HEADERS, stat_result=st)


@router.get("/media")
async def made(request: Request) -> Response:
    if err := await _paired(request):
        return err
    if not light_media.enabled():
        _count("list", "feature_off")
        return _err("feature_off", 404)
    try:
        items = await asyncio.to_thread(light_media.made_list)
    except Exception as e:  # noqa: BLE001 — a database or file error: counted, short answer
        _count("list", "error")
        logger.warning("[LIGHT] The made-by-Jess list failed: %s", type(e).__name__)
        return _err("server_error", 503)
    _count("list", "ok")
    return JSONResponse({"ok": True, "items": items})


@router.get("/media/{media_id}")
async def media_file(media_id: str, request: Request) -> Response:
    if err := await _paired(request):
        return err
    if not light_media.pictures_on():
        _count("media", "feature_off")
        return _err("feature_off", 404)
    if not media_maker.valid_id(media_id):
        _count("media", "bad_id")
        return _err("bad_id", 400)
    found = await asyncio.to_thread(light_media.stored_media, media_id)
    if found is None:
        # Not done, failed, or pruned after COMFYUI_KEEP_DAYS.
        _count("media", "not_found")
        return _err("not_found", 404)
    kind, path = found
    if kind == "video":
        return await _stored_file("video", "media", path, "video/mp4", request)
    try:
        async with _slots():
            jpeg = await asyncio.to_thread(light_media.phone_picture, path)
    except ValueError as e:
        _count("picture", "error")
        reason = e.args[0] if e.args else "error"
        # log-safe: a fixed reason code (light_media.phone_picture) and a random job id prefix
        logger.warning("[LIGHT] Stored picture %s didn't re-encode for the phone: %s", media_id[:8], reason)
        return _err("not_found", 404)
    _sent("picture", len(jpeg), request)
    return Response(content=jpeg, media_type="image/jpeg", headers=_HEADERS)


@router.get("/music/{music_id}")
async def song_file(music_id: str, request: Request) -> Response:
    if err := await _paired(request):
        return err
    if not light_media.songs_on():
        _count("song", "feature_off")
        return _err("feature_off", 404)
    if not music_maker.valid_id(music_id):
        _count("song", "bad_id")
        return _err("bad_id", 400)
    path = await asyncio.to_thread(music_maker.stored_song, music_id)
    if path is None:
        # Not done, failed, or pruned after MUSIC_KEEP_DAYS.
        _count("song", "not_found")
        return _err("not_found", 404)
    return await _stored_file("song", "song", path, "audio/mpeg", request)
