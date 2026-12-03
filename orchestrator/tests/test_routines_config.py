"""
Tests for orchestrator/routines_config.py — Routines panel backend.

Covers:
- validate_routines: structural + semantic rejection cases.
- merge_with_existing: power-user field preservation, renamed-step semantics,
  top-level field preservation, untouched-routine preservation, trigger.type
  default of "scheduled".
- effective_path: overrides win when present; falls back to base.
- save_routines: validates, merges, atomic-writes, ha_action survives a
  panel-shaped round-trip that doesn't mention it.
- list_routines_for_panel: strips power-user step fields; defaults for missing
  routine-level fields.
- reload_routines_and_reschedule: reloads routine_manager state, schedules
  cron jobs, prunes deleted routines.
- routine_cron_fields: missing days = every day, days: [] / invalid days =
  not scheduled; one bad routine never stops the others; startup and the
  Settings save share one code path.
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from orchestrator import background_jobs, routine_manager, shared
from orchestrator.routines_config import (
    ALL_DAYS,
    PRESERVED_STEP_KEYS,
    _is_routine_trigger_job,
    effective_path,
    list_routines_for_panel,
    load_routines,
    merge_with_existing,
    reload_routines_and_reschedule,
    routine_cron_fields,
    save_routines,
    validate_routines,
)

# ---------------------------------------------------------------------------
# Helpers + fixtures
# ---------------------------------------------------------------------------


def _canonical_payload() -> Dict[str, Any]:
    """A minimum-correct routines payload mirroring the panel's PUT shape."""
    return {
        "routines": {
            "morning": {
                "display_name": "Morning Routine",
                "trigger": {"time": "07:00", "days": ["mon", "tue", "wed"]},
                "speaker": "media_player.bedroom",
                "nudge_delay_minutes": 10,
                "steps": [
                    {"id": "meds", "label": "Take meds", "est_minutes": 2, "skippable": False},
                    {"id": "shower", "label": "Shower", "est_minutes": 15, "skippable": True},
                ],
            }
        }
    }


def _existing_with_ha_action() -> Dict[str, Any]:
    """An on-disk YAML shape with power-user fields the panel can't touch."""
    return {
        "routines": {
            "morning": {
                "display_name": "Morning Routine",
                "trigger": {"type": "scheduled", "time": "07:00", "days": ["mon"]},
                "speaker": "media_player.bedroom",
                "nudge_delay_minutes": 10,
                "steps": [
                    {
                        "id": "meds",
                        "label": "Take meds",
                        "est_minutes": 2,
                        "skippable": False,
                        "ha_action": {
                            "entity_id": "light.bedroom",
                            "service": "turn_on",
                            "data": {"brightness": 200},
                        },
                    },
                    {
                        "id": "breakfast",
                        "label": "Eat breakfast",
                        "est_minutes": 20,
                        "skippable": True,
                        "fallback_label": "Grab a bar",
                        "fallback_threshold_minutes": 30,
                    },
                ],
            },
            "evening": {
                "display_name": "Evening Routine",
                "trigger": {"type": "scheduled", "time": "21:00", "days": ["mon"]},
                "speaker": "media_player.bedroom",
                "nudge_delay_minutes": 15,
                "steps": [
                    {"id": "wind_down", "label": "Wind down", "est_minutes": 5, "skippable": True},
                ],
            },
        }
    }


@pytest.fixture
def routines_paths(tmp_path, monkeypatch):
    """Redirect routines_config to a tmp base + overrides path pair."""
    base = tmp_path / "base.yaml"
    overrides = tmp_path / "overrides.yaml"
    monkeypatch.setenv("ROUTINES_YAML_PATH", str(base))
    monkeypatch.setenv("ROUTINES_OVERRIDES_PATH", str(overrides))
    return {"base": base, "overrides": overrides, "tmp": tmp_path}


# ---------------------------------------------------------------------------
# validate_routines
# ---------------------------------------------------------------------------


def _routine(**fields) -> Dict[str, Any]:
    return {"routines": {"morning": fields}}


def _one_step(**fields) -> Dict[str, Any]:
    return _routine(steps=[{"id": "x", "label": "x", **fields}])


def test_validate_routines_accepts_canonical_shape():
    payload = _canonical_payload()
    out = validate_routines(payload)
    assert out is payload  # validate returns the same dict on success
    # skippable is only checked when present: None is allowed.
    validate_routines(_one_step(skippable=None))


