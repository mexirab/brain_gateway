"""The live state check on the internal HA paths that report an outcome.

HA answers 200 to a service call on an ``unavailable`` entity and does
nothing, so anything that trusts the 200 reports a success that never
happened. The chat tool and the fast path check first (``test_ha_dead_target``);
this file covers the rest:

- ``HomeAssistantClient.call_service(check_live=...)`` / ``dead_target``: a
  dead target is never sent, ``ExecutionResult.dead_state`` says why, every
  read is counted on ``bgw_ha_target_check_total{path}``; an unknowable state
  still sends (fail open); without ``check_live`` nothing is read;
- focus audio (``focus_manager``): the reply says the speaker is offline
  instead of "with lo-fi on the …", for a new session and a next sprint;
- a routine step's ``ha_action``: skipped and logged, never a "HA action" line;
- wind-down scenes: counted ``offline``, the other scenes still run.

Light Phone shortcuts and rooms: ``test_light_bridge`` (TestShortcutsLiveState).
Announcements: ``test_announce_speaker_liveness``.

No real Home Assistant: a real client over ``FakeHAServer`` (``ha_voice_ha_client``).
Entity ids and names are made up; the names are distinctive so the "never
logged" checks can't pass by accident.
"""

import re
from unittest.mock import patch

import pytest

from orchestrator import jobs_winddown, shared
from orchestrator.metrics import HA_TARGET_CHECK, HA_TARGET_CHECK_PATHS, WIND_DOWN_SCENE_RESULT
from orchestrator.routine_manager import RoutineStep
from orchestrator.routine_manager import _fire_step_ha_action as fire_step_ha_action
from orchestrator.tests._helpers import REPO_ROOT, capture_logs, metric_value

SPEAKER = "media_player.office"  # FOCUS_AUDIO_PLAYER in the selfcare_focus fixture
LAMP = "light.zz_test_lamp"
SCENE_DEAD = "scene.zz_test_dim_dead"
SCENE_LIVE = "scene.zz_test_dim_live"
SECRET_NAME = "Quokka Hallway Thing"  # a friendly name: shown to the model, never logged


def _state(entity_id, state, name=SECRET_NAME):
    return {"entity_id": entity_id, "state": state, "attributes": {"friendly_name": name}}


def _checks(path, result):
    return metric_value(HA_TARGET_CHECK, path=path, result=result)


def test_every_path_is_pre_seeded():
    """increase() can't see a first increment from "absent": each path's four
    results exist at 0 from import."""
    seen = {(s.labels["path"], s.labels["result"]) for f in HA_TARGET_CHECK.collect() for s in f.samples}
    for path in ("focus", "light", "routine", "winddown", "announce", "tool", "nlp"):
        assert path in HA_TARGET_CHECK_PATHS
        for result in ("live", "unavailable", "missing", "unknown"):
            assert (path, result) in seen


# The path label in each call site: a literal, so a typo would quietly make a
# series that isn't pre-created (and isn't on the panel's legend list).
_PATH_LITERAL = re.compile(r'check_live="([^"]*)"|dead_target\([^()]*?,\s*"([^"]*)"\)|count_target_check\(\s*"([^"]*)"')


def test_every_call_site_uses_a_known_path():
    used = set()
    for path in sorted((REPO_ROOT / "orchestrator").glob("*.py")):
        for match in _PATH_LITERAL.finditer(path.read_text()):
            used.add(next(g for g in match.groups() if g is not None))
    assert used <= set(HA_TARGET_CHECK_PATHS), used - set(HA_TARGET_CHECK_PATHS)
    assert used == set(HA_TARGET_CHECK_PATHS)  # each pre-created path has a caller


# ---------------------------------------------------------------------------
# call_service(check_live=...) / dead_target
# ---------------------------------------------------------------------------


