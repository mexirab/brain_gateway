"""After 5 scout routes for the dashboard card (``AfterFiveCard``).

The logic lives in ``event_scout`` (``dashboard_state``, ``act_on_pick``), the
same code the ``event_scout`` chat tool runs, under the same lock, so a Keep
tapped on the dashboard and a "keep Tuesday" said to Jess do exactly the same
thing and can't both act on one pick.

- ``GET /api/event-scout``: whether the scout is on, its calendar's name and
  whether it exists, when the digest runs, this week's picks (id, title, times,
  venue, price, link) and the last digest's "playing this week" shows. Always
  200: a calendar problem is the ``problem`` field. Read by the closet kiosk
  too (``frontend/src/lib/kiosk-session.ts``).
- ``POST /api/event-scout/picks/{pick_id}/keep`` / ``…/skip``: ``pick_id`` is
  the 24-hex part of the pick's ``scout-…@jess`` UID, looked up among the
  scout's current picks. ``{ok, message}`` plus ``error`` (the outcome) when not
  ok: 400 bad_request, 404 gone / feature_off, 409 no_calendar, 503
  calendar_error, 502 failed.

Bearer-gated like every /api route (the dashboard proxy adds the token; the
kiosk's read-only session may only GET). Event text comes from public web
pages: the card renders it as text, and links are http(s) only
(``caldav_calendar.clean_url``). Logs never carry titles; the access log shows
the pick id (a hash of a public event key).
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from orchestrator import event_scout, shared

router = APIRouter()

_OFF = {
    "ok": True,
    "enabled": False,
    "calendar_ready": False,
    "calendar_name": "",
    "schedule": "",
    "problem": "",
    "picks": [],
    "playing": [],
}
_STATUS = {"ok": 200, "bad_request": 400, "gone": 404, "no_calendar": 409, "calendar_error": 503, "failed": 502}


@router.get("/api/event-scout")
async def get_event_scout() -> JSONResponse:
    """This week's After 5 picks and shows for the dashboard card."""
    if not shared.EVENT_SCOUT_ENABLED:
        return JSONResponse(_OFF)
    return JSONResponse(await event_scout.dashboard_state())


@router.post("/api/event-scout/picks/{pick_id}/{action}")
async def act_on_pick(pick_id: str, action: str) -> JSONResponse:
    """Keep (onto the real calendar) or skip (delete for good) one pick."""
    if not shared.EVENT_SCOUT_ENABLED:
        return JSONResponse({"ok": False, "error": "feature_off"}, status_code=404)
    result = await event_scout.act_on_pick(pick_id, action)
    body: dict = {"ok": result.ok, "message": result.message}
    if not result.ok:
        body["error"] = result.outcome
    return JSONResponse(body, status_code=_STATUS.get(result.outcome, 500))
