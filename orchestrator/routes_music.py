"""GET /api/music/{id}: a finished make_music song (music_maker.py).

Bearer-gated like every /api route; the dashboard loads it through its
cookie-checked /api/proxy for the inbox card (kind ``music``). Side-effect-free.
Always served as audio/mpeg: music_maker stores only files that passed its MP3
check, under ``<id>.mp3``. Not on the kiosk allow-list. ``no-store``: the card
fetches the file once per view.
"""

import asyncio

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse, Response

from orchestrator import music_maker

router = APIRouter()


@router.get("/api/music/{music_id}")
async def get_music(music_id: str) -> Response:
    if not music_maker.valid_id(music_id):
        return JSONResponse({"ok": False, "error": "bad_id"}, status_code=400)
    path = await asyncio.to_thread(music_maker.stored_song, music_id)
    if path is None:
        # Not done, failed, or pruned after MUSIC_KEEP_DAYS.
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    return FileResponse(
        path,
        media_type="audio/mpeg",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
