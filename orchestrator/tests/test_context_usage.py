"""The context meter: window detection, measured reading, Jess's note, overflow reply."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from orchestrator import context_usage, shared
from orchestrator.config import Settings
from orchestrator.metrics import CONTEXT_OVERFLOWS
from orchestrator.tests._helpers import metric_value
from orchestrator.tests.fixtures_loop import (
    LOOP_MODEL_URL,
    PRIMARY_URL,
    FakeStreamBackend,
    make_brain,
    reply,
    run_loop,
    run_stream_loop,
    tool_call,
)


@pytest.fixture(autouse=True)
def _fresh_meter(monkeypatch):
    monkeypatch.setattr(context_usage, "_detected_window", None)
    monkeypatch.setattr(context_usage, "_ratio", 0.25)
    monkeypatch.setattr(context_usage, "_last", None)
    monkeypatch.setattr(context_usage.settings, "brain_context_window", 0)
    monkeypatch.setattr(context_usage.settings, "context_warn_pct", 75)
    monkeypatch.setattr(shared, "MODEL_URL", LOOP_MODEL_URL)
    monkeypatch.setattr(shared, "MODEL_NAME", "fake")


def _window(monkeypatch, n=1000):
    monkeypatch.setattr(context_usage.settings, "brain_context_window", n)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"data": [{"meta": {"n_ctx": 65536, "n_ctx_train": 1048576}}]}, 65536),
        ({"data": [{"max_model_len": 32768}]}, 32768),
        ({"data": [{"meta": {"n_ctx_train": 1048576}}]}, None),
        ({"data": [{"meta": None}]}, None),
        ({"data": [{"meta": {"n_ctx": "65536"}}]}, None),
        ({"data": []}, None),
        ([], None),
        (None, None),
    ],
)
def test_window_from_models_reply(payload, expected):
    context_usage.note_models_response(payload)
    assert context_usage.window() == expected


def test_configured_window_wins(monkeypatch):
    context_usage.note_models_response({"data": [{"meta": {"n_ctx": 65536}}]})
    _window(monkeypatch, 8192)
    assert context_usage.window() == 8192


async def test_health_probe_learns_the_window(monkeypatch):
    from orchestrator import model_manager

    ok = httpx.Response(200, json={"data": [{"meta": {"n_ctx": 4096}}]})
    monkeypatch.setattr(shared, "MODEL_BACKEND", "openai_compatible")
    monkeypatch.setattr(shared, "_http", MagicMock(get=AsyncMock(return_value=ok)))
    assert await model_manager.check_model_health() is True
    assert context_usage.window() == 4096
    # A server that answers 200 with something else is still healthy.
    shared._http.get.return_value = httpx.Response(200, text="not json")
    assert await model_manager.check_model_health() is True


def test_snapshot_empty_then_measured(monkeypatch):
    _window(monkeypatch)
    assert context_usage.snapshot()["used_tokens"] is None
    assert context_usage.snapshot()["level"] == "unknown"
    context_usage.record({"prompt_tokens": 700, "completion_tokens": 50}, 2800, is_voice=True)
    snap = context_usage.snapshot()
    assert (snap["used_tokens"], snap["percent"], snap["level"], snap["is_voice"]) == (750, 75.0, "warning", True)


@pytest.mark.parametrize(
    ("used", "level"), [(749, "ok"), (750, "warning"), (899, "warning"), (900, "critical"), (1100, "critical")]
)
def test_levels(monkeypatch, used, level):
    _window(monkeypatch)
    context_usage.record({"prompt_tokens": used})
    assert context_usage.snapshot()["level"] == level


@pytest.mark.parametrize("usage", [None, {}, {"prompt_tokens": None}, {"prompt_tokens": "9"}, {"prompt_tokens": 0}, []])
def test_unusable_usage_is_ignored(usage):
    context_usage.record(usage, 100)
    assert context_usage.snapshot()["used_tokens"] is None


def test_note_warns_by_this_chats_size(monkeypatch):
    _window(monkeypatch)

    def note(tokens):
        return context_usage.prompt_note("", None, [{"content": "x" * (tokens * 4 - 15)}])

    assert "about 50%" in note(500) and "Otherwise don't mention it" in note(500)
    assert "start a new one soon" in note(800) and "Skip that sentence only if" in note(800)
    assert "start a new chat now" in note(950)
    assert "about 100%" in note(5000)


@pytest.mark.parametrize(("tokens", "shown"), [(36_000, "36,000"), (52_500, "52,000"), (62_000, "62,000")])
def test_note_says_it_is_the_counter_at_every_level(monkeypatch, tokens, shown):
    """Jess denied having a counter when the chat already held an earlier denial."""
    monkeypatch.setattr(context_usage, "_detected_window", 65_536)
    note = context_usage.prompt_note("", None, [{"content": "x" * (tokens * 4 - 15)}])
    assert "Your live context counter" in note and f"about {shown} of 65,536 tokens" in note
    assert "even if you said earlier in this chat that you have no counter" in note


@pytest.mark.parametrize(
    ("size", "tokens", "shown"),
    [(65_536, 70_000, "65,536 of 65,536"), (8_192, 100, "400 of 8,192"), (1_000, 500, "500 of 1,000")],
)
def test_note_token_figure_is_possible_at_the_edges(monkeypatch, size, tokens, shown):
    monkeypatch.setattr(context_usage, "_detected_window", size)
    assert f"about {shown} tokens" in context_usage.prompt_note("", None, [{"content": "x" * (tokens * 4 - 15)}])


@pytest.mark.parametrize("tokens", [800, 950])
def test_the_warning_order_comes_before_the_if_asked_part(monkeypatch, tokens):
    """The other way round, the live brain mostly skipped the warning."""
    _window(monkeypatch)
    note = context_usage.prompt_note("", None, [{"content": "x" * (tokens * 4 - 15)}])
    assert note.index("Start your reply") < note.index("If the user asks")


def test_note_uses_the_measured_ratio(monkeypatch):
    _window(monkeypatch)
    chat = [{"content": "x" * 1600}]
    assert "Otherwise don't mention it" in context_usage.prompt_note("", None, chat)  # ~400 at the default 0.25
    context_usage.record({"prompt_tokens": 500}, 1000)
    assert "Otherwise don't mention it" in context_usage.prompt_note("", None, chat)  # one dense turn isn't enough
    for _ in range(10):
        context_usage.record({"prompt_tokens": 500}, 1000)
    assert "start a new one soon" in context_usage.prompt_note("", None, chat)  # ~800 at 0.5


def test_no_note_without_a_window():
    assert context_usage.prompt_note("x" * 10_000_000, None, []) == ""


@pytest.mark.parametrize(("raw", "expected"), [("", 0), ("abc", 0), ("-5", 0), ("32768", 32768), (131072, 131072)])
def test_window_setting_never_stops_startup(raw, expected):
    assert Settings._context_meter_parse(raw, MagicMock(field_name="brain_context_window")) == expected


@pytest.mark.parametrize(("raw", "expected"), [("", 75), ("5", 75), ("95", 75), ("60", 60), ("75%", 75)])
def test_warn_setting_never_stops_startup(raw, expected):
    assert Settings._context_meter_parse(raw, MagicMock(field_name="context_warn_pct")) == expected


# --- in the chat loop ---


async def test_buffered_round_is_recorded(monkeypatch):
    _window(monkeypatch)
    answer = {**reply("hello"), "usage": {"prompt_tokens": 400, "completion_tokens": 10}}
    assert await run_loop(AsyncMock(return_value=answer)) == "hello"
    assert context_usage.snapshot()["used_tokens"] == 410


async def test_fallback_model_is_not_recorded(monkeypatch):
    monkeypatch.setattr(shared, "MODEL_URL", PRIMARY_URL)
    await run_loop(AsyncMock(return_value={**reply("hello"), "usage": {"prompt_tokens": 400}}))
    assert context_usage.snapshot()["used_tokens"] is None


async def test_streamed_usage_chunk_is_returned():
    from orchestrator.tests.fixtures_loop import run_round

    chunks = [
        {"choices": [{"delta": {"content": "hi"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 24, "completion_tokens": 8}},
    ]
    result, text = await run_round(FakeStreamBackend([f"data: {json.dumps(c)}\n\n" for c in chunks]))
    assert (text, result["finish_reason"]) == ("hi", "stop")
    assert result["usage"] == {"prompt_tokens": 24, "completion_tokens": 8}


def _http_error(status, **kwargs):
    request = httpx.Request("POST", LOOP_MODEL_URL)
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, request=request, **kwargs))


async def test_overflow_tells_the_user_to_start_a_new_chat(monkeypatch):
    _window(monkeypatch)
    error = _http_error(400, json={"error": {"type": "exceed_context_size_error", "n_prompt_tokens": 1200}})
    assert await run_loop(AsyncMock(side_effect=error)) == context_usage.OVERFLOW_REPLY
    snap = context_usage.snapshot()
    assert (snap["percent"], snap["level"]) == (120.0, "critical")


@pytest.mark.parametrize(
    "error",
    [_http_error(400, text="bad tool schema"), _http_error(500, text="maximum context length"), RuntimeError("boom")],
    ids=["other-400", "500", "not-http"],
)
async def test_other_failures_keep_the_generic_apology(error):
    assert "couldn't complete" in await run_loop(AsyncMock(side_effect=error))


async def test_route_returns_the_snapshot():
    from orchestrator.api_routes import get_context_usage

    with patch.object(context_usage, "snapshot", return_value={"percent": 1}):
        assert await get_context_usage() == {"ok": True, "percent": 1}


@pytest.mark.parametrize("is_voice", [False, True])
async def test_chat_path_hands_jess_the_reading(monkeypatch, is_voice):
    _window(monkeypatch)
    loop = AsyncMock(return_value="ok")
    brain = make_brain(monkeypatch, loop)
    await brain.chat([{"role": "user", "content": "x" * 3300}], is_voice=is_voice)
    prompt = loop.await_args.kwargs["system_prompt"]
    assert prompt.startswith("sys") and "[CONTEXT SPACE]" in prompt.rsplit("\n\n", 1)[1]


async def test_a_broken_meter_does_not_break_the_chat(monkeypatch):
    monkeypatch.setattr(context_usage, "prompt_note", MagicMock(side_effect=RuntimeError("x")))
    loop = AsyncMock(return_value="ok")
    await make_brain(monkeypatch, loop).chat([{"role": "user", "content": "hi"}])
    assert loop.await_args.kwargs["system_prompt"] == "sys"


async def test_streaming_asks_for_token_counts():
    from orchestrator.llm_backend import LLMConfig, OpenAICompatibleBackend

    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = OpenAICompatibleBackend(LLMConfig(backend="openai_compatible", url="http://m/v1", model="m"), client)
        async for _ in backend.stream_chat_completion([]):
            pass
    assert seen[0]["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("tokens", [800, 950], ids=["warning", "critical"])
def test_warning_opens_the_reply_so_a_yes_still_counts(monkeypatch, tokens):
    from orchestrator.ha_intent import assess, closing_sentences

    _window(monkeypatch)
    note = context_usage.prompt_note("", None, [{"content": "x" * (tokens * 4)}])
    assert "start your reply" in note.lower() and "end your reply" not in note.lower()
    warning, ask = "This chat is getting long, so start a new one soon.", "Want me to turn off the porch light?"
    assert assess("yes", f"{warning} {ask}").via_for(after_untrusted=True)
    assert closing_sentences(f"{warning} {ask}")
    # Why it can't go last:
    assert assess("yes", f"{ask} {warning}").via_for(after_untrusted=True) is None


async def test_overflow_after_a_tool_ran_says_so():
    error = _http_error(400, json={"error": {"type": "exceed_context_size_error"}})
    call = {**reply("", tool_calls=[tool_call("focus_status", {})])}
    assert await run_loop(AsyncMock(side_effect=[call, error])) == context_usage.OVERFLOW_REPLY_AFTER_TOOLS


async def test_recorded_when_the_fallback_is_the_same_server(monkeypatch):
    """Jupiter's real config: both URLs point at the one brain."""
    monkeypatch.setattr(shared, "FALLBACK_MODEL_URL", LOOP_MODEL_URL)
    await run_loop(AsyncMock(return_value={**reply("hello"), "usage": {"prompt_tokens": 400}}))
    assert context_usage.snapshot()["used_tokens"] == 400


