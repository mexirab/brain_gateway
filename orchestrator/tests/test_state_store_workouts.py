"""
Tests for state_store workout and meal functions.

Uses the tmp_db fixture from conftest to get a fresh isolated SQLite DB per test.
"""

import sqlite3

import pytest

from orchestrator import state_store
from orchestrator.exercises_seed import (
    EQUIPMENT_LABELS,
    EQUIPMENT_TOKENS,
    EXERCISES,
    FALLBACK_VARIANTS,
    custom_gear_token,
    exercise_requires,
    location_gear,
)
from orchestrator.tests.fixtures_pantry import workout_session

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SQUAT_EX = {
    "name": "Barbell Squat",
    "primary_muscle": "quads",
    "secondary_muscles": ["glutes", "hamstrings"],
    "equipment": "barbell",
    "is_compound": True,
    "movement_pattern": "squat",
}

_BENCH_EX = {
    "name": "Bench Press",
    "primary_muscle": "chest",
    "secondary_muscles": ["triceps", "front_delts"],
    "equipment": "barbell",
    "is_compound": True,
    "movement_pattern": "push_horizontal",
}


# ---------------------------------------------------------------------------
# seed_exercises — idempotency
# ---------------------------------------------------------------------------


def test_seed_exercises_idempotent(tmp_db):
    """Calling seed_exercises twice with the same data inserts each exercise once."""
    novel = [
        {**_SQUAT_EX, "name": "ZZZ_Idempotent_Squat"},
        {**_BENCH_EX, "name": "ZZZ_Idempotent_Bench"},
    ]
    first = state_store.seed_exercises(novel)
    second = state_store.seed_exercises(novel)
    assert first == 2
    assert second == 0  # nothing new — both already exist

    # Verify exact count in DB for these names
    all_ex = state_store.get_exercises()
    names = [e["name"] for e in all_ex]
    assert names.count("ZZZ_Idempotent_Squat") == 1
    assert names.count("ZZZ_Idempotent_Bench") == 1


# ---------------------------------------------------------------------------
# get_exercises — filtering
# ---------------------------------------------------------------------------


def test_get_exercises_by_pattern(tmp_db):
    """get_exercises(movement_pattern=...) filters correctly."""
    # Use a novel pattern name that won't exist in the production seed
    novel = {**_SQUAT_EX, "name": "ZZZ_PatternFilter_Squat", "movement_pattern": "zzz_novel_pattern"}
    state_store.seed_exercises([novel])
    results = state_store.get_exercises(movement_pattern="zzz_novel_pattern")
    assert len(results) == 1
    assert results[0]["name"] == "ZZZ_PatternFilter_Squat"
    assert isinstance(results[0]["secondary_muscles"], list)
    assert "glutes" in results[0]["secondary_muscles"]


# ---------------------------------------------------------------------------
# create_workout / get_workout / get_todays_workout
# ---------------------------------------------------------------------------


def test_create_and_get_workout(tmp_db):
    wid = state_store.create_workout(
        workout_type="full_body",
        generated_by_jess=True,
        reasoning="Test reasoning",
    )
    assert isinstance(wid, int) and wid > 0

    w = state_store.get_workout(wid)
    assert w is not None
    assert w["workout_type"] == "full_body"
    assert w["generated_by_jess"] is True
    assert w["reasoning"] == "Test reasoning"
    assert w["sets"] == []


def test_get_todays_workout(tmp_db):
    assert state_store.get_todays_workout() is None
    wid = state_store.create_workout("full_body", True)
    today = state_store.get_todays_workout()
    assert today is not None
    assert today["id"] == wid


# ---------------------------------------------------------------------------
# add_planned_set / log_completed_set
# ---------------------------------------------------------------------------


def test_add_planned_set(tmp_db):
    wid = state_store.create_workout("full_body", True)
    sid = state_store.add_planned_set(
        workout_id=wid,
        exercise_name="Barbell Squat",
        muscle_groups=["quads", "glutes"],
        set_number=1,
        target_reps=8,
        target_weight_lbs=135.0,
    )
    assert isinstance(sid, int) and sid > 0

    w = state_store.get_workout(wid)
    assert len(w["sets"]) == 1
    s = w["sets"][0]
    assert s["exercise_name"] == "Barbell Squat"
    assert s["target_reps"] == 8
    assert s["completed"] is False


