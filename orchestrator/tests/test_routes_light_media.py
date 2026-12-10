"""Light Phone: what Jess made (/light/v1/media, /light/v1/media/{id},
/light/v1/music/{id}) and the ``media`` field on Light inbox cards.

Pins: the pairing and feature gates; a file is served only for its own done
row (never another row's file, a symlink, a pruned file or the wrong kind of
file); a picture goes out as a phone-sized JPEG with nothing but pixels; a
video and a song go out byte for byte; every file is ``no-store`` +
``nosniff``; the list and the cards never carry a prompt.

``test_contract_*`` pin the JSON the jess-light Jess tool decodes (its
``MediaWireTest`` uses the same literals)."""

from __future__ import annotations

import io
import logging
import os
import struct

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from orchestrator import (
    inbox,
    light_auth,
    light_chat,
    light_media,
    light_push,
    light_shortcuts,
    media_maker,
    music_maker,
    routes_light,
    routes_light_media,
)
from orchestrator.config import Settings, settings
from orchestrator.metrics import LIGHT_MEDIA_SERVED_TOTAL
from orchestrator.tests._helpers import metric_value

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
DEVICE = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
OTHER_DEVICE = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)
SECRET_PROMPT = "a secret prompt about Nadim"  # must never reach the phone or a log
PIC = "a" * 32
VID = "b" * 32
SONG = "c" * 32
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + os.urandom(4096)
MP3 = b"\xff\xfb\x90\x00" + os.urandom(4096)


def _headers(device: str = DEVICE) -> dict:
    return {"Authorization": f"Bearer {LIGHT}", "X-Light-Device": device}


def _reset():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    routes_light.reset_for_tests()


def _png(size=(1536, 1024)) -> bytes:
    """A picture like ComfyUI's, with the prompt in a text chunk."""
    meta = PngImagePlugin.PngInfo()
    meta.add_text("prompt", SECRET_PROMPT)
    meta.add_text("comment", SECRET_PROMPT)  # the JPEG writer would copy this one
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, format="PNG", pnginfo=meta)
    return out.getvalue()


def _done_media(job_id: str, kind: str, data: bytes, ext: str = "") -> None:
    ext = ext or ("png" if kind == "picture" else "mp4")
    media_maker._insert_job(job_id, kind, f"pid-{job_id[:8]}")
    folder = media_maker.media_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{job_id}.{ext}").write_bytes(data)
    assert media_maker._close_job(job_id, "done", f"{job_id}.{ext}")


def _png_cut_in_second_idat() -> bytes:
    """A noisy PNG (several IDAT chunks) cut 4 bytes into the second IDAT's
    header: Image.open succeeds, the decode in convert() raises SyntaxError."""
    out = io.BytesIO()
    Image.frombytes("RGB", (600, 600), os.urandom(600 * 600 * 3)).save(out, format="PNG")
    data = out.getvalue()
    at, idats = 8, []
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        if data[at + 4 : at + 8] == b"IDAT":
            idats.append(at)
        at += 12 + length
    assert len(idats) >= 2
    return data[: idats[1] + 4]


def _done_song(job_id: str, data: bytes = MP3) -> None:
    music_maker._insert_job(job_id, 120)
    folder = music_maker.music_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{job_id}.mp3").write_bytes(data)
    assert music_maker._close_job(job_id, "done", f"{job_id}.mp3")


@pytest.fixture
def client(tmp_db, tmp_path, monkeypatch):
    import orchestrator.orchestrator as orch

    monkeypatch.setattr(settings, "light_enabled", True)
    monkeypatch.setattr(settings, "light_token", LIGHT)
    monkeypatch.setattr(settings, "light_previous_token", "")
    monkeypatch.setattr(settings, "light_edge_subnet", "10.213.251.0/29")
    monkeypatch.setattr(settings, "light_edge_address", "10.213.251.2")
    monkeypatch.setattr(settings, "light_media_enabled", True)
    monkeypatch.setattr(settings, "comfyui_enabled", True)
    monkeypatch.setattr(settings, "music_enabled", True)
    monkeypatch.setattr(settings, "comfyui_media_dir", str(tmp_path / "media"))
    monkeypatch.setattr(settings, "music_dir", str(tmp_path / "music"))
    monkeypatch.setattr(settings, "api_token", API)
    monkeypatch.setattr(orch, "API_TOKEN", API)
    monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
    _reset()
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light.router)
    app.include_router(routes_light_media.router)
    yield TestClient(app, client=EDGE_CLIENT)
    _reset()


