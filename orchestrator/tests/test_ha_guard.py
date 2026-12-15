"""Shared Home Assistant guard (ha_guard.check_ha_call) and the paths that
must use it besides the chat tool:

- ``check_ha_call`` — domain, deny list, service allow-list, targeting keys,
  play_media / join argument checks;
- the legacy NLP path ``HomeAssistantClient.execute_command`` (fast path and
  ``POST /api/ha/command`` text) — refused calls never reach HA;
- ``GET /api/ha/entities`` hides denied + unlisted-domain entities;
- ``POST /api/ha/command`` structured body is guarded;
- ``play_media`` plays only a saved media preset (by name or its own id) or
  Jess's own audio; any other media-source id / URL never reaches HA
  (made-up ids: the module tests are in ``test_media_presets.py``);
- device-setting entities (HA entity_category config / diagnostic, or a
  camera/motion/LED-style name when the registry is unreadable) are refused on
  the chat and NLP paths, hidden from the tool schema, and still allowed on
  the structured dashboard call.
- ``HomeAssistantClient.call_service``'s own entity id / service format check
  (the only check internal callers get) refuses before any HTTP request.
"""

import json
import logging

import pytest

from orchestrator import api_routes, ha_guard, ha_registry, media_presets, shared, tool_handlers
from orchestrator.fast_path import is_fast_path_eligible, try_fast_path
from orchestrator.ha_guard import check_ha_call, ha_device_setting
from orchestrator.ha_integration import Entity, ExecutionResult, HomeAssistantClient
from orchestrator.metrics import HA_CALL_REFUSED, HA_DEVICE_SETTING_REFUSED, HA_PLAY_MEDIA_TOTAL
from orchestrator.schemas import HACommandRequest
from orchestrator.tests._helpers import metric_value
from orchestrator.tests.fixtures_ha_voice import EntityStub
from orchestrator.tool_definitions import format_ha_entity_listing

PLUG = "switch.helios_test_plug"

# Made-up preset ids (public repo): never a real station uuid or file.
RAIN_ID = "media-source://radio_browser/00000000-0000-4000-8000-000000000001"
NIGHT_ID = "media-source://media_source/local/night_test.mp3"
PRESETS_YAML = f"""presets:
  - name: Rain
    media_content_id: {RAIN_ID}
  - name: Night music
    media_content_id: {NIGHT_ID}
    media_content_type: audio/mpeg
"""

STATES = [
    ("light.kitchen", "Kitchen"),
    ("switch.office_desk", "Office Desk"),
    (PLUG, "Helios Plug"),
    ("switch.router_power", "Router Power"),
    ("lock.front_door", "Front Door"),
    ("cover.garage_door", "Garage Door"),
    ("media_player.living_room_speaker", "Living Room Speaker"),
    ("media_player.blocked_speaker", "Blocked Speaker"),
    ("vacuum.robo", "Robo"),
    ("switch.porch_cam_power_save", "Porch Cam Power Save"),
    ("switch.porch_widget_toggle", "Porch Widget Toggle"),
    ("switch.porch_flood", "Porch Flood"),
]

# Registry categories as ha_registry.get_registry_meta would return them.
REGISTRY = {
    "light.kitchen": {"area": "Kitchen", "category": None, "hidden": False},
    "switch.office_desk": {"area": "Office", "category": None, "hidden": False},
    "switch.porch_cam_power_save": {"area": "Porch", "category": None, "hidden": False},
    "switch.porch_flood": {"area": "Porch", "category": None, "hidden": False},
    "switch.porch_widget_toggle": {"area": "Porch", "category": "config", "hidden": False},
    "switch.desk_plug_status_report": {"area": None, "category": "diagnostic", "hidden": False},
}


@pytest.fixture
def registry(monkeypatch):
    """Registry readable: categories come from it."""
    monkeypatch.setattr(ha_registry, "_cache", dict(REGISTRY))


@pytest.fixture(autouse=True)
def _deny_defaults(monkeypatch, tmp_path):
    presets = tmp_path / "media_presets.yaml"
    presets.write_text(PRESETS_YAML)
    monkeypatch.setattr(media_presets, "PRESETS_PATH", str(presets))
    monkeypatch.setattr(media_presets, "_cache", None)
    monkeypatch.setattr(shared, "HA_TOOL_DENY_ENTITIES", "switch.router_*,media_player.blocked_speaker")
    monkeypatch.setattr(shared, "HELIOS_PLUG_ENTITY", PLUG)
    monkeypatch.setattr(shared, "FOCUS_AUDIO_LOFI_URL", "https://stream.example/lofi.mp3", raising=False)
    monkeypatch.setattr(shared, "FOCUS_AUDIO_COFFEE_URL", "", raising=False)
    monkeypatch.setattr(ha_guard.settings, "orchestrator_url", "http://10.0.0.248:8888")

    async def _no_registry(url, token):
        return {}

    monkeypatch.setattr(api_routes, "get_registry_meta", _no_registry)


@pytest.fixture
async def client(ha_voice_ha_client):
    """A real HomeAssistantClient over STATES; ``fake.service_calls`` lists what reached HA."""
    return await ha_voice_ha_client(STATES)


# ---------------------------------------------------------------------------
# check_ha_call
# ---------------------------------------------------------------------------


