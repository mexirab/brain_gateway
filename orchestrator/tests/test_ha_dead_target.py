"""Steerable HA calls on a dead target, and media failures that HA reports
badly (the 2026-12 bedroom-music incident).

HA answers 200 to a service call on an ``unavailable`` entity and does
nothing, so Jess said "Playing on Bedroom speaker" twice while nothing played
(a ghost entity left over from an HA move, then a speaker that is rarely
online). The 500s on a healthy speaker group were a guessed radio_browser
station id; the model saw only "500 Internal Server Error" and retried it.

Covers:
- ``HomeAssistantClient.live_state`` (state / "missing" / unknowable);
- ``tool_handlers.tool_home_assistant``: a dead target is never called, is
  counted, logged without its name, and the reply offers working look-alikes;
  unknowable state still calls; play_media / media_play 500s get a reply that
  says why;
- the NLP path (``execute_command``) and the fast path on a dead target;
- ``parse_command``: "play <content> on <device>" is not a media_play resume.

No real Home Assistant: a real client over ``FakeHAServer`` (``ha_voice_ha_client``).
"""

import httpx
import pytest

from orchestrator import media_presets, shared, tool_handlers
from orchestrator.fast_path import try_fast_path
from orchestrator.ha_integration import HomeAssistantClient
from orchestrator.metrics import HA_TARGET_CHECK
from orchestrator.tests._helpers import capture_logs, metric_value

PLUG = "switch.helios_test_plug"
GHOST = "media_player.bedroom_speaker_old"
NEST = "media_player.mini_speaker_test"
PAIR = "media_player.bedroom_group"


def _state(entity_id, name, state):
    return {"entity_id": entity_id, "state": state, "attributes": {"friendly_name": name}}


# The incident's shape: two dead speakers sharing a name, one healthy group.
STATES = [
    _state(GHOST, "Bedroom speaker", "unavailable"),
    _state(NEST, "Bedroom speaker", "unavailable"),
    _state(PAIR, "Bedroom group", "off"),
    _state("media_player.bedroom_tv", "Bedroom TV", "idle"),
    _state("media_player.living_room_speaker", "Living Room Speaker", "idle"),
    _state("light.bedroom_lamp", "Grandmas Reading Lamp", "unavailable"),
    _state("light.kitchen", "Kitchen", "off"),
    _state(PLUG, "Helios Plug", "on"),
]


# A made-up saved preset: play_media only reaches HA for one (media_presets.py).
PRESET_ID = "media-source://radio_browser/00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _deny_defaults(monkeypatch, tmp_path):
    monkeypatch.setattr(shared, "HA_TOOL_DENY_ENTITIES", "media_player.bedroom_tv")
    monkeypatch.setattr(shared, "HELIOS_PLUG_ENTITY", PLUG)
    presets = tmp_path / "media_presets.yaml"
    presets.write_text(f"presets:\n  - name: Meditation\n    media_content_id: {PRESET_ID}\n")
    monkeypatch.setattr(media_presets, "PRESETS_PATH", str(presets))
    monkeypatch.setattr(media_presets, "_cache", None)


@pytest.fixture
async def ha(ha_voice_ha_client, monkeypatch):
    """A real client over STATES, installed as the tool handler's client."""
    client, fake = await ha_voice_ha_client(STATES)
    monkeypatch.setattr(tool_handlers, "ha_client", client)
    return client, fake


MEDIA = {"media_content_id": PRESET_ID, "media_content_type": "music"}


# ---------------------------------------------------------------------------
# HomeAssistantClient.live_state
# ---------------------------------------------------------------------------