def test_log_completed_set_updates_planned(tmp_db):
    state_store.seed_exercises([_SQUAT_EX])
    wid = state_store.create_workout("full_body", True)
    sid = state_store.add_planned_set(wid, "Barbell Squat", ["quads"], 1, 8, 135.0)

    row = state_store.log_completed_set(
        workout_id=wid,
        exercise_name="Barbell Squat",
        weight_lbs=135.0,
        reps=8,
        rpe=7.0,
        set_id=sid,
    )
    assert row["completed"] is True
    assert row["weight_lbs"] == 135.0
    assert row["reps"] == 8


def test_log_completed_set_insert_new(tmp_db):
    """Log a set without an existing planned set — should insert new row."""
    state_store.seed_exercises([_SQUAT_EX])
    wid = state_store.create_workout("full_body", True)
    row = state_store.log_completed_set(
        workout_id=wid,
        exercise_name="Barbell Squat",
        weight_lbs=100.0,
        reps=5,
    )
    assert row["completed"] is True
    assert row["exercise_name"] == "Barbell Squat"


# ---------------------------------------------------------------------------
# count_workouts_in_window / days_since_last_workout
# ---------------------------------------------------------------------------


def test_count_workouts_in_window(tmp_db):
    assert state_store.count_workouts_in_window(7) == 0
    state_store.create_workout("full_body", True)
    state_store.create_workout("push_day", True)
    assert state_store.count_workouts_in_window(7) == 2


def test_days_since_last_workout_today(tmp_db):
    assert state_store.days_since_last_workout() is None
    state_store.create_workout("full_body", True)
    assert state_store.days_since_last_workout() == 0


# ---------------------------------------------------------------------------
# get_recent_muscle_groups
# ---------------------------------------------------------------------------


def test_get_recent_muscle_groups_counts(tmp_db):
    assert state_store.get_recent_muscle_groups(days=3) == {}
    state_store.seed_exercises([_SQUAT_EX])
    wid = state_store.create_workout("full_body", True)
    state_store.log_completed_set(wid, "Barbell Squat", 135.0, 8)
    state_store.log_completed_set(wid, "Barbell Squat", 135.0, 8)

    muscles = state_store.get_recent_muscle_groups(days=1)
    assert muscles.get("quads", 0) == 2


# ---------------------------------------------------------------------------
# get_exercise_prs
# ---------------------------------------------------------------------------


def test_get_exercise_prs_returns_best(tmp_db):
    assert state_store.get_exercise_prs("Barbell Squat") is None
    state_store.seed_exercises([_SQUAT_EX])
    wid = state_store.create_workout("full_body", True)
    state_store.log_completed_set(wid, "Barbell Squat", 100.0, 8)
    state_store.log_completed_set(wid, "Barbell Squat", 150.0, 5)  # heavier — should be PR

    pr = state_store.get_exercise_prs("Barbell Squat")
    assert pr is not None
    assert float(pr["weight_lbs"]) == 150.0


# ---------------------------------------------------------------------------
# update_meal — photo_path NOT in allowlist (security regression)
# ---------------------------------------------------------------------------


def test_update_meal_rejects_photo_path(tmp_db):
    """photo_path must NOT be in the update_meal allowlist."""
    meal = state_store.add_meal(
        description="Salad",
        meal_type="lunch",
        calories=300,
        photo_path=None,
    )
    meal_id = meal["id"]

    # Attempt to overwrite photo_path via update — must return False (not allowed)
    ok = state_store.update_meal(meal_id, {"photo_path": "/etc/passwd"})
    assert ok is False

    # Row must be unchanged
    fetched = state_store.get_meal(meal_id)
    assert fetched["photo_path"] is None


