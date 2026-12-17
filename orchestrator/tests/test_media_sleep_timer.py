"""media_sleep_timer.py: "play rain in the bedroom for an hour" stops on its own.

Covers parsing ``minutes`` out of a home_assistant call, the chat tool path
(play_media with minutes, the ``sleep_timer`` service, what ends a timer
early), the scheduled stop and each of its outcomes, persistence across a
restart, the metric, and that logs never carry a preset name. The tool runs
against a real HomeAssistantClient over a fake HA (``FakeHAServer``), so
"reached HA" means an HTTP request. Every id here is made up.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from orchestrator import ha_guard, media_presets, media_sleep_timer, shared, state_store, tool_handlers
from orchestrator.metrics import MEDIA_SLEEP_TIMER_TOTAL, scheduler_job_family
from orchestrator.tests._helpers import metric_value

SPEAKER = "media_player.test_bedroom_pair"
OTHER = "media_player.test_kitchen_speaker"
DENIED = "media_player.test_blocked_speaker"
JOB = f"media_sleep_{SPEAKER}"
# Made-up preset ids (public repo): never a real station uuid or file.
RAIN_ID = "media-source://radio_browser/00000000-0000-4000-8000-0000000000aa"
OCEAN_ID = "media-source://media_source/local/test_ocean.mp3"
PRESETS_YAML = f"""presets:
  - name: Rain
    media_content_id: {RAIN_ID}
  - name: Ocean waves
    media_content_id: {OCEAN_ID}