class TestLiveState:
    async def test_reads_current_state_not_the_cache(self, ha):
        client, fake = ha
        assert client.get_entity(PAIR).state == "off"
        fake.states = [_state(PAIR, "Bedroom group", "unavailable")]
        assert await client.live_state(PAIR) == "unavailable"
        assert fake.paths[-1] == f"GET /api/states/{PAIR}"

    async def test_404_is_missing(self, ha):
        client, _ = ha
        assert await client.live_state("light.not_in_ha") == "missing"

    @pytest.mark.parametrize("status", [401, 500, 503])
    async def test_other_status_is_unknowable(self, ha, status):
        client, fake = ha
        fake.status = status
        assert await client.live_state(PAIR) is None

    async def test_transport_error_is_unknowable(self, ha):
        client, fake = ha
        fake.fail = True
        assert await client.live_state(PAIR) is None

    async def test_slow_ha_is_unknowable_within_the_cap(self, ha_voice_ha_client, monkeypatch):
        """A slow state read fails open after LIVE_STATE_TIMEOUT_S, whole read."""
        from orchestrator import ha_integration

        monkeypatch.setattr(ha_integration, "LIVE_STATE_TIMEOUT_S", 0.05)
        client, fake = await ha_voice_ha_client(STATES)
        fake.delay = 0.5
        assert await client.live_state(PAIR) is None

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(b"not json", id="not-json"),
            pytest.param(b"[]", id="list"),
            pytest.param(b'{"entity_id": "x"}', id="no-state"),
            pytest.param(b'{"state": 5}', id="non-string-state"),
        ],
    )
    async def test_odd_body_is_unknowable(self, body):
        def handler(request):
            return httpx.Response(200, content=body)

        client = HomeAssistantClient(
            url="http://ha.test:8123", token="t", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )
        try:
            assert await client.live_state(PAIR) is None
        finally:
            await client._http.aclose()

    @pytest.mark.parametrize(
        "entity_id",
        ["media_player.x/../../config", "media_player.x?y=1", "light.kitchen\n", "nodot", "", None, 5],
    )
    async def test_malformed_id_never_reaches_ha(self, entity_id):
        seen = []

        def handler(request):
            seen.append(request.url.raw_path)
            return httpx.Response(404)

        client = HomeAssistantClient(
            url="http://ha.test:8123", token="t", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )
        try:
            assert await client.live_state(entity_id) is None
        finally:
            await client._http.aclose()
        assert seen == []


# ---------------------------------------------------------------------------
# tool_home_assistant
# ---------------------------------------------------------------------------


class TestToolDeadTarget:
    async def test_unavailable_speaker_is_never_called(self, ha):
        """play_media on the ghost speaker used to come back "Success"."""
        client, fake = ha
        before = metric_value(HA_TARGET_CHECK, path="tool", result="unavailable")
        with capture_logs("orchestrator.tool_handlers") as logs:
            out = await tool_handlers.tool_home_assistant(GHOST, "play_media", dict(MEDIA))
        assert out.startswith("Failed:") and "unavailable in Home Assistant" in out
        assert "Nothing was changed." in out
        assert fake.service_calls == []
        assert metric_value(HA_TARGET_CHECK, path="tool", result="unavailable") == before + 1
        assert f"[HA] media_player.play_media not sent: {GHOST} is unavailable in HA" in logs.text
        assert GHOST in out
        assert "[HA] Success" not in logs.text

    async def test_device_name_shown_to_the_model_never_logged(self, ha):
        with capture_logs("orchestrator.tool_handlers") as logs:
            out = await tool_handlers.tool_home_assistant("light.bedroom_lamp", "turn_on")
        assert "Grandmas Reading Lamp" in out
        assert "[HA] light.turn_on not sent: light.bedroom_lamp is unavailable in HA" in logs.text
        assert "Grandmas" not in logs.text

    async def test_working_look_alike_offered_dead_and_denied_ones_not(self, ha):
        _, _ = ha
        out = await tool_handlers.tool_home_assistant(GHOST, "play_media", dict(MEDIA))
        assert PAIR in out
        assert "ask before using one of these" in out
        assert NEST not in out  # same name, also dead
        assert "media_player.bedroom_tv" not in out  # denied

    async def test_no_look_alike_says_tell_the_user(self, ha):
        out = await tool_handlers.tool_home_assistant("light.bedroom_lamp", "turn_on")
        assert out.endswith("Nothing was changed. Tell the user.")

    async def test_entity_gone_from_ha_since_the_cache(self, ha):
        client, fake = ha
        fake.states = [s for s in STATES if s["entity_id"] != "light.kitchen"]  # cache still has it
        before = metric_value(HA_TARGET_CHECK, path="tool", result="missing")
        out = await tool_handlers.tool_home_assistant("light.kitchen", "turn_on")
        assert "Home Assistant doesn't know" in out
        assert fake.service_calls == []
        assert metric_value(HA_TARGET_CHECK, path="tool", result="missing") == before + 1

    @pytest.mark.parametrize("state", ["off", "idle", "on", "unknown", "playing"])
    async def test_live_states_are_called(self, ha, state):
        client, fake = ha
        fake.states = [_state(PAIR, "Bedroom group", state)]
        before = metric_value(HA_TARGET_CHECK, path="tool", result="live")
        out = await tool_handlers.tool_home_assistant(PAIR, "media_pause")
        assert out.startswith("✓")
        assert metric_value(HA_TARGET_CHECK, path="tool", result="live") == before + 1
        assert fake.service_calls == [("/api/services/media_player/media_pause", {"entity_id": PAIR})]

    async def test_unknowable_state_still_calls(self, ha, monkeypatch):
        """A flaky state API must never block a command (fail open, as before)."""
        client, fake = ha

        async def unknowable(entity_id):
            return None

        monkeypatch.setattr(client, "live_state", unknowable)
        before = metric_value(HA_TARGET_CHECK, path="tool", result="unknown")
        out = await tool_handlers.tool_home_assistant(PAIR, "media_pause")
        assert out.startswith("✓")
        assert len(fake.service_calls) == 1
        # Fail open is visible: a rising "unknown" share means the check is off.
        assert metric_value(HA_TARGET_CHECK, path="tool", result="unknown") == before + 1

    async def test_the_live_answer_wins_over_a_stale_cache(self, ha):
        """Cache says unavailable, HA now says idle: the call goes through."""
        client, fake = ha
        fake.states = [_state(NEST, "Bedroom speaker", "idle")]
        out = await tool_handlers.tool_home_assistant(NEST, "media_pause")
        assert out.startswith("✓")
        assert fake.service_calls == [("/api/services/media_player/media_pause", {"entity_id": NEST})]