def test_update_meal_allowed_fields(tmp_db):
    """description/meal_type/calories are allowed via update_meal."""
    meal = state_store.add_meal(description="Oats", meal_type="breakfast", calories=350)
    ok = state_store.update_meal(meal["id"], {"calories": 400, "description": "Oats + banana"})
    assert ok is True
    updated = state_store.get_meal(meal["id"])
    assert updated["calories"] == 400
    assert updated["description"] == "Oats + banana"


# ---------------------------------------------------------------------------
# get_meals_today
# ---------------------------------------------------------------------------


def test_get_meals_today_returns_todays_meals(tmp_db):
    assert state_store.get_meals_today() == []
    state_store.add_meal("Breakfast", "breakfast", 400)
    state_store.add_meal("Lunch", "lunch", 600)
    meals = state_store.get_meals_today()
    assert len(meals) == 2
    descs = {m["description"] for m in meals}
    assert "Breakfast" in descs
    assert "Lunch" in descs


# ---------------------------------------------------------------------------
# Program builder: catalog requires, upsert, migration, locations, programs
# ---------------------------------------------------------------------------


def test_seed_catalog_is_unchanged_on_reseed(tmp_db):
    """init_db already seeded the real catalog; seeding it again changes nothing."""
    assert state_store.seed_exercises(EXERCISES) == 0


def test_seed_upsert_updates_requires(tmp_db):
    ex = {**_BENCH_EX, "name": "ZZZ_Upsert_Bench", "requires": ["barbell"]}
    assert state_store.seed_exercises([ex]) == 1
    assert state_store.get_exercise("ZZZ_Upsert_Bench")["requires"] == ["barbell"]

    fixed = {**ex, "requires": ["barbell", "bench"]}
    assert state_store.seed_exercises([fixed]) == 1
    assert state_store.get_exercise("ZZZ_Upsert_Bench")["requires"] == ["barbell", "bench"]
    assert state_store.seed_exercises([fixed]) == 0


def test_seed_derives_requires_from_equipment(tmp_db):
    state_store.seed_exercises(
        [
            {**_BENCH_EX, "name": "ZZZ_Db", "equipment": "dumbbell"},
            {**_BENCH_EX, "name": "ZZZ_Bw", "equipment": "bodyweight"},
            {**_BENCH_EX, "name": "ZZZ_Machine", "equipment": "machine"},
        ]
    )
    assert state_store.get_exercise("ZZZ_Db")["requires"] == ["dumbbells"]
    assert state_store.get_exercise("ZZZ_Bw")["requires"] == []
    assert state_store.get_exercise("ZZZ_Machine")["requires"] == ["machines"]


def test_catalog_requires_only_use_known_tokens():
    names = {ex["name"] for ex in EXERCISES}
    assert len(names) == len(EXERCISES), "duplicate exercise names in seed"
    for ex in EXERCISES:
        assert set(exercise_requires(ex)) <= set(EQUIPMENT_TOKENS), ex["name"]
    assert names >= FALLBACK_VARIANTS


def test_get_exercises_available_equipment_filter(tmp_db):
    everything = state_store.get_exercises()
    home = state_store.get_exercises(available_equipment={"dumbbells", "kettlebell"})
    bare = state_store.get_exercises(available_equipment=set())
    assert len(bare) < len(home) < len(everything)
    assert all(set(e["requires"]) <= {"dumbbells", "kettlebell"} for e in home)
    assert all(e["requires"] == [] for e in bare)
    assert [e["name"] for e in everything] == sorted(e["name"] for e in everything)