def test_window_with_several_models_listed():
    ours, other = {"id": "fake", "max_model_len": 4096}, {"id": "other", "max_model_len": 999}
    context_usage.note_models_response({"data": [other, {"id": "third"}]})
    assert context_usage.window() is None
    context_usage.note_models_response({"data": [other, ours]})
    assert context_usage.window() == 4096


def test_no_new_chat_advice_when_the_instructions_alone_fill_the_window(monkeypatch):
    _window(monkeypatch)
    assert "Otherwise don't mention it" in context_usage.prompt_note("x" * 3800, None, [{"content": "hi"}])


async def test_streamed_overflow_is_not_sent_twice(monkeypatch):
    from orchestrator.llm_backend import LLMConfig, OpenAICompatibleBackend

    _window(monkeypatch)
    hits = []

    def handler(request):
        hits.append(1)
        return httpx.Response(400, json={"error": {"type": "exceed_context_size_error", "n_prompt_tokens": 1200}})

    before = metric_value(CONTEXT_OVERFLOWS)
    buffered = AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = OpenAICompatibleBackend(LLMConfig(backend="openai_compatible", url="http://m/v1", model="m"), client)
        result, deltas = await run_stream_loop(backend, call_model=buffered)
    assert result == "".join(deltas) == context_usage.OVERFLOW_REPLY
    assert len(hits) == 1 and buffered.await_count == 0
    assert context_usage.snapshot()["percent"] == 120.0
    assert metric_value(CONTEXT_OVERFLOWS) == before + 1