class TestToolMedia500:
    # fake.status answers every request, the live state read included: that
    # read is unknowable (fail open), so these also cover "call anyway".

    async def test_call_service_reports_the_http_status(self, ha):
        client, fake = ha
        fake.status = 500
        result = await client.call_service(PAIR, "play_media", dict(MEDIA))
        assert result.details["status"] == 500 and result.reason == "HA returned 500"

    async def test_play_media_500_says_the_id_is_probably_bad(self, ha):
        """A preset whose station has gone → HA 500, which the model used to retry."""
        client, fake = ha
        fake.status, fake.body = 500, "500 Internal Server Error\n\nServer got itself in trouble"
        with capture_logs("orchestrator.tool_handlers") as logs:
            out = await tool_handlers.tool_home_assistant(PAIR, "play_media", dict(MEDIA))
        assert out.startswith("Failed: Home Assistant couldn't start that media on")
        assert PAIR in out
        assert "doesn't exist" in out and "Don't retry the same preset" in out
        assert "Settings → Media presets" in out
        assert "Nothing is playing" in out
        assert "[HA] media_player.play_media failed: HA returned 500" in logs.text

    async def test_media_play_500_says_nothing_to_resume(self, ha):
        client, fake = ha
        fake.status = 500
        out = await tool_handlers.tool_home_assistant(PAIR, "media_play")
        assert "nothing loaded to resume" in out and out.startswith("Failed:")

    async def test_play_media_400_keeps_ha_body(self, ha):
        client, fake = ha
        fake.status, fake.body = 400, "extra keys not allowed @ data['x']"
        out = await tool_handlers.tool_home_assistant(PAIR, "play_media", dict(MEDIA))
        assert out == "Failed: HA API error: 400 - extra keys not allowed @ data['x']"

    async def test_other_domain_500_unchanged(self, ha):
        client, fake = ha
        fake.status = 500
        out = await tool_handlers.tool_home_assistant("light.kitchen", "turn_on")
        assert out.startswith("Failed: HA API error: 500")


# ---------------------------------------------------------------------------
# NLP path + fast path
# ---------------------------------------------------------------------------