_BAD_PAYLOADS = [
    *(pytest.param(p, None, id=f"root-{type(p).__name__}") for p in ("not a dict", ["a", "list"], 42, None)),
    pytest.param({}, "routines must be a non-empty object", id="no-routines"),
    pytest.param({"routines": {}}, "routines must be a non-empty object", id="empty-routines"),
    pytest.param({"routines": {"morning": "not a dict"}}, "must be an object", id="routine-not-dict"),
    *(
        pytest.param(_routine(trigger={"time": t, "days": ["mon"]}), None, id=f"time-{t}")
        for t in ("25:99", "abc", "12", "12:60", "24:00")
    ),
    pytest.param(_routine(trigger={"time": 700, "days": ["mon"]}), "must be HH:MM string", id="time-int"),
    *(
        pytest.param(_routine(trigger={"time": "07:00", "days": ["mon", d]}), None, id=f"day-{d!r}")
        for d in ("funday", "Monday1", "MO", "", 7)
    ),
    pytest.param(_routine(trigger={"time": "07:00", "days": "mon"}), "trigger.days must be a list", id="days-str"),
    pytest.param(
        _routine(steps=[{"id": "meds", "label": "first"}, {"id": "meds", "label": "duplicate"}]),
        "duplicate step id",
        id="duplicate-step-id",
    ),
    pytest.param(_routine(steps=[{"label": "no id"}]), r"step\[0\].id", id="missing-step-id"),
    *(
        pytest.param(_routine(steps=[{"id": bad, "label": "x"}]), None, id=f"step-id-{bad!r}")
        for bad in (42, ["meds"], "", "   ", None)
    ),
    pytest.param(_one_step(est_minutes=-1), "est_minutes", id="est-negative"),
    pytest.param(_one_step(est_minutes=241), "est_minutes", id="est-241"),
    *(pytest.param(_one_step(skippable=v), "skippable", id=f"skippable-{v!r}") for v in ("true", 1, 0, "yes")),
    pytest.param(_routine(display_name=42, steps=[{"id": "x"}]), "display_name", id="display-name-int"),
    *(
        pytest.param(
            _routine(nudge_delay_minutes=n, steps=[{"id": "x", "label": "x"}]), "nudge_delay_minutes", id=f"nudge-{n}"
        )
        for n in (0, -1, 241, 9999)
    ),
    pytest.param(_routine(speaker=["a", "b"], steps=[{"id": "x"}]), "speaker", id="speaker-list"),
]


@pytest.mark.parametrize(("payload", "match"), _BAD_PAYLOADS)
def test_validate_routines_rejects(payload, match):
    with pytest.raises(ValueError, match=match):
        validate_routines(payload)


# ---------------------------------------------------------------------------
# merge_with_existing
# ---------------------------------------------------------------------------


def test_merge_preserves_all_PRESERVED_step_keys():
    """Every key in PRESERVED_STEP_KEYS comes back on a matching id."""
    existing = {
        "routines": {
            "morning": {
                "steps": [
                    {
                        "id": "everything",
                        "label": "Old label",
                        "ha_action": {"x": 1},
                        "fallback_label": "fb label",
                        "fallback_threshold_minutes": 20,
                        "include_calendar_summary": True,
                        "calendar_days_ahead": 2,
                    }
                ]
            }
        }
    }
    incoming = {
        "routines": {
            "morning": {"steps": [{"id": "everything", "label": "New label", "est_minutes": 5, "skippable": True}]}
        }
    }
    merged_step = merge_with_existing(incoming, existing)["routines"]["morning"]["steps"][0]
    for k in PRESERVED_STEP_KEYS:
        assert k in merged_step, f"PRESERVED_STEP_KEY {k} dropped on round-trip"
    # The panel's own edits win; the power-user values come back unchanged.
    assert merged_step["label"] == "New label"
    assert merged_step["est_minutes"] == 5
    assert merged_step["ha_action"] == {"x": 1}


def test_merge_renamed_step_id_loses_power_user_fields():
    """Deliberate behavior: a renamed step.id is treated as a new step. The
    panel can't accidentally re-attach an old ha_action to a different action."""
    existing = _existing_with_ha_action()
    incoming = {
        "routines": {
            "morning": {
                "steps": [
                    # Rename 'meds' -> 'morning_meds'. Different id => different step.
                    {"id": "morning_meds", "label": "Take morning meds", "est_minutes": 2, "skippable": False},
                ],
            }
        }
    }
    merged = merge_with_existing(incoming, existing)
    new_step = merged["routines"]["morning"]["steps"][0]
    assert new_step["id"] == "morning_meds"
    assert "ha_action" not in new_step
    assert "fallback_label" not in new_step