class TestCheckHaCall:
    def test_allowed_call_passes_and_strips_targeting(self):
        refusal, data = check_ha_call(
            "light.kitchen", "turn_on", {"brightness": 128, "entity_id": "lock.front_door", "area_id": "x"}
        )
        assert refusal is None
        assert data == {"brightness": 128}

    @pytest.mark.parametrize(
        "entity_id,service,needle",
        [
            ("vacuum.robo", "turn_on", "domain can't be controlled"),
            ("sensor.x", "turn_on", "domain can't be controlled"),
            (PLUG, "turn_off", "can't be controlled from chat"),
            ("light.helios_test_plug", "turn_off", "can't be controlled from chat"),
            ("switch.router_power", "turn_off", "can't be controlled from chat"),
            ("lock.front_door", "unlock", "confirmation step"),
            ("cover.garage_door", "open_cover", "confirmation step"),
            ("scene.x", "apply", "isn't available"),
            ("light.kitchen", "turn_on\n", "must look like"),
            ("light.kitchen; rm", "turn_on", "must look like"),
            pytest.param("light.kitchen\n", "turn_on", "must look like", id="entity-trailing-newline"),
            pytest.param("l" * 65 + ".kitchen", "turn_on", "must look like", id="domain-too-long"),
            # 64 is the domain bound: passes the format check, then the domain
            # allow-list refuses it.
            pytest.param("l" * 64 + ".kitchen", "turn_on", "domain can't be controlled", id="domain-64-chars"),
        ],
    )
    def test_refusals(self, entity_id, service, needle):
        refusal, data = check_ha_call(entity_id, service, {})
        assert refusal and needle in refusal
        assert data == {}

    def test_non_dict_data_refused(self):
        refusal, _ = check_ha_call("light.kitchen", "turn_on", ["x"])
        assert "must be an object" in refusal

    @pytest.mark.parametrize(
        "media_id",
        [
            RAIN_ID,
            NIGHT_ID,
            "https://stream.example/lofi.mp3",
            "http://10.0.0.248:8888/api/audio/abc123.wav",
            "http://10.0.0.248:8888/api/audio/3f9a1c2e.mp3",
            # secrets.token_urlsafe(18) one-clip names (reminder_manager)
            "http://10.0.0.248:8888/api/audio/Ab3_-x9Kq2LmN0pQr7StUv8w.wav",
            # a one-clip token can start with "s-": still 24 chars, not s-+24
            "http://10.0.0.248:8888/api/audio/s-3_-x9Kq2LmN0pQr7StUv8w.wav",
            "http://10.0.0.248:8888/api/audio/s-short.wav",
        ],
    )
    def test_play_media_allowed(self, media_id):
        refusal, data = check_ha_call(
            "media_player.living_room_speaker",
            "play_media",
            {"media_content_id": media_id, "media_content_type": "music"},
        )
        assert refusal is None
        assert data["media_content_id"] == media_id

    @pytest.mark.parametrize(
        "media_id",
        [
            "http://10.0.0.1/admin",
            "https://evil.example/x.mp3",
            "http://10.0.0.248:8888/api/audio/../health",
            # encoded traversal / a second segment / not a bare filename
            "http://10.0.0.248:8888/api/audio/%2e%2e%2fhealth",
            "http://10.0.0.248:8888/api/audio/%2E%2E%2Fmemory%2Flearned",
            "http://10.0.0.248:8888/api/audio/a.wav%2f..%2f..%2fhealth",
            "http://10.0.0.248:8888/api/audio/%252e%252e%252fhealth",
            "http://10.0.0.248:8888/api/audio/a.wav/x",
            "http://10.0.0.248:8888/api/audio/a.wav?x=1",
            "http://10.0.0.248:8888/api/audio/a.wav#x",
            "http://10.0.0.248:8888/api/audio/a.wav%00",
            "http://10.0.0.248:8888/api/audio/a%5cb.wav",
            "http://10.0.0.248:8888/api/audio/",
            "http://10.0.0.248:8888/api/audio/.",
            "http://10.0.0.248:8888/api/audiox/a.wav",
            "http://10.0.0.248:8888.evil.example/api/audio/a.wav",
            # a live voice-satellite reply stream (audio_stream.py) is never replayable
            "http://10.0.0.248:8888/api/audio/s-Ab3_-x9Kq2LmN0pQr7StUv8w.wav",
            "http://10.0.0.248:8888/api/audio/s-------------------------.wav",
            "file:///etc/passwd",
            "media-source://tts/cloud?message=hi",
            "media-source://camera/camera.front",
            "media-source://",
            "media-source://media_source/local/../../../etc/passwd",
            # well-formed but not a saved preset: the model made it up
            "media-source://radio_browser/abc",
            "media-source://radio_browser/00000000-0000-4000-8000-000000000002",
            "media-source://media_source/local/song.mp3",
            RAIN_ID + "/x",
            "https://stream.example/lofi.mp3?x=1",
            "",
            None,
            123,
        ],
    )
    def test_play_media_refused(self, media_id):
        data = {"media_content_type": "music"}
        if media_id is not None:
            data["media_content_id"] = media_id
        refusal, _ = check_ha_call("media_player.living_room_speaker", "play_media", data)
        assert refusal and refusal.startswith("Failed:")

    def test_play_media_drops_other_keys(self):
        refusal, data = check_ha_call(
            "media_player.living_room_speaker",
            "play_media",
            {
                "media_content_id": RAIN_ID,
                "media_content_type": "music",
                "media": {"media_content_id": "http://attacker/x"},
                "extra": {"thumb": "http://attacker/t.png"},
                "announce": True,
            },
        )
        assert refusal is None
        assert set(data) == {"media_content_id", "media_content_type", "announce"}

    @pytest.mark.parametrize(
        "data,expected_id,expected_type",
        [
            ({"preset": "Rain"}, RAIN_ID, "music"),
            ({"preset": "rain", "media_content_type": "video"}, RAIN_ID, "music"),
            # the model's own words for a preset: whole-word match, one hit
            ({"preset": "rain sounds"}, RAIN_ID, "music"),
            ({"preset": "night"}, NIGHT_ID, "audio/mpeg"),
            # a preset name sent as the media id
            ({"media_content_id": "Night Music"}, NIGHT_ID, "audio/mpeg"),
            # preset wins over a made-up id sent alongside it
            ({"preset": "Rain", "media_content_id": "media-source://radio_browser/abc"}, RAIN_ID, "music"),
        ],
    )
    def test_play_media_preset_resolves(self, data, expected_id, expected_type):
        before = metric_value(HA_PLAY_MEDIA_TOTAL, result="preset")
        refusal, out = check_ha_call("media_player.living_room_speaker", "play_media", data)
        assert refusal is None
        assert out == {"media_content_id": expected_id, "media_content_type": expected_type}
        assert metric_value(HA_PLAY_MEDIA_TOTAL, result="preset") == before + 1

    @pytest.mark.parametrize("asked", ["thunderstorm", "jazz", "white noise"])
    def test_play_media_unknown_preset_lists_the_real_ones(self, asked):
        before = metric_value(HA_PLAY_MEDIA_TOTAL, result="unknown")
        refusal, out = check_ha_call("media_player.living_room_speaker", "play_media", {"preset": asked})
        assert out == {}
        assert refusal.startswith("Failed:") and refusal.endswith("Nothing was changed.")
        assert '"Night music", "Rain"' in refusal
        assert "make up" in refusal
        assert metric_value(HA_PLAY_MEDIA_TOTAL, result="unknown") == before + 1

    @pytest.mark.parametrize(
        "data",
        [
            {"preset": "https://evil.example/rain.mp3"},
            {"preset": "media-source://radio_browser/rain"},
            {"preset": "radio_browser/rain"},
            {"media_content_id": "https://stream.example/" + "a" * 2048},
            {"preset": 7},
            {"preset": ["Rain"]},
            {"preset": "x" * 65},
        ],
    )
    def test_play_media_id_in_the_preset_slot_is_a_made_up_id(self, data):
        before = metric_value(HA_PLAY_MEDIA_TOTAL, result="raw_refused")
        refusal, out = check_ha_call("media_player.living_room_speaker", "play_media", data)
        assert refusal.startswith("Failed: That isn't a preset.") and out == {}
        assert metric_value(HA_PLAY_MEDIA_TOTAL, result="raw_refused") == before + 1

    def test_play_media_made_up_id_lists_presets(self):
        before = metric_value(HA_PLAY_MEDIA_TOTAL, result="raw_refused")
        refusal, _ = check_ha_call(
            "media_player.living_room_speaker",
            "play_media",
            {"media_content_id": "media-source://radio_browser/00000000-0000-4000-8000-0000000000ff"},
        )
        assert refusal.startswith("Failed: That isn't a preset.")
        assert '"Night music", "Rain"' in refusal
        assert metric_value(HA_PLAY_MEDIA_TOTAL, result="raw_refused") == before + 1

    @pytest.mark.parametrize(
        "data",
        [
            {"preset": "Rain"},
            {"media_content_id": "media-source://radio_browser/abc"},
            {"media_content_id": "https://evil.example/x.mp3"},
        ],
    )
    def test_play_media_with_no_presets_says_nothing_to_play(self, monkeypatch, tmp_path, data):
        monkeypatch.setattr(media_presets, "PRESETS_PATH", str(tmp_path / "missing.yaml"))
        before = metric_value(HA_PLAY_MEDIA_TOTAL, result="none_configured")
        refusal, out = check_ha_call("media_player.living_room_speaker", "play_media", data)
        assert out == {}
        assert "no sound or music presets are set up" in refusal
        assert "Settings → Media presets" in refusal
        assert metric_value(HA_PLAY_MEDIA_TOTAL, result="none_configured") == before + 1

    def test_play_media_jess_audio_still_plays_without_presets(self, monkeypatch, tmp_path):
        monkeypatch.setattr(media_presets, "PRESETS_PATH", str(tmp_path / "missing.yaml"))
        before = metric_value(HA_PLAY_MEDIA_TOTAL, result="jess_audio")
        refusal, _ = check_ha_call(
            "media_player.living_room_speaker", "play_media", {"media_content_id": "https://stream.example/lofi.mp3"}
        )
        assert refusal is None
        assert metric_value(HA_PLAY_MEDIA_TOTAL, result="jess_audio") == before + 1

    def test_play_media_raw_preset_id_gets_the_preset_type(self):
        refusal, out = check_ha_call("media_player.living_room_speaker", "play_media", {"media_content_id": NIGHT_ID})
        assert refusal is None
        assert out == {"media_content_id": NIGHT_ID, "media_content_type": "audio/mpeg"}

    @pytest.mark.parametrize(
        "media_id", ["/api/audio/rain.mp3", "radio_browser/rain", "rain.mp3", "media_source/night"]
    )
    def test_play_media_path_like_id_never_matches_a_preset_by_its_words(self, media_id):
        refusal, out = check_ha_call("media_player.living_room_speaker", "play_media", {"media_content_id": media_id})
        assert refusal.startswith("Failed: That isn't a preset.") and out == {}

    @pytest.mark.parametrize(
        "data", [{}, {"media_content_id": None}, {"media_content_id": 5}, {"media_content_type": "music"}]
    )
    def test_play_media_with_nothing_to_play_is_counted(self, data):
        before = metric_value(HA_PLAY_MEDIA_TOTAL, result="missing")
        refusal, _ = check_ha_call("media_player.living_room_speaker", "play_media", data)
        assert refusal.startswith("Failed: play_media needs data")
        assert metric_value(HA_PLAY_MEDIA_TOTAL, result="missing") == before + 1

    def test_play_media_operator_focus_stream_may_be_a_media_source_id(self, monkeypatch):
        focus = "media-source://radio_browser/00000000-0000-4000-8000-0000000000aa"
        monkeypatch.setattr(shared, "FOCUS_AUDIO_COFFEE_URL", focus, raising=False)
        refusal, _ = check_ha_call("media_player.living_room_speaker", "play_media", {"media_content_id": focus})
        assert refusal is None

    def test_play_media_decision_log_is_content_free(self, caplog):
        with caplog.at_level(logging.INFO, logger="orchestrator.ha_guard"):
            check_ha_call("media_player.living_room_speaker", "play_media", {"preset": "night"})
            check_ha_call("media_player.living_room_speaker", "play_media", {"preset": "Lullaby for Sam"})
        assert "[HA] play_media: result=preset preset_index=1 presets=2" in caplog.text
        assert "[HA] play_media: result=unknown preset_index=- presets=2" in caplog.text
        for secret in ("Night", "night", NIGHT_ID, "Lullaby", "Sam"):
            assert secret not in caplog.text

    def test_join_drops_other_keys(self):
        refusal, data = check_ha_call(
            "media_player.living_room_speaker", "join", {"group_members": ["media_player.k"], "x": 1}
        )
        assert refusal is None and data == {"group_members": ["media_player.k"]}

    def test_mixed_case_helios_plug_still_denied(self, monkeypatch):
        monkeypatch.setattr(shared, "HELIOS_PLUG_ENTITY", "switch.Helios_Test_Plug")
        refusal, _ = check_ha_call(PLUG, "turn_off", {})
        assert refusal and "can't be controlled" in refusal

    def test_play_media_clip_rule_with_trailing_slash_base(self, monkeypatch):
        # The clip segment is sliced off the rstripped base: a configured
        # "…:8888/" still accepts a clip URL and still checks its segment.
        monkeypatch.setattr(ha_guard.settings, "orchestrator_url", "http://10.0.0.248:8888/")
        speaker = "media_player.living_room_speaker"
        ok = "http://10.0.0.248:8888/api/audio/3f9a1c2e.wav"
        refusal, _ = check_ha_call(speaker, "play_media", {"media_content_id": ok, "media_content_type": "music"})
        assert refusal is None
        for bad in ("http://10.0.0.248:8888/api/audio/%2e%2e%2fhealth", "http://10.0.0.248:8888//api/audio/a.wav"):
            refusal, _ = check_ha_call(speaker, "play_media", {"media_content_id": bad, "media_content_type": "music"})
            assert refusal and refusal.startswith("Failed:"), bad

    def test_play_media_ignores_unset_stream_url(self, monkeypatch):
        monkeypatch.setattr(ha_guard.settings, "orchestrator_url", "")
        refusal, _ = check_ha_call("media_player.living_room_speaker", "play_media", {"media_content_id": ""})
        assert refusal
        refusal, _ = check_ha_call(
            "media_player.living_room_speaker", "play_media", {"media_content_id": "/api/audio/a.wav"}
        )
        assert refusal

    def test_join_allowed_members(self):
        refusal, data = check_ha_call(
            "media_player.living_room_speaker", "join", {"group_members": ["media_player.kitchen"]}
        )
        assert refusal is None
        assert data["group_members"] == ["media_player.kitchen"]

    def test_join_string_member_normalised(self):
        refusal, data = check_ha_call(
            "media_player.living_room_speaker", "join", {"group_members": "media_player.kitchen"}
        )
        assert refusal is None
        assert data["group_members"] == ["media_player.kitchen"]

    @pytest.mark.parametrize(
        "members",
        [
            ["media_player.blocked_speaker"],
            ["switch.office_desk"],
            [PLUG],
            ["media_player.ok", "light.kitchen"],
            ["media_player.bad id"],
            pytest.param(["media_player.kitchen\n"], id="member-trailing-newline"),
            [],
            None,
            [1],
            [f"media_player.s{i}" for i in range(17)],
        ],
    )
    def test_join_refused(self, members):
        data = {} if members is None else {"group_members": members}
        refusal, _ = check_ha_call("media_player.living_room_speaker", "join", data)
        assert refusal and "join" in refusal


