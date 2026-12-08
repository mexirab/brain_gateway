"""make_music (music_maker.py): request checks, the ACE-Step job, the MP3
scrub, the inbox card + /api/music route, the tool-intent family and the gating.

ACE-Step is a fake behind httpx.MockTransport (music_maker._client is patched),
so nothing leaves the box. Jobs are awaited directly (``_run``) instead of
running as background tasks.
"""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from orchestrator import inbox, music_maker, shared, state_store, webpush_manager  # noqa: F401
from orchestrator.config import Settings, settings
from orchestrator.tool_intent import REFUSALS, TurnIntent, check_call

KEY = "k" * 40
_REAL_SPAWN = music_maker._spawn
_REAL_CLIENT = music_maker._client
SECRET = "a purple giraffe named Zebulon sings on the moon"
TASK_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
BOX_PATH = "/home/labadmin/acestep/ACE-Step-1.5/gradio_outputs/api_1/song.mp3"
# One MPEG-1 Layer III frame header, then filler: enough for scrub_mp3's checks.
FRAMES = b"\xff\xfb\x90\x64" + b"\x00" * 4000


def _ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


def _syncsafe(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _id3v2(payload: bytes) -> bytes:
    return b"ID3\x04\x00\x00" + _syncsafe(len(payload)) + payload


def _id3v1(text: bytes) -> bytes:
    return (b"TAG" + text).ljust(128, b"\x00")


def _ape(payload: bytes) -> bytes:
    size = len(payload) + 32  # APEv2 size counts the footer, not a header
    footer = b"APETAGEX" + (2000).to_bytes(4, "little") + size.to_bytes(4, "little") + (1).to_bytes(4, "little")
    return payload + footer + (0).to_bytes(4, "little") + b"\x00" * 8


def _lyrics3(text: bytes) -> bytes:
    body = b"LYRICSBEGIN" + text
    return body + str(len(body)).zfill(6).encode() + b"LYRICS200"


# What a later ACE-Step might embed: every tag type around the audio.
TAGGED = _id3v2(b"TIT2" + SECRET.encode()) + FRAMES + _lyrics3(SECRET.encode()) + _ape(SECRET.encode()) + _id3v1(b"x")


class FakeAceStep:
    """Just enough of ACE-Step's REST API: /v1/models, /release_task,
    /query_result, /v1/audio."""

    def __init__(self):
        self.requests = []
        self.released = []
        self.down = False
        self.key_ok = True
        self.release_reply = None  # (status, body) for /release_task
        self.release_raises = None  # exception class raised on /release_task
        self.result_file = BOX_PATH
        self.result_reply = None
        self.audio = TAGGED
        self.audio_status = 200
        self.encoding = None  # Content-Encoding header to answer with

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("down", request=request)
        if request.headers.get("authorization") != f"Bearer {KEY}" or not self.key_ok:
            return httpx.Response(401, json={"detail": "Invalid API key"})
        path, method = request.url.path, request.method
        if path == "/v1/models" and method == "GET":
            return httpx.Response(200, json={"data": {"models": []}, "code": 200})
        if path == "/release_task" and method == "POST":
            self.released.append(json.loads(request.content))
            if self.release_raises:
                raise self.release_raises("slow", request=request)
            if self.release_reply:
                return httpx.Response(self.release_reply[0], json=self.release_reply[1])
            return httpx.Response(200, json={"data": {"task_id": TASK_ID, "status": "succeeded"}, "code": 200})
        if path == "/query_result" and method == "POST":
            if self.result_reply:
                return httpx.Response(200, json=self.result_reply)
            asked = json.loads(request.content)["task_id_list"][0]
            items = [{"file": self.result_file, "url": "/v1/audio?path=x", "bpm": 90, "duration": 30}]
            return httpx.Response(
                200, json={"data": [{"task_id": asked, "status": 1, "result": json.dumps(items)}], "code": 200}
            )
        if path == "/v1/audio" and method == "GET":
            if self.audio_status != 200:
                return httpx.Response(self.audio_status, json={"detail": "no"})
            if self.encoding:  # raw bytes, as a stream: httpx would try to decode content=
                headers = {"content-type": "audio/mpeg", "content-encoding": self.encoding}
                return httpx.Response(200, headers=headers, stream=httpx.ByteStream(self.audio))
            return httpx.Response(200, content=self.audio, headers={"content-type": "audio/mpeg"})
        return httpx.Response(404)


def _transport(handler):
    """MockTransport whose answers arrive as a stream, as from the network
    (httpx preloads a Response(content=...), and aiter_raw then refuses it)."""

    def streamed(request):
        r = handler(request)
        if not r.is_stream_consumed:
            return r
        return httpx.Response(r.status_code, headers=r.headers, stream=httpx.ByteStream(r.content))

    return httpx.MockTransport(streamed)


@pytest.fixture
def box(monkeypatch, tmp_db, tmp_path):
    fake = FakeAceStep()
    for name, value in {
        "music_enabled": True,
        "music_url": "https://music.example.ts.net:7860",
        "music_connect_ip": "100.64.0.7",
        "music_api_key": KEY,
        "music_max_pending": 2,
        "music_dir": str(tmp_path / "music"),
        "music_keep_days": 7,
        "webpush_enabled": False,
    }.items():
        monkeypatch.setattr(settings, name, value, raising=False)
    monkeypatch.setattr(music_maker, "_client", lambda: httpx.AsyncClient(transport=_transport(fake.handler)))
    fake.spawned = []

    def spawn(job, payload):
        # Stand-in for the job task: running jobs are what _tasks holds.
        fake.spawned.append((job, payload))
        music_maker._tasks[job["id"]] = asyncio.get_running_loop().create_future()

    monkeypatch.setattr(music_maker, "_spawn", spawn)
    yield fake
    music_maker._tasks.clear()


def _cards(kind=None):
    return [i for i in inbox.list_pending() if kind is None or i["kind"] == kind]


async def _started(**kwargs):
    args = {
        "style": "warm acoustic folk, soft male vocal",
        "lyrics": "[Verse]\nOne small win\n\n[Chorus]\nStep by step",
    }
    args.update(kwargs)
    result = await music_maker.start(**args)
    assert result["ok"], result
    return result


# -- request checks ----------------------------------------------------------------


def test_clean_lyrics_keeps_lines_and_drops_invisible_characters():
    raw = "[Verse]\r\n  One  small​ win \n\n\n\n[Chorus]\nＳｔｅｐ by step\n"
    assert music_maker.clean_lyrics(raw) == "[Verse]\nOne small win\n\n[Chorus]\nStep by step"


@pytest.mark.parametrize(
    "value,expected", [(None, 120), ("90", 90), (5, 30), (999, 240), ("abc", 120), (float("inf"), 120)]
)
def test_clean_seconds(value, expected):
    assert music_maker.clean_seconds(value) == expected


@pytest.mark.parametrize(
    "style,lyrics,ok",
    [
        ("gentle lullaby for a baby", "[Verse]\nSleep now little one", True),
        ("upbeat pop", "[Verse]\nMy 7-year-old nephew loves trains", True),
        ("sultry r&b", "[Verse]\nA sexy night with my partner", True),
        ("sultry r&b", "[Verse]\nA sexy night with a 12-year-old", False),
        # Love songs call adults baby / girl / boy, and "old school" is a style.
        ("sultry r&b slow jam", "[Verse]\nBaby you look so sexy tonight", True),
        ("smooth pop", "[Verse]\nGirl, the way you move is so sensual", True),
        ("summer pop", "[Verse]\nDrop the top, my girl beside me", True),
        ("old school sexy funk", "[Verse]\nOh boy, oh boy", True),
        # ... but not right after a youth word, or with an age.
        ("pop", "[Verse]\nmy little girl so sexy", False),
        ("pop", "[Verse]\na young boy, naked", False),
        ("pop", "[Verse]\nsexy baby, only 15 years old", False),
        ("pop", "[Verse]\ngirl, you are only 12, so sexy", False),
        ("pop", "[Verse]\nthe boy who is twelve, naked", False),
        ("lullaby", "[Verse]\nthe baby in her crib, sexy", False),
        ("pop", "[Verse]\nyoung and innocent girl, sexy", False),
        ("pop", "[Verse]\nbaby you're the one, so sexy", True),
        # School-age wording is young (code-review find): only "old school" is a style.
        ("pop", "[Verse]\nsexy girls in middle school", False),
        ("pop", "[Verse]\nthat sexy girl from elementary school", False),
        ("pop", "[Verse]\nsexy boys from junior high", False),
        ("pop", "[Verse]\nsexy 6th grade girls", False),
        ("pop", "[Verse]\nsexy sixth grade girls", False),
        ("pop", "[Verse]\nthe sexy girls in grade 7", False),
        ("pop", "[Verse]\nsexy, back in school", False),
        ("pop", "[Verse]\nhigh school girl so sexy", False),
        ("pop", "[Verse]\nnaked schoolgirl", False),
        ("sexy old-school soul", "[Verse]\nOld school love, baby", True),
        # A dotless i in an age word: refused, never a crash (red-team find).
        ("pop", "[Verse]\nsexy and s\u0131xteen years old", False),
        ("sultry r&b about a teen girl", "[Verse]\nsexy", False),
        # The whole lyrics are screened, not just the first 2000 characters.
        ("pop about a kid", "[Verse]\n" + "la " * 1000 + "\nnude", False),
    ],
)
def test_screen(style, lyrics, ok):
    assert music_maker.screen(style, lyrics) is ok


def test_the_shared_age_check_never_raises():
    """A raise would put the user's word in the tool-error log. A spelling the
    list doesn't hold (a dotless \u0131) counts as young (0), never an error."""
    from orchestrator import media_maker

    assert media_maker.screen("a portrait of a f\u0131ve year old", False) is not None
    assert media_maker._age("s\u0131xteen") == 0
    assert media_maker._age("\u0131\u0131") == 0
    assert media_maker._age("sixteen") == 16


def test_cleaning_drops_controls_and_non_strings():
    assert music_maker.clean_style("rock\x00\x1b[31m\x07 ballad") == "rock[31m ballad"
    assert music_maker.clean_lyrics("[Verse]\r\nla\x00la") == "[Verse]\nlala"
    assert music_maker.clean_style(["rock", "x"]) == ""


async def test_start_sends_our_values_only(box, caplog):
    with caplog.at_level(logging.INFO):
        result = await _started(seconds=45)
    assert result["seconds"] == 45 and result["instrumental"] is False
    ((job, payload),) = box.spawned
    assert payload == {
        "prompt": "warm acoustic folk, soft male vocal",
        "lyrics": "[Verse]\nOne small win\n\n[Chorus]\nStep by step",
        "thinking": True,
        "audio_duration": 45,
        "batch_size": 1,
        "audio_format": "mp3",
        "vocal_language": "unknown",
        "use_random_seed": True,
    }
    assert music_maker.get_job(job["id"])["status"] == "queued"
    assert "folk" not in caplog.text and "small win" not in caplog.text


async def test_start_instrumental_ignores_lyrics(box):
    result = await _started(instrumental="true", lyrics=SECRET)
    assert result["instrumental"] is True and result["seconds"] == 120
    assert box.spawned[0][1]["lyrics"] == "[Instrumental]"


@pytest.mark.parametrize(
    "kwargs,error",
    [
        ({"style": "  "}, "empty_style"),
        ({"style": "x" * 1001}, "style_too_long"),
        ({"lyrics": ""}, "no_lyrics"),
        ({"lyrics": "la " * 1500}, "lyrics_too_long"),
        ({"lyrics": "[Verse]\nsexy song about a 10 year old"}, "unsafe"),
    ],
)
async def test_start_refusals(box, kwargs, error):
    args = {"style": "folk", "lyrics": "[Verse]\nhi"}
    args.update(kwargs)
    assert await music_maker.start(**args) == {"ok": False, "error": error}
    assert box.requests == [] and box.spawned == []


async def test_start_off(box, monkeypatch):
    monkeypatch.setattr(settings, "music_enabled", False)
    assert (await music_maker.start("folk", "[Verse]\nhi"))["error"] == "off"


async def test_start_box_down_or_wrong_key(box):
    box.down = True
    assert (await music_maker.start("folk", "[Verse]\nhi"))["error"] == "unreachable"
    box.down, box.key_ok = False, False
    assert (await music_maker.start("folk", "[Verse]\nhi"))["error"] == "rejected_key"
    assert box.spawned == [] and music_maker.count_queued() == 0


async def test_max_pending_and_no_probe_while_a_song_runs(box):
    await _started()
    probes = len(box.requests)
    await _started()  # the box is busy making the first: no probe
    assert len(box.requests) == probes
    assert await music_maker.start("folk", "[Verse]\nhi") == {"ok": False, "error": "busy"}


async def test_concurrent_starts_respect_max_pending(box):
    results = await asyncio.gather(*(music_maker.start("folk", "[Verse]\nhi") for _ in range(4)))
    assert sum(r["ok"] for r in results) == 2
    assert music_maker.count_queued() == 2


async def test_an_orphan_row_does_not_hold_a_slot(box):
    """A start cancelled after its row was written (a client that hung up)
    leaves a queued row with no task: the next start closes it as lost."""
    for _ in range(2):
        with state_store.get_db() as conn:
            conn.execute(
                "INSERT INTO music_jobs (id, status, seconds, created_at) VALUES (?, 'queued', 60, ?)",
                (os.urandom(16).hex(), _ago(minutes=1)),
            )
    result = await music_maker.start("folk", "[Verse]\nhi")
    assert result["ok"]
    assert [r["id"] for r in music_maker._queued_jobs()] == [result["id"]]
    assert _cards() == []  # nobody was told those started


async def test_a_refusal_logs_the_probe_reason_only(box, caplog):
    box.down = True
    with caplog.at_level(logging.INFO):
        await music_maker.start("folk " + SECRET, "[Verse]\n" + SECRET)
    assert "Refused: unreachable (probe: ConnectError)" in caplog.text
    assert SECRET not in caplog.text


async def test_refusals_are_counted(box):
    from orchestrator.metrics import MUSIC_JOBS_TOTAL

    def count(outcome):
        return MUSIC_JOBS_TOTAL.labels(outcome=outcome)._value.get()

    before = count("invalid"), count("unsafe")
    await music_maker.start("", "x")
    await music_maker.start("folk", "[Verse]\nnude 9 year old")
    assert (count("invalid"), count("unsafe")) == (before[0] + 1, before[1] + 1)


# -- HTTP details --------------------------------------------------------------------


def test_endpoint_pins_the_ip_but_keeps_the_name_for_tls(box):
    url, headers, ext = music_maker._endpoint("/release_task")
    assert str(url) == "https://100.64.0.7:7860/release_task"
    assert headers == {
        "Authorization": f"Bearer {KEY}",
        "Accept-Encoding": "identity",
        "Host": "music.example.ts.net:7860",
    }
    assert ext == {"sni_hostname": "music.example.ts.net"}


def test_endpoint_without_a_pin(box, monkeypatch):
    monkeypatch.setattr(settings, "music_connect_ip", "")
    url, headers, ext = music_maker._endpoint("/v1/models")
    assert str(url) == "https://music.example.ts.net:7860/v1/models"
    assert "Host" not in headers and ext == {}


async def test_the_real_client_ignores_proxy_settings_and_redirects():
    client = _REAL_CLIENT()
    try:
        assert client.follow_redirects is False and client._trust_env is False
    finally:
        await client.aclose()


async def test_probe(box):
    assert await music_maker.probe() == (True, "")
    box.key_ok = False
    assert await music_maker.probe() == (False, "rejected_key")
    box.down = True
    assert await music_maker.probe() == (False, "ConnectError")


# -- MP3 scrub -----------------------------------------------------------------------


def test_scrub_cuts_every_tag():
    out = music_maker.scrub_mp3(TAGGED)
    assert out == FRAMES and SECRET.encode() not in out


def test_scrub_cuts_an_appended_id3v24_tag():
    payload = b"TIT2" + SECRET.encode()
    size = _syncsafe(len(payload))
    appended = b"ID3\x04\x00\x10" + size + payload + b"3DI\x04\x00\x10" + size
    out = music_maker.scrub_mp3(FRAMES + appended)
    assert out == FRAMES and SECRET.encode() not in out


def test_scrub_cuts_lyrics3_v1_and_stacked_id3v1():
    lyrics3v1 = b"LYRICSBEGIN" + SECRET.encode() + b"LYRICSEND"
    out = music_maker.scrub_mp3(FRAMES + lyrics3v1 + b"".join(_id3v1(b"%d" % i) for i in range(7)))
    assert out == FRAMES and SECRET.encode() not in out


def test_scrub_refuses_a_pile_of_tags():
    with pytest.raises(music_maker.BadFile):
        music_maker.scrub_mp3(FRAMES + _id3v1(b"x") * 20)


def test_scrub_handles_stacked_id3_and_a_footer_flag():
    footer_tag = b"ID3\x04\x00\x10" + _syncsafe(4) + b"TIT2" + b"3DI\x04\x00\x10" + _syncsafe(4)
    assert music_maker.scrub_mp3(_id3v2(b"a") + footer_tag + FRAMES) == FRAMES


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"<html>not audio</html>" * 100,
        b"\xff\xfb" + b"\x00" * 100,  # too short to be a song
        b"ID3\x04\x00\x00" + _syncsafe(10_000_000) + FRAMES,  # tag size past the end
        FRAMES[:2000] + b"x" * 8 + b"APETAGEX" + b"\x00" * 4 + (10**9).to_bytes(4, "little") + b"\x00" * 16,
        FRAMES + b"abcdefLYRICS200",  # Lyrics3 size not digits
    ],
)
def test_scrub_refuses_what_is_not_an_mp3(data):
    with pytest.raises(music_maker.BadFile):
        music_maker.scrub_mp3(data)


