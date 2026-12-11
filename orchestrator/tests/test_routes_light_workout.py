"""Light Phone Workout tool (/light/v1/workout): pairing and feature gate, the
phone's view of today, planning once, logging planned sets (resend-safe),
ending, how-to text, database failures, and that exercise names never reach
the logs.

``test_contract_*`` pin the exact JSON the jess-light Workout tool decodes
(its ``WorkoutContractTest`` uses the same literals)."""

from __future__ import annotations

import logging
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import (
    exercise_library,
    light_auth,
    light_chat,
    light_push,
    light_shortcuts,
    routes_light,
    routes_light_workout,
    state_store,
    workout_manager,
    workout_setup,
)
from orchestrator.config import settings
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.tests._helpers import metric_value

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
DEVICE = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
OTHER_DEVICE = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)
SECRET_EXERCISE = "Nadims Secret Press"  # must never show up in a log line
SECRET_PLACE = "Nadims Garage Gym"
BASE = "/light/v1/workout"


def _headers(device: str = DEVICE) -> dict:
    return {"Authorization": f"Bearer {LIGHT}", "X-Light-Device": device}


def _reset():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    routes_light.reset_for_tests()
    routes_light_workout.reset_for_tests()


@pytest.fixture
def client(tmp_db, monkeypatch):
    import orchestrator.orchestrator as orch

    monkeypatch.setattr(settings, "light_enabled", True)
    monkeypatch.setattr(settings, "light_token", LIGHT)
    monkeypatch.setattr(settings, "light_previous_token", "")
    monkeypatch.setattr(settings, "light_edge_subnet", "10.213.251.0/29")
    monkeypatch.setattr(settings, "light_edge_address", "10.213.251.2")
    monkeypatch.setattr(settings, "api_token", API)
    monkeypatch.setattr(settings, "workouts_enabled", True)
    monkeypatch.setattr(orch, "API_TOKEN", API)
    monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
    _reset()
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light.router)
    app.include_router(routes_light_workout.router)
    yield TestClient(app, client=EDGE_CLIENT)
    _reset()


def _approve(device: str = DEVICE) -> None:
    light_push.open_pairing(600)
    out = light_push.register_device(device, "Light - Workout", "1.0.0", None)
    assert out["error"] is None and out["device"]["approved"]


@pytest.fixture
def paired(client):
    _approve()
    return client


def _count(action: str, result: str) -> float:
    return metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="workout", action=action, result=result)


def _plan(*, ended: bool = False):
    """Today's workout by hand: a loaded lift (2 sets), a timed hold, a bodyweight move.
    Returns (workout_id, {name: [set ids]})."""
    wid = state_store.create_workout("upper", True, reasoning="Upper day.")
    ids = {
        "Bench Press": [
            state_store.add_planned_set(wid, "Bench Press", ["chest"], 1, 8, 135.0, "+5 lb from last time", None, 120),
            state_store.add_planned_set(wid, "Bench Press", ["chest"], 2, 8, 135.0, None, None, 120),
        ],
        "Plank": [state_store.add_planned_set(wid, "Plank", ["core"], 1, None, None, None, 30, 45)],
        "Push-Up": [state_store.add_planned_set(wid, "Push-Up", ["chest"], 1, 12, None, None, None, 60)],
    }
    if ended:
        state_store.end_workout(wid)
    return wid, ids


def _workouts() -> int:
    with state_store.get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM workouts").fetchone()[0]


# ===========================================================================
# Gate
# ===========================================================================

ROUTES = [
    ("get", f"{BASE}"),
    ("post", f"{BASE}/start"),
    ("post", f"{BASE}/sets/1/log"),
    ("post", f"{BASE}/1/end"),
    ("get", f"{BASE}/howto?name=Plank"),
]