# ---------------------------------------------------------------------------
# Legacy NLP path
# ---------------------------------------------------------------------------


class TestLegacyNlpPath:
    async def test_allowed_command_posts(self, client):
        c, fake = client
        result = await c.execute_command("turn on the kitchen")
        assert result.success
        assert fake.service_calls == [("/api/services/light/turn_on", {"entity_id": "light.kitchen"})]

    @pytest.mark.parametrize(
        "text",
        [
            "unlock the front door",
            "open the garage door",
            "turn off helios plug",
            "turn off router power",
            "turn on robo",
        ],
    )
    async def test_refused_commands_never_reach_ha(self, client, text):
        c, fake = client
        result = await c.execute_command(text)
        assert not result.success
        assert fake.service_calls == []

    async def test_unlock_counted_with_guard_wording(self, client):

        c, fake = client
        before = metric_value(HA_CALL_REFUSED, path="nlp")
        result = await c.execute_command("unlock the front door")
        assert "confirmation step" in result.message
        assert metric_value(HA_CALL_REFUSED, path="nlp") == before + 1
        assert fake.service_calls == []

    async def test_lock_still_works(self, client):
        c, fake = client
        result = await c.execute_command("lock the front door")
        assert result.success
        assert fake.service_calls == [("/api/services/lock/lock", {"entity_id": "lock.front_door"})]

    async def test_compound_command_refuses_only_denied_part(self, client):
        c, fake = client
        result = await c.execute_command("turn on the kitchen and turn off helios plug")
        assert not result.success
        assert fake.service_calls == [("/api/services/light/turn_on", {"entity_id": "light.kitchen"})]

    def test_service_map_has_no_unlock_or_open(self):
        c = HomeAssistantClient(url="http://ha.test", token="t")
        assert c._get_service_for_action("unlock", "lock") is None
        assert c._get_service_for_action("open_cover", "cover") is None


