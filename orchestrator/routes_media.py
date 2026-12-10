"""GET /api/media/{id}: a finished make_media picture or video (media_maker.py).

Bearer-gated like every /api route; the dashboard loads it through its
cookie-checked /api/proxy for the inbox card (kind ``media``). Side-effect-free.
The served type comes from the stored extension, which media_maker picked from
the file's own bytes, never from ComfyUI. Not on the kiosk allow-list.
``no-store``: the card fetches the file once per view, and an adult picture
shouldn't sit in the phone's browser cache after "Got it".
"""

import asyncio

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse, Response

from orchestrator import media_maker

router = APIRouter()


@router.get("/api/media/{media_id}")
async def get_media(media_id: str) -> Response:
    if not media_maker.valid_id(media_id):
        return JSONResponse({"ok": False, "error": "bad_id"}, status_code=400)
    job = await asyncio.to_thread(media_maker.get_job, media_id)
    path = media_maker.media_path(job["file"]) if job and job.get("status") == "done" else None
    if path is None or not await asyncio.to_thread(path.is_file):
        # Not done, failed, or pruned after COMFYUI_KEEP_DAYS.
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    return FileResponse(
        path,
        media_type=media_maker.content_type(path.name),
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