def test_merge_preserves_top_level_fields_panel_didnt_send():
    """speaker, nudge_delay_minutes, display_name absent from incoming
    payload should survive from existing."""
    existing = _existing_with_ha_action()
    incoming = {
        "routines": {
            "morning": {
                # Only steps changed; no speaker/nudge_delay/display_name in payload
                "steps": [{"id": "meds", "label": "Take meds", "est_minutes": 2, "skippable": False}]
            }
        }
    }
    merged_routine = merge_with_existing(incoming, existing)["routines"]["morning"]
    assert merged_routine["speaker"] == "media_player.bedroom"
    assert merged_routine["nudge_delay_minutes"] == 10
    assert merged_routine["display_name"] == "Morning Routine"


def test_merge_preserves_routines_not_in_incoming_payload():
    """If incoming only mentions 'morning', 'evening' must still be present."""
    existing = _existing_with_ha_action()
    incoming = {
        "routines": {"morning": {"steps": [{"id": "meds", "label": "X", "est_minutes": 2, "skippable": False}]}}
    }
    merged = merge_with_existing(incoming, existing)
    assert "evening" in merged["routines"]
    assert merged["routines"]["evening"]["display_name"] == "Evening Routine"


def test_merge_defaults_trigger_type_to_scheduled():
    """When the panel sends a trigger without 'type', merge fills in 'scheduled'."""
    existing = {"routines": {}}
    incoming = {
        "routines": {
            "morning": {
                "trigger": {"time": "08:30", "days": ["mon"]},
                "steps": [{"id": "x", "label": "x", "est_minutes": 1, "skippable": True}],
            }
        }
    }
    merged = merge_with_existing(incoming, existing)
    trig = merged["routines"]["morning"]["trigger"]
    assert trig["type"] == "scheduled"
    assert trig["time"] == "08:30"


# ---------------------------------------------------------------------------
# effective_path
# ---------------------------------------------------------------------------


def test_effective_path_returns_overrides_when_present(routines_paths):
    routines_paths["overrides"].write_text("routines: {}\n")
    assert effective_path() == str(routines_paths["overrides"])


def test_effective_path_falls_back_to_base_when_overrides_missing(routines_paths):
    # overrides file does NOT exist
    assert not routines_paths["overrides"].exists()
    assert effective_path() == str(routines_paths["base"])


def test_load_routines_from_overrides(routines_paths):
    routines_paths["overrides"].write_text(yaml.safe_dump(_existing_with_ha_action()))
    data = load_routines()
    assert "morning" in data["routines"]
    assert data["routines"]["morning"]["steps"][0]["ha_action"]["entity_id"] == "light.bedroom"


def test_load_routines_from_base_when_no_overrides(routines_paths):
    routines_paths["base"].write_text(yaml.safe_dump({"routines": {"morning": {"display_name": "Base"}}}))
    data = load_routines()
    assert data["routines"]["morning"]["display_name"] == "Base"


# ---------------------------------------------------------------------------
# save_routines
# ---------------------------------------------------------------------------


def test_save_routines_writes_to_overrides(routines_paths):
    payload = _canonical_payload()
    save_routines(payload)
    assert routines_paths["overrides"].exists()
    on_disk = yaml.safe_load(routines_paths["overrides"].read_text())
    assert "morning" in on_disk["routines"]
    # And load_routines reads it back identically.
    loaded = load_routines()
    assert loaded == on_disk


def test_save_routines_validates_before_write(routines_paths):
    bad = {"routines": {"morning": {"trigger": {"time": "99:99"}}}}
    with pytest.raises(ValueError):
        save_routines(bad)
    # Nothing landed on disk.
    assert not routines_paths["overrides"].exists()