# ---------------------------------------------------------------------------
# /api/ha/entities + /api/ha/command
# ---------------------------------------------------------------------------


class TestRoutes:
    async def test_entities_hides_denied_and_unlisted(self, client, monkeypatch):
        c, _ = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        out = await api_routes.list_ha_entities()
        ids = {e["entity_id"] for ents in out["controllable"].values() for e in ents}
        assert "light.kitchen" in ids and "media_player.living_room_speaker" in ids
        assert not ids & {PLUG, "switch.router_power", "media_player.blocked_speaker", "vacuum.robo"}
        assert "vacuum" not in out["controllable"]
        assert out["total"] == len(ids)

    async def test_structured_command_allowed(self, client, monkeypatch):
        c, fake = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        out = await api_routes.execute_ha_command(
            HACommandRequest(entity_id="light.kitchen", service="turn_on", data={"brightness": 10, "entity_id": PLUG})
        )
        assert out["ok"] is True and "success" not in out
        assert fake.service_calls == [("/api/services/light/turn_on", {"entity_id": "light.kitchen", "brightness": 10})]

    @pytest.mark.parametrize(
        "entity_id,service",
        [(PLUG, "turn_off"), ("lock.front_door", "unlock"), ("vacuum.robo", "start"), ("light.kitchen", "x.y")],
    )
    async def test_structured_command_refused(self, client, monkeypatch, entity_id, service):
        c, fake = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        resp = await api_routes.execute_ha_command(HACommandRequest(entity_id=entity_id, service=service))
        assert resp.status_code == 403
        body = json.loads(resp.body)
        assert body["ok"] is False and body["error"].startswith("Failed:")
        assert fake.service_calls == []

    async def test_structured_command_ha_failure_is_generic_502(self, client, monkeypatch):
        c, fake = client

        async def boom(*a, **k):

            return ExecutionResult(
                success=False, action="x", entity_id="light.kitchen", message="HTTP 500: secret body"
            )

        monkeypatch.setattr(c, "call_service", boom)
        monkeypatch.setattr(api_routes, "ha_client", c)
        resp = await api_routes.execute_ha_command(HACommandRequest(entity_id="light.kitchen", service="turn_on"))
        assert resp.status_code == 502
        assert json.loads(resp.body) == {"ok": False, "error": "Home Assistant call failed"}

    async def test_text_command_refused(self, client, monkeypatch):
        c, fake = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        out = await api_routes.execute_ha_command(HACommandRequest(command="unlock the front door"))
        assert out["ok"] is False
        assert fake.service_calls == []

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"command": "turn on kitchen", "entity_id": "light.kitchen", "service": "turn_on"},
            {"entity_id": "light.kitchen"},
            {"service": "turn_on"},
            {"command": ""},
            {"entity_id": "light.kitchen", "service": "turn_on", "data": {f"k{i}": i for i in range(33)}},
        ],
    )
    def test_request_shape_validation(self, body):
        with pytest.raises(ValueError):
            HACommandRequest(**body)

    async def test_structured_refusal_counted_on_api_path(self, client, monkeypatch):

        c, _ = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        before = metric_value(HA_CALL_REFUSED, path="api")
        await api_routes.execute_ha_command(HACommandRequest(entity_id=PLUG, service="turn_off"))
        assert metric_value(HA_CALL_REFUSED, path="api") == before + 1

    async def test_structured_play_media_arbitrary_url_refused(self, client, monkeypatch):
        c, fake = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        resp = await api_routes.execute_ha_command(
            HACommandRequest(
                entity_id="media_player.living_room_speaker",
                service="play_media",
                data={"media_content_id": "http://10.0.0.1/admin", "media_content_type": "music"},
            )
        )
        assert resp.status_code == 403
        assert fake.service_calls == []

    async def test_text_command_allowed_shape(self, client, monkeypatch):
        c, fake = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        out = await api_routes.execute_ha_command(HACommandRequest(command="turn on the kitchen"))
        assert out["ok"] is True
        assert set(out) == {"ok", "action", "entity_id", "message"}
        assert fake.service_calls == [("/api/services/light/turn_on", {"entity_id": "light.kitchen"})]