class TestGate:
    @pytest.mark.parametrize("method,path", ROUTES)
    def test_unregistered_and_pending_phones_get_409(self, client, method, path):
        kwargs = {"json": {"workout_id": 1, "reps": 8}} if method == "post" else {}
        r = getattr(client, method)(path, headers=_headers(), **kwargs)
        assert r.status_code == 409 and r.json()["error"] == "not_registered"
        light_push.register_device(OTHER_DEVICE, "Light", "1.0.0", None)
        r = getattr(client, method)(path, headers=_headers(OTHER_DEVICE), **kwargs)
        assert r.status_code == 409 and r.json()["error"] == "not_approved"

    @pytest.mark.parametrize("method,path", ROUTES)
    def test_workouts_off_is_feature_off(self, paired, monkeypatch, method, path):
        monkeypatch.setattr(settings, "workouts_enabled", False)
        action = path.split("/")[-1].split("?")[0]
        action = {"workout": "today", "start": "start", "log": "log", "end": "end", "howto": "howto"}[action]
        before = _count(action, "feature_off")
        kwargs = {"json": {"workout_id": 1, "reps": 8}} if method == "post" else {}
        r = getattr(paired, method)(path, headers=_headers(), **kwargs)
        assert r.status_code == 404 and r.json()["error"] == "feature_off"
        assert _count(action, "feature_off") == before + 1

    def test_bridge_off_is_404(self, paired, monkeypatch):
        monkeypatch.setattr(settings, "light_enabled", False)
        assert paired.get(BASE, headers=_headers()).status_code == 404

    def test_api_token_opens_nothing(self, paired):
        r = paired.get(BASE, headers={"Authorization": f"Bearer {API}", "X-Light-Device": DEVICE})
        assert r.status_code == 401

    @pytest.mark.parametrize("on", [True, False])
    def test_device_advertises_workout(self, client, monkeypatch, on):
        monkeypatch.setattr(settings, "workouts_enabled", on)
        light_push.open_pairing(600)
        body = {"device_id": DEVICE, "name": "Light - Workout", "app_version": "1.0.0", "push_endpoint": None}
        r = client.post("/light/v1/device", headers=_headers(), json=body)
        assert r.status_code == 200 and r.json()["features"]["workout"] is on


# ===========================================================================
# Today
# ===========================================================================


class TestToday:
    def test_nothing_set_up(self, paired):
        body = paired.get(BASE, headers=_headers()).json()
        assert body == {"ok": True, "today": None, "next": None, "locations": [], "default_location_id": None}

    def test_next_day_and_locations(self, paired):
        workout_setup.set_program("muscle", 4, 60)
        loc = workout_setup.add_location("Gym", template="commercial_gym")["location"]
        body = paired.get(BASE, headers=_headers()).json()
        assert body["today"] is None
        assert body["next"] == {"label": "Upper", "day": 1, "of": 4, "deload": False}
        assert body["locations"] == [{"id": loc["id"], "name": "Gym", "last_used": False}]
        # The only location is the default, as on the dashboard.
        assert body["default_location_id"] == loc["id"]

    def test_todays_plan(self, paired):
        wid, ids = _plan()
        today = paired.get(BASE, headers=_headers()).json()["today"]
        assert today["id"] == wid and today["ended"] is False
        assert (today["completed_sets"], today["total_sets"]) == (0, 4)
        # Plan order, not A-Z.
        assert [e["name"] for e in today["exercises"]] == ["Bench Press", "Plank", "Push-Up"]
        bench, plank, push = today["exercises"]
        assert (bench["measure"], bench["bodyweight"], bench["rest_seconds"]) == ("reps", False, 120)
        assert (bench["gear"], plank["gear"], push["gear"]) == (True, False, False)
        assert bench["note"] == "+5 lb from last time"
        assert [s["id"] for s in bench["sets"]] == ids["Bench Press"]
        assert bench["sets"][0]["target_weight_lbs"] == 135.0 and bench["sets"][0]["target_reps"] == 8
        assert plank["measure"] == "seconds" and plank["sets"][0]["target_seconds"] == 30
        assert push["bodyweight"] is True and push["sets"][0]["target_weight_lbs"] is None

    def test_ended_plan(self, paired):
        _plan(ended=True)
        assert paired.get(BASE, headers=_headers()).json()["today"]["ended"] is True

    def test_db_error_is_503(self, paired, monkeypatch, caplog):
        def boom():
            raise RuntimeError(f"disk {SECRET_EXERCISE}")

        monkeypatch.setattr(workout_manager, "get_status", boom)
        before = _count("today", "error")
        with caplog.at_level(logging.ERROR):
            r = paired.get(BASE, headers=_headers())
        assert r.status_code == 503 and r.json()["error"] == "server_error"
        assert _count("today", "error") == before + 1
        # Class and where it was raised, never the exception's text.
        assert "Workout today failed: RuntimeError at test_routes_light_workout.py:" in caplog.text
        assert SECRET_EXERCISE not in caplog.text

    def test_only_the_last_used_location_is_marked(self, paired):
        gym = workout_setup.add_location("Gym", template="commercial_gym")["location"]
        home = workout_setup.add_location("Home", template="commercial_gym")["location"]
        # Two places, neither used yet: no default, as on the dashboard.
        assert paired.get(BASE, headers=_headers()).json()["default_location_id"] is None
        state_store.touch_workout_location(gym["id"])
        state_store.touch_workout_location(home["id"])
        body = paired.get(BASE, headers=_headers()).json()
        assert [(loc["id"], loc["last_used"]) for loc in body["locations"]] == [(home["id"], True), (gym["id"], False)]
        assert body["default_location_id"] == home["id"]