def test_save_routines_ha_action_survives_round_trip(routines_paths):
    """The KILLER test for the panel write path:
    1. Seed an existing routines.yaml with a step that has ha_action.
    2. Save a panel-shaped payload that does NOT mention ha_action.
    3. Re-load + verify ha_action is still on disk.
    """
    routines_paths["overrides"].write_text(yaml.safe_dump(_existing_with_ha_action()))

    panel_payload = {
        "routines": {
            "morning": {
                "display_name": "Morning Routine",
                "trigger": {"time": "07:30", "days": ["mon", "tue"]},
                "speaker": "media_player.bedroom",
                "nudge_delay_minutes": 10,
                "steps": [
                    # Same id 'meds' — ha_action MUST come back from disk.
                    {"id": "meds", "label": "Take meds", "est_minutes": 2, "skippable": False},
                    {"id": "breakfast", "label": "Eat breakfast", "est_minutes": 20, "skippable": True},
                ],
            }
        }
    }
    save_routines(panel_payload)

    on_disk = load_routines()
    meds = on_disk["routines"]["morning"]["steps"][0]
    assert meds["ha_action"] == {
        "entity_id": "light.bedroom",
        "service": "turn_on",
        "data": {"brightness": 200},
    }
    # And label was actually edited (sanity).
    assert meds["label"] == "Take meds"
    assert on_disk["routines"]["morning"]["trigger"]["time"] == "07:30"
    # 'evening' routine NOT in payload — must still be on disk.
    assert "evening" in on_disk["routines"]
    # fallback_* on the breakfast step survive too.
    breakfast = on_disk["routines"]["morning"]["steps"][1]
    assert breakfast["fallback_label"] == "Grab a bar"
    assert breakfast["fallback_threshold_minutes"] == 30


# ---------------------------------------------------------------------------
# list_routines_for_panel
# ---------------------------------------------------------------------------


def test_list_routines_strips_power_user_step_keys(routines_paths):
    routines_paths["overrides"].write_text(yaml.safe_dump(_existing_with_ha_action()))
    out = list_routines_for_panel()

    morning_steps = out["routines"]["morning"]["steps"]
    meds = morning_steps[0]
    # Editable keys present:
    assert meds["id"] == "meds"
    assert meds["label"] == "Take meds"
    assert "est_minutes" in meds
    assert "skippable" in meds
    # Power-user keys stripped:
    for k in (
        "ha_action",
        "fallback_label",
        "fallback_threshold_minutes",
        "include_calendar_summary",
        "calendar_days_ahead",
    ):
        assert k not in meds, f"power-user key {k!r} leaked into panel view"

    breakfast = morning_steps[1]
    for k in ("fallback_label", "fallback_threshold_minutes"):
        assert k not in breakfast


def test_list_routines_defaults_for_missing_routine_fields(routines_paths):
    # Bare routine — no display_name, no speaker, no nudge_delay_minutes, no trigger.
    routines_paths["overrides"].write_text(yaml.safe_dump({"routines": {"weekend": {"steps": []}}}))
    out = list_routines_for_panel()
    weekend = out["routines"]["weekend"]
    assert weekend["display_name"] == "Weekend"  # rid.title()
    assert weekend["speaker"] == ""
    assert weekend["nudge_delay_minutes"] == 10
    assert weekend["trigger"]["time"] == "07:00"
    assert weekend["trigger"]["days"] == ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    assert weekend["steps"] == []


def test_list_routines_skips_non_dict_routine(routines_paths):
    routines_paths["overrides"].write_text(
        yaml.safe_dump({"routines": {"morning": "garbage", "evening": {"steps": []}}})
    )
    out = list_routines_for_panel()
    assert "morning" not in out["routines"]
    assert "evening" in out["routines"]


# ---------------------------------------------------------------------------
# reload_routines_and_reschedule
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_scheduler(monkeypatch):
    """Replace shared.scheduler with a MagicMock that records add_job/remove_job/get_jobs."""
    fake = MagicMock()
    fake._jobs = {}

    def add_job(func, *, trigger, hour, minute, day_of_week, args, id, name, replace_existing):
        fake._jobs[id] = MagicMock(id=id, hour=hour, minute=minute, day_of_week=day_of_week, args=args)
        return fake._jobs[id]

    def remove_job(job_id):
        if job_id in fake._jobs:
            del fake._jobs[job_id]
        else:
            raise KeyError(job_id)

    def get_jobs():
        return list(fake._jobs.values())

    fake.add_job.side_effect = add_job
    fake.remove_job.side_effect = remove_job
    fake.get_jobs.side_effect = get_jobs

    monkeypatch.setattr(shared, "scheduler", fake)
    return fake


@pytest.fixture
def reload_env(routines_paths, fake_scheduler, monkeypatch):
    """routines_config.reload_routines_and_reschedule with trigger_routine and
    routine_manager.load_routines mocked; returns the mocked load_routines."""
    monkeypatch.setattr(background_jobs, "trigger_routine", AsyncMock())
    load = AsyncMock()
    monkeypatch.setattr(routine_manager, "load_routines", load)
    return load