def _old_schema_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE exercises (
            name TEXT PRIMARY KEY,
            primary_muscle TEXT NOT NULL,
            secondary_muscles TEXT NOT NULL DEFAULT '[]',
            equipment TEXT NOT NULL DEFAULT 'barbell',
            is_compound INTEGER NOT NULL DEFAULT 1,
            movement_pattern TEXT NOT NULL DEFAULT 'other'
        );
        CREATE TABLE workouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            workout_type TEXT NOT NULL DEFAULT 'full_body',
            generated_by_jess INTEGER NOT NULL DEFAULT 0,
            reasoning TEXT,
            notes TEXT
        );
        CREATE TABLE workout_sets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workout_id INTEGER NOT NULL REFERENCES workouts(id) ON DELETE CASCADE,
            exercise_name TEXT NOT NULL,
            muscle_groups TEXT NOT NULL DEFAULT '[]',
            set_number INTEGER NOT NULL,
            target_reps INTEGER,
            target_weight_lbs REAL,
            weight_lbs REAL,
            reps INTEGER,
            rpe REAL,
            completed INTEGER NOT NULL DEFAULT 0,
            completed_at TEXT,
            notes TEXT
        );
        INSERT INTO exercises (name, primary_muscle, equipment, movement_pattern)
            VALUES ('Back Squat', 'quads', 'barbell', 'squat');
        INSERT INTO exercises (name, primary_muscle, equipment, movement_pattern)
            VALUES ('ZZZ_Legacy_Only', 'core', 'bodyweight', 'core');
        INSERT INTO workouts (started_at, workout_type, generated_by_jess, reasoning)
            VALUES ('2026-01-05T10:00:00', 'push_day', 1, 'legacy row');
        INSERT INTO workout_sets (workout_id, exercise_name, set_number, weight_lbs, reps, completed)
            VALUES (1, 'Back Squat', 1, 135, 5, 1);
        """
    )
    conn.commit()
    conn.close()


def test_init_db_migrates_pre_program_schema(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    _old_schema_db(path)
    monkeypatch.setattr(state_store, "DB_PATH", path)

    state_store.init_db()

    conn = sqlite3.connect(path)
    ex_cols = {r[1] for r in conn.execute("PRAGMA table_info(exercises)")}
    w_cols = {r[1] for r in conn.execute("PRAGMA table_info(workouts)")}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert {"requires", "measure", "is_custom"} <= ex_cols
    assert {"location_id", "program_id", "program_day", "is_deload"} <= w_cols
    assert {"workout_locations", "workout_programs"} <= tables
    conn = sqlite3.connect(path)
    set_cols = {r[1] for r in conn.execute("PRAGMA table_info(workout_sets)")}
    conn.close()
    assert {"target_seconds", "seconds", "rest_seconds"} <= set_cols

    # Existing rows survive; the catalog row gets its requires from the upsert,
    # a row the seed doesn't know keeps the column default.
    w = state_store.get_workout(1)
    assert w["reasoning"] == "legacy row"
    assert w["location_id"] is None and w["program_id"] is None and w["program_day"] is None
    assert w["is_deload"] == 0
    assert len(w["sets"]) == 1
    assert state_store.get_exercise("Back Squat")["requires"] == ["barbell", "squat_rack"]
    assert state_store.get_exercise("ZZZ_Legacy_Only")["requires"] == []
    # Timed catalog rows come from the seed; unknown rows keep the defaults.
    assert state_store.get_exercise("Plank")["measure"] == "seconds"
    legacy = state_store.get_exercise("ZZZ_Legacy_Only")
    assert (legacy["measure"], legacy["is_custom"]) == ("reps", False)
    assert w["sets"][0]["seconds"] is None and w["sets"][0]["rest_seconds"] is None

    # Idempotent: a second init on the migrated DB is a no-op.
    state_store.init_db()
    assert state_store.get_workout(1)["reasoning"] == "legacy row"


def test_location_crud_and_ordering(tmp_db):
    a = state_store.create_workout_location("Home", ["dumbbells"], {"dumbbell_max_lbs": 50})
    b = state_store.create_workout_location("Big Gym", ["barbell"], {})
    c = state_store.create_workout_location("Hotel", [], {})
    assert a["equipment"] == ["dumbbells"] and a["limits"] == {"dumbbell_max_lbs": 50}

    with pytest.raises(sqlite3.IntegrityError):
        state_store.create_workout_location("home", [], {})

    # Never-used sorted by name; then most recently used first.
    assert [loc["name"] for loc in state_store.list_workout_locations()] == ["Big Gym", "Home", "Hotel"]
    state_store.touch_workout_location(c["id"])
    assert [loc["name"] for loc in state_store.list_workout_locations()] == ["Hotel", "Big Gym", "Home"]

    upd = state_store.update_workout_location(b["id"], equipment=["barbell", "bench"])
    assert upd["name"] == "Big Gym" and upd["equipment"] == ["barbell", "bench"]
    assert state_store.update_workout_location(9999, name="X") is None

    assert state_store.delete_workout_location(a["id"]) is True
    assert state_store.delete_workout_location(a["id"]) is False
    assert state_store.get_workout_location(a["id"]) is None


def test_location_bad_json_columns_deserialize_safely(tmp_db):
    loc = state_store.create_workout_location("Home", [], {})
    with state_store.get_db() as conn:
        conn.execute(
            "UPDATE workout_locations SET equipment='nope', limits='{', custom_equipment='[' WHERE id=?",
            (loc["id"],),
        )
    got = state_store.get_workout_location(loc["id"])
    assert got["equipment"] == [] and got["limits"] == {} and got["custom_equipment"] == []


def test_location_wrong_json_types_deserialize_safely(tmp_db):
    """Valid JSON of the wrong shape (a string would make location_gear iterate characters)."""
    loc = state_store.create_workout_location("Home", [], {})
    with state_store.get_db() as conn:
        conn.execute(
            """UPDATE workout_locations SET equipment='"step"', custom_equipment='{"a": 1}', limits='[1]'
               WHERE id=?""",
            (loc["id"],),
        )
    got = state_store.get_workout_location(loc["id"])
    assert (got["equipment"], got["custom_equipment"], got["limits"]) == ([], [], {})


def test_location_custom_equipment_round_trip(tmp_db):
    loc = state_store.create_workout_location("Home", ["step"], {}, ["Foam roller"])
    assert loc["custom_equipment"] == ["Foam roller"]
    assert state_store.create_workout_location("Gym", [], {})["custom_equipment"] == []

    upd = state_store.update_workout_location(loc["id"], custom_equipment=["TRX"])
    assert (upd["equipment"], upd["custom_equipment"]) == (["step"], ["TRX"])
    # Not passing it leaves it alone.
    assert state_store.update_workout_location(loc["id"], name="House")["custom_equipment"] == ["TRX"]


def test_equipment_labels_cover_the_vocabulary():
    assert list(EQUIPMENT_LABELS) == list(EQUIPMENT_TOKENS)
    assert all(label.strip() for label in EQUIPMENT_LABELS.values())


def test_location_gear_adds_own_equipment_tokens():
    loc = {"equipment": ["step", "kettlebell"], "custom_equipment": ["Foam  ROLLER", 7]}
    assert location_gear(loc) == {"step", "kettlebell", custom_gear_token("foam roller")}
    assert custom_gear_token("Foam  ROLLER") == "gear:foam roller"
    # Rows from before own equipment, or with junk, still work.
    assert location_gear({"equipment": ["bench"]}) == {"bench"}
    assert location_gear({"equipment": None, "custom_equipment": None}) == set()


def test_step_exercises_need_the_step(tmp_db):
    step_moves = {e["name"] for e in EXERCISES if "step" in exercise_requires(e)}
    assert {"Step-Up", "Dumbbell Step-Up", "Kettlebell Goblet Step-Up", "Decline Push-Up"} <= step_moves
    without = {e["name"] for e in state_store.get_exercises(available_equipment={"dumbbells", "kettlebell"})}
    assert not (step_moves & without)
    with_step = {e["name"] for e in state_store.get_exercises(available_equipment={"dumbbells", "kettlebell", "step"})}
    assert step_moves <= with_step


def test_active_program_lifecycle(tmp_db):
    assert state_store.get_active_program() is None
    p1 = state_store.set_active_program("general", 3, 45)
    p2 = state_store.set_active_program("strength", 4, 60)
    assert state_store.get_active_program()["id"] == p2["id"]
    with state_store.get_db() as conn:
        row = conn.execute("SELECT active FROM workout_programs WHERE id=?", (p1["id"],)).fetchone()
    assert row["active"] == 0  # kept for history

    upd = state_store.update_active_program(p2["id"], "muscle", 90)
    assert (upd["id"], upd["goal"], upd["session_minutes"], upd["days_per_week"]) == (p2["id"], "muscle", 90, 4)

    assert state_store.clear_active_program() is True
    assert state_store.get_active_program() is None
    assert state_store.clear_active_program() is False


def test_last_trained_program_day_requires_completed_set(tmp_db):
    p = state_store.set_active_program("general", 3, 45)
    assert state_store.last_trained_program_day(p["id"]) is None

    w0 = state_store.create_workout("full_body", True)
    state_store.set_workout_context(w0, None, p["id"], 0)
    state_store.add_planned_set(w0, "Push-Up", ["chest"], 1, 10, None)
    assert state_store.last_trained_program_day(p["id"]) is None  # planned only

    state_store.log_completed_set(w0, "Push-Up", 0.0, 10)
    assert state_store.last_trained_program_day(p["id"]) == 0

    w1 = state_store.create_workout("full_body", True)
    state_store.set_workout_context(w1, 7, p["id"], 1)
    assert state_store.last_trained_program_day(p["id"]) == 0  # newer but untouched
    w = state_store.get_workout(w1)
    assert (w["location_id"], w["program_id"], w["program_day"]) == (7, p["id"], 1)


# ---------------------------------------------------------------------------
# Progression phase: exercise session history + deload migration
# ---------------------------------------------------------------------------


def test_get_exercise_sessions_corrupt_location_limits(tmp_db):
    bad = state_store.create_workout_location("Bad", [], {"dumbbell_max_lbs": 50})
    listy = state_store.create_workout_location("Listy", [], {})
    good = state_store.create_workout_location("Good", [], {"dumbbell_max_lbs": 40})
    with state_store.get_db() as conn:
        conn.execute("UPDATE workout_locations SET limits = '{oops' WHERE id = ?", (bad["id"],))
        conn.execute("UPDATE workout_locations SET limits = '[1, 2]' WHERE id = ?", (listy["id"],))
    w_bad = workout_session("Bench Press", 100.0, [8], days_ago=3, location_id=bad["id"])
    w_list = workout_session("Bench Press", 100.0, [8], days_ago=2, location_id=listy["id"])
    w_good = workout_session("Bench Press", 100.0, [8], days_ago=1, location_id=good["id"])
    w_none = workout_session("Bench Press", 100.0, [8], days_ago=4, location_id=9999)  # location row gone

    sessions = state_store.get_exercise_sessions("Bench Press", limit=10)
    assert [s["workout_id"] for s in sessions] == [w_good, w_list, w_bad, w_none]
    assert [s["location_limits"] for s in sessions] == [{"dumbbell_max_lbs": 40}, {}, {}, {}]


def test_get_exercise_sessions_limit_exclusions_and_rows(tmp_db):
    oldest = workout_session("Bench Press", 100.0, [8, 8], days_ago=6)
    middle = workout_session("Bench Press", 100.0, [8, None], days_ago=4)
    newest = workout_session("Bench Press", 100.0, [8, 8], days_ago=2)
    workout_session("Bench Press", 100.0, [8, 8], days_ago=1, deload=True)  # deload: excluded
    workout_session("Bench Press", 100.0, [None, None], days_ago=0)  # planned only: excluded
    workout_session("Back Squat", 100.0, [5], days_ago=1)  # other exercise

    assert [s["workout_id"] for s in state_store.get_exercise_sessions("Bench Press", limit=2)] == [newest, middle]
    assert [s["workout_id"] for s in state_store.get_exercise_sessions("Bench Press", exclude_workout_id=newest)] == [
        middle,
        oldest,
    ]
    rows = next(s for s in state_store.get_exercise_sessions("Bench Press") if s["workout_id"] == middle)["sets"]
    assert [(r["reps"], r["target_reps"], r["completed"]) for r in rows] == [(8, 8, True), (None, 8, False)]


def test_last_exercise_completed_at_counts_deload_ignores_planned(tmp_db):
    assert state_store.last_exercise_completed_at("Bench Press") is None
    workout_session("Bench Press", 100.0, [8], days_ago=5)
    deload = workout_session("Bench Press", 100.0, [8], days_ago=2, deload=True)
    workout_session("Bench Press", 100.0, [None], days_ago=0)
    got = state_store.last_exercise_completed_at("Bench Press")
    assert got == state_store.get_workout(deload)["started_at"]
    assert state_store.last_exercise_completed_at("Bench Press", exclude_workout_id=deload) < got


def test_init_db_adds_deload_columns_to_program_builder_schema(tmp_path, monkeypatch):
    """A DB from the program-builder phase (programs + locations, no deload columns)."""
    path = str(tmp_path / "phase1.db")
    _old_schema_db(path)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        ALTER TABLE exercises ADD COLUMN requires TEXT NOT NULL DEFAULT '[]';
        ALTER TABLE workouts ADD COLUMN location_id INTEGER;
        ALTER TABLE workouts ADD COLUMN program_id INTEGER;
        ALTER TABLE workouts ADD COLUMN program_day INTEGER;
        CREATE TABLE workout_locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            equipment TEXT NOT NULL DEFAULT '[]',
            limits TEXT NOT NULL DEFAULT '{}',
            last_used_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE workout_programs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goal TEXT NOT NULL DEFAULT 'general',
            days_per_week INTEGER NOT NULL,
            session_minutes INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        INSERT INTO workout_programs (goal, days_per_week, session_minutes, active, created_at)
            VALUES ('strength', 4, 60, 1, '2026-09-01T10:00:00');
        UPDATE workouts SET program_id = 1, program_day = 0 WHERE id = 1;
        INSERT INTO workout_locations (name, equipment, limits, created_at, updated_at)
            VALUES ('Home', '["dumbbells"]', '{}', '2026-09-01T10:00:00', '2026-09-01T10:00:00');
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(state_store, "DB_PATH", path)

    state_store.init_db()

    program = state_store.get_active_program()
    assert (program["goal"], program["days_per_week"], program["deload_every_weeks"]) == ("strength", 4, 6)
    w = state_store.get_workout(1)
    assert (w["program_id"], w["program_day"], w["is_deload"]) == (1, 0, 0)
    # The trained legacy session counts toward the deload cycle and is history for progression.
    assert state_store.count_trained_program_sessions(1) == 1
    assert [s["workout_id"] for s in state_store.get_exercise_sessions("Back Squat")] == [1]

    # A location from before own equipment gets the empty list, gear intact.
    [home] = state_store.list_workout_locations()
    assert (home["equipment"], home["custom_equipment"]) == (["dumbbells"], [])

    state_store.init_db()  # idempotent
    assert state_store.get_active_program()["deload_every_weeks"] == 6


# ---------------------------------------------------------------------------
# Timed sets + the user's own exercises
# ---------------------------------------------------------------------------


def test_seed_marks_timed_and_cardio_rows(tmp_db):
    assert state_store.get_exercise("Plank")["measure"] == "seconds"
    assert state_store.get_exercise("Push-Up")["measure"] == "reps"
    cardio = state_store.get_exercises(movement_pattern="conditioning")
    assert {"Jumping Jacks", "High Knees"} <= {e["name"] for e in cardio}
    # Cardio moves are bodyweight; the step is the only gear one may need (the cardio
    # block only runs at a chosen location, so the gear filter always applies).
    assert all(
        e["measure"] == "seconds" and set(e["requires"]) <= {"step"} and e["primary_muscle"] == "cardio" for e in cardio
    )


def test_seed_names_are_unique_ignoring_case():
    names = [e["name"].lower() for e in EXERCISES]
    assert len(names) == len(set(names))


def test_get_exercise_falls_back_to_any_case(tmp_db):
    assert state_store.get_exercise("plank")["name"] == "Plank"
    assert state_store.get_exercise("PUSH-UP")["name"] == "Push-Up"
    assert state_store.get_exercise("nope") is None


def test_custom_exercise_create_and_case_insensitive_uniqueness(tmp_db):
    ex = state_store.create_custom_exercise("Pec Deck", "chest", "machine", ["machines"], True, "reps")
    assert (ex["is_custom"], ex["movement_pattern"], ex["requires"]) == (True, "custom", ["machines"])
    assert state_store.create_custom_exercise("pec deck", "chest", "machine", ["machines"], True, "reps") is None
    assert state_store.create_custom_exercise("PLANK", "core", "bodyweight", [], False, "seconds") is None
    assert state_store.count_custom_exercises() == 1


def test_delete_custom_exercise_keeps_catalog_and_history(tmp_db):
    state_store.create_custom_exercise("Pec Deck", "chest", "machine", ["machines"], True, "reps")
    wid = state_store.create_workout("custom", False)
    state_store.log_completed_set(wid, "Pec Deck", 100.0, 8)

    assert state_store.delete_custom_exercise("Plank") is None
    assert state_store.get_exercise("Plank") is not None
    assert state_store.delete_custom_exercise("PEC DECK") == "Pec Deck"
    assert state_store.get_exercise("Pec Deck") is None
    assert [s["exercise_name"] for s in state_store.get_workout(wid)["sets"]] == ["Pec Deck"]


def test_seed_takes_over_a_custom_row_with_the_same_name(tmp_db):
    state_store.create_custom_exercise("Sissy Squat", "quads", "bodyweight", [], True, "reps")
    seeded = {
        "name": "Sissy Squat",
        "primary_muscle": "quads",
        "equipment": "bodyweight",
        "movement_pattern": "squat",
        "measure": "reps",
    }
    assert state_store.seed_exercises([seeded]) == 1
    ex = state_store.get_exercise("Sissy Squat")
    assert (ex["is_custom"], ex["movement_pattern"]) == (False, "squat")
    assert state_store.seed_exercises([seeded]) == 0


def test_timed_set_planned_and_logged_in_seconds(tmp_db):
    wid = state_store.create_workout("full_body", True)
    sid = state_store.add_planned_set(wid, "Plank", ["core"], 1, None, None, target_seconds=30, rest_seconds=45)
    row = state_store.log_completed_set(wid, "Plank", None, None, set_id=sid, seconds=42)
    assert (row["target_seconds"], row["seconds"], row["rest_seconds"]) == (30, 42, 45)
    assert (row["weight_lbs"], row["reps"], row["completed"]) == (None, None, True)
    session = state_store.get_exercise_sessions("Plank")[0]
    assert (session["sets"][0]["seconds"], session["sets"][0]["target_seconds"]) == (42, 30)


def test_adhoc_timed_set_insert(tmp_db):
    wid = state_store.create_workout("custom", False)
    row = state_store.log_completed_set(wid, "Wall Sit", None, None, seconds=60)
    assert (row["seconds"], row["reps"], row["muscle_groups"]) == (60, None, ["quads", "glutes"])


def test_custom_exercise_cap_is_checked_inside_the_insert(tmp_db):
    state_store.create_custom_exercise("Pec Deck", "chest", "machine", ["machines"], True, "reps", max_custom=1)
    with pytest.raises(state_store.CustomExerciseLimitReached):
        state_store.create_custom_exercise("Hack Squat", "quads", "machine", ["machines"], True, "reps", max_custom=1)
    assert state_store.count_custom_exercises() == 1


def test_concurrent_saves_of_one_name_in_different_case_store_one_row(tmp_db):
    import threading

    names = ["case var", "CASE VAR", "Case Var", "case VAR", "cAsE vAr", "Case var", "CASE var", "case Var"]
    barrier = threading.Barrier(len(names))
    results = []

    def save(name):
        barrier.wait()
        results.append(state_store.create_custom_exercise(name, "core", "bodyweight", [], False, "reps"))

    threads = [threading.Thread(target=save, args=(n,)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is not None for r in results) == 1
    assert state_store.count_custom_exercises() == 1


def test_log_completed_set_refuses_a_set_id_from_another_workout(tmp_db):
    a = state_store.create_workout("full_body", True)
    b = state_store.create_workout("full_body", True)
    sid = state_store.add_planned_set(a, "Bench Press", ["chest"], 1, 5, 135.0)
    assert state_store.log_completed_set(b, "Bench Press", 100.0, 5, set_id=sid) == {}
    assert state_store.log_completed_set(a, "Squat", 100.0, 5, set_id=sid) == {}
    assert state_store.get_workout(a)["sets"][0]["completed"] is False