# ===========================================================================
# Start
# ===========================================================================


class TestStart:
    def test_plans_at_the_default_location(self, paired):
        loc = workout_setup.add_location("Gym", template="commercial_gym")["location"]
        r = paired.post(f"{BASE}/start", headers=_headers(), json={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["already_exists"] is False
        assert body["today"]["exercises"] and body["today"]["location"] == "Gym"
        assert state_store.get_workout(body["today"]["id"])["location_id"] == loc["id"]

    def test_empty_body_is_fine(self, paired):
        r = paired.post(f"{BASE}/start", headers=_headers())
        assert r.status_code == 200 and r.json()["today"]["exercises"]

    def test_second_start_returns_the_same_workout(self, paired):
        first = paired.post(f"{BASE}/start", headers=_headers(), json={}).json()["today"]["id"]
        before = _count("start", "already_exists")
        again = paired.post(f"{BASE}/start", headers=_headers(), json={}).json()
        assert again["already_exists"] is True and again["today"]["id"] == first
        assert _workouts() == 1
        assert _count("start", "already_exists") == before + 1

    def test_concurrent_starts_plan_once(self, paired):
        barrier = threading.Barrier(4)

        def go():
            barrier.wait()
            workout_manager.generate_today(None)

        threads = [threading.Thread(target=go) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert _workouts() == 1

    def test_null_location_is_the_default_one(self, paired):
        loc = workout_setup.add_location("Gym", template="commercial_gym")["location"]
        r = paired.post(f"{BASE}/start", headers=_headers(), json={"location_id": None})
        assert r.status_code == 200 and r.json()["today"]["location_id"] == loc["id"]

    def test_unknown_location(self, paired):
        r = paired.post(f"{BASE}/start", headers=_headers(), json={"location_id": 999})
        assert r.status_code == 404 and r.json() == {"ok": False, "error": "bad_location"}
        assert _workouts() == 0

    @pytest.mark.parametrize("raw", ["abc", 1.5, True, -1, 2**70], ids=["text", "float", "bool", "neg", "huge"])
    def test_bad_location_id(self, paired, raw):
        r = paired.post(f"{BASE}/start", headers=_headers(), json={"location_id": raw})
        assert r.status_code == 400 and r.json()["error"] == "bad_id"

    def test_bad_body(self, paired):
        r = paired.post(f"{BASE}/start", headers={**_headers(), "Content-Type": "application/json"}, content=b"[1]")
        assert r.status_code == 400 and r.json()["error"] == "bad_body"

    def test_nothing_fits_is_no_plan_without_the_place_name(self, paired, monkeypatch):
        loc = workout_setup.add_location(SECRET_PLACE, template="commercial_gym")["location"]
        monkeypatch.setattr(
            workout_manager, "generate_workout", lambda location_id=None: {"ok": False, "error": f"x {SECRET_PLACE}"}
        )
        r = paired.post(f"{BASE}/start", headers=_headers(), json={"location_id": loc["id"]})
        assert r.status_code == 409 and r.json() == {"ok": False, "error": "no_plan"}


# ===========================================================================
# Log a set
# ===========================================================================


class TestLog:
    def test_logs_a_loaded_set(self, paired):
        wid, ids = _plan()
        sid = ids["Bench Press"][0]
        r = paired.post(
            f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "reps": 8, "weight_lbs": 135}
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["set"]["done"] is True and body["set"]["reps"] == 8 and body["set"]["weight_lbs"] == 135.0
        assert (body["completed_sets"], body["total_sets"]) == (1, 4)

    def test_resend_overwrites_the_same_row(self, paired):
        wid, ids = _plan()
        sid = ids["Bench Press"][0]
        url = f"{BASE}/sets/{sid}/log"
        paired.post(url, headers=_headers(), json={"workout_id": wid, "reps": 8, "weight_lbs": 135})
        r = paired.post(url, headers=_headers(), json={"workout_id": wid, "reps": 6, "weight_lbs": 140})
        assert r.status_code == 200 and r.json()["completed_sets"] == 1
        sets = [s for s in state_store.get_workout(wid)["sets"] if s["exercise_name"] == "Bench Press"]
        assert len(sets) == 2
        row = next(s for s in sets if s["id"] == sid)
        assert (row["reps"], row["weight_lbs"], row["completed"]) == (6, 140.0, 1)

    def test_timed_set_needs_seconds(self, paired):
        wid, ids = _plan()
        url = f"{BASE}/sets/{ids['Plank'][0]}/log"
        r = paired.post(url, headers=_headers(), json={"workout_id": wid, "reps": 10})
        assert r.status_code == 400 and r.json()["error"] == "seconds_required"
        r = paired.post(url, headers=_headers(), json={"workout_id": wid, "seconds": 35, "reps": 10})
        assert r.status_code == 200
        assert r.json()["set"]["seconds"] == 35 and r.json()["set"]["reps"] is None

    def test_loaded_lift_needs_a_weight(self, paired):
        wid, ids = _plan()
        r = paired.post(
            f"{BASE}/sets/{ids['Bench Press'][0]}/log", headers=_headers(), json={"workout_id": wid, "reps": 8}
        )
        assert r.status_code == 400 and r.json()["error"] == "weight_required"

    def test_bodyweight_needs_no_weight(self, paired):
        wid, ids = _plan()
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": wid, "reps": 12}
        )
        assert r.status_code == 200 and r.json()["set"]["weight_lbs"] is None

    def test_a_name_not_in_the_catalog_has_no_gear_and_needs_no_weight(self, paired):
        # The phone asks for a weight exactly when "gear" (or a planned weight) says the log will.
        wid = state_store.create_workout("upper", True)
        sid = state_store.add_planned_set(wid, "Sled Push Backward", [], 1, 10, None, None, None, 60)
        ex = paired.get(BASE, headers=_headers()).json()["today"]["exercises"][0]
        assert (ex["bodyweight"], ex["gear"]) == (False, False)
        r = paired.post(f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "reps": 10})
        assert r.status_code == 200

    def test_rep_set_needs_reps(self, paired):
        wid, ids = _plan()
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": wid, "seconds": 30}
        )
        assert r.status_code == 400 and r.json()["error"] == "reps_required"

    def test_another_workouts_set_is_404(self, paired):
        wid, ids = _plan()
        other = state_store.create_workout("lower", True)
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": other, "reps": 12}
        )
        assert r.status_code == 404 and r.json()["error"] == "not_found"
        r = paired.post(f"{BASE}/sets/987654/log", headers=_headers(), json={"workout_id": wid, "reps": 12})
        assert r.status_code == 404
        assert not any(s["completed"] for s in state_store.get_workout(wid)["sets"])

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param({"reps": 0}, id="reps-0"),
            pytest.param({"reps": 1.5}, id="reps-frac"),
            pytest.param({"reps": True}, id="reps-bool"),
            pytest.param({"reps": 8, "weight_lbs": -1}, id="weight-neg"),
            pytest.param({"reps": 8, "weight_lbs": "heavy"}, id="weight-text"),
            pytest.param({"reps": 8, "weight_lbs": 5000}, id="weight-huge"),
            pytest.param({"seconds": 4000}, id="seconds-huge"),
        ],
    )
    def test_bad_numbers(self, paired, extra):
        wid, ids = _plan()
        r = paired.post(
            f"{BASE}/sets/{ids['Bench Press'][0]}/log", headers=_headers(), json={"workout_id": wid, **extra}
        )
        assert r.status_code == 400 and r.json()["error"] == "bad_number"

    @pytest.mark.parametrize("path", ["abc", "0", "1" * 20], ids=["text", "zero", "long"])
    def test_bad_set_id(self, paired, path):
        wid, _ = _plan()
        r = paired.post(f"{BASE}/sets/{path}/log", headers=_headers(), json={"workout_id": wid, "reps": 8})
        assert r.status_code == 400 and r.json()["error"] == "bad_id"

    def test_missing_workout_id(self, paired):
        _, ids = _plan()
        r = paired.post(f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"reps": 12})
        assert r.status_code == 400 and r.json()["error"] == "bad_id"

    def test_planned_reps_win_over_a_changed_catalog(self, paired):
        # Plank is timed in the catalog; this plan says reps. The phone shows reps, so reps must log.
        wid = state_store.create_workout("core", True)
        sid = state_store.add_planned_set(wid, "Plank", [], 1, 10, None)
        today = paired.get(BASE, headers=_headers()).json()["today"]
        assert today["exercises"][0]["measure"] == "reps"
        r = paired.post(f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "reps": 10})
        assert r.status_code == 200 and r.json()["set"]["reps"] == 10

    def test_a_timed_row_makes_the_exercise_timed(self, paired):
        # A planned reps row plus an ad-hoc timed row: shown as seconds, so seconds log.
        wid = state_store.create_workout("core", True)
        sid = state_store.add_planned_set(wid, "Push-Up", [], 1, 12, None)
        state_store.add_planned_set(wid, "Push-Up", [], 2, None, None, None, 40)
        assert paired.get(BASE, headers=_headers()).json()["today"]["exercises"][0]["measure"] == "seconds"
        r = paired.post(f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "seconds": 40})
        assert r.status_code == 200 and r.json()["set"]["seconds"] == 40

    def test_own_loaded_exercise_needs_a_weight(self, paired):
        out = workout_setup.add_custom_exercise("Garage Curl", "biceps", "dumbbell")
        assert out["ok"], out
        wid = state_store.create_workout("arms", True)
        sid = state_store.add_planned_set(wid, "Garage Curl", [], 1, 10, None)
        r = paired.post(f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "reps": 10})
        assert r.status_code == 400 and r.json()["error"] == "weight_required"

    def test_a_planned_weight_needs_a_weight_even_off_the_catalog(self, paired):
        wid = state_store.create_workout("custom", False)
        sid = state_store.add_planned_set(wid, "Gone From The Catalog", [], 1, 8, 50.0)
        r = paired.post(f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "reps": 8})
        assert r.status_code == 400 and r.json()["error"] == "weight_required"

    def test_rpe_from_the_dashboard_survives_a_phone_resend(self, paired):
        wid, ids = _plan()
        sid = ids["Bench Press"][0]
        state_store.log_completed_set(wid, "Bench Press", 135.0, 8, rpe=8.5, set_id=sid)
        paired.post(
            f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "reps": 8, "weight_lbs": 135}
        )
        assert next(s for s in state_store.get_workout(wid)["sets"] if s["id"] == sid)["rpe"] == 8.5

    def test_an_ended_workout_still_takes_sets(self, paired):
        wid, ids = _plan(ended=True)
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": wid, "reps": 12}
        )
        assert r.status_code == 200

    def test_old_workouts_are_out_of_reach(self, paired):
        from orchestrator.tests.fixtures_pantry import workout_backdate

        wid, ids = _plan()
        workout_backdate(wid, 3)
        before = _count("log", "not_found")
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": wid, "reps": 12}
        )
        assert r.status_code == 404 and _count("log", "not_found") == before + 1
        assert paired.post(f"{BASE}/{wid}/end", headers=_headers()).status_code == 404
        assert not state_store.get_workout(wid)["ended_at"]
        assert not any(s["completed"] for s in state_store.get_workout(wid)["sets"])

    def test_yesterday_evenings_queue_still_lands(self, paired):
        # A set queued offline last night, sent the next morning: 30 h is inside RECENT_HOURS.
        from orchestrator.tests.fixtures_pantry import workout_backdate

        wid, ids = _plan()
        workout_backdate(wid, 1.25)
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": wid, "reps": 12}
        )
        assert r.status_code == 200
        assert paired.post(f"{BASE}/{wid}/end", headers=_headers()).status_code == 200

    def test_body_must_be_an_object(self, paired):
        wid, ids = _plan()
        before = _count("log", "bad_request")
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log",
            headers={**_headers(), "Content-Type": "application/json"},
            content=b"[12]",
        )
        assert r.status_code == 400 and r.json()["error"] == "bad_body"
        assert _count("log", "bad_request") == before + 1

    def test_db_error_is_503(self, paired, monkeypatch):
        wid, ids = _plan()

        def boom(*a, **k):
            raise RuntimeError("disk")

        monkeypatch.setattr(state_store, "get_workout", boom)
        before = _count("log", "error")
        r = paired.post(
            f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": wid, "reps": 12}
        )
        assert r.status_code == 503 and _count("log", "error") == before + 1