class TestCallServiceCheckLive:
    @pytest.mark.parametrize("dead", ["unavailable", "missing"])
    async def test_dead_target_is_not_sent(self, ha_voice_ha_client, dead):
        client, fake = await ha_voice_ha_client([_state(LAMP, "off")])
        fake.states = [_state(LAMP, "unavailable")] if dead == "unavailable" else []
        before = _checks("routine", dead)

        result = await client.call_service(LAMP, "turn_on", {"brightness": 10}, check_live="routine")

        assert result.success is False
        assert result.dead_state == dead
        assert result.reason == f"target {dead}"
        assert result.message.startswith("Failed:") and "Nothing was changed." in result.message
        assert SECRET_NAME in result.message  # for whoever reports it, not for a log
        assert fake.service_calls == []
        assert f"GET /api/states/{LAMP}" in fake.paths
        assert _checks("routine", dead) == before + 1

    @pytest.mark.parametrize("state", ["off", "on", "unknown", "idle"])
    async def test_live_target_is_sent(self, ha_voice_ha_client, state):
        client, fake = await ha_voice_ha_client([_state(LAMP, state)])
        before = _checks("winddown", "live")

        result = await client.call_service(LAMP, "turn_on", check_live="winddown")

        assert result.success is True and result.dead_state is None
        assert [p for p, _ in fake.service_calls] == ["/api/services/light/turn_on"]
        assert _checks("winddown", "live") == before + 1

    async def test_unknowable_state_still_sends(self, ha_voice_ha_client, monkeypatch):
        client, fake = await ha_voice_ha_client([_state(LAMP, "unavailable")])

        async def unknowable(entity_id):
            return None

        monkeypatch.setattr(client, "live_state", unknowable)
        before = _checks("focus", "unknown")

        result = await client.call_service(LAMP, "turn_on", check_live="focus")

        assert result.success is True
        assert len(fake.service_calls) == 1
        assert _checks("focus", "unknown") == before + 1

    async def test_no_check_without_check_live(self, ha_voice_ha_client):
        """Stop / off calls (focus media_stop, ambient LED) don't pay for a read."""
        client, fake = await ha_voice_ha_client([_state(LAMP, "unavailable")])
        fake.paths.clear()

        result = await client.call_service(LAMP, "turn_off")

        assert result.success is True
        assert fake.paths == ["POST /api/services/light/turn_off"]

    async def test_malformed_id_refused_before_any_read(self, ha_voice_ha_client):
        client, fake = await ha_voice_ha_client([])
        fake.paths.clear()
        result = await client.call_service("light.x/../../config", "turn_on", check_live="routine")
        assert result.success is False and result.dead_state is None
        assert fake.paths == []

    async def test_ordinary_failure_has_no_dead_state(self, ha_voice_ha_client):
        client, fake = await ha_voice_ha_client([_state(LAMP, "off")])
        fake.status = 500
        result = await client.call_service(LAMP, "turn_on")
        assert result.success is False and result.dead_state is None


# ---------------------------------------------------------------------------
# Focus audio
# ---------------------------------------------------------------------------


@pytest.fixture
async def focus_ha(selfcare_focus, ha_voice_ha_client):
    """selfcare_focus with a real HA client: the focus speaker is unavailable."""
    client, fake = await ha_voice_ha_client([_state(SPEAKER, "unavailable")])
    with patch.object(selfcare_focus["fm"], "ha_client", client):
        yield selfcare_focus, client, fake


