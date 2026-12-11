"""Light Phone "Workout" tool: today's gym session (``/light/v1/workout/*``).

The same workouts as the dashboard's ``/workouts`` page and the chat tools
(``workout_manager``, ``state_store``). The planner is plain Python, so no LLM
is in the path and a session works while Helios sleeps.

Auth is the bridge's own and runs first (``BearerAuthMiddleware`` →
``light_auth.check``: LIGHT_TOKEN only, a valid ``X-Light-Device``, the
per-phone limit, 16 KB bodies, 404 for everything while ``LIGHT_ENABLED`` is
off). Every route then needs the device approved (``routes_light._paired``,
409) and ``WORKOUTS_ENABLED`` (404 ``feature_off``; the phone also reads
``features.workout`` from ``POST /device``). The Workout tool pairs as its own
device.

- ``GET ""``: today's workout in a phone-sized form (``today``, null when there
  is none yet), what the program has next (``next``), and the locations, the
  last-used one first and marked ``last_used`` (``default_location_id`` is the
  one the dashboard would preselect).
- ``POST /start {location_id?}``: plan today's workout, or answer
  ``already_exists`` with the one there is (``workout_manager.generate_today``
  is serialized with the dashboard's, so two taps or a retry never plan twice;
  the chat tool still can). No location, or null, = the default one: unlike
  the dashboard, the phone has no "whole catalog" choice. Then the same answer
  as ``GET``; ``today.location_id`` says where an existing plan was made.
- ``POST /sets/{set_id}/log {workout_id, reps?, weight_lbs?, seconds?}``: log a
  planned set. The exercise comes from the set row, never from the phone. It
  overwrites that row (last write wins, the RPE logged on the dashboard is
  kept), so the phone can resend it (its offline queue does) and
  ``client_msg_id`` isn't needed. An ended workout still takes sets: a queue
  may flush after END. Log and end reach only a workout started in the last
  ``RECENT_HOURS`` (404 ``not_found`` for older ones): rewriting history,
  which progression reads, stays on the dashboard. Same limits as the dashboard (``workout_validation``).
  Timed or not follows ``workout_manager.exercise_measure``, the rule ``GET``
  shows the phone: a timed exercise needs ``seconds``, anything else ``reps``,
  and a loaded lift (catalog gear, or a planned weight) a weight.
- ``POST /{workout_id}/end``: end it. Already ended: nothing changes, so a
  resent end never moves ``ended_at``.
- ``GET /howto?name=``: the how-to library's steps as plain text (at most
  ``MAX_STEPS`` of ``MAX_STEP_CHARS``), no photos.

Swaps, setup (program, locations, own exercises) and history stay on the
dashboard. A database or planner error answers 503 ``server_error`` (counted as
``result="error"``, logged ERROR with the exception class and where it was
raised, never its text). Refusals log INFO with their code. Logs carry the
device-id prefix, ids and codes, never exercise or location names or numbers.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from orchestrator import exercise_library, state_store, workout_manager, workout_setup
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.routes_light import _device, _err, _json, _paired
from orchestrator.workout_validation import MAX_REPS, MAX_SECONDS, MAX_WEIGHT_LBS, BadNumber, opt_id, opt_number

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1/workout")

TOOL = "workout"
MAX_EXERCISES = 20  # per answer; a planned session has about 10
MAX_SETS = 20  # per exercise
MAX_LOCATIONS = 20
MAX_STEPS = 8
MAX_STEP_CHARS = 300
# How far back the phone may log or end: today's session, plus a queue that flushes after
# midnight. Older history is the dashboard's.
RECENT_HOURS = 36
_ID_RE = re.compile(r"^[0-9]{1,15}\Z")


class _DbError(Exception):
    pass


def _count(action: str, result: str) -> None:
    LIGHT_TOOL_ACTIONS_TOTAL.labels(tool=TOOL, action=action, result=result).inc()


async def _db(action: str, fn: Callable[..., Any], *args: Any) -> Any:
    """Run blocking work off the event loop; a failure is counted, logged and raised as _DbError."""
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as e:  # noqa: BLE001 — a database or planner failure is a 503 to the phone
        _count(action, "error")
        logger.error("[LIGHT] Workout %s failed: %s at %s", action, exc_brief(e), exc_where(e))
        raise _DbError from e


async def _gate(request: Request, action: str) -> Optional[JSONResponse]:
    if err := await _paired(request):
        return err
    if not settings.workouts_enabled:
        _count(action, "feature_off")
        return _err("feature_off", 404)
    return None


def _path_id(raw: str) -> Optional[int]:
    if not _ID_RE.fullmatch(raw):
        return None
    try:
        return opt_id(raw)
    except BadNumber:
        return None


# --- the phone's view of a workout ---


def _has_gear(equipment: Optional[str]) -> bool:
    """Catalog equipment that isn't bodyweight (None: not in the catalog). The phone's ``gear``
    and _log's ``weight_required`` both use this, so they can't drift apart."""
    return equipment not in (None, "bodyweight")


def _num(value: Any) -> Optional[float]:
    return float(value) if value not in (None, "") else None


def _int(value: Any) -> Optional[int]:
    return int(value) if value not in (None, "") else None


def _phone_set(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "n": row.get("set_number"),
        "target_reps": _int(row.get("target_reps")),
        "target_weight_lbs": _num(row.get("target_weight_lbs")),
        "target_seconds": _int(row.get("target_seconds")),
        "done": bool(row.get("completed")),
        "reps": _int(row.get("reps")),
        "weight_lbs": _num(row.get("weight_lbs")),
        "seconds": _int(row.get("seconds")),
    }


def _phone_today(status: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """get_status() trimmed for the phone: no reasoning text, muscle lists or timestamps."""
    if not status.get("has_workout"):
        return None
    exercises = []
    for ex in (status.get("exercises") or [])[:MAX_EXERCISES]:
        exercises.append(
            {
                "name": ex["name"],
                "measure": ex.get("measure") or "reps",
                "bodyweight": ex.get("equipment") == "bodyweight",
                # Catalog gear: _log then refuses a rep set without a weight (weight_required).
                # False for a name not in the catalog (equipment None), which takes one but needn't.
                "gear": _has_gear(ex.get("equipment")),
                "rest_seconds": _int(ex.get("rest_seconds")),
                "note": ex.get("note") or None,
                "sets": [_phone_set(s) for s in (ex.get("sets") or [])[:MAX_SETS]],
            }
        )
    return {
        "id": status["workout_id"],
        "type": status.get("workout_type"),
        "location": status.get("location"),
        "location_id": status.get("location_id"),
        "deload": bool(status.get("is_deload")),
        "ended": bool(status.get("ended_at")),
        "completed_sets": status.get("completed_sets", 0),
        "total_sets": status.get("total_sets", 0),
        "exercises": exercises,
    }


def _next_up() -> Optional[Dict[str, Any]]:
    program = workout_manager.get_program_overview().get("program")
    if not program:
        return None
    return {
        "label": program.get("next_day_label"),
        "day": int(program.get("next_day_index", 0)) + 1,
        "of": len(program.get("split") or []),
        "deload": bool((program.get("deload") or {}).get("is_deload")),
    }


def _answer() -> Dict[str, Any]:
    """The GET answer (blocking: call in a thread)."""
    today = _phone_today(workout_manager.get_status())
    locations = state_store.list_workout_locations()  # most recently used first
    return {
        "ok": True,
        "today": today,
        "next": None if today else _next_up(),
        "locations": [
            {"id": loc["id"], "name": loc["name"], "last_used": i == 0 and bool(loc.get("last_used_at"))}
            for i, loc in enumerate(locations[:MAX_LOCATIONS])
        ],
        "default_location_id": workout_manager.default_location_id(locations),
    }


@router.get("")
async def workout_today(request: Request) -> JSONResponse:
    if err := await _gate(request, "today"):
        return err
    try:
        answer = await _db("today", _answer)
    except _DbError:
        return _err("server_error", 503)
    _count("today", "ok")
    return JSONResponse(answer)


# --- start ---


def _start(location_id: Optional[int], use_default: bool) -> Tuple[str, Dict[str, Any]]:
    """(result, answer or refusal extras). Blocking."""
    existing, result = workout_manager.generate_today(location_id, use_default=use_default)
    if existing is None and not (result or {}).get("ok"):
        # generate_workout's error text names the location: the phone gets a code only.
        missing = location_id is not None and state_store.get_workout_location(location_id) is None
        return ("bad_location" if missing else "no_plan"), {}
    answer = _answer()
    answer["already_exists"] = existing is not None
    return ("already_exists" if existing is not None else "ok"), answer


@router.post("/start")
async def workout_start(request: Request) -> JSONResponse:
    if err := await _gate(request, "start"):
        return err
    if (await request.body()).strip():
        body = await _json(request)
        if body is None:
            _count("start", "bad_request")
            return _err("bad_body", 400)
    else:
        body = {}
    raw = body.get("location_id")
    try:
        location_id = opt_id(raw)
    except BadNumber:
        _count("start", "bad_request")
        return _err("bad_id", 400)
    try:
        result, answer = await _db("start", _start, location_id, location_id is None)
    except _DbError:
        return _err("server_error", 503)
    _count("start", result)
    if result in ("bad_location", "no_plan"):
        # log-safe: device id prefix and a result code
        logger.info("[LIGHT] Workout start from %s refused: %s", _device(request)[:8], result)
        return _err(result, 404 if result == "bad_location" else 409)
    today = answer.get("today") or {}
    # log-safe: device id prefix, a workout id, counts and a result code
    logger.info(
        "[LIGHT] Workout start from %s: workout %s (%d exercises) %s",
        _device(request)[:8],
        today.get("id"),
        len(today.get("exercises") or []),
        result,
    )
    return JSONResponse(answer)


# --- log a set ---


def _recent(workout: Optional[Dict[str, Any]]) -> bool:
    """A workout the phone may change: started in the last RECENT_HOURS."""
    try:
        started = datetime.fromisoformat((workout or {}).get("started_at") or "")
    except (TypeError, ValueError):
        return False
    return started.replace(tzinfo=None) >= datetime.now() - timedelta(hours=RECENT_HOURS)


def _log(
    workout_id: int, set_id: int, weight: Optional[float], reps: Optional[int], seconds: Optional[int]
) -> Tuple[str, Dict[str, Any]]:
    """(result code, answer). Blocking."""
    workout = state_store.get_workout(workout_id)
    if not _recent(workout):
        return "not_found", {}
    all_sets = (workout or {}).get("sets") or []
    row = next((s for s in all_sets if s["id"] == set_id), None)
    if row is None:
        return "not_found", {}
    name = row["exercise_name"]
    known = state_store.get_exercise(name) or {}
    same = [s for s in all_sets if s["exercise_name"] == name]
    timed = workout_manager.exercise_measure(same, known) == "seconds"
    if timed and seconds is None:
        return "seconds_required", {}
    if not timed and reps is None:
        return "reps_required", {}
    loaded = _has_gear(known.get("equipment")) or bool(row.get("target_weight_lbs"))
    if not timed and loaded and not weight:
        # Saved without a weight, a loaded set reads as a miss and can trigger a weight cut.
        return "weight_required", {}
    result = workout_manager.log_set(
        name,
        weight or None,
        None if timed else reps,
        row.get("rpe"),  # the phone has no RPE: keep one logged on the dashboard
        workout_id,
        set_id,
        seconds if timed else None,
    )
    if not result.get("ok"):
        return "not_found", {}
    sets = (state_store.get_workout(workout_id) or {}).get("sets") or []
    return "ok", {
        "ok": True,
        "set": _phone_set(result["set"]),
        "completed_sets": sum(1 for s in sets if s.get("completed")),
        "total_sets": len(sets),
    }


def _log_refused(request: Request, sid: Optional[int], result: str, code: str, status: int) -> JSONResponse:
    _count("log", result)
    # log-safe: a row id, the device id prefix and a refusal code
    logger.info("[LIGHT] Workout set %s from %s refused: %s", sid, _device(request)[:8], code)
    return _err(code, status)


@router.post("/sets/{set_id}/log")
async def workout_log(set_id: str, request: Request) -> JSONResponse:
    if err := await _gate(request, "log"):
        return err
    sid = _path_id(set_id)
    body = await _json(request)
    if sid is None or body is None:
        return _log_refused(request, sid, "bad_request", "bad_id" if sid is None else "bad_body", 400)
    try:
        wid = opt_id(body.get("workout_id"))
        weight = opt_number(body.get("weight_lbs"), 0, MAX_WEIGHT_LBS, integer=False)
        reps_f = opt_number(body.get("reps"), 1, MAX_REPS, integer=True)
        seconds_f = opt_number(body.get("seconds"), 1, MAX_SECONDS, integer=True)
    except BadNumber:
        return _log_refused(request, sid, "bad_request", "bad_number", 400)
    if wid is None:
        return _log_refused(request, sid, "bad_request", "bad_id", 400)
    reps = int(reps_f) if reps_f is not None else None
    seconds = int(seconds_f) if seconds_f is not None else None
    try:
        result, answer = await _db("log", _log, wid, sid, weight, reps, seconds)
    except _DbError:
        return _err("server_error", 503)
    if result == "not_found":
        return _log_refused(request, sid, "not_found", "not_found", 404)
    if result != "ok":
        return _log_refused(request, sid, "bad_request", result, 400)
    _count("log", "ok")
    # log-safe: device id prefix and row ids
    logger.info("[LIGHT] Workout set %s logged from %s (workout %s)", sid, _device(request)[:8], wid)
    return JSONResponse(answer)


# --- end ---


def _end(workout_id: int) -> str:
    workout = state_store.get_workout(workout_id)
    if workout is None or not _recent(workout):
        return "not_found"
    if workout.get("ended_at"):
        return "already_ended"
    return "ok" if state_store.end_workout(workout_id) else "not_found"


@router.post("/{workout_id}/end")
async def workout_end(workout_id: str, request: Request) -> JSONResponse:
    if err := await _gate(request, "end"):
        return err
    wid = _path_id(workout_id)
    if wid is None:
        _count("end", "bad_request")
        return _err("bad_id", 400)
    try:
        result = await _db("end", _end, wid)
    except _DbError:
        return _err("server_error", 503)
    _count("end", result)
    if result == "not_found":
        # log-safe: a workout id, the device id prefix and a refusal code
        logger.info("[LIGHT] Workout %s end from %s refused: not_found", wid, _device(request)[:8])
        return _err("not_found", 404)
    # log-safe: device id prefix, a workout id and a result code
    logger.info("[LIGHT] Workout %s ended from %s: %s", wid, _device(request)[:8], result)
    return JSONResponse({"ok": True, "id": wid, "already_ended": result == "already_ended"})


# --- how to ---


def _steps(info: Dict[str, Any]) -> List[str]:
    """Plain one-line steps: control and format characters (bidi overrides, zero-width) dropped."""
    steps = []
    for raw in (info.get("instructions") or [])[:MAX_STEPS]:
        if not isinstance(raw, str):
            continue
        visible = "".join(c for c in raw if unicodedata.category(c) not in ("Cc", "Cf") or c.isspace())
        text = " ".join(visible.split())
        if text:
            steps.append(text[:MAX_STEP_CHARS])
    return steps


@router.get("/howto")
async def workout_howto(request: Request, name: str = "") -> JSONResponse:
    # No Query(max_length): FastAPI would answer 422 before the pairing and feature gates.
    if err := await _gate(request, "howto"):
        return err
    clean = workout_setup.valid_exercise_name(name[:200])
    if not clean:
        _count("howto", "bad_request")
        return _err("bad_name", 400)
    try:
        info = await _db("howto", exercise_library.get_info, clean)
    except _DbError:
        return _err("server_error", 503)
    steps = _steps(info) if info.get("found") else []
    _count("howto", "ok" if steps else "not_found")
    return JSONResponse({"ok": True, "found": bool(steps), "steps": steps})


def reset_for_tests() -> None:
    """Nothing kept between requests: here for the shared test reset."""