@pytest.mark.parametrize(("completion", "full"), [(10, True), (0, False)], ids=["no-room", "plain-empty"])
async def test_blank_reply_for_lack_of_room_is_explained(monkeypatch, completion, full):
    _window(monkeypatch)
    prompt = 990 if full else 100
    blank = {
        **reply("", finish_reason="length"),
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }
    model = AsyncMock(return_value=blank)
    result = await run_loop(model)
    assert (result == context_usage.OVERFLOW_REPLY) is full
    assert model.await_count == (1 if full else 2)  # the usual empty-reply retry otherwise


async def test_the_fallback_model_does_not_get_the_note(monkeypatch):
    _window(monkeypatch)
    loop = AsyncMock(side_effect=[RuntimeError("down"), "ok"])
    await make_brain(monkeypatch, loop).chat([{"role": "user", "content": "hi"}])
    primary, fallback = (c.kwargs["system_prompt"] for c in loop.await_args_list)
    assert "[CONTEXT SPACE]" in primary and fallback == "sys"


async def test_overflow_on_the_closing_call_is_explained_too():
    """A repeated tool call makes the loop ask for closing words (_forced_final)."""
    error = _http_error(400, json={"error": {"type": "exceed_context_size_error"}})
    same = reply("", tool_calls=[tool_call("focus_status", {})])
    model = AsyncMock(side_effect=[same, same, error])
    assert await run_loop(model) == context_usage.OVERFLOW_REPLY_AFTER_TOOLS
    assert "tools" not in model.await_args.kwargs