def _approve(device: str = DEVICE) -> None:
    light_push.open_pairing(600)
    out = light_push.register_device(device, "Light - Jess", "1.3.0", None)
    assert out["error"] is None and out["device"]["approved"]


@pytest.fixture
def paired(client):
    _approve()
    return client


def _count(kind: str, result: str) -> float:
    return metric_value(LIGHT_MEDIA_SERVED_TOTAL, type=kind, result=result)


# ===========================================================================
# Gates
# ===========================================================================

ROUTES = ["/light/v1/media", f"/light/v1/media/{PIC}", f"/light/v1/music/{SONG}"]


class TestGate:
    @pytest.mark.parametrize("path", ROUTES)
    def test_not_registered_is_409(self, client, path):
        r = client.get(path, headers=_headers())
        assert r.status_code == 409
        assert r.json()["error"] == "not_registered"

    @pytest.mark.parametrize("path", ROUTES)
    def test_no_token_is_401(self, paired, path):
        r = paired.get(path, headers={"X-Light-Device": DEVICE})
        assert r.status_code == 401

    @pytest.mark.parametrize("path", ROUTES)
    def test_switched_off_is_404(self, paired, monkeypatch, path):
        monkeypatch.setattr(settings, "light_media_enabled", False)
        r = paired.get(path, headers=_headers())
        assert r.status_code == 404
        assert r.json()["error"] == "feature_off"

    def test_off_when_jess_can_make_nothing(self, paired, monkeypatch):
        monkeypatch.setattr(settings, "comfyui_enabled", False)
        monkeypatch.setattr(settings, "music_enabled", False)
        assert paired.get("/light/v1/media", headers=_headers()).json()["error"] == "feature_off"

    def test_device_answer_advertises_media(self, paired, monkeypatch):
        r = paired.post("/light/v1/device", headers=_headers(), json={"name": "Light", "app_version": "1.3.0"})
        assert r.json()["features"]["media"] is True
        monkeypatch.setattr(settings, "light_media_enabled", False)
        r = paired.post("/light/v1/device", headers=_headers(), json={"name": "Light", "app_version": "1.3.0"})
        assert r.json()["features"]["media"] is False

    @pytest.mark.parametrize("bad", ["abc", "A" * 32, "g" * 32, "a" * 33, "a" * 31 + "."])
    def test_bad_ids_are_400(self, paired, bad):
        before, song_before = _count("media", "bad_id"), _count("song", "bad_id")
        assert paired.get(f"/light/v1/media/{bad}", headers=_headers()).status_code == 400
        assert paired.get(f"/light/v1/music/{bad}", headers=_headers()).status_code == 400
        assert _count("media", "bad_id") == before + 1
        assert _count("song", "bad_id") == song_before + 1

    def test_each_kind_follows_its_own_maker(self, paired, monkeypatch):
        _done_media(PIC, "picture", _png((64, 64)))
        _done_song(SONG)
        inbox.add_music_item(SONG)
        monkeypatch.setattr(settings, "music_enabled", False)  # songs left from when it was on
        assert paired.get(f"/light/v1/music/{SONG}", headers=_headers()).json()["error"] == "feature_off"
        assert [i["type"] for i in paired.get("/light/v1/media", headers=_headers()).json()["items"]] == ["picture"]
        assert "media" not in paired.get("/light/v1/inbox", headers=_headers()).json()["items"][0]
        monkeypatch.setattr(settings, "music_enabled", True)
        monkeypatch.setattr(settings, "comfyui_enabled", False)
        assert paired.get(f"/light/v1/media/{PIC}", headers=_headers()).json()["error"] == "feature_off"
        assert [i["type"] for i in paired.get("/light/v1/media", headers=_headers()).json()["items"]] == ["song"]

    @pytest.mark.parametrize(
        "value,expected,logged",
        [("flase", False, True), ("false", False, False), ("", True, False), ("on", True, False)],
    )
    def test_a_typo_in_the_switch_reads_as_off(self, monkeypatch, caplog, value, expected, logged):
        monkeypatch.setenv("LIGHT_MEDIA_ENABLED", value)
        with caplog.at_level(logging.ERROR):
            assert Settings().light_media_enabled is expected
        assert ("LIGHT_MEDIA_ENABLED" in caplog.text) is logged


# ===========================================================================
# Files
# ===========================================================================