async def test_reload_loads_routines_and_schedules_crons(routines_paths, fake_scheduler, reload_env, monkeypatch):
    fake_load = reload_env
    monkeypatch.setattr(routine_manager, "_routines", {"morning": {}, "evening": {}})

    routines_paths["overrides"].write_text(yaml.safe_dump(_existing_with_ha_action()))

    summary = await reload_routines_and_reschedule()

    fake_load.assert_awaited_once_with(str(routines_paths["overrides"]))
    assert sorted(summary["loaded"]) == ["evening", "morning"]
    assert "routine_morning" in summary["rescheduled"]
    assert "routine_evening" in summary["rescheduled"]
    assert summary["removed"] == []

    # The scheduler got two cron jobs added with correct hour/minute
    morning_job = fake_scheduler._jobs["routine_morning"]
    assert morning_job.hour == 7 and morning_job.minute == 0
    assert morning_job.args == ["morning"]
    evening_job = fake_scheduler._jobs["routine_evening"]
    assert evening_job.hour == 21 and evening_job.minute == 0


async def test_reload_preserves_live_nudge_jobs(routines_paths, fake_scheduler, reload_env, monkeypatch):
    """Regression: a settings PUT during an active routine must NOT prune the
    live routine_nudge_* job. Killing it disabled the stuck-step auto-skip /
    auto-end escape, and the orphaned session then blocked every future
    scheduled routine."""
    monkeypatch.setattr(routine_manager, "_routines", {"morning": {}})

    # Simulate an active routine session: its nudge job is in the scheduler
    # (naming scheme from routine_manager._schedule_nudge), plus a genuinely
    # stale trigger job that SHOULD be pruned.
    fake_scheduler._jobs["routine_nudge_073015"] = MagicMock(id="routine_nudge_073015")
    fake_scheduler._jobs["routine_old_id"] = MagicMock(id="routine_old_id")

    yaml_only_morning = {
        "routines": {
            "morning": {
                "trigger": {"type": "scheduled", "time": "07:00", "days": ["mon"]},
                "steps": [{"id": "x", "label": "x"}],
            }
        }
    }
    routines_paths["overrides"].write_text(yaml.safe_dump(yaml_only_morning))

    summary = await reload_routines_and_reschedule()

    # Stale trigger pruned; live nudge job untouched; the YAML routine re-armed.
    assert summary["removed"] == ["routine_old_id"]
    assert "routine_morning" in summary["rescheduled"]
    assert "routine_nudge_073015" in fake_scheduler._jobs
    assert "routine_old_id" not in fake_scheduler._jobs


def test_is_routine_trigger_job_classifier():
    assert _is_routine_trigger_job("routine_morning")
    assert _is_routine_trigger_job("routine_evening")
    assert not _is_routine_trigger_job("routine_nudge_073015")
    assert not _is_routine_trigger_job("reminder_42")
    assert not _is_routine_trigger_job("selfcare_check")


async def test_reload_skips_non_scheduled_triggers(routines_paths, reload_env, monkeypatch):
    monkeypatch.setattr(routine_manager, "_routines", {"adhoc": {}})

    routines_paths["overrides"].write_text(
        yaml.safe_dump({"routines": {"adhoc": {"trigger": {"type": "manual"}, "steps": [{"id": "x"}]}}})
    )

    summary = await reload_routines_and_reschedule()
    assert summary["rescheduled"] == []
    # Manual routines never get a job by design: not reported as "not scheduled".
    assert summary["not_scheduled"] == []


async def test_reload_skips_routine_with_bad_time(routines_paths, reload_env, monkeypatch):
    """Defensive: if YAML somehow contains a bad trigger.time after save,
    reload logs a warning and skips that routine instead of crashing."""
    monkeypatch.setattr(routine_manager, "_routines", {})

    routines_paths["overrides"].write_text(
        yaml.safe_dump(
            {"routines": {"broken": {"trigger": {"type": "scheduled", "time": "not-a-time"}, "steps": [{"id": "x"}]}}}
        )
    )

    summary = await reload_routines_and_reschedule()
    assert summary["rescheduled"] == []


# ---------------------------------------------------------------------------
# routine_cron_fields: THE rule for when a routine's trigger fires
# ---------------------------------------------------------------------------