# ---------------------------------------------------------------------------
# Chat tool path (tool_handlers.tool_home_assistant)
# ---------------------------------------------------------------------------


class TestToolPath:
    @pytest.fixture
    def tool_client(self, client, monkeypatch):

        c, fake = client
        monkeypatch.setattr(tool_handlers, "ha_client", c)
        return tool_handlers, fake

    async def test_refusal_counted_on_tool_path_only(self, tool_client):

        th, fake = tool_client
        before = {p: metric_value(HA_CALL_REFUSED, path=p) for p in ("tool", "nlp", "api")}
        out = await th.tool_home_assistant("lock.front_door", "unlock")
        assert "confirmation step" in out
        after = {p: metric_value(HA_CALL_REFUSED, path=p) for p in ("tool", "nlp", "api")}
        assert after == {**before, "tool": before["tool"] + 1}
        assert fake.service_calls == []

    async def test_play_media_drops_bypass_keys_end_to_end(self, tool_client):
        th, fake = tool_client
        await th.tool_home_assistant(
            "media_player.living_room_speaker",
            "play_media",
            {
                "media_content_id": RAIN_ID,
                "media_content_type": "music",
                "media": {"media_content_id": "http://attacker/x"},
                "extra": {"thumb": "http://attacker/t.png"},
                "entity_id": PLUG,
            },
        )
        assert len(fake.service_calls) == 1
        path, body = fake.service_calls[0]
        assert path == "/api/services/media_player/play_media"
        assert body == {
            "entity_id": "media_player.living_room_speaker",
            "media_content_id": RAIN_ID,
            "media_content_type": "music",
        }

    async def test_play_media_arbitrary_url_never_reaches_ha(self, tool_client):
        th, fake = tool_client
        out = await th.tool_home_assistant(
            "media_player.living_room_speaker",
            "play_media",
            {"media_content_id": "https://evil.example/x.mp3", "media_content_type": "music"},
        )
        assert out.startswith("Failed:")
        assert fake.service_calls == []

    async def test_play_media_preset_reaches_ha_as_the_saved_id(self, tool_client):
        th, fake = tool_client
        out = await th.tool_home_assistant(
            "media_player.living_room_speaker", "play_media", {"preset": "rain", "entity_id": PLUG}
        )
        assert not out.startswith("Failed:")
        assert fake.service_calls == [
            (
                "/api/services/media_player/play_media",
                {
                    "entity_id": "media_player.living_room_speaker",
                    "media_content_id": RAIN_ID,
                    "media_content_type": "music",
                },
            )
        ]

    async def test_play_media_made_up_station_never_reaches_ha(self, tool_client):
        # 2026-12-13: three invented radio_browser ids, each an HA 500.
        th, fake = tool_client
        out = await th.tool_home_assistant(
            "media_player.living_room_speaker",
            "play_media",
            {"media_content_id": "media-source://radio_browser/meditation-sleep-123", "media_content_type": "music"},
        )
        assert out.startswith("Failed:") and '"Rain"' in out
        assert fake.service_calls == []

    async def test_join_with_denied_member_never_reaches_ha(self, tool_client):
        th, fake = tool_client
        out = await th.tool_home_assistant(
            "media_player.living_room_speaker", "join", {"group_members": ["media_player.blocked_speaker"]}
        )
        assert out.startswith("Failed:")
        assert fake.service_calls == []


