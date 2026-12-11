"""Photos from the Light Phone, held in RAM until a chat turn uses them.

``POST /light/v1/photos`` (routes_light) takes one JPEG the phone picked from
its own album (the Light SDK has no camera capture a tool may use) and answers
a ``photo_id``. The next ``POST /light/v1/chat`` (``photo_id`` in the body) or
``POST /light/v1/voice/turn`` (``X-Light-Photo`` header) from that phone sends
it to Jess with the words, the same way the dashboard sends a photo: an
``image_url`` data-URL part on ``/v1/chat/completions``. So ``_process_vision``
describes it and puts it in ``shared._vision_image_cache``, which is what
``analyze_image`` and ``make_media`` "from my photo" read. Light chat history
keeps only "[Shared a photo]" (light_chat), never the image, so later turns
don't re-run vision on it.

Rules:
- **Only the re-encoded copy is kept.** The upload must be a JPEG by its magic
  bytes with at most ``MAX_SCANS`` scans (counted before Pillow sees it) and
  decode as one (Pillow, ``formats=("JPEG",)``, at most ``MAX_PIXELS`` read from
  the header before decoding, decoded at a reduced scale; at most two decodes at
  once, routes_light). It is rotated upright, shrunk to ``MAX_SIDE`` and re-encoded with no
  metadata: EXIF (GPS too) never reaches the brain, the vision cache or Helios.
- **RAM only, short-lived, this phone only.** ``TTL_SECONDS``, at most
  ``MAX_PER_DEVICE`` per phone and ``MAX_TOTAL`` overall (oldest dropped first).
  A photo is used once: the chat turn takes it. Another phone's id is unknown.
- **Limits before the body is read:** one upload in flight per phone and
  ``RATE_LIMIT`` a minute; the body cap is ``LIGHT_PHOTO_MAX_BYTES`` (the
  middleware and the edge enforce it too).
- Logs carry ids (first 8 characters), sizes and outcomes, never pixels.
"""

from __future__ import annotations

import io
import logging
import re
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, Optional, Set, Tuple

from orchestrator.config import settings
from orchestrator.metrics import LIGHT_PHOTO_UPLOADS_TOTAL

logger = logging.getLogger(__name__)

MAX_SIDE = 1280  # the dashboard's first pass (frontend/src/lib/chat-photos.ts)
JPEG_QUALITY = 85
# From the header, before decoding: a small JPEG can hold a huge image. The phone
# sends ≤ 1280 px (~1.2 MP); 2048 x 2048 leaves room and caps decode memory.
MAX_PIXELS = 2048 * 2048
# Start-of-scan markers: libjpeg has no scan limit, and a 600 KB progressive file
# with ~13,000 tiny scans costs ~10 s of CPU to decode. Real photos have 1-20
# (baseline 1, progressive ~10, CMYK ~18, a two-frame MPO ~20).
MAX_SCANS = 64
TTL_SECONDS = 30 * 60  # media_maker.PHOTO_MAX_AGE_S: older photos aren't used for pictures anyway
MAX_PER_DEVICE = 2
MAX_TOTAL = 20
RATE_LIMIT = 6  # uploads per phone per minute

_CLIENT_MSG_RE = re.compile(r"^[A-Za-z0-9-]{8,64}\Z")
_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")

_photos: Dict[str, Dict[str, Any]] = {}
_by_client_msg: Dict[Tuple[str, str], str] = {}
_uploading: Set[str] = set()
_times: Dict[str, Deque[float]] = {}


def enabled() -> bool:
    """features.photos: LIGHT_PHOTOS_ENABLED and a vision path to send them to."""
    return bool(settings.light_photos_enabled and settings.vision_enabled)


def valid_client_msg_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_CLIENT_MSG_RE.fullmatch(value))


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def _prune() -> None:
    now = time.monotonic()
    for photo_id in [p for p, v in _photos.items() if now - v["created"] > TTL_SECONDS]:
        _drop(photo_id)
    while len(_photos) > MAX_TOTAL:
        _drop(min(_photos, key=lambda p: _photos[p]["created"]))


def _drop(photo_id: str) -> None:
    photo = _photos.pop(photo_id, None)
    if photo:
        _by_client_msg.pop((photo["device"], photo["client_msg_id"]), None)


def known(device_id: str, client_msg_id: Any) -> Optional[str]:
    """The photo id a retried upload (same ``X-Client-Msg-Id``) already got."""
    if not valid_client_msg_id(client_msg_id):
        return None
    _prune()
    photo_id = _by_client_msg.get((device_id, client_msg_id))
    return photo_id if photo_id in _photos else None