class TestFocusAudio:
    async def test_offline_speaker_reply_says_so(self, focus_ha):
        focus, _, fake = focus_ha
        before = _checks("focus", "unavailable")
        with capture_logs("orchestrator.focus_manager") as logs:
            reply = await focus["fm"].tool_start_focus(task="Draw", audio="lofi")

        assert "office is offline in Home Assistant" in reply
        assert "no audio is playing" in reply
        assert "lo-fi on the" not in reply
        assert fake.service_calls == []
        assert focus["session"]["audio_player"] is None  # nothing to stop at the break
        assert _checks("focus", "unavailable") == before + 1
        assert f"[FOCUS] stream audio not started: {SPEAKER} is unavailable in HA" in logs.text
        assert "failed to start" not in logs.text  # one line, not two
        assert SECRET_NAME not in logs.text

    async def test_speaker_gone_from_ha(self, focus_ha):
        focus, _, fake = focus_ha
        fake.states = []
        reply = await focus["fm"].tool_start_focus(task="Draw", audio="coffee_shop")
        assert "Home Assistant doesn't know the office" in reply
        assert fake.service_calls == []

    async def test_endel_on_offline_speaker(self, focus_ha):
        focus, _, fake = focus_ha

        async def url(*a, **k):
            return "https://endel.test/a.m3u8"

        with patch.object(focus["fm"], "get_endel_focus_url", url):
            reply = await focus["fm"].tool_start_focus(task="Draw")
        assert "offline in Home Assistant" in reply and "Endel" not in reply
        assert fake.service_calls == []

    def test_audio_start_truthiness_is_started(self, selfcare_focus):
        fm = selfcare_focus["fm"]
        assert fm.AudioStart(True)
        assert not fm.AudioStart(False)
        assert not fm.AudioStart(False, offline="unavailable")

    async def test_live_speaker_still_plays(self, focus_ha):
        focus, _, fake = focus_ha
        fake.states = [_state(SPEAKER, "idle")]
        reply = await focus["fm"].tool_start_focus(task="Draw", audio="lofi")
        assert "Focus session started with lo-fi on the office." in reply
        assert "offline" not in reply
        assert [p for p, _ in fake.service_calls] == ["/api/services/media_player/play_media"]
        assert focus["session"]["audio_player"] == SPEAKER

    async def test_silence_reads_nothing(self, focus_ha):
        focus, _, fake = focus_ha
        fake.paths.clear()
        reply = await focus["fm"].tool_start_focus(task="Draw", audio="silence")
        assert "offline" not in reply
        assert fake.paths == []

    @pytest.mark.parametrize("speaker", ["media_player.office speaker", "media_player.x\nINJECTED", "media_player."])
    async def test_malformed_speaker_id_never_reaches_ha_or_logs(self, focus_ha, speaker):
        focus, _, fake = focus_ha
        fake.paths.clear()
        with capture_logs("orchestrator.focus_manager") as logs:
            reply = await focus["fm"].tool_start_focus(task="Draw", speaker=speaker, audio="lofi")
        assert reply.startswith("I couldn't find a speaker")
        assert fake.paths == []
        assert "INJECTED" not in logs.text and "office speaker" not in logs.text

    async def test_next_sprint_on_offline_speaker(self, focus_ha):
        focus, _, fake = focus_ha
        focus["session"].update(
            {
                "active": True,
                "task": "Draw",
                "duration": 25,
                "break_duration": 5,
                "sprint_count": 1,
                "check_in_interval": None,
                "audio_player": None,
                "audio_source": "lofi",
                "block_sites": False,
                "job_id": None,
                "check_in_job_id": None,
            }
        )
        reply = await focus["fm"].tool_focus_sprint(action="next_sprint")

        assert reply.startswith("Sprint 2 starting!")
        assert "office is offline in Home Assistant" in reply
        assert fake.service_calls == []
        # The spoken line stays the plain sprint start.
        spoken = focus["announce"].await_args.args[0]
        assert "offline" not in spoken


# ---------------------------------------------------------------------------
# Routine step ha_action
# ---------------------------------------------------------------------------


@pytest.fixture
async def routine_ha(ha_voice_ha_client, monkeypatch):
    client, fake = await ha_voice_ha_client([_state(LAMP, "unavailable")])
    monkeypatch.setattr(shared, "ha_client", client)
    monkeypatch.setattr(shared, "DND_ACTIVE", False)
    return client, fake


