"""scripts/whatsapp_link_qr.py: the owner's one-off linking helper (run inside
brain-orchestrator, PNG on stdout). It creates the device slot when GOWA has
none, refuses an already-linked slot, writes only a PNG, and never asks for
the QR from anywhere but whatsapp-api's own /statics/qrcode/ path."""

from __future__ import annotations

import io

import httpx
import pytest
import respx

from orchestrator.tests._helpers import REPO_ROOT, load_script

API = "http://10.213.253.2:3000"
PNG = b"\x89PNG\r\n\x1a\nfake"


@pytest.fixture
def link():
    return load_script(REPO_ROOT / "scripts" / "whatsapp_link_qr.py", "whatsapp_link_qr_under_test")


def _login(router, qr_link="http://10.213.253.2:3000/statics/qrcode/scan-abc.png"):
    router.get(f"{API}/devices/jess/login").mock(
        return_value=httpx.Response(200, json={"results": {"qr_link": qr_link, "qr_duration": 30}})
    )


def test_creates_the_slot_then_writes_the_png(link):
    out = io.BytesIO()
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{API}/devices/jess/status").mock(return_value=httpx.Response(404))
        made = router.post(f"{API}/devices").mock(return_value=httpx.Response(200, json={"code": "SUCCESS"}))
        _login(router)
        router.get(f"{API}/statics/qrcode/scan-abc.png").mock(return_value=httpx.Response(200, content=PNG))
        assert link.link_qr(API, "jess", "p" * 30, out) == 0
        assert made.calls.last.request.content == b'{"device_id":"jess"}'
        assert made.calls.last.request.headers["Authorization"].startswith("Basic ")
    assert out.getvalue() == PNG


def test_refuses_an_already_linked_slot(link):
    out = io.BytesIO()
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/devices/jess/status").mock(
            return_value=httpx.Response(200, json={"results": {"is_logged_in": True}})
        )
        login = router.get(f"{API}/devices/jess/login")
        assert link.link_qr(API, "jess", "p" * 30, out) == 1
        assert not login.called
    assert out.getvalue() == b""


@pytest.mark.parametrize(
    "qr_link",
    [
        pytest.param("http://evil.example/statics/qrcode/x.png", id="other-host-uses-the-api-anyway"),
        pytest.param("http://10.213.253.2:3000/devices/jess/logout", id="not-a-qr-path"),
        pytest.param("http://10.213.253.2:3000/statics/qrcode/../../app/logout", id="dotdot"),
        pytest.param("", id="missing"),
    ],
)
def test_only_ever_fetches_a_qr_path_from_the_api(link, qr_link):
    out = io.BytesIO()
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/devices/jess/status").mock(
            return_value=httpx.Response(200, json={"results": {"is_logged_in": False}})
        )
        _login(router, qr_link)
        png = router.get(url__startswith=f"{API}/statics/qrcode/").mock(return_value=httpx.Response(200, content=PNG))
        code = link.link_qr(API, "jess", "p" * 30, out)
    if qr_link.startswith("http://evil.example"):
        assert code == 0 and png.called  # the host is ignored: always whatsapp-api's own path
    else:
        assert code == 2 and out.getvalue() == b""


def test_wrong_password_is_said_plainly(link, capsys):
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/devices/jess/status").mock(return_value=httpx.Response(401))
        assert link.link_qr(API, "jess", "p" * 30, io.BytesIO()) == 2
    assert "WHATSAPP_API_PASSWORD" in capsys.readouterr().err


def test_never_writes_a_non_png(link):
    out = io.BytesIO()
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/devices/jess/status").mock(
            return_value=httpx.Response(200, json={"results": {"is_logged_in": False}})
        )
        _login(router)
        router.get(f"{API}/statics/qrcode/scan-abc.png").mock(return_value=httpx.Response(200, content=b"<html>"))
        assert link.link_qr(API, "jess", "p" * 30, out) == 2
    assert out.getvalue() == b""