class TestPicture:
    def test_phone_sized_jpeg_with_nothing_but_pixels(self, paired):
        _done_media(PIC, "picture", _png())
        before = _count("picture", "ok")
        r = paired.get(f"/light/v1/media/{PIC}", headers=_headers())
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"
        assert r.headers["cache-control"] == "private, no-store"
        assert r.headers["x-content-type-options"] == "nosniff"
        img = Image.open(io.BytesIO(r.content))
        assert img.format == "JPEG"
        assert max(img.size) == light_media.PHONE_PICTURE_SIDE
        assert img.size == (1080, 720)  # aspect kept
        assert "exif" not in img.info and "comment" not in img.info
        assert SECRET_PROMPT.encode() not in r.content
        assert _count("picture", "ok") == before + 1

    def test_small_picture_not_enlarged(self, paired):
        _done_media(PIC, "picture", _png((512, 512)))
        img = Image.open(io.BytesIO(paired.get(f"/light/v1/media/{PIC}", headers=_headers()).content))
        assert img.size == (512, 512)

    def test_broken_png_is_404_and_counted(self, paired, caplog):
        _done_media(PIC, "picture", b"\x89PNG\r\n\x1a\n" + b"junk" * 100)
        before = _count("picture", "error")
        with caplog.at_level(logging.WARNING):
            r = paired.get(f"/light/v1/media/{PIC}", headers=_headers())
        assert r.status_code == 404
        assert _count("picture", "error") == before + 1
        assert PIC not in caplog.text

    def test_damage_found_while_decoding_is_404_and_counted(self, paired, caplog):
        _done_media(PIC, "picture", _png_cut_in_second_idat())
        before = _count("picture", "error")
        with caplog.at_level(logging.WARNING):
            r = paired.get(f"/light/v1/media/{PIC}", headers=_headers())
        assert r.status_code == 404
        assert _count("picture", "error") == before + 1
        assert "SyntaxError" in caplog.text and PIC[:8] in caplog.text and PIC not in caplog.text

    def test_too_many_pixels_is_not_decoded(self, paired):
        _done_media(PIC, "picture", _png((2049, 2048)))
        assert paired.get(f"/light/v1/media/{PIC}", headers=_headers()).status_code == 404

    def test_a_jpeg_stored_as_png_is_refused(self, paired):
        out = io.BytesIO()
        Image.new("RGB", (64, 64)).save(out, format="JPEG")
        _done_media(PIC, "picture", out.getvalue())
        assert paired.get(f"/light/v1/media/{PIC}", headers=_headers()).status_code == 404


class TestVideoAndSong:
    def test_video_byte_for_byte(self, paired):
        _done_media(VID, "video", MP4)
        r = paired.get(f"/light/v1/media/{VID}", headers=_headers())
        assert r.status_code == 200
        assert r.content == MP4
        assert r.headers["content-type"] == "video/mp4"
        assert r.headers["cache-control"] == "private, no-store"
        assert r.headers["x-content-type-options"] == "nosniff"

    def test_song_byte_for_byte(self, paired):
        _done_song(SONG)
        before = _count("song", "ok")
        r = paired.get(f"/light/v1/music/{SONG}", headers=_headers())
        assert r.status_code == 200
        assert r.content == MP3
        assert r.headers["content-type"] == "audio/mpeg"
        assert r.headers["cache-control"] == "private, no-store"
        assert _count("song", "ok") == before + 1

    @pytest.mark.parametrize("path", [f"/light/v1/media/{VID}", f"/light/v1/music/{SONG}"])
    def test_one_range_seeks(self, paired, path):
        _done_media(VID, "video", MP4)
        _done_song(SONG)
        r = paired.get(path, headers={**_headers(), "Range": "bytes=10-19"})
        assert r.status_code == 206
        assert len(r.content) == 10

    @pytest.mark.parametrize("path", [f"/light/v1/media/{VID}", f"/light/v1/music/{SONG}"])
    @pytest.mark.parametrize(
        "rng",
        [pytest.param("bytes=0-0,2-2", id="two"), pytest.param("bytes=" + "0" * 70 + "-1", id="long")],
    )
    def test_many_ranges_are_refused_before_parsing(self, paired, path, rng):
        _done_media(VID, "video", MP4)
        _done_song(SONG)
        r = paired.get(path, headers={**_headers(), "Range": rng})
        assert r.status_code == 416
        assert r.json()["error"] == "bad_range"

    def test_files_over_the_send_cap_are_refused(self, paired, monkeypatch):
        _done_media(VID, "video", MP4)
        _done_song(SONG)
        monkeypatch.setattr(light_media, "MAX_SEND_BYTES", 100)
        before = _count("video", "too_big")
        for path in (f"/light/v1/media/{VID}", f"/light/v1/music/{SONG}"):
            r = paired.get(path, headers=_headers())
            assert r.status_code == 404 and r.json()["error"] == "too_big"
        assert _count("video", "too_big") == before + 1

    def test_song_id_on_media_route_is_404(self, paired):
        _done_song(SONG)
        assert paired.get(f"/light/v1/media/{SONG}", headers=_headers()).status_code == 404