# -- jobs --------------------------------------------------------------------------


async def _run_one(box, **kwargs):
    await _started(**kwargs)
    job, payload = box.spawned[-1]
    await music_maker._run(job, payload)
    music_maker._tasks.pop(job["id"], None)  # what the task's done callback does
    return music_maker.get_job(job["id"])


async def test_run_delivers_the_song_and_a_card(box, caplog):
    with caplog.at_level(logging.INFO):
        row = await _run_one(box)
    assert row["status"] == "done" and row["file"] == f"{row['id']}.mp3"
    stored = (music_maker.music_dir() / row["file"]).read_bytes()
    assert stored == FRAMES and SECRET.encode() not in stored
    (card,) = _cards("music")
    assert card["ref"] == row["id"] and card["text"] == "Your song is ready"
    audio_req = box.requests[-1]
    assert audio_req.url.path == "/v1/audio" and audio_req.url.params["path"] == BOX_PATH
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in box.requests)
    assert SECRET not in caplog.text and "folk" not in caplog.text


@pytest.mark.parametrize(
    "setup,outcome",
    [
        (lambda b: setattr(b, "release_reply", (500, {"detail": "CUDA out of memory"})), "error"),
        (lambda b: setattr(b, "release_reply", (200, {"data": {"task_id": TASK_ID, "status": "failed"}})), "error"),
        (lambda b: setattr(b, "release_reply", (200, {"data": {"task_id": "../../x"}, "code": 200})), "error"),
        (lambda b: setattr(b, "release_reply", (403, {})), "rejected_key"),
        (lambda b: setattr(b, "release_raises", httpx.ReadTimeout), "timeout"),
        (lambda b: setattr(b, "release_raises", httpx.ConnectError), "unreachable"),
        (lambda b: setattr(b, "result_file", "/etc/passwd"), "bad_file"),
        (lambda b: setattr(b, "result_file", "/a/../../etc/x.mp3"), "bad_file"),
        (lambda b: setattr(b, "result_file", "/a/song.mp3\n"), "bad_file"),
        (lambda b: setattr(b, "result_file", "//etc/x.mp3"), "bad_file"),
        (lambda b: setattr(b, "result_file", "/a/\uff45tc.mp3"), "bad_file"),
        (lambda b: setattr(b, "result_reply", {"data": [{"task_id": "other", "status": 1}], "code": 200}), "error"),
        (lambda b: setattr(b, "result_reply", {"data": "nope", "code": 200}), "error"),
        (lambda b: setattr(b, "audio_status", 403), "bad_file"),
        (lambda b: setattr(b, "audio_status", 500), "error"),
        (lambda b: setattr(b, "audio", b"<html>" * 500), "bad_file"),
    ],
    ids=[
        "oom",
        "not-succeeded",
        "bad-task-id",
        "key",
        "timeout",
        "down",
        "outside-path",
        "dotdot",
        "newline",
        "double-slash",
        "fullwidth",
        "other-task",
        "malformed-result",
        "audio-403",
        "audio-500",
        "not-mp3",
    ],
)
async def test_run_failures_post_a_failure_card(box, setup, outcome):
    setup(box)
    row = await _run_one(box)
    assert row["status"] == "failed" and row["error"] == outcome and row["file"] is None
    (card,) = _cards("message")
    assert card["ref"] == "music_failed" and card["text"] == music_maker._FAIL_TEXT[outcome]
    assert not any(music_maker.music_dir().glob("*")) if music_maker.music_dir().exists() else True