class TestNlpDeadTarget:
    async def test_execute_command_refuses_unavailable(self, ha):
        client, fake = ha
        before = metric_value(HA_TARGET_CHECK, path="nlp", result="unavailable")
        with capture_logs("orchestrator.ha_integration") as logs:
            result = await client.execute_command("turn on grandmas reading lamp")
        assert result.success is False
        assert "unavailable in Home Assistant" in result.message
        assert result.reason == "target unavailable"
        assert fake.service_calls == []
        assert metric_value(HA_TARGET_CHECK, path="nlp", result="unavailable") == before + 1
        assert "[HA] Legacy command not sent: light.turn_on: light.bedroom_lamp is unavailable in HA" in logs.text
        assert "Grandmas" in result.message and "Grandmas" not in logs.text

    async def test_fast_path_says_offline_on_dead_speaker(self, ha):
        """The fast path used to answer "Done! Playing on Bedroom speaker."
        Now it says so itself: no brain round trip or Helios wake to say it."""
        client, fake = ha
        with capture_logs("orchestrator.fast_path") as logs:
            result = await try_fast_path("resume the bedroom speaker", client)
        assert result.handled is True and result.action == "offline"
        assert "offline" in result.response_text and "Bedroom speaker" in result.response_text
        assert "Done" not in result.response_text and "Playing" not in result.response_text
        assert fake.service_calls == []
        assert "[FAST-PATH] Target offline, answered: action=media_play, reason=target unavailable" in logs.text
        # Only this module's line: cloud_brain's "[FAST-PATH] Handled: offline -> <name>"
        # logs the name for every fast-path reply, as it always has.
        assert "Bedroom speaker" not in logs.text

    async def test_fast_path_gone_entity_falls_through(self, ha):
        """404: the cache may hold a just-renamed id, so the model's tool path
        (which offers the new one) answers, not the fast path."""
        client, fake = ha
        fake.states = [s for s in STATES if s["entity_id"] != "light.kitchen"]
        result = await try_fast_path("turn on the kitchen", client)
        assert result.handled is False
        assert fake.service_calls == []

    @pytest.mark.parametrize("ghost_last", [True, False], ids=["ghost-last", "ghost-first"])
    async def test_live_twin_wins_a_name_clash(self, ha_voice_ha_client, ghost_last):
        """An HA move leaves a ghost with the old name next to its working
        replacement. Whatever HA's state order, the name means the live one."""
        live = _state("media_player.bedroom_speaker_new", "Bedroom speaker", "idle")
        ghost = _state("media_player.bedroom_speaker_old", "Bedroom speaker", "unavailable")
        lamp_live = _state("light.reading_lamp_new", "Reading Lamp", "off")
        lamp_ghost = _state("light.reading_lamp_old", "Reading Lamp", "unavailable")
        states = [live, lamp_live, ghost, lamp_ghost] if ghost_last else [ghost, lamp_ghost, live, lamp_live]
        client, fake = await ha_voice_ha_client(states)

        result = await try_fast_path("pause the bedroom speaker", client)
        assert result.handled is True and result.action == "media_pause"
        result = await try_fast_path("turn on the reading lamp", client)
        assert result.handled is True
        assert fake.service_calls == [
            ("/api/services/media_player/media_pause", {"entity_id": "media_player.bedroom_speaker_new"}),
            ("/api/services/light/turn_on", {"entity_id": "light.reading_lamp_new"}),
        ]

    async def test_fast_path_ha_error_still_falls_through_with_reason(self, ha):
        """Any other failure goes to the model; the log now says why (status only)."""
        client, fake = ha
        fake.status = 500
        with capture_logs("orchestrator.fast_path") as logs:
            result = await try_fast_path("turn on the kitchen", client)
        assert result.handled is False
        assert "falling through: action=turn_on, reason=HA returned 500" in logs.text

    async def test_fast_path_still_handles_live_entity(self, ha):
        client, fake = ha
        result = await try_fast_path("turn on the kitchen", client)
        assert result.handled is True
        assert fake.service_calls == [("/api/services/light/turn_on", {"entity_id": "light.kitchen"})]


class TestPlayContentIsNotResume:
    @pytest.mark.parametrize(
        "text",
        [
            "play meditation music on the bedroom speaker",
            "play meditation music on the bedroom group",
            "play meditation music on media_player.bedroom_group",
            "play some jazz on the living room speaker",
            "Play rain sounds on bedroom group",
            "play jazz through the bedroom group",
            "play lofi in the bedroom group",
            "play meditation music in the bedroom",
            "play rain sounds to the living room speaker",
        ],
    )
    async def test_content_request_not_parsed_or_sent(self, ha, text):
        client, fake = ha
        assert client.parse_command(text) is None
        result = await try_fast_path(text, client)
        assert result.handled is False
        assert fake.service_calls == []

    @pytest.mark.parametrize(
        "text,target",
        [
            ("play music on the bedroom group", "bedroom group"),
            ("resume the living room speaker", "living room speaker"),
            ("play the living room speaker", "living room speaker"),
            ("resume music on living room speaker", "living room speaker"),
        ],
    )
    def test_resume_commands_still_parse(self, text, target):
        parsed = HomeAssistantClient(url="http://ha.test", token="t").parse_command(text)
        assert parsed is not None and parsed.action == "media_play"
        assert parsed.target_text == target

    def test_device_name_containing_on_like_word_still_parses(self):
        """Prepositions match whole words only: "onkyo", "station", "tonight's" don't trip it."""
        parsed = HomeAssistantClient(url="http://ha.test", token="t").parse_command("play the onkyo station")
        assert parsed is not None and parsed.target_text == "onkyo station"