# ---------------------------------------------------------------------------
# Fast path (fast_path.try_fast_path) on top of the guarded NLP path
# ---------------------------------------------------------------------------


class TestFastPath:
    @pytest.mark.parametrize("text", ["turn off helios plug", "unlock the front door", "turn on robo"])
    async def test_guard_refusal_falls_through(self, client, text):

        c, fake = client
        # Must actually get as far as the guard, not be filtered out earlier.
        assert is_fast_path_eligible(text) and c.parse_command(text)
        result = await try_fast_path(text, c)
        assert result.handled is False
        assert result.response_text == ""
        assert fake.service_calls == []

    async def test_allowed_command_handled(self, client):

        c, fake = client
        result = await try_fast_path("turn on the kitchen", c)
        assert result.handled is True
        assert fake.service_calls == [("/api/services/light/turn_on", {"entity_id": "light.kitchen"})]

    async def test_failure_log_does_not_carry_result_message(self, client, caplog):
        """The fall-through log must not include result.message (it can quote
        the user's text or the guard's refusal)."""

        c, _ = client
        with caplog.at_level(logging.INFO, logger="orchestrator.fast_path"):
            result = await try_fast_path("turn on zzqxsecretthing", c)
        assert c.parse_command("turn on zzqxsecretthing")
        assert result.handled is False
        fell = [r.getMessage() for r in caplog.records if "falling through" in r.getMessage()]
        assert fell, "expected a fall-through log line"
        assert all("zzqxsecretthing" not in m and "Could not" not in m for m in fell)


# ---------------------------------------------------------------------------
# Device-setting entities (entity_category config / diagnostic)
# ---------------------------------------------------------------------------


class TestDeviceSettings:
    def test_registry_category_decides(self, registry):
        assert ha_guard.device_setting_reason("switch.porch_widget_toggle") == "registry"
        assert ha_guard.device_setting_reason("switch.desk_plug_status_report") == "registry"
        assert ha_guard.device_setting_reason("switch.office_desk") is None

    def test_name_match_applies_even_with_uncategorised_registry_entry(self, registry):
        # Many camera integrations ship their enable/motion switches with no
        # entity_category: the name check still refuses them.
        assert ha_guard.device_setting_reason("switch.porch_cam_power_save") == "name"

    @pytest.mark.parametrize(
        "entity_id",
        [
            "switch.porch_camera_enabled",
            "switch.porchcamera",
            "switch.cameras",
            "switch.cam1_power",
            "switch.frontcam",
            "switch.hall_motion_detection",
            "switch.yard_cam_privacy_mode",
            "switch.garage_recordings",
            "switch.plug_leds",
            "light.desk_plug_status_light",
            "switch.door_push_notifications",
            "switch.yard_ir_mode",
            "switch.doorbell_chime",
        ],
    )
    def test_name_match(self, entity_id):
        assert ha_device_setting(entity_id)

    @pytest.mark.parametrize(
        "entity_id",
        [
            "switch.office_desk",
            "light.kitchen",
            "switch.porch_flood",
            "fan.bedroom",
            "light.led_strip",
            "media_player.record_player",
        ],
    )
    def test_name_match_leaves_ordinary_entities(self, entity_id):
        assert not ha_device_setting(entity_id)

    def test_scene_or_group_with_device_setting_member(self, monkeypatch, registry):

        ents = {
            "scene.away": Entity(
                "scene.away", "scene", "Away", "x", {"entity_id": ["light.kitchen", "switch.porch_widget_toggle"]}
            ),
            "scene.evening": Entity("scene.evening", "scene", "Evening", "x", {"entity_id": ["light.kitchen"]}),
        }

        monkeypatch.setattr(shared, "ha_client", EntityStub(ents.values()))
        assert ha_guard.device_setting_reason("scene.away") == "member"
        assert ha_guard.device_setting_reason("scene.evening") is None
        assert check_ha_call("scene.away", "turn_on")[0]
        assert check_ha_call("scene.evening", "turn_on")[0] is None

    def test_guard_refuses_by_default_allows_for_dashboard(self, registry):
        refusal, _ = check_ha_call("switch.porch_widget_toggle", "turn_off")
        assert refusal and ha_guard.DEVICE_SETTING_REFUSAL in refusal and "Nothing was changed" in refusal
        assert "dashboard" not in refusal.lower()
        refusal, data = check_ha_call("switch.porch_widget_toggle", "turn_off", {}, allow_device_settings=True)
        assert refusal is None and data == {}

    def test_dashboard_flag_allows_name_matched_entity(self):
        assert check_ha_call("switch.porch_camera_enabled", "turn_on", allow_device_settings=True)[0] is None

    async def test_registry_change_invalidates_tool_schema(self, monkeypatch):
        async def fetch(url, token):
            return dict(REGISTRY)

        monkeypatch.setattr(ha_registry, "_fetch", fetch)
        monkeypatch.setattr(shared, "_ha_tool_cache", {"stale": True})
        await ha_registry.get_registry_meta("http://ha.test:8123", "t")
        assert shared._ha_tool_cache is None

    def test_dashboard_flag_does_not_bypass_other_checks(self, registry):
        assert check_ha_call(PLUG, "turn_off", allow_device_settings=True)[0]
        assert check_ha_call("lock.front_door", "unlock", allow_device_settings=True)[0]

    async def test_tool_path_refuses_and_never_reaches_ha(self, client, registry, monkeypatch):

        c, fake = client
        monkeypatch.setattr(tool_handlers, "ha_client", c)
        before = metric_value(HA_CALL_REFUSED, path="tool")
        before_src = metric_value(HA_DEVICE_SETTING_REFUSED, path="tool", source="registry")
        out = await tool_handlers.tool_home_assistant("switch.porch_widget_toggle", "turn_off")
        assert ha_guard.DEVICE_SETTING_REFUSAL in out
        assert fake.service_calls == []
        assert metric_value(HA_CALL_REFUSED, path="tool") == before + 1
        assert metric_value(HA_DEVICE_SETTING_REFUSED, path="tool", source="registry") == before_src + 1

    async def test_other_refusals_not_counted_as_device_setting(self, client, monkeypatch):

        c, _ = client
        monkeypatch.setattr(tool_handlers, "ha_client", c)
        before = {s: metric_value(HA_DEVICE_SETTING_REFUSED, path="tool", source=s) for s in ("registry", "name")}
        # Denied by name pattern *and* the deny list: the deny list fires first.
        monkeypatch.setattr(shared, "HA_TOOL_DENY_ENTITIES", "switch.porch_cam_*")
        await tool_handlers.tool_home_assistant("switch.porch_cam_power_save", "turn_off")
        after = {s: metric_value(HA_DEVICE_SETTING_REFUSED, path="tool", source=s) for s in ("registry", "name")}
        assert after == before

    async def test_refusal_log_only_for_known_entities(self, client, monkeypatch, caplog):

        c, _ = client
        monkeypatch.setattr(tool_handlers, "ha_client", c)
        with caplog.at_level(logging.WARNING, logger="orchestrator.tool_handlers"):
            await tool_handlers.tool_home_assistant("switch.say_hello_world_camera", "turn_off")
            await tool_handlers.tool_home_assistant("switch.porch_cam_power_save", "turn_off")
        msgs = [r.getMessage() for r in caplog.records]
        assert not any("say_hello_world" in m for m in msgs)
        assert any("switch.porch_cam_power_save" in m and "source=name" in m for m in msgs)

    async def test_tool_path_registry_down_uses_name_match(self, client, monkeypatch):

        c, fake = client
        monkeypatch.setattr(tool_handlers, "ha_client", c)
        out = await tool_handlers.tool_home_assistant("switch.porch_cam_power_save", "turn_off")
        assert ha_guard.DEVICE_SETTING_REFUSAL in out
        assert fake.service_calls == []
        await tool_handlers.tool_home_assistant("switch.office_desk", "turn_off")
        assert fake.service_calls == [("/api/services/switch/turn_off", {"entity_id": "switch.office_desk"})]

    async def test_tool_unknown_id_suggestions_skip_device_settings(self, client, registry, monkeypatch):

        c, fake = client
        monkeypatch.setattr(tool_handlers, "ha_client", c)
        out = await tool_handlers.tool_home_assistant("switch.porch_widget", "turn_off")
        assert "switch.porch_widget_toggle" not in out
        assert fake.service_calls == []

    async def test_nlp_path_refuses(self, client, registry):

        c, fake = client
        before = metric_value(HA_CALL_REFUSED, path="nlp")
        before_src = metric_value(HA_DEVICE_SETTING_REFUSED, path="nlp", source="registry")
        result = await c.execute_command("turn off porch widget toggle")
        assert result.success is False and ha_guard.DEVICE_SETTING_REFUSAL in result.message
        assert fake.service_calls == []
        assert metric_value(HA_CALL_REFUSED, path="nlp") == before + 1
        assert metric_value(HA_DEVICE_SETTING_REFUSED, path="nlp", source="registry") == before_src + 1

    async def test_fast_path_falls_through(self, client, registry):

        c, fake = client
        result = await try_fast_path("turn off porch widget toggle", c)
        assert result.handled is False
        assert fake.service_calls == []

    async def test_structured_api_call_allowed(self, client, registry, monkeypatch):
        c, fake = client
        monkeypatch.setattr(api_routes, "ha_client", c)
        await api_routes.execute_ha_command(
            HACommandRequest(entity_id="switch.porch_widget_toggle", service="turn_off")
        )
        assert fake.service_calls == [("/api/services/switch/turn_off", {"entity_id": "switch.porch_widget_toggle"})]

    def test_tool_schema_listing_hides_device_settings(self, client, registry):

        c, _ = client
        listing = format_ha_entity_listing({d: c.get_entities_by_domain(d) for d in ha_guard.HA_LISTED_DOMAINS})
        assert "switch.office_desk" in listing and "switch.porch_flood" in listing
        assert "switch.porch_widget_toggle" not in listing
        assert "switch.porch_cam_power_save" not in listing