# ===========================================================================
# End
# ===========================================================================


class TestEnd:
    def test_end_then_again(self, paired):
        wid, _ = _plan()
        r = paired.post(f"{BASE}/{wid}/end", headers=_headers())
        assert r.status_code == 200 and r.json() == {"ok": True, "id": wid, "already_ended": False}
        ended_at = state_store.get_workout(wid)["ended_at"]
        assert ended_at
        r = paired.post(f"{BASE}/{wid}/end", headers=_headers())
        assert r.json()["already_ended"] is True
        assert state_store.get_workout(wid)["ended_at"] == ended_at

    def test_unknown_workout(self, paired):
        r = paired.post(f"{BASE}/424242/end", headers=_headers())
        assert r.status_code == 404 and r.json()["error"] == "not_found"

    @pytest.mark.parametrize("raw", ["x1", "0", "1" * 20], ids=["text", "zero", "long"])
    def test_bad_id(self, paired, raw):
        assert paired.post(f"{BASE}/{raw}/end", headers=_headers()).status_code == 400


# ===========================================================================
# How to
# ===========================================================================


class TestHowto:
    def test_steps_are_trimmed_and_capped(self, paired, monkeypatch):
        info = {"found": True, "instructions": ["  Lie   face down.\n", "x" * 500] + [f"step {i}" for i in range(20)]}
        monkeypatch.setattr(exercise_library, "get_info", lambda name: info)
        body = paired.get(f"{BASE}/howto", params={"name": "Plank"}, headers=_headers()).json()
        assert body["found"] is True
        assert body["steps"][0] == "Lie face down."
        assert len(body["steps"][1]) == routes_light_workout.MAX_STEP_CHARS
        assert len(body["steps"]) == routes_light_workout.MAX_STEPS
        assert set(body) == {"ok", "found", "steps"}  # no video link: the phone has no browser

    def test_steps_lose_invisible_characters(self, paired, monkeypatch):
        info = {"found": True, "instructions": ["Hold\u202e it\u200b straight.", 7, "Breathe."]}
        monkeypatch.setattr(exercise_library, "get_info", lambda name: info)
        steps = paired.get(f"{BASE}/howto", params={"name": "Plank"}, headers=_headers()).json()["steps"]
        assert steps == ["Hold it straight.", "Breathe."]

    def test_long_name_is_gated_before_it_is_checked(self, client, paired):
        long_name = "x" * 300
        r = paired.get(f"{BASE}/howto", params={"name": long_name}, headers=_headers(OTHER_DEVICE))
        assert r.status_code == 409  # not FastAPI's 422, which would echo the input
        r = paired.get(f"{BASE}/howto", params={"name": long_name}, headers=_headers())
        assert r.status_code == 400 and r.json() == {"ok": False, "error": "bad_name"}

    def test_no_library(self, paired, monkeypatch):
        monkeypatch.setattr(exercise_library, "get_info", lambda name: {"found": False, "library_available": False})
        before = _count("howto", "not_found")
        body = paired.get(f"{BASE}/howto", params={"name": "Plank"}, headers=_headers()).json()
        assert body == {"ok": True, "found": False, "steps": []}
        assert _count("howto", "not_found") == before + 1

    @pytest.mark.parametrize("name", ["", "<script>", "x" * 61], ids=["empty", "markup", "too-long"])
    def test_bad_name(self, paired, name):
        r = paired.get(f"{BASE}/howto", params={"name": name}, headers=_headers())
        assert r.status_code == 400 and r.json()["error"] == "bad_name"