_EVERY_DAY = "mon,tue,wed,thu,fri,sat,sun"


def _sched(**trigger) -> Dict[str, Any]:
    return {"trigger": {"type": "scheduled", "time": "07:30", **trigger}, "steps": [{"id": "x"}]}


def test_cron_fields_missing_days_key_means_every_day():
    """The documented YAML default: no `days` key = every day."""
    assert routine_cron_fields("morning", _sched()) == {"hour": 7, "minute": 30, "day_of_week": _EVERY_DAY}


def test_cron_fields_empty_days_means_not_scheduled(caplog):
    """`days: []` is what the panel saves when every day is deselected: off,
    never every day. INFO log, routine id only."""
    rdef = _sched(days=[])
    rdef["display_name"] = "SECRET-NAME"
    rdef["steps"] = [{"id": "x", "label": "SECRET-STEP"}]
    with caplog.at_level("INFO", logger="orchestrator.routines_config"):
        assert routine_cron_fields("morning", rdef) is None
    recs = [r for r in caplog.records if "morning" in r.getMessage()]
    assert [r.levelname for r in recs] == ["INFO"]
    assert "no days" in recs[0].getMessage()
    for r in caplog.records:
        assert "SECRET" not in r.getMessage()
        assert "07:30" not in r.getMessage()


@pytest.mark.parametrize(
    "days",
    [
        pytest.param(["mon", "funday"], id="unknown-name"),
        pytest.param(["mon", ""], id="empty-string"),
        pytest.param(["mon", 7], id="int-entry"),
        pytest.param(["mon-fri"], id="range-expr"),
        pytest.param(["mo"], id="two-letter"),
        pytest.param(["monkey"], id="three-letter-start-only"),
        pytest.param("mon", id="string-not-list"),
        pytest.param(None, id="null"),
        pytest.param({"mon": True}, id="mapping"),
    ],
)
def test_cron_fields_invalid_days_means_not_scheduled(days, caplog):
    """Present-but-invalid days never fall back to every day."""
    with caplog.at_level("WARNING", logger="orchestrator.routines_config"):
        assert routine_cron_fields("morning", _sched(days=days)) is None
    assert any(r.levelname == "WARNING" and "morning" in r.getMessage() for r in caplog.records)


def test_cron_fields_normalizes_day_names():
    """Full names, 3+ letter abbreviations and any case are accepted
    (hand-edited YAML worked before); duplicates collapse and the output is
    in week order."""
    rdef = _sched(days=["Sunday", "MON", " wed ", "mon", "friday", "Tues", "THURS"])
    assert routine_cron_fields("morning", rdef)["day_of_week"] == "mon,tue,wed,thu,fri,sun"


@pytest.mark.parametrize(
    "rdef",
    [
        pytest.param(_sched(), id="missing-days"),
        pytest.param(_sched(days=["Sunday", "MON"]), id="normalized"),
        pytest.param(_sched(days=["sat"]), id="one-day"),
    ],
)
def test_cron_fields_are_accepted_by_real_apscheduler(rdef):
    """Whatever the helper returns must build a real CronTrigger: the original
    bug was `day_of_week=""`, which APScheduler rejects."""
    from apscheduler.triggers.cron import CronTrigger

    CronTrigger(**routine_cron_fields("morning", rdef), timezone="UTC")


@pytest.mark.parametrize(
    "rdef",
    [
        pytest.param({"trigger": {"type": "manual"}}, id="manual"),
        pytest.param({"steps": [{"id": "x"}]}, id="no-trigger"),
        pytest.param({"trigger": None}, id="trigger-null"),
        pytest.param({"trigger": {"time": "07:00", "days": ["mon"]}}, id="type-missing"),
        pytest.param("not a mapping", id="rdef-str"),
        pytest.param(None, id="rdef-null"),
    ],
)
def test_cron_fields_not_a_scheduled_routine(rdef):
    assert routine_cron_fields("adhoc", rdef) is None