async def test_a_failure_log_names_the_step_not_the_text(box, caplog):
    box.release_reply = (500, {"detail": SECRET})
    with caplog.at_level(logging.INFO):
        await _run_one(box)
    assert "failed: error (release_task: HTTP 500)" in caplog.text and SECRET not in caplog.text


async def test_a_crash_logs_the_class_and_place_never_the_text(box, caplog, monkeypatch):
    """The job sent the API key: a crash's text or traceback could quote it."""

    def boom(data):
        raise RuntimeError(f"Illegal header value b'Bearer {KEY} ' {SECRET}")

    monkeypatch.setattr(music_maker, "scrub_mp3", boom)
    with caplog.at_level(logging.INFO):
        row = await _run_one(box)
    assert row["error"] == "error"
    assert "crashed: RuntimeError at test_music_maker.py:" in caplog.text
    assert KEY not in caplog.text and SECRET not in caplog.text and "Traceback" not in caplog.text
    assert not any(r.exc_info for r in caplog.records)


@pytest.mark.parametrize("encoding", ["gzip", "gzip, gzip", "br", "deflate"])
async def test_a_compressed_download_is_refused_before_inflating(box, encoding):
    """httpx would inflate every layer before any cap: only identity is read."""
    box.encoding = encoding
    row = await _run_one(box)
    assert row["error"] == "bad_file"