class TestDeviceSettingMembers:
    """The scene/group member check must degrade safely when the HA client
    can't describe the entity."""

    def test_no_ha_client(self, monkeypatch, registry):
        monkeypatch.setattr(shared, "ha_client", None)
        assert ha_guard.device_setting_reason("scene.away") is None
        assert check_ha_call("scene.away", "turn_on")[0] is None

    def test_client_lacks_entity(self, monkeypatch, registry):
        monkeypatch.setattr(shared, "ha_client", EntityStub([]))
        assert ha_guard.device_setting_reason("scene.unknown") is None

    @pytest.mark.parametrize(
        "attrs",
        [None, {}, {"entity_id": "switch.porch_widget_toggle"}, {"entity_id": [None, 3, {"x": 1}]}],
    )
    def test_malformed_member_attribute_ignored(self, monkeypatch, registry, attrs):

        monkeypatch.setattr(shared, "ha_client", EntityStub([Entity("scene.odd", "scene", "Odd", "x", attrs)]))
        assert ha_guard.device_setting_reason("scene.odd") is None

    def test_member_caught_by_name_without_registry(self, monkeypatch):

        ents = {
            # A light group (allowed domain) whose member is a status LED.
            "light.porch_group": Entity(
                "light.porch_group", "light", "Porch", "on", {"entity_id": ["light.desk_plug_status_light"]}
            )
        }
        monkeypatch.setattr(shared, "ha_client", EntityStub(ents.values()))
        assert ha_guard.device_setting_reason("light.porch_group") == "member"
        refusal, _ = check_ha_call("light.porch_group", "turn_off")
        assert refusal and ha_guard.DEVICE_SETTING_REFUSAL in refusal
        assert check_ha_call("light.porch_group", "turn_off", allow_device_settings=True)[0] is None

    def test_member_check_is_one_level(self, monkeypatch, registry):
        # A group of a scene that contains a device setting: only direct
        # members are inspected (documents current behaviour).

        ents = {
            "scene.away": Entity("scene.away", "scene", "Away", "x", {"entity_id": ["switch.porch_widget_toggle"]}),
            "group.outer": Entity("group.outer", "group", "Outer", "on", {"entity_id": ["scene.away"]}),
        }
        monkeypatch.setattr(shared, "ha_client", EntityStub(ents.values()))
        assert ha_guard.device_setting_reason("scene.away") == "member"
        assert ha_guard.device_setting_reason("group.outer") is None