class TestOnlyItsOwnFile:
    def test_queued_and_failed_rows_are_404(self, paired):
        media_maker._insert_job(PIC, "picture", "pid-queued")
        assert paired.get(f"/light/v1/media/{PIC}", headers=_headers()).status_code == 404
        media_maker._close_job(PIC, "failed", None, "boom")
        assert paired.get(f"/light/v1/media/{PIC}", headers=_headers()).status_code == 404

    def test_pruned_file_is_404(self, paired):
        _done_media(PIC, "picture", _png())
        (media_maker.media_dir() / f"{PIC}.png").unlink()
        before = _count("media", "not_found")
        assert paired.get(f"/light/v1/media/{PIC}", headers=_headers()).status_code == 404
        assert _count("media", "not_found") == before + 1

    def test_row_pointing_at_another_rows_file_is_404(self, paired):
        _done_media(VID, "video", MP4)
        other = "d" * 32
        media_maker._insert_job(other, "video", "pid-other")
        media_maker._close_job(other, "done", f"{VID}.mp4")
        assert paired.get(f"/light/v1/media/{other}", headers=_headers()).status_code == 404

    def test_wrong_extension_for_its_kind_is_404(self, paired):
        _done_media(VID, "video", _png(), ext="png")
        assert paired.get(f"/light/v1/media/{VID}", headers=_headers()).status_code == 404

    def test_symlinks_are_refused(self, paired, tmp_path):
        outside = tmp_path / "outside.mp4"
        outside.write_bytes(MP4)
        media_maker._insert_job(VID, "video", "pid-link")
        media_maker.media_dir().mkdir(parents=True, exist_ok=True)
        (media_maker.media_dir() / f"{VID}.mp4").symlink_to(outside)
        media_maker._close_job(VID, "done", f"{VID}.mp4")
        assert paired.get(f"/light/v1/media/{VID}", headers=_headers()).status_code == 404

        song_outside = tmp_path / "outside.mp3"
        song_outside.write_bytes(MP3)
        music_maker._insert_job(SONG, 60)
        music_maker.music_dir().mkdir(parents=True, exist_ok=True)
        (music_maker.music_dir() / f"{SONG}.mp3").symlink_to(song_outside)
        music_maker._close_job(SONG, "done", f"{SONG}.mp3")
        assert paired.get(f"/light/v1/music/{SONG}", headers=_headers()).status_code == 404


# ===========================================================================
# The list and the cards
# ===========================================================================


class TestList:
    def test_newest_first_only_what_is_still_there(self, paired, monkeypatch):
        _done_media(PIC, "picture", _png((64, 64)))
        _done_song(SONG)
        _done_media(VID, "video", MP4)
        gone = "e" * 32
        _done_media(gone, "picture", _png((64, 64)))
        (media_maker.media_dir() / f"{gone}.png").unlink()
        media_maker._insert_job("f" * 32, "picture", "pid-queued")
        r = paired.get("/light/v1/media", headers=_headers())
        assert r.status_code == 200
        items = r.json()["items"]
        assert [i["id"] for i in items] == [VID, SONG, PIC]
        assert [i["type"] for i in items] == ["video", "song", "picture"]
        assert all(set(i) == {"id", "type", "created_at"} for i in items)
        assert SECRET_PROMPT not in r.text

    def test_at_most_twenty(self, paired):
        for n in range(25):
            _done_media(f"{n:032x}", "picture", _png((8, 8)))
        assert len(paired.get("/light/v1/media", headers=_headers()).json()["items"]) == 20

    def test_a_failing_list_is_a_counted_503(self, paired, monkeypatch):
        def boom(*_a, **_k):
            raise OSError("disk")

        monkeypatch.setattr(light_media, "made_list", boom)
        before = _count("list", "error")
        r = paired.get("/light/v1/media", headers=_headers())
        assert r.status_code == 503 and r.json()["error"] == "server_error"
        assert _count("list", "error") == before + 1

    def test_contract_list(self, paired):
        _done_song(SONG)
        body = paired.get("/light/v1/media", headers=_headers()).json()
        assert body["ok"] is True
        assert body["items"][0]["type"] == "song"
        assert body["items"][0]["id"] == SONG
        assert isinstance(body["items"][0]["created_at"], str)