"""


def _state(entity_id: str, name: str, state: str = "playing") -> dict:
    return {"entity_id": entity_id, "state": state, "attributes": {"friendly_name": name}}


def _set_state(fake, entity_id: str, state: str) -> None:
    for s in fake.states:
        if s["entity_id"] == entity_id:
            s["state"] = state


@pytest.fixture
def sched(monkeypatch, tmp_db):
    """A fresh, never-started scheduler, an empty timer set and a temp state DB."""
    scheduler = AsyncIOScheduler(timezone="UTC", job_defaults={"misfire_grace_time": 300, "coalesce": True})
    monkeypatch.setattr(shared, "scheduler", scheduler)
    monkeypatch.setattr(shared, "TIMEZONE", "UTC")
    monkeypatch.setattr(media_sleep_timer, "_timers", {})
    return scheduler


@pytest.fixture
def presets(monkeypatch, tmp_path):
    path = tmp_path / "media_presets.yaml"
    path.write_text(PRESETS_YAML)
    monkeypatch.setattr(media_presets, "PRESETS_PATH", str(path))
    monkeypatch.setattr(media_presets, "_cache", None)
    monkeypatch.setattr(shared, "HA_TOOL_DENY_ENTITIES", DENIED)
    monkeypatch.setattr(shared, "HELIOS_PLUG_ENTITY", "")
    monkeypatch.setattr(ha_guard.settings, "orchestrator_url", "http://192.0.2.1:8888")


@pytest.fixture
async def ha(ha_voice_ha_client, monkeypatch, sched, presets):
    """(client, fake): a real HomeAssistantClient over a fake HA, wired in as
    both the tool's and the timer's client."""
    client, fake = await ha_voice_ha_client(
        [
            _state(SPEAKER, "Bedroom pair", "idle"),
            _state(OTHER, "Kitchen speaker", "idle"),
            _state(DENIED, "Blocked speaker", "idle"),
            _state("light.test_lamp", "Lamp", "off"),
        ]
    )
    monkeypatch.setattr(tool_handlers, "ha_client", client)
    monkeypatch.setattr(shared, "ha_client", client)
    return client, fake


def _saved() -> dict:
    raw = state_store.get_app_state(media_sleep_timer.APP_STATE_KEY)
    return json.loads(raw) if raw else {}


def _events() -> dict:
    return {
        e: metric_value(MEDIA_SLEEP_TIMER_TOTAL, event=e)
        for e in ("scheduled", "cancelled", "superseded", "stopped", "idle", "unavailable", "retry", "failed")
    }


def _delta(before: dict) -> dict:
    after = _events()
    return {k: after[k] - before[k] for k in after if after[k] != before[k]}


async def _fire_now(entity_id: str = SPEAKER) -> None:
    """Run the armed stop job as the scheduler would."""
    job = shared.scheduler.get_job(f"media_sleep_{entity_id}")
    assert job is not None
    await job.func(*job.args)


def _run_in_minutes(job) -> float:
    return (job.trigger.run_date - datetime.now(UTC)).total_seconds() / 60


# ---------------------------------------------------------------------------
# Parsing minutes out of the call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value,expected", [(30, 30), (1, 1), (480, 480), (60.0, 60), ("45", 45), (" 90 ", 90)])
def test_parse_minutes_accepts(value, expected):
    assert media_sleep_timer.parse_minutes(value, allow_zero=False) == (expected, None)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(0, id="zero"),
        pytest.param(481, id="over-8h"),
        pytest.param(-5, id="negative"),
        pytest.param(7.5, id="fraction"),
        pytest.param(True, id="bool"),
        pytest.param(None, id="none"),
        pytest.param("thirty", id="words"),
        pytest.param("³", id="superscript-digit"),
        pytest.param("99999", id="long-digits"),
        pytest.param([30], id="list"),
    ],
)
def test_parse_minutes_refuses(value):
    minutes, refusal = media_sleep_timer.parse_minutes(value, allow_zero=False)
    assert minutes is None
    assert refusal.startswith("Failed:") and "Nothing was changed" in refusal


def test_parse_minutes_zero_only_where_it_cancels():
    assert media_sleep_timer.parse_minutes(0, allow_zero=True) == (0, None)
    assert "0 cancels" in media_sleep_timer.parse_minutes(500, allow_zero=True)[1]


def test_split_minutes_takes_it_out_without_touching_the_callers_dict():
    data = {"preset": "Rain", "minutes": 30}
    out, minutes, refusal = media_sleep_timer.split_minutes(SPEAKER, "play_media", data)
    assert (out, minutes, refusal) == ({"preset": "Rain"}, 30, None)
    assert data == {"preset": "Rain", "minutes": 30}


@pytest.mark.parametrize("service", ["media_stop", "volume_set", "turn_off"])
def test_split_minutes_refuses_it_on_other_media_services(service):
    _, minutes, refusal = media_sleep_timer.split_minutes(SPEAKER, service, {"minutes": 30})
    assert minutes is None and "sleep_timer" in refusal


@pytest.mark.parametrize("data", [None, {}, {"seconds": 30}])
def test_split_minutes_sleep_timer_needs_minutes(data):
    _, _, refusal = media_sleep_timer.split_minutes(SPEAKER, "sleep_timer", data)
    assert refusal.startswith('Failed: sleep_timer needs data {"minutes": N}')


def test_split_minutes_leaves_other_domains_alone():
    data = {"brightness": 10, "minutes": 3}
    assert media_sleep_timer.split_minutes("light.test_lamp", "turn_on", data) == (data, None, None)


def test_play_media_minutes_never_reaches_ha_from_other_paths(presets):
    # /api/ha/command, the NLP path and Light shortcuts don't split it out:
    # the guard drops it with the other unknown play_media keys.
    refusal, data = ha_guard.check_ha_call(SPEAKER, "play_media", {"media_content_id": RAIN_ID, "minutes": 30})
    assert refusal is None and "minutes" not in data
    refusal, _ = ha_guard.check_ha_call(SPEAKER, "sleep_timer", {"minutes": 30})
    assert "isn't available from chat" in refusal


def test_job_ids_fold_into_one_metric_family():
    assert scheduler_job_family(JOB) == "media_sleep"


# ---------------------------------------------------------------------------
# Chat tool: play_media with minutes
# ---------------------------------------------------------------------------


async def test_play_with_minutes_plays_then_schedules_the_stop(ha):
    client, fake = ha
    before = _events()
    out = await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})

    assert fake.service_calls == [
        (
            "/api/services/media_player/play_media",
            {"entity_id": SPEAKER, "media_content_id": RAIN_ID, "media_content_type": "music"},
        )
    ]
    assert "Sleep timer set" in out and "in 30 min" in out
    job = shared.scheduler.get_job(JOB)
    assert job is not None and 29.9 < _run_in_minutes(job) <= 30
    assert job.misfire_grace_time == media_sleep_timer.LATE_STOP_MAX_S
    assert _saved()[SPEAKER]["minutes"] == 30
    assert _delta(before) == {"scheduled": 1}

    # ~30 minutes later the speaker is still playing: the stop goes to HA.
    _set_state(fake, SPEAKER, "playing")
    await _fire_now()
    assert fake.service_calls[-1] == ("/api/services/media_player/media_stop", {"entity_id": SPEAKER})
    assert media_sleep_timer.pending(SPEAKER) is None
    assert _saved() == {}
    assert _delta(before) == {"scheduled": 1, "stopped": 1}


async def test_a_new_play_with_minutes_replaces_the_timer(ha):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    first = media_sleep_timer.pending(SPEAKER)
    before = _events()

    out = await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "ocean waves", "minutes": "60"})
    assert "replaces the earlier sleep timer" in out

    jobs = [j for j in shared.scheduler.get_jobs() if j.id.startswith("media_sleep_")]
    assert [j.id for j in jobs] == [JOB]
    assert 59.9 < _run_in_minutes(jobs[0]) <= 60
    assert media_sleep_timer.pending(SPEAKER).minutes == 60
    assert _saved()[SPEAKER]["minutes"] == 60
    assert _delta(before) == {"superseded": 1, "scheduled": 1}

    # The first timer's job, had it already been handed out, does nothing.
    _set_state(fake, SPEAKER, "playing")
    calls = len(fake.service_calls)
    await media_sleep_timer._fire(SPEAKER, first.token)
    assert len(fake.service_calls) == calls
    assert media_sleep_timer.pending(SPEAKER).minutes == 60


async def test_a_play_without_minutes_cancels_the_timer_and_says_so(ha):
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    before = _events()
    out = await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "ocean waves"})
    assert "plays until stopped" in out
    assert media_sleep_timer.pending(SPEAKER) is None
    assert shared.scheduler.get_job(JOB) is None
    assert _saved() == {}
    assert _delta(before) == {"superseded": 1}


@pytest.mark.parametrize("service", ["media_stop", "turn_off"])
async def test_stop_or_off_ends_the_timer(ha, service):
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    out = await tool_handlers.tool_home_assistant(SPEAKER, service)
    assert "sleep timer was cancelled" in out
    assert media_sleep_timer.pending(SPEAKER) is None
    assert shared.scheduler.get_job(JOB) is None


@pytest.mark.parametrize("service,data", [("media_pause", None), ("volume_set", {"volume_level": 0.2})])
async def test_pause_and_volume_keep_the_timer(ha, service, data):
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    out = await tool_handlers.tool_home_assistant(SPEAKER, service, data)
    assert "sleep timer" not in out
    assert media_sleep_timer.pending(SPEAKER) is not None
    assert shared.scheduler.get_job(JOB) is not None


async def test_a_play_on_another_speaker_leaves_this_timer(ha):
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    await tool_handlers.tool_home_assistant(OTHER, "play_media", {"preset": "rain"})
    assert media_sleep_timer.pending(SPEAKER) is not None


async def test_internal_stop_through_the_client_ends_the_timer(ha):
    # Focus audio, routines and the dashboard call call_service directly.
    client, _ = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    result = await client.call_service(SPEAKER, "media_stop", {})
    assert result.success
    assert media_sleep_timer.pending(SPEAKER) is None


async def test_nlp_path_stop_ends_the_timer(ha):
    client, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    result = await client.execute_command("stop bedroom pair")
    assert result.success, result.message
    assert fake.service_calls[-1][0] == "/api/services/media_player/media_stop"
    assert media_sleep_timer.pending(SPEAKER) is None


async def test_invalid_minutes_plays_nothing(ha):
    _, fake = ha
    out = await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 600})
    assert out.startswith("Failed:") and "480" in out
    assert fake.service_calls == []
    assert media_sleep_timer.pending(SPEAKER) is None


async def test_bad_minutes_is_not_counted_as_a_guard_refusal(ha):
    from orchestrator.metrics import HA_CALL_REFUSED

    before = metric_value(HA_CALL_REFUSED, path="tool")
    out = await tool_handlers.tool_home_assistant(DENIED, "play_media", {"preset": "rain", "minutes": "lots"})
    assert out.startswith("Failed: minutes must be")
    assert metric_value(HA_CALL_REFUSED, path="tool") == before


async def test_minutes_on_media_stop_is_refused_not_sent(ha):
    _, fake = ha
    out = await tool_handlers.tool_home_assistant(SPEAKER, "media_stop", {"minutes": 30})
    assert out.startswith("Failed:") and "sleep_timer" in out
    assert fake.service_calls == []


async def test_failed_play_sets_no_timer(ha):
    _, fake = ha
    fake.status = 500
    out = await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    assert out.startswith("Failed:")
    assert media_sleep_timer.pending(SPEAKER) is None
    assert shared.scheduler.get_job(JOB) is None


async def test_unknown_preset_with_minutes_sets_no_timer(ha):
    _, fake = ha
    out = await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "thunder", "minutes": 30})
    assert out.startswith("Failed:")
    assert fake.service_calls == [] and media_sleep_timer.pending(SPEAKER) is None


async def test_scheduler_error_still_reports_the_play(ha, monkeypatch):
    def _broken(*a, **k):
        raise RuntimeError("scheduler down")

    monkeypatch.setattr(shared.scheduler, "add_job", _broken)
    out = await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    assert "couldn't be set" in out and "plays until stopped" in out
    assert media_sleep_timer.pending(SPEAKER) is None


# ---------------------------------------------------------------------------
# Chat tool: the sleep_timer service
# ---------------------------------------------------------------------------


async def test_sleep_timer_sets_a_timer_on_what_is_playing_without_calling_ha(ha):
    _, fake = ha
    out = await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    assert out.startswith(f"{SPEAKER}: Sleep timer set")
    assert [p for p in fake.paths if p.startswith("POST")] == []
    assert 19.9 < _run_in_minutes(shared.scheduler.get_job(JOB)) <= 20


async def test_sleep_timer_replaces_and_says_so(ha):
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    before = _events()
    out = await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 45})
    assert "replaces the earlier sleep timer" in out
    assert 44.9 < _run_in_minutes(shared.scheduler.get_job(JOB)) <= 45
    assert _delta(before) == {"scheduled": 1}


async def test_sleep_timer_zero_cancels_and_it_keeps_playing(ha):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    before = _events()
    calls = len(fake.service_calls)
    out = await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 0})
    assert "cancelled; it keeps playing" in out
    assert len(fake.service_calls) == calls  # no stop
    assert shared.scheduler.get_job(JOB) is None and _saved() == {}
    assert _delta(before) == {"cancelled": 1}


async def test_sleep_timer_cancel_with_none_pending(ha):
    out = await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 0})
    assert out == f"There was no sleep timer on {SPEAKER}. Nothing was changed."


@pytest.mark.parametrize(
    "entity_id,needle",
    [
        pytest.param(DENIED, "can't be controlled from chat", id="denied-speaker"),
        pytest.param("light.test_lamp", "isn't available from chat", id="not-a-speaker"),
    ],
)
async def test_sleep_timer_is_held_to_the_guard(ha, entity_id, needle):
    out = await tool_handlers.tool_home_assistant(entity_id, "sleep_timer", {"minutes": 20})
    assert needle in out
    assert media_sleep_timer.pending(entity_id) is None


async def test_sleep_timer_on_an_unknown_speaker_offers_real_ones(ha):
    out = await tool_handlers.tool_home_assistant("media_player.test_bedroom_pear", "sleep_timer", {"minutes": 20})
    assert out.startswith("Failed: no Home Assistant entity") and SPEAKER in out
    assert media_sleep_timer._timers == {}


async def test_replace_on_a_running_scheduler_keeps_one_job(sched):
    # Live, the scheduler is started: replace_existing swaps the job in place.
    sched.start(paused=True)
    try:
        media_sleep_timer.set_timer(SPEAKER, 20)
        _, replaced = media_sleep_timer.set_timer(SPEAKER, 45)
        jobs = [j for j in sched.get_jobs() if j.id.startswith("media_sleep_")]
        assert replaced and [j.id for j in jobs] == [JOB]
        assert 44.9 < _run_in_minutes(jobs[0]) <= 45
        assert media_sleep_timer.cancel(SPEAKER, reason="cancelled") is not None
        assert sched.get_job(JOB) is None
    finally:
        sched.shutdown(wait=False)


async def _until(condition, limit_s: float = 2.0) -> None:
    """Let the running scheduler work until ``condition()`` holds (bounded)."""
    for _ in range(int(limit_s / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("scheduler didn't get there in time")


async def test_running_scheduler_fires_retries_and_cleans_up(ha):
    # The path production takes: the scheduler runs the job, the date job
    # removes itself, and a retry re-arms the same id from inside the job.
    _, fake = ha
    _set_state(fake, SPEAKER, "playing")
    shared.scheduler.start()
    try:
        timer, _ = media_sleep_timer.set_timer(SPEAKER, 20)
        media_sleep_timer._arm(timer, datetime.now(UTC))  # due now
        await _until(lambda: media_sleep_timer.pending(SPEAKER) is None)
        assert fake.service_calls == [("/api/services/media_player/media_stop", {"entity_id": SPEAKER})]
        assert shared.scheduler.get_job(JOB) is None and _saved() == {}

        fake.fail = True
        timer, _ = media_sleep_timer.set_timer(SPEAKER, 20)
        media_sleep_timer._arm(timer, datetime.now(UTC))
        await _until(lambda: (job := shared.scheduler.get_job(JOB)) is not None and job.args[2] == 2)
        assert media_sleep_timer.pending(SPEAKER) is timer
    finally:
        shared.scheduler.shutdown(wait=False)


# ---------------------------------------------------------------------------
# When it fires
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["idle", "off", "standby"])
async def test_fire_on_a_quiet_speaker_sends_nothing(ha, state):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    _set_state(fake, SPEAKER, state)
    before = _events()
    await _fire_now()
    assert fake.service_calls == []
    assert media_sleep_timer.pending(SPEAKER) is None and _saved() == {}
    assert _delta(before) == {"idle": 1}


@pytest.mark.parametrize("state", ["gone", "unavailable", "unknown"])
async def test_fire_on_an_offline_speaker_sends_nothing(ha, state):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    if state == "gone":
        fake.states = [s for s in fake.states if s["entity_id"] != SPEAKER]  # 404
    else:
        _set_state(fake, SPEAKER, state)
    before = _events()
    await _fire_now()
    if state == "unknown":
        # HA restarting reads "unknown" for a while: one more look first.
        assert _delta(before) == {"retry": 1} and media_sleep_timer.pending(SPEAKER) is not None
        await _fire_now()
    assert fake.service_calls == []
    assert media_sleep_timer.pending(SPEAKER) is None
    assert _delta(before) == ({"retry": 1, "unavailable": 1} if state == "unknown" else {"unavailable": 1})


@pytest.mark.parametrize("state", ["paused", "buffering"])
async def test_fire_stops_a_paused_or_buffering_speaker(ha, state):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    _set_state(fake, SPEAKER, state)
    await _fire_now()
    assert fake.service_calls == [("/api/services/media_player/media_stop", {"entity_id": SPEAKER})]


async def test_failed_stop_is_retried_once_then_given_up(ha, caplog):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    fake.status = 500  # state unreadable too: the stop is tried anyway
    before = _events()

    await _fire_now()
    job = shared.scheduler.get_job(JOB)
    assert job is not None and job.args[2] == 2
    assert 1.9 < _run_in_minutes(job) <= 2
    assert media_sleep_timer.pending(SPEAKER) is not None
    assert SPEAKER in _saved()
    assert _delta(before) == {"retry": 1}

    with caplog.at_level(logging.WARNING, logger="orchestrator.media_sleep_timer"):
        await _fire_now()
    assert media_sleep_timer.pending(SPEAKER) is None and _saved() == {}
    assert _delta(before) == {"retry": 1, "failed": 1}
    # One WARNING for the timer (the retry line is INFO), with the state read.
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "orchestrator.media_sleep_timer" and r.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1 and "state=None" in warnings[0] and "may still be playing" in warnings[0]


async def test_retry_that_succeeds(ha):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    fake.fail = True
    await _fire_now()
    fake.fail = False
    _set_state(fake, SPEAKER, "playing")
    before = _events()
    await _fire_now()
    assert fake.service_calls[-1][0] == "/api/services/media_player/media_stop"
    assert _delta(before) == {"stopped": 1}


async def test_cancelled_timer_never_fires(ha):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    token = media_sleep_timer.pending(SPEAKER).token
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 0})
    _set_state(fake, SPEAKER, "playing")
    await media_sleep_timer._fire(SPEAKER, token)
    assert fake.service_calls == []


async def test_speaker_denied_since_the_timer_was_set_is_not_stopped(ha, monkeypatch):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    monkeypatch.setattr(shared, "HA_TOOL_DENY_ENTITIES", f"{DENIED},{SPEAKER}")
    _set_state(fake, SPEAKER, "playing")
    before = _events()
    await _fire_now()
    assert fake.service_calls == [] and "GET /api/states/" + SPEAKER not in fake.paths
    assert media_sleep_timer.pending(SPEAKER) is None and _saved() == {}
    assert metric_value(MEDIA_SLEEP_TIMER_TOTAL, event="refused") >= 1
    assert _delta(before) == {}  # refused isn't in _events(): nothing else moved


async def test_restored_row_that_is_not_a_speaker_is_never_sent(ha):
    _, fake = ha
    stop_at = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    _save({"switch.test_heater": {"stop_at": stop_at, "minutes": 5}})
    media_sleep_timer.restore()
    refused = metric_value(MEDIA_SLEEP_TIMER_TOTAL, event="refused")
    await _fire_now("switch.test_heater")
    assert fake.service_calls == []
    assert metric_value(MEDIA_SLEEP_TIMER_TOTAL, event="refused") == refused + 1


@pytest.mark.parametrize("during", ["new_timer", "new_play"])
async def test_change_during_the_state_read_wins(ha, monkeypatch, during):
    # The read can take up to 3 s: a new timer or play in that window must
    # not be dropped, and the old timer must not stop the new sound.
    client, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    job = shared.scheduler.get_job(JOB)
    real_read = client.live_state

    async def _read_while_user_acts(entity_id):
        if during == "new_timer":
            media_sleep_timer.set_timer(SPEAKER, 45)
        else:
            media_sleep_timer.speaker_changed(SPEAKER, "play_media")
        return await real_read(entity_id)

    monkeypatch.setattr(client, "live_state", _read_while_user_acts)
    _set_state(fake, SPEAKER, "playing")
    await job.func(*job.args)
    assert fake.service_calls == []
    if during == "new_timer":
        assert media_sleep_timer.pending(SPEAKER).minutes == 45
        assert _saved()[SPEAKER]["minutes"] == 45
    else:
        assert media_sleep_timer.pending(SPEAKER) is None


async def test_failed_stop_after_a_newer_timer_took_over_is_not_a_failure(ha, monkeypatch):
    client, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    job = shared.scheduler.get_job(JOB)
    _set_state(fake, SPEAKER, "playing")
    real_call = client.call_service

    async def _stop_fails_while_user_sets_another(entity_id, service, data=None, **kw):
        media_sleep_timer.set_timer(SPEAKER, 45)
        fake.status = 500
        try:
            return await real_call(entity_id, service, data, **kw)
        finally:
            fake.status = 200

    monkeypatch.setattr(client, "call_service", _stop_fails_while_user_sets_another)
    before = _events()
    await job.func(*job.args)
    assert media_sleep_timer.pending(SPEAKER).minutes == 45
    assert _saved()[SPEAKER]["minutes"] == 45
    assert _delta(before) == {"scheduled": 1}  # no retry, no failed


async def test_vacation_and_sleep_mode_never_hold_the_stop(ha, monkeypatch):
    from orchestrator import vacation_mode

    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "sleep_timer", {"minutes": 20})
    monkeypatch.setattr(vacation_mode, "_since", "2026-12-16T22:00:00+00:00")
    monkeypatch.setattr(shared, "DND_ACTIVE", True)
    _set_state(fake, SPEAKER, "playing")
    await _fire_now()
    assert fake.service_calls == [("/api/services/media_player/media_stop", {"entity_id": SPEAKER})]


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------


def _save(entries: dict) -> None:
    state_store.set_app_state(media_sleep_timer.APP_STATE_KEY, json.dumps(entries))


def test_restore_rearms_future_fires_late_and_drops_stale(sched):
    now = datetime(2026, 12, 16, 23, 0, tzinfo=UTC)
    future = now + timedelta(minutes=25)
    _save(
        {
            SPEAKER: {"stop_at": future.isoformat(), "minutes": 30},
            OTHER: {"stop_at": (now - timedelta(minutes=5)).isoformat(), "minutes": 60},
            "media_player.test_den": {"stop_at": (now - timedelta(hours=2)).isoformat(), "minutes": 60},
        }
    )
    expired = metric_value(MEDIA_SLEEP_TIMER_TOTAL, event="expired")

    counts = media_sleep_timer.restore(now=now)

    assert counts == {"restored": 1, "late": 1, "expired": 1}
    assert sched.get_job(JOB).trigger.run_date == future
    late_job = sched.get_job(f"media_sleep_{OTHER}")
    assert now < late_job.trigger.run_date <= now + timedelta(seconds=30)
    assert sched.get_job("media_sleep_media_player.test_den") is None
    assert set(_saved()) == {SPEAKER, OTHER}
    assert metric_value(MEDIA_SLEEP_TIMER_TOTAL, event="expired") == expired + 1


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("not json", id="garbage"),
        pytest.param("[1, 2]", id="not-an-object"),
    ],
)
def test_restore_survives_a_bad_store(sched, raw):
    state_store.set_app_state(media_sleep_timer.APP_STATE_KEY, raw)
    assert media_sleep_timer.restore() == {"restored": 0, "late": 0, "expired": 0}
    assert sched.get_jobs() == []


def test_restore_skips_bad_entries(sched):
    stop_at = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    _save(
        {
            "media_player.x; rm -rf": {"stop_at": stop_at, "minutes": 10},
            OTHER: {"stop_at": "yesterday", "minutes": 10},
            SPEAKER: {"stop_at": stop_at, "minutes": 10},
        }
    )
    assert media_sleep_timer.restore()["restored"] == 1
    assert [j.id for j in sched.get_jobs()] == [JOB]
    assert set(_saved()) == {SPEAKER}


async def test_timer_survives_a_restart_end_to_end(ha):
    _, fake = ha
    await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "rain", "minutes": 30})
    stop_at = media_sleep_timer.pending(SPEAKER).stop_at
    # The process restarts: memory and scheduler are empty, the DB isn't.
    shared.scheduler.remove_all_jobs()
    media_sleep_timer._timers.clear()

    media_sleep_timer.restore()

    assert shared.scheduler.get_job(JOB).trigger.run_date == stop_at
    _set_state(fake, SPEAKER, "playing")
    await _fire_now()
    assert fake.service_calls[-1] == ("/api/services/media_player/media_stop", {"entity_id": SPEAKER})


def test_store_error_never_fails_the_timer(sched, monkeypatch, caplog):
    def _broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(state_store, "set_app_state", _broken)
    with caplog.at_level(logging.ERROR, logger="orchestrator.media_sleep_timer"):
        timer, replaced = media_sleep_timer.set_timer(SPEAKER, 10)
    assert media_sleep_timer.pending(SPEAKER) is timer and not replaced
    assert sched.get_job(JOB) is not None
    assert "won't survive a restart" in caplog.text and "disk full" not in caplog.text


# ---------------------------------------------------------------------------
# Schema + logs
# ---------------------------------------------------------------------------


def test_schema_documents_minutes_and_sleep_timer(presets, monkeypatch):
    from orchestrator import tool_definitions

    monkeypatch.setattr(shared, "_ha_tool_cache", None)
    first = tool_definitions.get_ha_tool_definition()["function"]["description"]
    monkeypatch.setattr(shared, "_ha_tool_cache", None)
    second = tool_definitions.get_ha_tool_definition()["function"]["description"]
    assert first == second  # byte-stable: part of the prompt-cache prefix
    assert '"minutes": N to play_media' in first
    assert 'sleep_timer (data: {"minutes": N})' in first
    assert '{"minutes": 0} cancels the timer' in first


async def test_logs_carry_ids_and_minutes_never_preset_names(ha, caplog):
    _, fake = ha
    with caplog.at_level(logging.DEBUG, logger="orchestrator.media_sleep_timer"):
        await tool_handlers.tool_home_assistant(SPEAKER, "play_media", {"preset": "ocean waves", "minutes": 30})
        _set_state(fake, SPEAKER, "playing")
        await _fire_now()
    lines = [r.getMessage() for r in caplog.records if r.name == "orchestrator.media_sleep_timer"]
    assert any("minutes=30" in line for line in lines)
    assert any("stopped after 30 min" in line for line in lines)
    assert not any("ocean" in line.lower() or "rain" in line.lower() for line in lines)
