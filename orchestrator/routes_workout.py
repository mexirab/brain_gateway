"""Workout API routes — dashboard + voice flow share the same endpoints."""

import asyncio
import json
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from orchestrator import exercise_library, state_store, workout_setup
from orchestrator.exercises_seed import (
    EQUIPMENT_LABELS,
    EQUIPMENT_TOKENS,
    LB_PER_KG,
    LOCATION_TEMPLATES,
    kg_to_lb,
    location_gear,
)
from orchestrator.workout_manager import (
    MAX_MODIFY_NAMES,
    generate_today,
    get_history,
    get_program_overview,
    get_status,
    log_set,
    modify_workout,
)
from orchestrator.workout_validation import MAX_ID, MAX_REPS, MAX_SECONDS, MAX_WEIGHT_LBS, BadNumber, opt_id, opt_number

logger = logging.getLogger(__name__)

router = APIRouter()

# Hard limits and number checks (workout_validation) are shared with the Light Phone Workout tool.
# Path ids: a value SQLite can't bind (>= 2**63) would otherwise be a 500. Annotated, not a
# shared `= Path(...)` default: FastAPI writes the parameter name into a shared Path object.
IdPath = Annotated[int, Path(ge=1, lt=MAX_ID)]
_MAX_NAME_LEN = 200