# ===========================================================================
# Logs
# ===========================================================================


def test_names_never_reach_the_logs(paired, caplog):
    loc = workout_setup.add_location(SECRET_PLACE, template="commercial_gym")["location"]
    wid = state_store.create_workout("custom", False)
    sid = state_store.add_planned_set(wid, SECRET_EXERCISE, [], 1, 8, None)
    with caplog.at_level(logging.DEBUG):
        paired.get(BASE, headers=_headers())
        paired.post(f"{BASE}/sets/{sid}/log", headers=_headers(), json={"workout_id": wid, "reps": 7, "weight_lbs": 61})
        paired.post(f"{BASE}/{wid}/end", headers=_headers())
        state_store.delete_workout(wid)
        paired.post(f"{BASE}/start", headers=_headers(), json={"location_id": loc["id"]})
        paired.get(f"{BASE}/howto", params={"name": SECRET_EXERCISE}, headers=_headers())
    text = caplog.text
    assert SECRET_EXERCISE not in text and SECRET_PLACE not in text
    # The routes did log (ids only), so the check above means something.
    assert any("[LIGHT] Workout" in r.getMessage() for r in caplog.records)


# ===========================================================================
# Contract with jess-light's WorkoutContractTest
# ===========================================================================

CONTRACT_TODAY = {
    "ok": True,
    "today": {
        "id": 7,
        "type": "upper",
        "location": "Gym",
        "location_id": 3,
        "deload": False,
        "ended": False,
        "completed_sets": 1,
        "total_sets": 2,
        "exercises": [
            {
                "name": "Bench Press",
                "measure": "reps",
                "bodyweight": False,
                "gear": True,
                "rest_seconds": 120,
                "note": "+5 lb from last time",
                "sets": [
                    {
                        "id": 41,
                        "n": 1,
                        "target_reps": 8,
                        "target_weight_lbs": 135.0,
                        "target_seconds": None,
                        "done": True,
                        "reps": 8,
                        "weight_lbs": 135.0,
                        "seconds": None,
                    }
                ],
            },
            {
                "name": "Plank",
                "measure": "seconds",
                "bodyweight": True,
                "gear": False,
                "rest_seconds": 45,
                "note": None,
                "sets": [
                    {
                        "id": 42,
                        "n": 1,
                        "target_reps": None,
                        "target_weight_lbs": None,
                        "target_seconds": 30,
                        "done": False,
                        "reps": None,
                        "weight_lbs": None,
                        "seconds": None,
                    }
                ],
            },
        ],
    },
    "next": None,
    "locations": [{"id": 3, "name": "Gym", "last_used": True}],
    "default_location_id": 3,
}

