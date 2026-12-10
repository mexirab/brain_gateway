"""GET /api/music/{id}: a finished make_music song (music_maker.py).

Bearer-gated like every /api route; the dashboard loads it through its
cookie-checked /api/proxy for the inbox card (kind ``music``). Side-effect-free.
Always served as audio/mpeg: music_maker stores only files that passed its MP3
check, under ``<id>.mp3``. Not on the kiosk allow-list. ``no-store``: the card
fetches the file once per view.
"""

import asyncio
from pathlib import Path
from typing import Optional

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse, Response

from orchestrator import music_maker

router = APIRouter()


def _stored_song(music_id: str) -> Optional[Path]:
    """This id's own ``<id>.mp3`` for a done row: never another row's file,
    never a symlink (a file planted in MUSIC_DIR can't point outside it)."""
    job = music_maker.get_job(music_id)
    if not job or job.get("status") != "done" or job.get("file") != f"{music_id}.mp3":
        return None
    path = music_maker.music_path(job["file"])
    if path is None or path.is_symlink() or not path.is_file():
        return None
    return path


@router.get("/api/music/{music_id}")
async def get_music(music_id: str) -> Response:
    if not music_maker.valid_id(music_id):
        return JSONResponse({"ok": False, "error": "bad_id"}, status_code=400)
    path = await asyncio.to_thread(_stored_song, music_id)
    if path is None:
        # Not done, failed, or pruned after MUSIC_KEEP_DAYS.
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    return FileResponse(
        path,
        media_type="audio/mpeg",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