async def _safe_json(req: Request) -> dict:
    try:
        body = await req.json()
    except (json.JSONDecodeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _str_list(value) -> list[str]:
    """Coerce a JSON value into a list[str], dropping anything else."""
    if not isinstance(value, list):
        return []
    return [str(v)[:_MAX_NAME_LEN] for v in value if isinstance(v, (str, int, float))]


@router.get("/api/workouts/today")
async def workouts_today() -> JSONResponse:
    """Return today's workout (plan + progress) or an empty-state payload."""
    status = await asyncio.to_thread(get_status)
    return JSONResponse(status)


@router.post("/api/workouts/generate")
async def workouts_generate(req: Request) -> JSONResponse:
    """Generate today's workout via the planner. Body (optional): {location_id}.

    Without location_id, uses the last-used (or only) location; an explicit
    null means no location (whole catalog). Idempotent for
    the day: if a workout already exists for today it is returned instead of
    creating a duplicate row. Concurrent calls cannot spam the DB.
    """
    body = await _safe_json(req)
    raw_loc = body.get("location_id")
    try:
        location_id = opt_id(raw_loc)  # refuses true, 1.9 and ids SQLite can't bind
    except BadNumber:
        return JSONResponse({"ok": False, "error": "location_id must be an integer"}, status_code=400)
    # Omitted → only/last-used location. An explicit null ("Not sure (full
    # gym)" on the dashboard) means no location: the whole catalog.
    existing, result = await asyncio.to_thread(generate_today, location_id, use_default="location_id" not in body)
    if existing:
        return JSONResponse(
            {
                "ok": True,
                "workout_id": existing["id"],
                "workout_type": existing["workout_type"],
                "reasoning": existing.get("reasoning"),
                "exercises": [],
                "already_exists": True,
                # The dashboard picked a different place than today's plan uses.
                "location_mismatch": location_id is not None and location_id != existing.get("location_id"),
            }
        )
    if not result.get("ok"):
        return JSONResponse(result, status_code=400)
    return JSONResponse(result)


@router.get("/api/workouts/history")
async def workouts_history(days: int = Query(14, ge=1, le=365)) -> JSONResponse:
    history = await asyncio.to_thread(get_history, days)
    return JSONResponse({"days": days, "sessions": history})


@router.get("/api/workouts/exercises")
async def workouts_exercises(
    movement_pattern: Optional[str] = None,
    equipment: Optional[str] = None,
    location_id: Optional[int] = None,
) -> JSONResponse:
    available = None
    if location_id is not None:
        loc = await asyncio.to_thread(state_store.get_workout_location, location_id)
        if not loc:
            return JSONResponse({"ok": False, "error": "location not found"}, status_code=404)
        available = location_gear(loc)
    rows = await asyncio.to_thread(state_store.get_exercises, movement_pattern, equipment, available)
    return JSONResponse(rows)


@router.post("/api/workouts/exercises")
async def workouts_exercise_create(req: Request) -> JSONResponse:
    """Save one of the user's own exercises.

    Body: {name, primary_muscle, equipment, measure?, is_compound?, needs?}. needs: one more piece
    of gear it takes, built-in ("step") or the user's own equipment name.
    """
    body = await _safe_json(req)
    result = await asyncio.to_thread(
        workout_setup.add_custom_exercise,
        body.get("name"),
        body.get("primary_muscle"),
        body.get("equipment"),
        body.get("measure") or "reps",
        body.get("is_compound"),
        needs=body.get("needs"),
    )
    return _setup_response(result, ok_status=201)


@router.delete("/api/workouts/exercises")
async def workouts_exercise_delete(name: str = Query(..., min_length=1, max_length=_MAX_NAME_LEN)) -> JSONResponse:
    """Delete one of the user's own exercises (?name=). Built-in exercises can't be deleted."""
    return _setup_response(await asyncio.to_thread(workout_setup.remove_custom_exercise, name))


@router.get("/api/workouts/exercise-info")
async def workouts_exercise_info(name: str = Query(..., min_length=1, max_length=_MAX_NAME_LEN)) -> JSONResponse:
    """How-to for one exercise: steps + photo frame URLs, or a video-search link."""
    if not name.strip():
        return JSONResponse({"ok": False, "error": "name is required"}, status_code=400)
    info = await asyncio.to_thread(exercise_library.get_info, name)
    return JSONResponse({"ok": True, **info})


@router.get("/api/workouts/exercise-library/{lib_id}/{frame}.jpg", response_model=None)
async def workouts_exercise_photo(lib_id: str, frame: int) -> FileResponse | JSONResponse:
    path = await asyncio.to_thread(exercise_library.image_file, lib_id, frame)
    if path is None:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    # Pinned upstream commit → frames never change under a given URL.
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


# --- Program builder: weekly program + workout locations -------------------
# Registered BEFORE the /api/workouts/{workout_id} routes — those would
# otherwise capture "program"/"locations" and 422 on the int conversion.


def _setup_response(result: dict, ok_status: int = 200) -> JSONResponse:
    if result.get("ok"):
        return JSONResponse(result, status_code=ok_status)
    status = 404 if result.get("error") in ("location not found", "no active program", "exercise not found") else 400
    return JSONResponse(result, status_code=status)


@router.get("/api/workouts/program")
async def workouts_program_get() -> JSONResponse:
    overview = await asyncio.to_thread(get_program_overview)
    return JSONResponse({"program": overview["program"]})


@router.put("/api/workouts/program")
async def workouts_program_put(req: Request) -> JSONResponse:
    """Body: {goal, days_per_week, session_minutes, deload_every_weeks?}. Replaces the active program."""
    body = await _safe_json(req)
    result = await asyncio.to_thread(
        workout_setup.set_program,
        body.get("goal"),
        body.get("days_per_week"),
        body.get("session_minutes"),
        deload_every_weeks=body.get("deload_every_weeks"),
    )
    if not result.get("ok"):
        return _setup_response(result)
    overview = await asyncio.to_thread(get_program_overview)
    return JSONResponse({"ok": True, "program": overview["program"]})


@router.delete("/api/workouts/program")
async def workouts_program_delete() -> JSONResponse:
    return _setup_response(await asyncio.to_thread(workout_setup.clear_program))


@router.get("/api/workouts/locations")
async def workouts_locations_list() -> JSONResponse:
    locations = await asyncio.to_thread(state_store.list_workout_locations)
    return JSONResponse(
        {
            "locations": locations,
            "equipment_vocabulary": list(EQUIPMENT_TOKENS),
            "equipment_labels": EQUIPMENT_LABELS,
            "equipment_aliases": {t: list(names) for t, names in workout_setup.BUILTIN_GEAR_ALIASES.items()},
            "max_custom_equipment": workout_setup.MAX_CUSTOM_EQUIPMENT,
            "templates": LOCATION_TEMPLATES,
        }
    )


@router.post("/api/workouts/locations")
async def workouts_locations_create(req: Request) -> JSONResponse:
    """Body: {name, template? | equipment?, limits?, custom_equipment?}."""
    body = await _safe_json(req)
    result = await asyncio.to_thread(
        workout_setup.add_location,
        body.get("name"),
        body.get("template") or "commercial_gym",
        body.get("equipment"),
        body.get("limits"),
        custom_equipment=body.get("custom_equipment"),
    )
    return _setup_response(result, ok_status=201)


@router.patch("/api/workouts/locations/{location_id}")
async def workouts_locations_update(req: Request, location_id: IdPath) -> JSONResponse:
    """Body: any of {name, equipment, add_equipment, remove_equipment, limits, custom_equipment,
    add_custom_equipment, remove_custom_equipment}."""
    body = await _safe_json(req)
    result = await asyncio.to_thread(
        workout_setup.update_location,
        location_id,
        body.get("name"),
        body.get("equipment"),
        body.get("add_equipment"),
        body.get("remove_equipment"),
        body.get("limits"),
        custom_equipment=body.get("custom_equipment"),
        add_custom_equipment=body.get("add_custom_equipment"),
        remove_custom_equipment=body.get("remove_custom_equipment"),
    )
    return _setup_response(result)


@router.delete("/api/workouts/locations/{location_id}")
async def workouts_locations_delete(location_id: IdPath) -> JSONResponse:
    return _setup_response(await asyncio.to_thread(workout_setup.remove_location, location_id))


@router.post("/api/workouts/sets")
async def workouts_log_set(req: Request) -> JSONResponse:
    """Record a completed set. Body: {exercise, weight_lbs? | weight_kg?, reps?, seconds?, rpe?, set_id?, workout_id?}.

    weight missing, blank or 0 = bodyweight. weight_kg (a location that shows
    its kettlebells in kg) is stored as lb. Needs reps or seconds (timed sets:
    planks, cardio moves).
    """
    body = await _safe_json(req)
    raw_name = body.get("exercise")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return JSONResponse({"error": "exercise is required"}, status_code=400)
    # Same rule as the user's own exercise names: the name is echoed into tool results.
    exercise = workout_setup.valid_exercise_name(raw_name)
    if not exercise:
        return JSONResponse(
            {"error": f"exercise name not accepted ({workout_setup.EXERCISE_NAME_RULE})"}, status_code=400
        )
    try:
        weight = opt_number(body.get("weight_lbs"), 0, MAX_WEIGHT_LBS, integer=False)
        weight_kg = opt_number(body.get("weight_kg"), 0, MAX_WEIGHT_LBS / LB_PER_KG, integer=False)
    except BadNumber:
        return JSONResponse({"error": f"weight_lbs must be between 0 and {MAX_WEIGHT_LBS:g}"}, status_code=400)
    if weight is None and weight_kg:
        weight = kg_to_lb(weight_kg)
    try:
        reps_f = opt_number(body.get("reps"), 1, MAX_REPS, integer=True)
    except BadNumber:
        return JSONResponse({"error": f"reps must be a whole number from 1 to {MAX_REPS}"}, status_code=400)
    try:
        seconds_f = opt_number(body.get("seconds"), 1, MAX_SECONDS, integer=True)
    except BadNumber:
        return JSONResponse({"error": f"seconds must be a whole number from 1 to {MAX_SECONDS}"}, status_code=400)
    if reps_f is None and seconds_f is None:
        return JSONResponse({"error": "reps or seconds is required"}, status_code=400)
    reps = int(reps_f) if reps_f is not None else None
    seconds = int(seconds_f) if seconds_f is not None else None

    rpe_raw = body.get("rpe")
    rpe: Optional[float] = None
    if rpe_raw not in (None, ""):
        try:
            rpe = float(rpe_raw)
        except (TypeError, ValueError, OverflowError):
            return JSONResponse({"error": "rpe must be numeric"}, status_code=400)
        if not (0 < rpe <= 10):
            return JSONResponse({"error": "rpe must be between 1 and 10"}, status_code=400)

    try:
        wid = opt_id(body.get("workout_id"))
        sid = opt_id(body.get("set_id"))
    except BadNumber:
        return JSONResponse({"error": "workout_id/set_id must be whole numbers in range"}, status_code=400)

    result = await asyncio.to_thread(log_set, exercise, weight or None, reps, rpe, wid, sid, seconds)
    if not result.get("ok"):
        status = 404 if result.get("error") in ("workout not found", "set not found") else 400
        return JSONResponse(result, status_code=status)
    return JSONResponse(result)


@router.patch("/api/workouts/{workout_id}")
async def workouts_modify(req: Request, workout_id: IdPath) -> JSONResponse:
    body = await _safe_json(req)
    lists = {}
    for key in ("remove_exercises", "add_exercises"):
        value = body.get(key)
        if value is not None and not isinstance(value, list):
            return JSONResponse({"ok": False, "error": f"{key} must be a list of names"}, status_code=400)
        if value and len(value) > MAX_MODIFY_NAMES:
            return JSONResponse(
                {"ok": False, "error": f"at most {MAX_MODIFY_NAMES} exercises to add or remove at a time"},
                status_code=400,
            )
        lists[key] = _str_list(value)
    result = await asyncio.to_thread(modify_workout, workout_id, lists["remove_exercises"], lists["add_exercises"])
    return JSONResponse(result)


@router.post("/api/workouts/{workout_id}/end")
async def workouts_end(req: Request, workout_id: IdPath) -> JSONResponse:
    body = await _safe_json(req)
    notes_raw = body.get("notes")
    notes = str(notes_raw)[:1000] if notes_raw else None
    ok = await asyncio.to_thread(state_store.end_workout, workout_id, notes)
    return JSONResponse({"ok": ok})


@router.delete("/api/workouts/sets/{set_id}")
async def workouts_delete_set(set_id: IdPath) -> JSONResponse:
    ok = await asyncio.to_thread(state_store.delete_workout_set, set_id)
    return JSONResponse({"ok": ok})


@router.delete("/api/workouts/{workout_id}")
async def workouts_delete(workout_id: IdPath) -> JSONResponse:
    ok = await asyncio.to_thread(state_store.delete_workout, workout_id)
    return JSONResponse({"ok": ok})
