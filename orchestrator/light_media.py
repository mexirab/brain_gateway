"""What Jess made, for the Light Phone: finished pictures, videos and songs.

The logic behind ``routes_light_media`` (``GET /light/v1/media``,
``/light/v1/media/{id}``, ``/light/v1/music/{id}``) and the ``media`` field
of a Light inbox card (``routes_light._card``). Read-only: a file is found
through its own ``media_jobs`` / ``music_jobs`` row, never by listing a
folder, and only as ``<id>.<ext>`` with the extension its kind allows, never a
symlink (stricter than ``/api/media``; ``/api/music`` shares ``stored_song``).

- **A picture** goes to the phone re-encoded: JPEG, longest side at most
  ``PHONE_PICTURE_SIDE`` (the screen is 1080 x 1240), nothing but pixels. The
  stored PNG is about 3 MB; the JPEG about 150 KB.
- **A video** (MP4, 1-5 s, about 5 MB) and **a song** (MP3, 2-4 MB) go as
  stored: the image has no ffmpeg, and both are already scrubbed of metadata
  by their makers.
- **Never a prompt, a style or lyrics**: the phone gets ids, types and times.
  The rows don't keep prompts anyway.

Every paired phone sees everything Jess made in the last keep-days, from any
channel (the dashboard's too): the inbox is shared the same way. Known limit
in docs/LIGHT_PHONE.md.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from orchestrator import media_maker, music_maker
from orchestrator.config import settings

logger = logging.getLogger(__name__)

PHONE_PICTURE_SIDE = 1080
PHONE_JPEG_QUALITY = 85
# A stored picture is at most 1536 x 1024; anything bigger than 2048 x 2048
# isn't one of Jess's and isn't decoded (a small PNG can hold a huge image).
MAX_PICTURE_PIXELS = 2048 * 2048
# A video or song bigger than this isn't sent (the phone gives up at 64 MB and
# 90 s anyway). Jess's are 1-5 MB; the makers' own caps are 200 / 30 MB.
MAX_SEND_BYTES = 48 * 1024 * 1024
MAX_LISTED = 20
TYPES = ("picture", "video", "song")


def pictures_on() -> bool:
    """Pictures and videos: LIGHT_MEDIA_ENABLED and COMFYUI_ENABLED."""
    return bool(settings.light_media_enabled and settings.comfyui_enabled)


def songs_on() -> bool:
    """Songs: LIGHT_MEDIA_ENABLED and MUSIC_ENABLED. With music off its files
    aren't pruned either, so they aren't shown."""
    return bool(settings.light_media_enabled and settings.music_enabled)


def enabled() -> bool:
    """features.media: either kind is on."""
    return pictures_on() or songs_on()


def stored_media(media_id: str) -> Optional[Tuple[str, Path]]:
    """``(kind, path)`` of a finished picture or video, else None (not done,
    failed, pruned, or a row whose file isn't its own). Blocking."""
    job = media_maker.get_job(media_id)
    if not job or job.get("status") != "done" or job.get("kind") not in media_maker.KINDS:
        return None
    kind = job["kind"]
    name = str(job.get("file") or "")
    stem, _, ext = name.partition(".")
    if stem != media_id or ext not in media_maker.OUTPUT_TYPES[kind]:
        return None
    path = media_maker.media_path(name)
    if path is None or path.is_symlink() or not path.is_file():
        return None
    return kind, path


def card_media(kind: str, ref: Any) -> Optional[Dict[str, str]]:
    """The ``media`` field of an inbox card: what the phone can fetch for a
    finished picture, video (kind ``media``) or song (kind ``music``). None
    for any other card, or when the file is gone. Blocking."""
    if not isinstance(ref, str):
        return None
    if kind == "media" and pictures_on() and media_maker.valid_id(ref):
        found = stored_media(ref)
        return {"type": found[0], "id": ref} if found else None
    if kind == "music" and songs_on() and music_maker.valid_id(ref):
        return {"type": "song", "id": ref} if music_maker.stored_song(ref) else None
    return None


def made_list(limit: int = MAX_LISTED) -> List[Dict[str, str]]:
    """Pictures, videos and songs whose files are still there, newest first:
    ``{id, type, created_at}``. Blocking."""
    items: List[Dict[str, str]] = []
    if pictures_on():
        for row in media_maker.list_done(limit):
            if stored_media(str(row["id"])):
                items.append({"id": row["id"], "type": row["kind"], "created_at": row["created_at"]})
    if songs_on():
        for row in music_maker.list_done(limit):
            if music_maker.stored_song(str(row["id"])):
                items.append({"id": row["id"], "type": "song", "created_at": row["created_at"]})
    items.sort(key=lambda i: str(i["created_at"]), reverse=True)
    return items[:limit]


def phone_picture(path: Path) -> bytes:
    """A stored PNG as a JPEG for the phone: longest side ≤ PHONE_PICTURE_SIDE,
    nothing but pixels. Raises ValueError when it isn't a PNG Jess could have
    made. Blocking (PIL)."""
    from PIL import Image

    try:
        with Image.open(path, formats=("PNG",)) as src:
            if src.width * src.height > MAX_PICTURE_PIXELS:
                raise ValueError("too_big")
            img = src.convert("RGB")  # decodes: a damaged file fails here
        # convert() copies the PNG's info, and the JPEG writer would write a
        # "comment" text chunk as a COM segment. media_maker._scrub_png drops
        # text chunks at store time; this keeps "nothing but pixels" true
        # without it.
        img.info = {}
        img.thumbnail((PHONE_PICTURE_SIDE, PHONE_PICTURE_SIDE))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=PHONE_JPEG_QUALITY, optimize=True)
    except ValueError as e:
        # A fixed code, never PIL's own message.
        raise ValueError("too_big" if str(e) == "too_big" else type(e).__name__) from e
    except Exception as e:  # noqa: BLE001 — any PIL failure (OSError, SyntaxError, a bomb…) is "not one of ours"
        raise ValueError(type(e).__name__) from e
    return out.getvalue()