class TestDashboardListing:
    async def test_entities_route_still_lists_device_settings_with_category(self, client, monkeypatch):
        c, _ = client
        monkeypatch.setattr(api_routes, "ha_client", c)

        async def reg(url, token):
            return dict(REGISTRY)

        monkeypatch.setattr(api_routes, "get_registry_meta", reg)
        out = await api_routes.list_ha_entities()
        by_id = {e["entity_id"]: e for ents in out["controllable"].values() for e in ents}
        # The /home "Device settings" card needs them; only chat hides them.
        assert by_id["switch.porch_widget_toggle"]["category"] == "config"
        assert "switch.porch_cam_power_save" in by_id
        assert out["rooms_available"] is True


# ---------------------------------------------------------------------------
# HomeAssistantClient.call_service format check
# ---------------------------------------------------------------------------


class TestCallServiceFormat:
    """Routines (``ha_action``), wind-down scenes, ambient LED and focus audio
    call ``call_service`` without ``check_ha_call``: its format check is their
    only one. A refused call must not make any HTTP request."""

    @pytest.mark.parametrize(
        "entity_id,service,refused",
        [
            pytest.param("light.kitchen", "turn_on", None, id="valid"),
            pytest.param("scene.movie_night_2", "turn_on", None, id="valid-digits"),
            pytest.param("media_player.living_room_speaker", "media_stop", None, id="valid-underscores"),
            pytest.param("light." + "a" * 128, "turn_on", None, id="valid-longest"),
            pytest.param("light.kitchen\n", "turn_on", "entity_id", id="entity-trailing-newline"),
            pytest.param("light.kitchen", "turn_on\n", "service", id="service-trailing-newline"),
            pytest.param("light.kitchen;curl", "turn_on", "entity_id", id="entity-semicolon"),
            pytest.param("light.kitchen", "turn_on;x", "service", id="service-semicolon"),
            pytest.param("Light.Kitchen", "turn_on", "entity_id", id="entity-uppercase"),
            pytest.param("light.kitchen", "Turn_On", "service", id="service-uppercase"),
            pytest.param("kitchen", "turn_on", "entity_id", id="missing-domain"),
            pytest.param(".kitchen", "turn_on", "entity_id", id="empty-domain"),
            pytest.param("light." + "a" * 129, "turn_on", "entity_id", id="entity-too-long"),
            pytest.param("l" * 65 + ".kitchen", "turn_on", "entity_id", id="domain-too-long"),
            pytest.param(123, "turn_on", "entity_id", id="entity-not-str"),
            pytest.param("light.kitchen", ["turn_on"], "service", id="service-not-str"),
            pytest.param("light.kitchen", "t" * 65, "service", id="service-too-long"),
        ],
    )
    async def test_format_check(self, client, monkeypatch, entity_id, service, refused):
        from unittest.mock import AsyncMock

        c, fake = client
        post = AsyncMock(wraps=c._http.post)
        monkeypatch.setattr(c._http, "post", post)
        result = await c.call_service(entity_id, service)
        if refused is None:
            assert result.success, result.message
            post.assert_awaited_once()
            domain = entity_id.split(".", 1)[0]
            assert fake.service_calls == [(f"/api/services/{domain}/{service}", {"entity_id": entity_id})]
        else:
            assert not result.success
            assert result.message == f"Invalid {refused} format"
            assert result.reason == f"invalid {refused}"
            post.assert_not_called()
            assert fake.service_calls == []


# ---------------------------------------------------------------------------
# config.py Helios plug entity id check
# ---------------------------------------------------------------------------


class TestHeliosPlugIdFormat:
    """``Settings.validate_helios_wake_config`` checks HELIOS_PLUG_ENTITY and
    HELIOS_PLUG_POWER_SENSOR with its own copy of ``ENTITY_ID_RE`` (config.py
    can't import ha_guard). A bad id turns off wake and plug monitoring, and
    the two copies must agree."""

    @pytest.mark.parametrize("field", ["HELIOS_PLUG_ENTITY", "HELIOS_PLUG_POWER_SENSOR"])
    @pytest.mark.parametrize(
        "value,valid",
        [
            pytest.param("switch.test_plug", True, id="valid"),
            pytest.param("l" * 64 + ".test_plug", True, id="domain-64"),
            pytest.param("switch." + "a" * 128, True, id="object-128"),
            pytest.param("switch.test_plug\n", False, id="trailing-newline"),
            pytest.param("l" * 65 + ".test_plug", False, id="domain-65"),
            pytest.param("switch." + "a" * 129, False, id="object-129"),
        ],
    )
    def test_plug_id_format(self, monkeypatch, caplog, field, value, valid):
        from orchestrator.config import Settings

        env = {
            "HELIOS_WAKE_ENABLED": "true",
            "HELIOS_PLUG_MONITOR_ENABLED": "true",
            "HA_URL": "http://ha.test:8123",
            "HA_TOKEN": "tok",
            "HELIOS_PLUG_ENTITY": "switch.test_plug",
            "HELIOS_PLUG_POWER_SENSOR": "sensor.test_plug_power",
        }
        env[field] = value
        for key, val in env.items():
            monkeypatch.setenv(key, val)
        with caplog.at_level("ERROR", logger="orchestrator.config"):
            s = Settings(_env_file=None)
        # The value reached the validator as given (not stripped on the way in).
        assert getattr(s, field.lower()) == value
        assert s.helios_wake_enabled is valid
        assert s.helios_plug_monitor_enabled is valid
        logged = any(f"{field}=" in r.getMessage() and "not a valid" in r.getMessage() for r in caplog.records)
        assert logged is not valid
        assert bool(ha_guard.ENTITY_ID_RE.fullmatch(value)) is valid