def _step():
    return RoutineStep(id="lights", label="Lights on", ha_action={"entity_id": LAMP, "service": "turn_on"})


class TestRoutineStep:
    async def test_offline_light_skipped_and_logged(self, routine_ha):
        _, fake = routine_ha
        before = _checks("routine", "unavailable")
        with capture_logs("orchestrator.routine_manager") as logs:
            await fire_step_ha_action(_step())

        assert fake.service_calls == []
        assert _checks("routine", "unavailable") == before + 1
        assert f"[ROUTINE] HA action skipped for step lights (turn_on): {LAMP} is unavailable in HA" in logs.text
        assert "[ROUTINE] HA action: " not in logs.text  # no success line
        assert SECRET_NAME not in logs.text

    async def test_live_light_runs(self, routine_ha):
        _, fake = routine_ha
        fake.states = [_state(LAMP, "off")]
        with capture_logs("orchestrator.routine_manager") as logs:
            await fire_step_ha_action(_step())
        assert [p for p, _ in fake.service_calls] == ["/api/services/light/turn_on"]
        assert f"[ROUTINE] HA action: turn_on on {LAMP}" in logs.text


# ---------------------------------------------------------------------------
# Wind-down scenes
# ---------------------------------------------------------------------------


class TestWindDownScenes:
    def test_configured_scenes_pre_created_at_startup(self, delivery_reset_shared):
        """Once a night + a restart on every deploy: the first failure must not
        be a brand-new series that increase() can't see."""
        scene = "scene.zz_test_seed_only"
        with patch.object(shared, "WIND_DOWN_SCENE", f"{scene},switch.zz_not_a_scene"):
            jobs_winddown.seed_scene_metrics()
        seen = {
            (smp.labels["scene"], smp.labels["result"])
            for fam in WIND_DOWN_SCENE_RESULT.collect()
            for smp in fam.samples
            if smp.name.endswith("_total")
        }
        assert {(scene, r) for r in jobs_winddown.SCENE_RESULTS} <= seen
        assert not any(sc == "switch.zz_not_a_scene" for sc, _ in seen)

    async def test_offline_scene_skipped_others_run(self, delivery_reset_shared, ha_voice_ha_client):
        client, fake = await ha_voice_ha_client([_state(SCENE_DEAD, "unavailable"), _state(SCENE_LIVE, "unknown")])
        before_offline = metric_value(WIND_DOWN_SCENE_RESULT, scene=SCENE_DEAD, result="offline")
        before_ok = metric_value(WIND_DOWN_SCENE_RESULT, scene=SCENE_LIVE, result="ok")
        before_check = _checks("winddown", "unavailable")

        with (
            patch.object(shared, "WIND_DOWN_SCENE", f"{SCENE_DEAD},{SCENE_LIVE}"),
            patch.object(shared, "ha_client", client),
            patch.object(jobs_winddown, "WIND_DOWN_DIM_LAST_RUN"),
            capture_logs("orchestrator.jobs_winddown") as logs,
        ):
            await jobs_winddown.wind_down_dim()

        assert [(p, d["entity_id"]) for p, d in fake.service_calls] == [("/api/services/scene/turn_on", SCENE_LIVE)]
        assert metric_value(WIND_DOWN_SCENE_RESULT, scene=SCENE_DEAD, result="offline") == before_offline + 1
        assert metric_value(WIND_DOWN_SCENE_RESULT, scene=SCENE_DEAD, result="ok") == 0
        assert metric_value(WIND_DOWN_SCENE_RESULT, scene=SCENE_LIVE, result="ok") == before_ok + 1
        assert _checks("winddown", "unavailable") == before_check + 1
        assert f"[WIND_DOWN] Scene skipped: {SCENE_DEAD} is unavailable in HA" in logs.text
        assert f"Scene activated: {SCENE_DEAD}" not in logs.text
        assert SECRET_NAME not in logs.text