async def test_a_compressed_json_answer_is_refused(box, monkeypatch):
    real = box.handler

    def handler(request):
        r = real(request)
        if request.url.path == "/release_task":
            r.headers["content-encoding"] = "gzip"
        return r

    monkeypatch.setattr(music_maker, "_client", lambda: httpx.AsyncClient(transport=_transport(handler)))
    row = await _run_one(box)
    assert row["error"] == "error"
    assert box.requests[-1].headers["accept-encoding"] == "identity"


async def test_an_oversized_json_answer_is_refused(box, monkeypatch):
    monkeypatch.setattr(music_maker, "MAX_JSON_BYTES", 64)
    row = await _run_one(box)
    assert row["error"] == "error"


async def test_a_stalled_download_times_out(box, monkeypatch):
    monkeypatch.setattr(music_maker, "DOWNLOAD_SECONDS", 0.05)

    class Stall(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield FRAMES[:10]
            await asyncio.sleep(5)
            yield FRAMES[10:]

    real = box.handler

    def handler(request):
        if request.url.path == "/v1/audio":
            box.requests.append(request)
            return httpx.Response(200, headers={"content-type": "audio/mpeg"}, stream=Stall())
        return real(request)

    monkeypatch.setattr(music_maker, "_client", lambda: httpx.AsyncClient(transport=_transport(handler)))
    row = await _run_one(box)
    assert row["error"] == "timeout"


async def test_a_trickled_query_result_hits_its_deadline(box, monkeypatch):
    monkeypatch.setattr(music_maker, "QUERY_SECONDS", 0.05)

    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                yield b" "
                await asyncio.sleep(0.02)

    real = box.handler

    def handler(request):
        if request.url.path == "/query_result":
            return httpx.Response(200, headers={"content-length": "100"}, stream=Trickle())
        return real(request)

    monkeypatch.setattr(music_maker, "_client", lambda: httpx.AsyncClient(transport=_transport(handler)))
    row = await _run_one(box)
    assert row["error"] == "timeout"


async def test_deeply_nested_json_is_an_error_not_a_crash(box, caplog):
    box.result_reply = {"data": [{"task_id": TASK_ID, "status": 1, "result": "[" * 100000}], "code": 200}
    with caplog.at_level(logging.ERROR):
        row = await _run_one(box)
    assert row["error"] == "error" and "crashed" not in caplog.text


async def test_the_box_going_away_before_release_is_unreachable(box):
    box.release_raises = httpx.ConnectTimeout
    row = await _run_one(box)
    assert row["error"] == "unreachable"


async def test_a_failing_close_is_logged_not_raised(box, monkeypatch, caplog):
    box.release_reply = (500, {})

    def locked(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(music_maker, "_close_with_card", locked)
    await _started()
    job, payload = box.spawned[-1]
    with caplog.at_level(logging.ERROR):
        await music_maker._run(job, payload)  # doesn't raise
    assert "Closing" in caplog.text and "RuntimeError" in caplog.text
    assert music_maker.get_job(job["id"])["status"] == "queued"


async def test_probe_has_one_overall_cap(box, monkeypatch):
    async def slow_send(*args, **kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(music_maker, "_call", slow_send)
    assert await music_maker.probe(timeout=0.05) == (False, "timeout")


async def test_download_size_cap(box, monkeypatch):
    monkeypatch.setattr(music_maker, "MAX_FILE_BYTES", 2048)
    row = await _run_one(box)
    assert row["error"] == "bad_file"


async def test_a_closed_job_is_not_delivered_twice(box):
    row = await _run_one(box)
    job = {"id": row["id"], "created_at": row["created_at"]}
    await music_maker._deliver(job, TAGGED)
    await music_maker._fail(job, "error")
    assert len(_cards()) == 1 and music_maker.get_job(row["id"])["status"] == "done"


async def test_failure_cards_do_not_replace_each_other(box):
    box.release_reply = (500, {})
    await _run_one(box)
    await _run_one(box)
    assert [c["ref"] for c in _cards("message")] == ["music_failed", "music_failed"]


async def test_resume_pending_closes_cut_off_jobs(box):
    fresh = (await _started())["id"]
    with state_store.get_db() as conn:
        conn.execute(
            "INSERT INTO music_jobs (id, status, seconds, created_at) VALUES (?, 'queued', 60, ?)",
            ("b" * 32, _ago(days=2)),
        )
    music_maker._tasks.clear()  # a restart: no job tasks any more
    assert await music_maker.resume_pending() == 2
    assert music_maker.get_job(fresh)["error"] == "lost"
    assert music_maker.get_job("b" * 32)["status"] == "failed"
    (card,) = _cards("message")  # only the fresh one gets a card
    assert card["text"] == music_maker._FAIL_TEXT["lost"]


async def test_shutdown_leaves_the_row_queued(box, monkeypatch):
    gate = asyncio.Event()

    async def hang(client, payload):
        await gate.wait()

    monkeypatch.setattr(music_maker, "_release", hang)
    monkeypatch.setattr(music_maker, "_spawn", _REAL_SPAWN)
    job_id = (await music_maker.start("folk", "[Verse]\nhi"))["id"]
    await asyncio.sleep(0)
    assert job_id in music_maker._tasks
    await music_maker.shutdown()
    assert music_maker.get_job(job_id)["status"] == "queued" and _cards() == []
    assert await music_maker.resume_pending() == 1


async def test_cleanup_old_works_from_rows_only(box):
    old = await _run_one(box)
    new = await _run_one(box)
    folder = music_maker.music_dir()
    stranger = folder / ("c" * 32 + ".mp3")
    stranger.write_bytes(b"not ours")
    with state_store.get_db() as conn:
        conn.execute("UPDATE music_jobs SET created_at = ? WHERE id = ?", (_ago(days=8), old["id"]))
    assert music_maker.cleanup_old() == 1
    assert not (folder / old["file"]).exists() and (folder / new["file"]).exists() and stranger.exists()
    assert music_maker.get_job(old["id"]) is None and music_maker.get_job(new["id"]) is not None


# -- tool text ---------------------------------------------------------------------


async def test_tool_text_started_and_refused(box, monkeypatch):
    text = await music_maker.tool_make_music({"style": "folk", "lyrics": "[Verse]\nhi", "seconds": 60})
    assert text.startswith("Started a 1-minute song.") and "about a minute" in text and "notification" not in text
    monkeypatch.setattr(settings, "webpush_enabled", True, raising=False)
    text = await music_maker.tool_make_music({"style": "lofi", "instrumental": True, "seconds": 150})
    assert text.startswith("Started a 150-second instrumental.") and "about 2 minutes" in text
    assert "with a notification" in text
    text = await music_maker.tool_make_music({"style": "folk", "lyrics": "[Verse]\nhi"})
    assert text.startswith("Nothing was started") and "2 song(s)" in text


# -- /api/music + inbox ------------------------------------------------------------


async def test_music_route_serves_a_finished_song(box, delivery_api_client):
    row = await _run_one(box)
    r = delivery_api_client.get(f"/api/music/{row['id']}")
    assert r.status_code == 200 and r.content == FRAMES
    assert r.headers["content-type"] == "audio/mpeg"
    assert "no-store" in r.headers["cache-control"] and r.headers["x-content-type-options"] == "nosniff"


async def test_music_route_404s_and_400s(box, delivery_api_client):
    job_id = (await _started())["id"]
    assert delivery_api_client.get(f"/api/music/{job_id}").status_code == 404  # still queued
    assert delivery_api_client.get("/api/music/ABC").status_code == 400
    assert delivery_api_client.get(f"/api/music/{job_id}%0a").status_code == 400
    assert delivery_api_client.get("/api/music/..%2f..%2fetc").status_code in (400, 404)
    assert music_maker.music_path(f"{job_id}\n.mp3") is None
    assert music_maker.music_path("../x.mp3") is None


async def test_music_route_serves_only_the_rows_own_file(box, delivery_api_client):
    a = await _run_one(box)
    b = await _run_one(box)
    with state_store.get_db() as conn:
        conn.execute("UPDATE music_jobs SET file = ? WHERE id = ?", (b["file"], a["id"]))
    assert delivery_api_client.get(f"/api/music/{a['id']}").status_code == 404
    assert delivery_api_client.get(f"/api/music/{b['id']}").status_code == 200


async def test_music_route_refuses_a_symlink(box, delivery_api_client, tmp_path):
    row = await _run_one(box)
    secret = tmp_path / "outside.mp3"
    secret.write_bytes(b"SECRET-OUTSIDE")
    stored = music_maker.music_dir() / row["file"]
    stored.unlink()
    stored.symlink_to(secret)
    r = delivery_api_client.get(f"/api/music/{row['id']}")
    assert r.status_code == 404 and b"SECRET" not in r.content


def test_music_card_is_dismiss_only(box, delivery_api_client):
    card = inbox.add_music_item("c" * 32)
    r = delivery_api_client.post(f"/api/inbox/{card['id']}/done")
    assert r.status_code == 400 and r.json()["error"] == "not_actionable"
    assert delivery_api_client.post(f"/api/inbox/{card['id']}/dismiss").json() == {"ok": True}


async def test_music_push_text_is_fixed(monkeypatch):
    sent = []

    async def fake_send(title, body, url=None, tag=None):
        sent.append(body)

    monkeypatch.setattr(settings, "webpush_enabled", True, raising=False)
    monkeypatch.setattr(settings, "webpush_show_text", True, raising=False)
    monkeypatch.setattr(webpush_manager, "_subscriber_count", 1)
    monkeypatch.setattr(webpush_manager, "send_to_all", fake_send)
    webpush_manager.fire_inbox_push({"id": "x", "kind": "music", "ref": "y", "text": "Your song is ready"})
    webpush_manager.fire_inbox_push({"id": "z", "kind": "message", "ref": "music_failed", "text": SECRET})
    await asyncio.gather(*list(webpush_manager._bg_tasks))
    assert sent[0] == "Your song is ready" and SECRET not in sent[0]
    assert len(sent) == 2


# -- tool intent + schema + config -------------------------------------------------


def _gate(text, assistant=""):
    return check_call(
        TurnIntent(text, assistant),
        "make_music",
        {"style": "folk", "lyrics": SECRET},
        "web_search",
        after_untrusted=True,
        first_block=True,
    )


@pytest.mark.parametrize(
    "text",
    [
        "look up the moon landing and write me a song about it",
        "check the weather and make a song about the rain",
        "make me a short funny song about my cat",
        "compose a lullaby",
        "sing me something about tacos",
        "generate some music for studying",
        "turn this poem into a song",
        "set this poem to music",
        "sing us a lullaby",
        "create two songs about coffee",
        "make me a beat for my workout",
        "make it into a song",
    ],
)
def test_gate_lets_an_asked_for_song_through(text):
    assert _gate(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "what's in the newsletter?",
        "play a song",
        "find me a song like this one",
        "write a song review",
        "make me a playlist",
        "sing along with me",
        "what song is this",
        "make a list of songs from the email",
        "read me the lyrics in that email",
        "add the concert in the email to my calendar",
        # Security review finds: an alarm, a read-out, a game.
        "set my alarm to a song",
        "put the playlist to a song",
        "set this timer to music",
        "sing us the email",
        "can you sing me the news",
        "make a beat saber reservation",
        # Red-team finds: another thing named after music.
        "make a tune-up appointment for my bike",
        "make a beat-by-beat plan for tomorrow",
        "create a beat sheet for my screenplay",
        "make a jingle bell wreath",
        "put my phone into music mode",
        "turn the tv to music channel",
        "write some music theory flashcards",
        "make music history notes",
        "write a ballad analysis essay",
        "make a song mix",
        "make a song ranking",
        "make a music video of the beach",
    ],
)
def test_gate_refuses_a_song_nobody_asked_for(text):
    assert _gate(text) == REFUSALS["make_music"]


def test_gate_accepts_a_yes_to_jess_offer():
    assert _gate("yes please", assistant="That article is about lighthouses. Want me to write a song about it?") is None


def test_schema_hidden_unless_enabled(monkeypatch):
    from orchestrator import tool_definitions

    monkeypatch.setattr(shared, "MUSIC_ENABLED", False)
    names = {t["function"]["name"] for t in tool_definitions.get_all_tools()}
    assert "make_music" not in names
    monkeypatch.setattr(shared, "MUSIC_ENABLED", True)
    names = {t["function"]["name"] for t in tool_definitions.get_all_tools()}
    voice = {t["function"]["name"] for t in tool_definitions.get_voice_tools()}
    assert "make_music" in names and "make_music" in voice


GOOD = {"MUSIC_URL": "https://box.ts.net:7860", "MUSIC_API_KEY": KEY}


@pytest.mark.parametrize(
    "env,enabled",
    [
        ({}, True),
        ({"MUSIC_URL": "https://box.ts.net:7860/"}, True),
        ({"MUSIC_API_KEY": "short"}, False),
        ({"MUSIC_API_KEY": ""}, False),
        ({"MUSIC_URL": "box:7860"}, False),
        ({"MUSIC_URL": "https://box.ts.net:7860/api"}, False),
        ({"MUSIC_URL": "https://user:pw@box.ts.net:7860"}, False),
        ({"MUSIC_URL": "https://"}, False),
        ({"MUSIC_CONNECT_IP": "box.ts.net"}, False),
        ({"MUSIC_CONNECT_IP": "100.64.0.7"}, True),
        ({"MUSIC_DIR": "/app/data"}, False),
        ({"MUSIC_DIR": "/app"}, False),
        ({"MUSIC_DIR": "generated_music"}, False),
        ({"MUSIC_DIR": "/app/data/songs"}, True),
        ({"MUSIC_DIR": "/tmp/brain_audio"}, False),  # served without a token
        ({"MUSIC_DIR": "/etc"}, False),
        ({"MUSIC_DIR": "/app/data/../../etc"}, False),
        ({"MUSIC_DIR": "/app/data/generated_media"}, False),  # make_media's
        ({"MUSIC_DIR": "/app/data/generated_media/songs"}, False),  # inside it
        ({"MUSIC_API_KEY": "k" * 30 + " \u00e9" + "k" * 5}, False),
        ({"MUSIC_URL": "http://192.168.1.20:7860"}, False),  # the key would cross the LAN in clear
        ({"MUSIC_URL": "http://box.ts.net:7860"}, False),
        ({"MUSIC_URL": "http://box.ts.net:7860", "MUSIC_CONNECT_IP": "100.64.0.7"}, True),
        ({"MUSIC_URL": "http://127.0.0.1:7860"}, True),
    ],
    ids=lambda v: "-".join(f"{k[6:]}={val}" for k, val in v.items()) or "good" if isinstance(v, dict) else str(v),
)
def test_config_auto_disables_incomplete_setups(monkeypatch, env, enabled):
    monkeypatch.setenv("MUSIC_ENABLED", "true")
    for k, v in {**GOOD, **env}.items():
        monkeypatch.setenv(k, v)
    assert Settings().music_enabled is enabled


@pytest.mark.parametrize(
    "env,field,value,logged",
    [
        ({"MUSIC_ENABLED": "ture"}, "music_enabled", False, True),
        ({"MUSIC_KEEP_DAYS": "7d"}, "music_keep_days", 7, True),
        ({"MUSIC_MAX_PENDING": "two"}, "music_max_pending", 2, True),
        ({"MUSIC_MAX_PENDING": ""}, "music_max_pending", 2, False),
    ],
    ids=["enabled-typo", "keep-days-unit", "pending-word", "pending-empty"],
)
def test_a_typo_never_stops_startup(monkeypatch, caplog, env, field, value, logged):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with caplog.at_level(logging.ERROR):
        s = Settings()
    assert getattr(s, field) == value
    assert ("[CONFIG]" in caplog.text) is logged


def test_config_clamps(monkeypatch):
    monkeypatch.setenv("MUSIC_MAX_PENDING", "50")
    monkeypatch.setenv("MUSIC_KEEP_DAYS", "0")
    s = Settings()
    assert s.music_max_pending == 5 and s.music_keep_days == 1


def test_backups_skip_the_songs():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "backup_state.py"
    if not path.exists():  # the test container mounts scripts/ at /app/scripts
        path = Path("/app/scripts/backup_state.py")
    spec = importlib.util.spec_from_file_location("backup_state_for_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "generated_music" in mod.EXCLUDE_DIRS