@pytest.mark.parametrize(
    "time",
    [
        pytest.param(None, id="missing"),
        pytest.param("25:00", id="hour-25"),
        pytest.param("07:60", id="minute-60"),
        pytest.param("seven", id="word"),
        pytest.param("07:00:00", id="seconds"),
        # Unquoted `time: 7:00` / `21:00` in YAML 1.1 parse as base-60 ints
        # (420 / 1260); `07:00` stays a string. Quote the time.
        pytest.param(420, id="yaml-sexagesimal-7"),
        pytest.param(1260, id="yaml-sexagesimal-21"),
    ],
)
def test_cron_fields_bad_time_means_not_scheduled(time, caplog):
    rdef = _sched(days=["mon"])
    if time is None:
        del rdef["trigger"]["time"]
    else:
        rdef["trigger"]["time"] = time
    with caplog.at_level("WARNING", logger="orchestrator.routines_config"):
        assert routine_cron_fields("morning", rdef) is None
    assert any(r.levelname == "WARNING" and "morning" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# reload: days handling end to end, one bad routine among good ones
# ---------------------------------------------------------------------------


async def test_reload_empty_days_not_scheduled_missing_days_every_day(routines_paths, fake_scheduler, reload_env):
    routines_paths["overrides"].write_text(
        yaml.safe_dump(
            {
                "routines": {
                    "morning": _sched(days=[]),
                    "evening": {"trigger": {"type": "scheduled", "time": "21:00"}, "steps": [{"id": "x"}]},
                }
            }
        )
    )

    summary = await reload_routines_and_reschedule()

    assert summary["rescheduled"] == ["routine_evening"]
    assert "routine_morning" not in fake_scheduler._jobs
    assert fake_scheduler._jobs["routine_evening"].day_of_week == _EVERY_DAY


async def test_reload_one_bad_routine_does_not_stop_the_others(routines_paths, fake_scheduler, reload_env, caplog):
    """Regression: startup once wrapped the whole loop in one try/except, so
    a single `days: []` routine left every routine unscheduled."""
    routines_paths["overrides"].write_text(
        yaml.safe_dump(
            {
                "routines": {
                    "a_off": _sched(days=[]),
                    "b_bad_day": _sched(days=["funday"]),
                    "c_bad_time": {"trigger": {"type": "scheduled", "time": "nope"}, "steps": [{"id": "x"}]},
                    "d_scheduler_raises": _sched(days=["tue"]),
                    "e_good": _sched(days=["mon", "thu"]),
                    "f_not_a_mapping": "oops",
                }
            }
        )
    )
    real_add_job = fake_scheduler.add_job.side_effect

    def add_job(func, **kwargs):
        if kwargs["id"] == "routine_d_scheduler_raises":
            raise ValueError("boom")
        return real_add_job(func, **kwargs)

    fake_scheduler.add_job.side_effect = add_job

    with caplog.at_level("INFO", logger="orchestrator.routines_config"):
        summary = await reload_routines_and_reschedule()

    assert summary["rescheduled"] == ["routine_e_good"]
    assert summary["not_scheduled"] == ["a_off", "b_bad_day", "c_bad_time", "d_scheduler_raises", "f_not_a_mapping"]
    assert fake_scheduler._jobs["routine_e_good"].day_of_week == "mon,thu"
    assert any("d_scheduler_raises" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)
    # The exception text itself never reaches the log, only its type.
    assert not any("boom" in r.getMessage() for r in caplog.records)


async def test_reload_mixed_key_types_and_reserved_ids(routines_paths, fake_scheduler, monkeypatch):
    """Hand-edited YAML: an int key next to string keys must not abort the
    reload (sorted() of mixed types raised TypeError), and a `nudge_*` id is
    refused (its job would land in the routine_nudge_* namespace)."""
    monkeypatch.setattr(background_jobs, "trigger_routine", AsyncMock())
    # Real routine_manager.load_routines runs; monkeypatch restores _routines after.
    monkeypatch.setattr(routine_manager, "_routines", {})
    routines_paths["overrides"].write_text(
        yaml.safe_dump({"routines": {1: _sched(days=["mon"]), "nudge_x": _sched(days=["tue"]), "e": _sched()}})
    )

    summary = await reload_routines_and_reschedule()

    assert summary["rescheduled"] == ["routine_1", "routine_e"]
    assert summary["not_scheduled"] == ["nudge_x"]
    assert "routine_nudge_x" not in fake_scheduler._jobs


async def test_reload_clearing_days_removes_the_existing_job(routines_paths, fake_scheduler, reload_env):
    """Deselecting every day in Settings turns the routine off now: its
    existing cron job is pruned (the save path used to re-arm it daily)."""
    fake_scheduler._jobs["routine_morning"] = MagicMock(id="routine_morning")
    routines_paths["overrides"].write_text(yaml.safe_dump({"routines": {"morning": _sched(days=[])}}))

    summary = await reload_routines_and_reschedule()

    assert summary["removed"] == ["routine_morning"]
    assert "routine_morning" not in fake_scheduler._jobs


async def test_reload_routines_not_a_mapping_schedules_nothing(routines_paths, fake_scheduler, reload_env):
    fake_scheduler._jobs["routine_morning"] = MagicMock(id="routine_morning")
    routines_paths["overrides"].write_text(yaml.safe_dump({"routines": ["morning", "evening"]}))

    summary = await reload_routines_and_reschedule()

    assert summary["rescheduled"] == []
    assert summary["removed"] == ["routine_morning"]


# ---------------------------------------------------------------------------
# Startup and Settings save agree
# ---------------------------------------------------------------------------


async def test_save_with_no_days_stays_off_and_panel_shows_it(routines_paths, fake_scheduler, reload_env):
    """The Settings round-trip: save `days: []` -> no cron job, and the panel
    reads back `[]` (shown as off), not the every-day default."""
    routines_paths["base"].write_text(yaml.safe_dump(_existing_with_ha_action()))
    payload = _canonical_payload()
    payload["routines"]["morning"]["trigger"]["days"] = []

    save_routines(payload)
    summary = await reload_routines_and_reschedule()

    assert "routine_morning" not in summary["rescheduled"]
    assert "routine_evening" in summary["rescheduled"]
    assert list_routines_for_panel()["routines"]["morning"]["trigger"]["days"] == []


def test_panel_missing_days_shows_every_day(routines_paths):
    """A routine with no `days` key is scheduled every day, and the panel
    shows every day highlighted: the two agree."""
    routines_paths["base"].write_text(
        yaml.safe_dump({"routines": {"evening": {"trigger": {"type": "scheduled", "time": "21:00"}, "steps": []}}})
    )
    shown = list_routines_for_panel()["routines"]["evening"]["trigger"]["days"]
    assert ",".join(shown) == routine_cron_fields("evening", load_routines()["routines"]["evening"])["day_of_week"]


@pytest.mark.parametrize(
    ("trigger", "shown"),
    [
        pytest.param({"type": "scheduled", "time": "07:00", "days": None}, [], id="null-shows-off"),
        pytest.param({"type": "scheduled", "time": "07:00", "days": ["funday"]}, [], id="unknown-shows-off"),
        pytest.param({"type": "scheduled", "time": "07:00", "days": "mon"}, [], id="string-shows-off"),
        pytest.param(
            {"type": "scheduled", "time": "07:00", "days": ["Friday", "MON"]},
            ["mon", "fri"],
            id="full-names-normalized",
        ),
        pytest.param("not a mapping", list(ALL_DAYS), id="trigger-not-mapping"),
    ],
)
def test_panel_days_match_what_the_scheduler_uses(routines_paths, trigger, shown):
    """The panel shows the days the scheduler acts on, not the raw YAML:
    invalid days (never scheduled) show as off instead of crashing the panel
    (`days: null` used to reach the frontend's `.length`), and hand-written
    full names light up the right buttons."""
    routines_paths["base"].write_text(yaml.safe_dump({"routines": {"morning": {"trigger": trigger, "steps": []}}}))
    out = list_routines_for_panel()["routines"]["morning"]["trigger"]
    assert out["days"] == shown


def _add_job_calls_with_trigger_routine(path) -> list[int]:
    """Line numbers of `<x>.add_job(trigger_routine, ...)` calls in a module."""
    import ast

    tree = ast.parse(path.read_text())
    lines = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_job"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "trigger_routine"
        ):
            lines.append(node.lineno)
    return lines


def test_routine_triggers_are_built_in_one_place_only():
    """Startup and save must share one code path: only routines_config adds
    the routine trigger cron jobs, and the startup lifespan calls
    reload_routines_and_reschedule() instead of building its own."""
    from pathlib import Path

    pkg = Path(__file__).resolve().parents[1]
    offenders = {
        p.name: lines
        for p in sorted(pkg.glob("*.py"))
        if p.name != "routines_config.py" and (lines := _add_job_calls_with_trigger_routine(p))
    }
    assert offenders == {}
    assert _add_job_calls_with_trigger_routine(pkg / "routines_config.py")

    import ast

    awaited = [
        node
        for node in ast.walk(ast.parse((pkg / "orchestrator.py").read_text()))
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "reload_routines_and_reschedule"
    ]
    assert len(awaited) == 1
