"""Exception text never reaches a log line or returned text at the sites that
handle a request carrying a secret (HA_TOKEN, MODEL_API_KEY, API_TOKEN).

httpx quotes a malformed token whole: ``LocalProtocolError: Illegal header
value b'Bearer <token> '``. Each test raises that text (or a RuntimeError
carrying it) at one call site and checks the log line and the returned text
hold the exception class, never the message.

SECRET is deliberately NOT a configured setting: the root handlers'
``RedactSecretsFilter`` (tested in test_redaction.py) would scrub it and hide a
call site that still logs ``str(e)``. ``capture_logs`` puts its handler on the
module logger, which runs before the root handlers.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from httpx import Response

from orchestrator.tests._helpers import capture_logs
from orchestrator.tests.fixtures_ha_voice import HA_URL, FakeTTS, ha_state_handler, make_entity
from orchestrator.tests.fixtures_loop import (
    content_chunk,
    drain,
    make_brain,
    reply,
    run_loop,
    run_round,
    stream_brain,
    stream_response,
    tool_call,
)

SECRET = "leaky-9f3c2a7e5b1d4c6a8e0f"
LEAK = f"Illegal header value b'Bearer {SECRET} '"
SPEAKER = "media_player.test_room"


def _assert_clean(text: str, *expected: str) -> None:
    """Negative: no secret. Positive: every expected fragment is there."""
    assert SECRET not in text
    for fragment in expected:
        assert fragment in text, f"{fragment!r} missing from {text!r}"


class _RaisingHTTP:
    """Stands in for shared._http: every request raises the leaky error."""

    is_closed = False

    async def get(self, *args, **kwargs):
        raise httpx.LocalProtocolError(LEAK)

    async def post(self, *args, **kwargs):
        raise httpx.LocalProtocolError(LEAK)


# ---------------------------------------------------------------------------
# reminder_manager: announcements and phone notifications
# ---------------------------------------------------------------------------


async def test_announce_tts_failure_is_class_only(ha_voice_announce_env):
    from orchestrator.reminder_manager import _announce_voice

    ha_voice_announce_env.use(FakeTTS(exc=httpx.LocalProtocolError(LEAK)))
    states, _ = ha_state_handler(default="idle")
    with respx.mock(assert_all_called=False) as mock, capture_logs("orchestrator.reminder_manager") as logs:
        mock.get(url__startswith=f"{HA_URL}/api/states/").mock(side_effect=states)
        result = await _announce_voice("hi", speaker=SPEAKER, announcement_type="manual", ignore_dnd=True)

    assert result == {"success": False, "error": "LocalProtocolError"}
    assert ha_voice_announce_env.rows[-1]["error"] == "LocalProtocolError"  # announcement history
    _assert_clean(logs.text, "Voice announcement failed (manual): LocalProtocolError at ")
    logs.assert_no_traceback()


async def test_announce_ha_failures_are_class_only(ha_voice_announce_env):
    from orchestrator.reminder_manager import _announce_voice

    states, _ = ha_state_handler(default="idle", attributes={"volume_level": 0.1})
    with respx.mock(assert_all_called=False) as mock, capture_logs("orchestrator.reminder_manager") as logs:
        mock.get(url__startswith=f"{HA_URL}/api/states/").mock(side_effect=states)
        mock.post(f"{HA_URL}/api/services/media_player/volume_set").mock(side_effect=httpx.LocalProtocolError(LEAK))
        mock.post(f"{HA_URL}/api/services/media_player/play_media").mock(side_effect=httpx.LocalProtocolError(LEAK))
        result = await _announce_voice(
            "hi", speaker=SPEAKER, announcement_type="manual", ignore_dnd=True, min_volume=0.5
        )

    assert result["success"] is False
    assert result["error"] == f"Connection error for {SPEAKER}: LocalProtocolError"
    _assert_clean(str(ha_voice_announce_env.rows), "LocalProtocolError")
    _assert_clean(logs.text, "floor check failed for", "play_media failed: Connection error for")


def test_announcement_record_failure_is_class_only(monkeypatch):
    from orchestrator import reminder_manager

    def _broken(**kwargs):
        raise RuntimeError(LEAK)

    monkeypatch.setattr(reminder_manager.state_store, "record_announcement", _broken)
    with capture_logs("orchestrator.reminder_manager") as logs:
        reminder_manager._record_announcement("hi", "manual", None, False, "RuntimeError", 5)
    _assert_clean(logs.text, "[ANNOUNCE] Failed to record announcement: RuntimeError at ")


@pytest.mark.parametrize(
    "error, error_type",
    [
        ("ConnectError", "connection"),
        ("ConnectTimeout", "connection"),
        (f"Connection error for {SPEAKER}: ReadTimeout", "connection"),
        (f"HA returned 500 for {SPEAKER}", "ha_error"),
        ("RuntimeError", "tts_error"),
    ],
    ids=["connect-error", "connect-timeout", "speaker-connection", "ha-status", "other"],
)
def test_class_only_error_keeps_its_tts_error_type(monkeypatch, error, error_type):
    # TTSSynthesisFailing counts error_type="tts_error": a connection failure
    # must stay out of it now that the text is a class name, not a message.
    from orchestrator import reminder_manager
    from orchestrator.metrics import TTS_ERRORS_TOTAL
    from orchestrator.tests._helpers import metric_value

    before = metric_value(TTS_ERRORS_TOTAL, error_type=error_type)
    reminder_manager._record_announcement("hi", "manual", None, False, error, 5, persist=False)
    assert metric_value(TTS_ERRORS_TOTAL, error_type=error_type) == before + 1


async def test_phone_notification_failure_is_class_only(monkeypatch):
    from orchestrator import reminder_manager

    monkeypatch.setattr(reminder_manager, "HA_URL", HA_URL, raising=False)
    monkeypatch.setattr(reminder_manager, "MOBILE_NOTIFY_SERVICES", ["notify.mobile_app_test"], raising=False)
    with respx.mock as mock, capture_logs("orchestrator.reminder_manager") as logs:
        mock.post(f"{HA_URL}/api/services/notify/mobile_app_test").mock(side_effect=httpx.LocalProtocolError(LEAK))
        result = await reminder_manager._send_notification("hi")

    assert result["success"] is False
    assert result["errors"] == ["notify.mobile_app_test: LocalProtocolError"]
    _assert_clean(logs.text, "Notification failed for")


async def test_phone_notification_client_failure_is_class_only(monkeypatch):
    from orchestrator import reminder_manager

    def _broken_client(*args, **kwargs):
        raise RuntimeError(LEAK)

    monkeypatch.setattr(reminder_manager, "MOBILE_NOTIFY_SERVICES", ["notify.mobile_app_test"], raising=False)
    monkeypatch.setattr(reminder_manager.httpx, "AsyncClient", _broken_client)
    with capture_logs("orchestrator.reminder_manager") as logs:
        result = await reminder_manager._send_notification("hi")

    assert result == {"success": False, "error": "RuntimeError"}
    _assert_clean(logs.text, "Mobile notification failed: RuntimeError at ")


# ---------------------------------------------------------------------------
# Background jobs and dashboard routes that call HA
# ---------------------------------------------------------------------------


async def test_presence_poll_failure_is_class_only(monkeypatch):
    from orchestrator import presence_tracker, shared

    monkeypatch.setattr(shared, "PRESENCE_ENABLED", True, raising=False)
    monkeypatch.setattr(shared, "_http", _RaisingHTTP(), raising=False)
    monkeypatch.setattr(presence_tracker, "_motion_sensors", {"office": "binary_sensor.office"})
    with capture_logs("orchestrator.presence_tracker") as logs:
        await presence_tracker.poll_presence()
    _assert_clean(logs.text, "[PRESENCE] Poll failed: LocalProtocolError at ")


async def test_closet_temperature_failure_is_class_only(monkeypatch):
    from orchestrator import jobs_monitoring, shared

    monkeypatch.setattr(shared, "_http", _RaisingHTTP(), raising=False)
    with capture_logs("orchestrator.jobs_monitoring") as logs:
        await jobs_monitoring.check_closet_temperature()
    _assert_clean(logs.text, "[TEMP_ALERT] Error: LocalProtocolError at ")


async def test_announce_route_failure_is_class_only(monkeypatch):
    from orchestrator import api_routes
    from orchestrator.schemas import AnnounceRequest

    monkeypatch.setattr(api_routes, "_announce_voice", AsyncMock(side_effect=RuntimeError(LEAK)))
    with capture_logs("orchestrator.api_routes") as logs:
        resp = await api_routes.announce_tts(AnnounceRequest(text="hi"))

    assert resp.status_code == 500
    _assert_clean(resp.body.decode(), "TTS announcement failed")
    _assert_clean(logs.text, "[ANNOUNCE] Failed: RuntimeError at ")


async def test_temperatures_route_failure_is_class_only(monkeypatch):
    from orchestrator import api_routes, shared

    monkeypatch.setattr(shared, "_http", _RaisingHTTP(), raising=False)
    with capture_logs("orchestrator.api_routes") as logs:
        body = await api_routes.get_temperatures()

    _assert_clean(str(body), "Sensor read failed")
    _assert_clean(logs.text, "sensor: LocalProtocolError at ")


# ---------------------------------------------------------------------------
# ha_integration: text that reaches the model and /api/ha/command
# ---------------------------------------------------------------------------


def _raising_ha_client(exc: Exception):
    from orchestrator.ha_integration import HomeAssistantClient

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return HomeAssistantClient(
        url=HA_URL, token="t", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


async def test_ha_call_service_failure_is_class_only():
    client = _raising_ha_client(httpx.LocalProtocolError(LEAK))
    try:
        result = await client.call_service("light.kitchen", "turn_on")
    finally:
        await client._http.aclose()
    assert result.success is False
    assert result.message == "Failed: LocalProtocolError"
    assert result.reason == "LocalProtocolError"


async def test_ha_call_service_http_error_reason_is_the_status():
    from orchestrator.ha_integration import HomeAssistantClient

    client = HomeAssistantClient(
        url=HA_URL,
        token="t",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: Response(503, text=SECRET))),
    )
    try:
        result = await client.call_service("light.kitchen", "turn_on")
    finally:
        await client._http.aclose()
    # HA's body goes back to the model (it names the bad key); the reason is what gets logged.
    assert result.message == f"HA API error: 503 - {SECRET}"
    assert result.reason == "HA returned 503"


async def test_ha_call_service_error_body_is_scrubbed_for_the_model():
    from orchestrator.ha_integration import HomeAssistantClient

    body = "Error playing http://bob:hunter2@nas.local/a.mp3"
    client = HomeAssistantClient(
        url=HA_URL,
        token="t",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: Response(500, text=body))),
    )
    try:
        result = await client.call_service("media_player.office", "play_media")
    finally:
        await client._http.aclose()
    assert result.message == "HA API error: 500 - Error playing http://<redacted>@nas.local/a.mp3"
    assert "hunter2" not in result.message


@pytest.mark.parametrize(
    "entity_id, service, reason",
    [
        pytest.param("", "turn_on", "missing entity_id or service", id="missing"),
        pytest.param("Light.Kitchen", "turn_on", "invalid entity_id", id="bad-entity"),
        pytest.param("light.kitchen", "turn-on", "invalid service", id="bad-service"),
    ],
)
async def test_ha_call_service_validation_reason(entity_id, service, reason):
    client = _raising_ha_client(AssertionError("no request expected"))
    try:
        result = await client.call_service(entity_id, service)
    finally:
        await client._http.aclose()
    assert result.success is False
    assert result.reason == reason


def test_execution_result_reason_without_details():
    from orchestrator.ha_integration import ExecutionResult

    assert ExecutionResult(success=False, action="a", entity_id="e", message=SECRET).reason == "unknown"


async def test_ha_execute_action_failure_is_class_only():
    from orchestrator.ha_integration import ParsedCommand

    client = _raising_ha_client(httpx.LocalProtocolError(LEAK))
    cmd = ParsedCommand(action="turn_on", domain="light", target_text="kitchen")
    try:
        result = await client._execute_action(cmd, make_entity("light.kitchen", "Kitchen"))
    finally:
        await client._http.aclose()
    assert result.success is False
    assert result.message == "Failed to execute: LocalProtocolError"


async def test_ha_execute_action_keeps_http_status():
    from orchestrator.ha_integration import HomeAssistantClient, ParsedCommand

    client = HomeAssistantClient(
        url=HA_URL,
        token="t",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: Response(503, text=SECRET))),
    )
    cmd = ParsedCommand(action="turn_on", domain="light", target_text="kitchen")
    try:
        result = await client._execute_action(cmd, make_entity("light.kitchen", "Kitchen"))
    finally:
        await client._http.aclose()
    assert result.message == "Failed to execute: HA returned 503"


async def test_ha_state_read_failure_is_logged_class_only(capsys):
    client = _raising_ha_client(httpx.LocalProtocolError(LEAK))
    try:
        with capture_logs("orchestrator.ha_integration") as logs:
            assert await client.get_entity_state("light.kitchen") is None
    finally:
        await client._http.aclose()
    _assert_clean(logs.text, "[HA] State read (light) failed: LocalProtocolError at ")
    assert "kitchen" not in logs.text  # an entity id can carry a device name
    _assert_clean(capsys.readouterr().out)  # the old print() went to stdout -> Loki


# Internal call_service callers log ExecutionResult.reason, never .message
# (it can carry HA's error body).

HA_BODY_MARKER = "ha_body_marker_7c1e"


async def _focus_stop(monkeypatch, ha):
    from orchestrator import focus_manager

    monkeypatch.setattr(focus_manager, "ha_client", ha)
    await focus_manager.stop_focus_audio("media_player.office")


async def _ambient_led(monkeypatch, ha):
    from orchestrator import ambient_manager, shared

    monkeypatch.setattr(shared, "AMBIENT_LED_ENTITY", "light.desk_led", raising=False)
    monkeypatch.setattr(shared, "ha_client", ha, raising=False)
    await ambient_manager.set_ambient_led("green")


async def _routine_step(monkeypatch, ha):
    from orchestrator import routine_manager, shared, vacation_mode

    monkeypatch.setattr(shared, "DND_ACTIVE", False)
    monkeypatch.setattr(vacation_mode, "is_on", lambda: False)
    monkeypatch.setattr(shared, "ha_client", ha, raising=False)
    step = SimpleNamespace(id="s1", ha_action={"entity_id": "light.hall", "service": "turn_on", "data": {}})
    await routine_manager._fire_step_ha_action(step)


async def _wind_down(monkeypatch, ha):
    from orchestrator import job_heartbeat, jobs_winddown, shared, vacation_mode

    monkeypatch.setattr(shared, "DND_ACTIVE", False)
    monkeypatch.setattr(vacation_mode, "is_on", lambda: False)
    monkeypatch.setattr(shared, "WIND_DOWN_SCENE", "scene.evening")
    monkeypatch.setattr(shared, "ha_client", ha, raising=False)
    monkeypatch.setattr(job_heartbeat, "stamp", lambda *args: None)
    await jobs_winddown.wind_down_dim()


@pytest.mark.parametrize(
    "run, logger_name, line",
    [
        pytest.param(
            _focus_stop,
            "orchestrator.focus_manager",
            "[FOCUS] Failed to stop audio on media_player.office: HA returned 500",
            id="focus",
        ),
        pytest.param(
            _ambient_led, "orchestrator.ambient_manager", "[AMBIENT] LED update failed: HA returned 500", id="led"
        ),
        pytest.param(
            _routine_step,
            "orchestrator.routine_manager",
            "[ROUTINE] HA action failed for step s1 (turn_on): HA returned 500",
            id="routine",
        ),
        pytest.param(
            _wind_down,
            "orchestrator.jobs_winddown",
            "[WIND_DOWN] Scene activation failed: scene.evening: HA returned 500",
            id="wind-down",
        ),
    ],
)
async def test_ha_callers_log_the_reason_not_the_message(monkeypatch, run, logger_name, line):
    from orchestrator.ha_integration import ExecutionResult

    failed = ExecutionResult(
        success=False,
        action="x.y",
        entity_id="x.y",
        message=f"HA API error: 500 - {HA_BODY_MARKER}",
        details={"error": "HA returned 500"},
    )
    ha = SimpleNamespace(call_service=AsyncMock(return_value=failed))
    with capture_logs(logger_name) as logs:
        await run(monkeypatch, ha)
    ha.call_service.assert_awaited_once()
    assert line in logs.text
    assert HA_BODY_MARKER not in logs.text


# ---------------------------------------------------------------------------
# unified_loop + cloud_brain: model requests carry MODEL_API_KEY
# ---------------------------------------------------------------------------


async def test_loop_model_call_failure_is_class_only():
    with capture_logs("orchestrator.unified_loop") as logs:
        result = await run_loop(AsyncMock(side_effect=httpx.LocalProtocolError(LEAK)))
    assert result == "Sorry, I couldn't complete that action. Please try again."
    _assert_clean(logs.text, "Call failed: LocalProtocolError at ")


async def test_loop_model_http_error_keeps_its_status():
    request = httpx.Request("POST", "http://fake:8080/v1/chat/completions")
    error = httpx.HTTPStatusError(LEAK, request=request, response=httpx.Response(503, request=request))
    with capture_logs("orchestrator.unified_loop") as logs:
        await run_loop(AsyncMock(side_effect=error))
    _assert_clean(logs.text, "Call failed: HTTPStatusError (HTTP 503) at ")


async def test_loop_forced_final_failure_is_class_only():
    same = tool_call("focus_status", {}, "call_1")
    call_model = AsyncMock(
        side_effect=[reply(tool_calls=[same]), reply(tool_calls=[same]), httpx.LocalProtocolError(LEAK)]
    )
    with capture_logs("orchestrator.unified_loop") as logs:
        result = await run_loop(call_model)
    assert result == "I found some results but couldn't summarize them. Please try again."
    _assert_clean(logs.text, "Final response failed: LocalProtocolError at ")


async def test_loop_stream_setup_and_emit_failures_are_class_only(monkeypatch):
    from unittest.mock import patch

    async def on_delta(text):
        raise RuntimeError(LEAK)

    with (
        patch("orchestrator.orchestrator.get_stream_capable_backend", side_effect=RuntimeError(LEAK)),
        capture_logs("orchestrator.unified_loop") as logs,
    ):
        result = await run_loop(AsyncMock(return_value=reply("Hello there.")), on_delta=on_delta)
    assert result == "Hello there."
    _assert_clean(
        logs.text,
        "Stream backend resolution failed: RuntimeError at ",
        "Final emit failed: RuntimeError at ",
    )


async def test_stream_ended_early_is_class_only():
    class _Breaks:
        async def stream_chat_completion(self, *args, **kwargs):
            yield content_chunk("Hello")
            raise httpx.LocalProtocolError(LEAK)

    with capture_logs("orchestrator.unified_loop") as logs:
        _, emitted = await run_round(_Breaks())
    assert emitted == "Hello"
    _assert_clean(logs.text, "Stream ended early after 5 emitted chars: LocalProtocolError at ")


async def test_brain_loop_and_fallback_failures_are_class_only(monkeypatch):
    from orchestrator import cloud_brain

    loop = AsyncMock(side_effect=httpx.LocalProtocolError(LEAK))
    brain = make_brain(monkeypatch, loop)
    monkeypatch.setattr(brain, "_brain_asleep_response", lambda stream, info: "asleep", raising=False)
    monkeypatch.setattr(cloud_brain.shared, "REAL_STREAMING_ENABLED", False)
    with capture_logs("orchestrator.cloud_brain") as logs:
        out = await brain.chat([{"role": "user", "content": "hi"}], stream=False)
    assert out == "asleep"
    assert loop.call_count == 2  # primary, then the fallback model
    _assert_clean(
        logs.text,
        "[UNIFIED] Tool loop failed: LocalProtocolError at ",
        "[UNIFIED-FALLBACK] Fallback also failed: LocalProtocolError at ",
    )


@pytest.mark.parametrize("fallback_url", ["", "http://fb.test"], ids=["no-fallback", "fallback-fails"])
async def test_brain_stream_loop_failure_is_class_only(fallback_url):
    loop = AsyncMock(side_effect=httpx.LocalProtocolError(LEAK))
    brain = stream_brain(loop, fallback_url=fallback_url)
    with capture_logs("orchestrator.cloud_brain") as logs:
        body = await drain(stream_response(brain))
    _assert_clean(body, "Sorry, something went wrong")
    expected = ["[UNIFIED-STREAM] Tool loop failed: LocalProtocolError at "]
    if fallback_url:
        assert loop.call_count == 2
        expected.append("[UNIFIED-STREAM] Fallback also failed: LocalProtocolError at ")
    _assert_clean(logs.text, *expected)


# ---------------------------------------------------------------------------
# meal_manager, the typed-error handler, telegram_bot
# ---------------------------------------------------------------------------


async def test_meal_vision_failure_is_class_only(tmp_path, monkeypatch):
    from orchestrator import meal_manager, shared

    photos = tmp_path / "meal_photos"
    photos.mkdir()
    photo = photos / "abc.jpg"
    photo.write_bytes(b"\xff\xd8 fake jpeg")
    monkeypatch.setattr(meal_manager, "MEAL_PHOTOS_DIR", str(photos))
    monkeypatch.setattr(shared, "VISION_ENABLED", True, raising=False)
    monkeypatch.setattr(meal_manager, "analyze_image", AsyncMock(side_effect=httpx.LocalProtocolError(LEAK)))
    with capture_logs("orchestrator.meal_manager") as logs:
        result = await meal_manager.estimate_from_photo(str(photo))
    assert result == {"error": "Vision call failed (LocalProtocolError)"}
    _assert_clean(logs.text, "[MEAL] Vision estimate failed: LocalProtocolError at ")


async def test_vision_unexpected_failure_is_class_only(monkeypatch):
    # The real catch site every vision caller reaches (chat photos, meals,
    # pantry, receipts, documents): analyze_image returns a fixed sentence.
    import base64

    from orchestrator import shared, vision_handler

    monkeypatch.setattr(shared, "VISION_ENABLED", True, raising=False)
    data_uri = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8 fake jpeg").decode()
    with capture_logs("orchestrator.vision_handler") as logs:
        out = await vision_handler.analyze_image(data_uri, http_client=_RaisingHTTP())
    assert out == vision_handler._FAIL_FAILED
    _assert_clean(logs.text, "[VISION] Unexpected error: LocalProtocolError at ")
    logs.assert_no_traceback()


@pytest.mark.parametrize("kind", ["reminder", "confirm"])
async def test_ntfy_push_failure_is_class_only(delivery_ntfy_on, monkeypatch, kind):
    from orchestrator import reminder_manager

    monkeypatch.setattr(delivery_ntfy_on, "ntfy_confirm_enabled", True, raising=False)
    with (
        respx.mock(base_url="http://ntfy.test:8889") as mock,
        capture_logs("orchestrator.reminder_manager") as logs,
    ):
        mock.post("/jess-reminders").mock(side_effect=httpx.LocalProtocolError(LEAK))
        if kind == "reminder":
            result = await reminder_manager.deliver_via_ntfy("r1", "hi")
        else:
            result = await reminder_manager.deliver_ack_confirm("t", "m", reminder_id="abc-123")
    assert result == {"success": False, "error": "LocalProtocolError"}
    _assert_clean(logs.text, "Push failed", "LocalProtocolError at ")


async def test_typed_error_handler_logs_class_only():
    from orchestrator.exceptions import TransientError
    from orchestrator.orchestrator import brain_gateway_error_handler

    with capture_logs("orchestrator.orchestrator") as logs:
        resp = await brain_gateway_error_handler(SimpleNamespace(), TransientError(LEAK))
    assert resp.status_code == 503
    _assert_clean(resp.body.decode(), "Service temporarily unavailable")
    _assert_clean(logs.text, "[API] TransientError at ")


TG_TOKEN = "123456:TEST-bot-token-value"


@pytest.fixture
def tg_settings(monkeypatch):
    from orchestrator.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", TG_TOKEN, raising=False)
    monkeypatch.setattr(settings, "telegram_self_url", "http://self.test:8888", raising=False)
    monkeypatch.setattr(settings, "api_token", "", raising=False)  # SECRET stays unconfigured
    return settings


async def test_telegram_relay_failure_is_class_only(tg_settings):
    from orchestrator import telegram_bot

    telegram_bot._history.clear()
    with respx.mock as mock, capture_logs("orchestrator.telegram_bot") as logs:
        mock.post("http://self.test:8888/v1/chat/completions").mock(side_effect=httpx.LocalProtocolError(LEAK))
        out = await telegram_bot._ask_jess("42", "hi")
    assert out == "I couldn't reach the gateway just now. Try again in a minute."
    _assert_clean(logs.text, "[TELEGRAM] Chat relay failed: LocalProtocolError at ")


async def test_telegram_update_failure_is_class_only(tg_settings, monkeypatch):
    from orchestrator import telegram_bot

    monkeypatch.setattr(telegram_bot, "_handle_message", AsyncMock(side_effect=RuntimeError(LEAK)))
    with capture_logs("orchestrator.telegram_bot") as logs:
        await telegram_bot._handle_update(None, {"message": {"chat": {"id": 42}}})
    _assert_clean(logs.text, "[TELEGRAM] Update handling failed: RuntimeError at ")
    logs.assert_no_traceback()