CONTRACT_EMPTY = {
    "ok": True,
    "today": None,
    "next": {"label": "Upper", "day": 1, "of": 4, "deload": False},
    "locations": [{"id": 3, "name": "Gym", "last_used": False}],
    "default_location_id": 3,
}


def _shape(value):
    """Keys all the way down (lists: the first element's shape)."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(value[0])] if value else []
    return None


def test_contract_today_shape(paired):
    loc = workout_setup.add_location("Gym", template="commercial_gym")["location"]
    wid = state_store.create_workout("upper", True)
    state_store.set_workout_context(wid, loc["id"], None, None, is_deload=False)
    state_store.touch_workout_location(loc["id"])
    s1 = state_store.add_planned_set(wid, "Bench Press", [], 1, 8, 135.0, "+5 lb from last time", None, 120)
    state_store.add_planned_set(wid, "Plank", [], 1, None, None, None, 30, 45)
    state_store.log_completed_set(wid, "Bench Press", 135.0, 8, set_id=s1)
    body = paired.get(BASE, headers=_headers()).json()
    assert _shape(body) == _shape(CONTRACT_TODAY)
    bench, plank = body["today"]["exercises"]
    assert bench["sets"][0]["done"] is True and bench["note"] == "+5 lb from last time"
    assert (plank["measure"], plank["bodyweight"], plank["sets"][0]["target_seconds"]) == ("seconds", True, 30)


def test_contract_empty_shape(paired):
    workout_setup.set_program("muscle", 4, 60)
    workout_setup.add_location("Gym", template="commercial_gym")
    body = paired.get(BASE, headers=_headers()).json()
    assert _shape(body) == _shape(CONTRACT_EMPTY)
    assert body["next"] == CONTRACT_EMPTY["next"]


def test_contract_log_end_and_errors(paired):
    wid, ids = _plan()
    log = paired.post(
        f"{BASE}/sets/{ids['Push-Up'][0]}/log", headers=_headers(), json={"workout_id": wid, "reps": 12}
    ).json()
    assert set(log) == {"ok", "set", "completed_sets", "total_sets"}
    assert set(log["set"]) == set(CONTRACT_TODAY["today"]["exercises"][0]["sets"][0])
    end = paired.post(f"{BASE}/{wid}/end", headers=_headers()).json()
    assert set(end) == {"ok", "id", "already_ended"}
    bad = paired.post(f"{BASE}/sets/{ids['Plank'][0]}/log", headers=_headers(), json={"workout_id": wid}).json()
    assert bad == {"ok": False, "error": "seconds_required"}