class TestCards:
    def test_finished_media_cards_carry_what_to_fetch(self, paired):
        _done_media(PIC, "picture", _png((64, 64)))
        _done_media(VID, "video", MP4)
        _done_song(SONG)
        inbox.add_media_item(PIC, "picture")
        inbox.add_media_item(VID, "video")
        inbox.add_music_item(SONG)
        inbox.add_message_item("light_pairing", "plain message")
        for path, key in (("/light/v1/sync", "cards"), ("/light/v1/inbox", "items")):
            cards = paired.get(path, headers=_headers()).json()[key]
            by_kind = {}
            for c in cards:
                by_kind.setdefault(c["kind"], []).append(c)
            medias = {c["media"]["id"]: c["media"]["type"] for c in by_kind["media"]}
            assert medias == {PIC: "picture", VID: "video"}
            assert by_kind["music"][0]["media"] == {"type": "song", "id": SONG}
            assert "media" not in by_kind["message"][0]
            assert all(c["actions"] == ["dismiss"] for c in by_kind["media"])

    def test_no_media_field_once_the_file_is_gone(self, paired):
        _done_media(PIC, "picture", _png((64, 64)))
        inbox.add_media_item(PIC, "picture")
        (media_maker.media_dir() / f"{PIC}.png").unlink()
        card = paired.get("/light/v1/inbox", headers=_headers()).json()["items"][0]
        assert card["kind"] == "media" and "media" not in card

    def test_no_media_field_while_switched_off(self, paired, monkeypatch):
        _done_media(PIC, "picture", _png((64, 64)))
        inbox.add_media_item(PIC, "picture")
        monkeypatch.setattr(settings, "light_media_enabled", False)
        card = paired.get("/light/v1/sync", headers=_headers()).json()["cards"][0]
        assert "media" not in card

    def test_a_failing_file_check_never_breaks_the_sync(self, paired, monkeypatch):
        _done_media(PIC, "picture", _png((64, 64)))
        inbox.add_media_item(PIC, "picture")
        inbox.add_message_item("light_pairing", "plain message")

        def unreadable(*_a, **_k):
            raise PermissionError("EACCES")

        monkeypatch.setattr(light_media, "card_media", unreadable)
        before = metric_value(LIGHT_MEDIA_SERVED_TOTAL, type="card", result="error")
        for path, key in (("/light/v1/sync", "cards"), ("/light/v1/inbox", "items")):
            r = paired.get(path, headers=_headers())
            assert r.status_code == 200
            cards = r.json()[key]
            assert len(cards) == 2 and all("media" not in c for c in cards)
        assert metric_value(LIGHT_MEDIA_SERVED_TOTAL, type="card", result="error") == before + 2

    def test_contract_card(self, paired):
        _done_media(PIC, "picture", _png((64, 64)))
        inbox.add_media_item(PIC, "picture")
        card = paired.get("/light/v1/sync", headers=_headers()).json()["cards"][0]
        assert card == {
            "id": card["id"],
            "kind": "media",
            "text": "Your picture is ready",
            "created_at": card["created_at"],
            "actions": ["dismiss"],
            "media": {"type": "picture", "id": PIC},
        }


def test_other_unpaired_device_gets_nothing(paired):
    _done_media(PIC, "picture", _png((64, 64)))
    assert paired.get(f"/light/v1/media/{PIC}", headers=_headers(OTHER_DEVICE)).status_code == 409


def test_logs_carry_no_ids_or_prompts(paired, caplog):
    _done_media(PIC, "picture", _png((64, 64)))
    _done_media(VID, "video", MP4)
    _done_song(SONG)
    with caplog.at_level(logging.DEBUG):
        for path in (f"/light/v1/media/{PIC}", f"/light/v1/media/{VID}", f"/light/v1/music/{SONG}", "/light/v1/media"):
            assert paired.get(path, headers=_headers()).status_code == 200
    assert SECRET_PROMPT not in caplog.text
    for full_id in (PIC, VID, SONG):
        assert full_id not in caplog.text
    assert "Sent a picture" in caplog.text