def limited(device_id: str) -> bool:
    """Over RATE_LIMIT uploads in the last minute (counted when one starts)."""
    times = _times.setdefault(device_id, deque())
    now = time.monotonic()
    while times and now - times[0] > 60:
        times.popleft()
    return len(times) >= RATE_LIMIT


def begin_upload(device_id: str) -> bool:
    """Claim this phone's one upload slot (False while another is in flight)."""
    if device_id in _uploading:
        return False
    _uploading.add(device_id)
    _times.setdefault(device_id, deque()).append(time.monotonic())
    return True


def end_upload(device_id: str) -> None:
    _uploading.discard(device_id)


def prepare(raw: bytes) -> Tuple[bytes, Tuple[int, int]]:
    """``(jpeg, (width, height))``: the upload upright, at most MAX_SIDE px, no
    metadata. Raises ValueError with a fixed code (``not_jpeg``, ``too_big``,
    ``bad_image``). Blocking (PIL): call in a thread."""
    if not raw.startswith(b"\xff\xd8\xff"):
        raise ValueError("not_jpeg")
    if raw.count(b"\xff\xda") > MAX_SCANS:
        raise ValueError("too_many_scans")
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw), formats=("JPEG",)) as src:
            if src.width * src.height > MAX_PIXELS:
                raise ValueError("too_big")
            # JPEG only: decode at 1/2, 1/4 or 1/8 while both sides stay ≥ MAX_SIDE (a 12 MP
            # photo at 2000x1500, a quarter of the memory); thumbnail() does the rest.
            src.draft("RGB", (MAX_SIDE, MAX_SIDE))
            img = ImageOps.exif_transpose(src).convert("RGB")
        img.info = {}  # nothing but pixels: no EXIF, comment or ICC rides along
        img.thumbnail((MAX_SIDE, MAX_SIDE))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    except ValueError as e:
        raise ValueError(str(e) if str(e) in ("too_big", "too_many_scans") else "bad_image") from e
    except Exception as e:  # noqa: BLE001 — any PIL failure (OSError, SyntaxError, a bomb…) is a bad image
        raise ValueError("bad_image") from e
    return out.getvalue(), img.size


def store(device_id: str, client_msg_id: str, jpeg: bytes) -> str:
    """Keep a prepared photo for this phone; returns its id."""
    _prune()
    mine = sorted((p for p, v in _photos.items() if v["device"] == device_id), key=lambda p: _photos[p]["created"])
    for photo_id in mine[: max(0, len(mine) - MAX_PER_DEVICE + 1)]:
        _drop(photo_id)
    photo_id = uuid.uuid4().hex
    _photos[photo_id] = {
        "device": device_id,
        "client_msg_id": client_msg_id,
        "data": jpeg,
        "created": time.monotonic(),
    }
    _by_client_msg[(device_id, client_msg_id)] = photo_id
    _prune()
    return photo_id


def exists(device_id: str, photo_id: Any) -> bool:
    """This phone's photo is still here (for a voice turn, checked before the clip runs)."""
    _prune()
    photo = _photos.get(photo_id) if valid_id(photo_id) else None
    return bool(photo and photo["device"] == device_id)


def note_expired() -> None:
    """A chat or voice turn named a photo that is gone (expired, used, another phone's)."""
    LIGHT_PHOTO_UPLOADS_TOTAL.labels(result="expired").inc()


def take(device_id: str, photo_id: Any) -> Optional[Tuple[bytes, float]]:
    """``(jpeg, created)`` of this phone's photo, removed from the store (a
    photo is used once), or None when it's unknown, expired or another phone's."""
    if not exists(device_id, photo_id):
        note_expired()
        return None
    photo = _photos[photo_id]
    _drop(photo_id)
    return photo["data"], photo["created"]


def restore(device_id: str, photo_id: str, jpeg: bytes, created: float) -> None:
    """Put a taken photo back under its own id and upload time (the 30 minutes
    don't restart; an expired one is dropped by the prune) and within the
    per-phone limit: the turn that took it got no answer (brain asleep, relay
    error), and the reply asks the user to try again."""
    if not valid_id(photo_id):
        return
    _photos[photo_id] = {"device": device_id, "client_msg_id": "", "data": jpeg, "created": created}
    mine = sorted((p for p, v in _photos.items() if v["device"] == device_id), key=lambda p: _photos[p]["created"])
    for old in mine[: max(0, len(mine) - MAX_PER_DEVICE)]:
        _drop(old)
    _prune()


def count() -> int:
    return len(_photos)


def reset_for_tests() -> None:
    _photos.clear()
    _by_client_msg.clear()
    _uploading.clear()
    _times.clear()
