"""media_prompt.py: the picture prompt rewrite and the photo person check.

The brain is a fake ``call_model`` (orchestrator.orchestrator is swapped in
sys.modules for the test), so nothing leaves the box.
"""

import io
import sys
import types

import httpx
import pytest

from orchestrator import media_prompt, shared
from orchestrator.llm_backend import thinking_off_kwargs

LONG = "The image is a wide realistic photograph of a red apple on a weathered wooden table. " * 4


def _png(size=(16, 12)):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, "green").save(buf, format="PNG")
    return buf.getvalue()


def _reply(content, finish="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}]}


@pytest.fixture
def brain(monkeypatch):
    """A fake call_model: set .answer (a reply dict or an exception); .calls
    holds each call's keyword arguments."""

    class Brain:
        answer = _reply(LONG)
        calls = []

    async def call_model(url, model, messages, system="", timeout=180, extra_body=None, **_):
        Brain.calls.append({"url": url, "messages": messages, "system": system, "extra": extra_body})
        if isinstance(Brain.answer, BaseException):
            raise Brain.answer
        return Brain.answer

    monkeypatch.setitem(sys.modules, "orchestrator.orchestrator", types.SimpleNamespace(call_model=call_model))
    monkeypatch.setattr(shared, "MODEL_URL", "http://brain.example:8080/v1")
    monkeypatch.setattr(shared, "MODEL_NAME", "brain")
    monkeypatch.setattr(shared, "VISION_MODEL_URL", "http://brain.example:8080/v1")
    monkeypatch.setattr(shared, "VISION_ENABLED", True)
    return Brain


# -- clean_reply ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        LONG,
        "Prompt: " + LONG,
        "**Rewritten prompt:** " + LONG,
        '"' + LONG.strip() + '"',
        "<think>planning the frame</think>\n" + LONG,
    ],
    ids=["plain", "label", "bold-label", "quoted", "think"],
)
def test_clean_reply_keeps_only_the_paragraph(raw):
    text = media_prompt.clean_reply(raw)
    assert text.startswith("The image is a wide realistic photograph") and text.endswith("table.")


@pytest.mark.parametrize(
    "raw",
    [None, 42, "", "A red apple.", "I'm sorry, but I can't help with that. " * 10, "<think>" + LONG],
    ids=["none", "int", "empty", "short", "refusal", "unclosed-think"],
)
def test_clean_reply_refuses_what_isnt_a_prompt(raw):
    assert media_prompt.clean_reply(raw) is None


def test_a_cut_off_reply_keeps_its_whole_sentences():
    text = media_prompt.clean_reply(LONG + "In the lower-left corner a half-finished", finish_reason="length")
    assert text.endswith("table.") and "half-finished" not in text


# -- rewrite --------------------------------------------------------------------------


async def test_rewrite_asks_the_brain_once_with_thinking_off(brain):
    text, outcome = await media_prompt.rewrite("an apple")
    assert outcome == "ok" and text == media_prompt.clean_reply(LONG)
    (call,) = brain.calls
    assert call["system"] == media_prompt.TEXT_SYSTEM
    assert call["messages"] == [{"role": "user", "content": "The request: an apple"}]
    assert call["extra"]["chat_template_kwargs"] == thinking_off_kwargs()
    assert call["extra"]["temperature"] <= 1.0  # llama-server rule (MTP acceptance)


async def test_rewrite_from_a_photo_shows_the_brain_the_photo(brain):
    text, outcome = await media_prompt.rewrite("the cat in space", _png())
    assert outcome == "ok"
    (call,) = brain.calls
    assert call["system"] == media_prompt.PHOTO_SYSTEM
    parts = call["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "The request: the cat in space"}
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


@pytest.mark.parametrize("setup", ["vision_off", "other_server", "bad_png"])
async def test_rewrite_from_a_photo_it_cant_see_is_skipped(brain, monkeypatch, setup):
    photo = _png()
    if setup == "vision_off":
        monkeypatch.setattr(shared, "VISION_ENABLED", False)
    elif setup == "other_server":
        monkeypatch.setattr(shared, "VISION_MODEL_URL", "http://vision.example:8010/v1")
    else:
        photo = b"\x89PNG not really"
    assert await media_prompt.rewrite("the cat in space", photo) == (None, "skipped")
    assert brain.calls == []


@pytest.mark.parametrize(
    "answer,outcome",
    [
        (httpx.ReadTimeout("slow"), "timeout"),
        (TimeoutError(), "timeout"),
        (httpx.ConnectError("down"), "error"),
        (
            httpx.HTTPStatusError("500", request=httpx.Request("POST", "http://x"), response=httpx.Response(500)),
            "error",
        ),
        (_reply("Sorry, I can't do that."), "unusable"),
        (_reply(None), "unusable"),
        ({"choices": []}, "unusable"),
        ("not a dict", "unusable"),
    ],
    ids=["read-timeout", "wait-timeout", "connect", "http-500", "refusal", "no-content", "no-choices", "not-dict"],
)
async def test_rewrite_failures_return_none(brain, answer, outcome):
    brain.answer = answer
    assert await media_prompt.rewrite("an apple") == (None, outcome)


# -- photo_shows_person ---------------------------------------------------------------


@pytest.mark.parametrize(
    "content,verdict",
    [
        ("no", False),
        ("No.", False),
        ("<think></think>no", False),
        ("YES", True),
        ("yes!", True),
        ("Yes, a hand is visible", True),
        ("yesterday", None),
        ("No, but a hand is visible", None),
        ("maybe", None),
        ("", None),
        (None, None),
    ],
    ids=["no", "No.", "think-no", "YES", "yes!", "yes-sentence", "yesterday", "no-sentence", "maybe", "empty", "none"],
)
async def test_person_check_reads_a_plain_yes_or_no(brain, content, verdict):
    brain.answer = _reply(content)
    assert await media_prompt.photo_shows_person(_png()) is verdict
    (call,) = brain.calls
    assert call["system"] == media_prompt.PERSON_SYSTEM
    assert call["extra"]["max_tokens"] <= 16 and call["extra"]["temperature"] == 0.0
    assert call["extra"]["chat_template_kwargs"] == thinking_off_kwargs()
    assert call["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


async def test_person_check_failures_are_unknown(brain, monkeypatch):
    brain.answer = httpx.ConnectError("down")
    assert await media_prompt.photo_shows_person(_png()) is None
    monkeypatch.setattr(shared, "VISION_ENABLED", False)
    brain.calls.clear()
    assert await media_prompt.photo_shows_person(_png()) is None
    assert brain.calls == []  # vision off: not even asked
