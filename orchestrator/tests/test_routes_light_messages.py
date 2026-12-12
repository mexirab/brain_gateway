"""/light/v1/messages/* end to end (middleware + routers): auth and approval,
feature gate, threads / thread / read / mute, replies (idempotency, limits,
send outcome), the unread count in /status and /sync, features on POST
/device, and the owner's /api/messages/status."""

from __future__ import annotations

import asyncio
import sqlite3
import time

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import (
    imessage_source,
    jobs_messages,
    light_auth,
    light_chat,
    light_push,
    light_shortcuts,
    messages_store,
    routes_light,
    routes_light_messages,
)
from orchestrator.config import settings
from orchestrator.tests.fixtures_delivery import drain_tasks

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
PASSWORD = "bluebubbles-password-0123456789"  # nosec B105
DEVICE = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
OTHER = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)
BB = "http://10.0.0.50:1234"
DM = "iMessage;-;+15551230000"


def _h(token: str = LIGHT, device: str = DEVICE) -> dict:
    return {"Authorization": f"Bearer {token}", "X-Light-Device": device}


def _reset():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    routes_light.reset_for_tests()
    routes_light_messages.reset_for_tests()
    jobs_messages.reset_for_tests()
    imessage_source.reset_for_tests()
    messages_store.reset_for_tests()


@pytest.fixture
def app(tmp_db, tmp_path, monkeypatch):
    import orchestrator.orchestrator as orch

    for name, value in {
        "light_enabled": True,
        "light_token": LIGHT,
        "light_previous_token": "",
        "light_edge_subnet": "10.213.251.0/29",
        "light_edge_address": "10.213.251.2",
        "light_push_allowed_hosts": "",
        "api_token": API,
        "messages_enabled": True,
        "messages_db_path": str(tmp_path / "messages" / "messages.db"),
        "messages_reply_max_chars": 1000,
        "imessage_enabled": True,
        "bluebubbles_url": BB,
        "bluebubbles_password": PASSWORD,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(orch, "API_TOKEN", API)
    monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
    _reset()
    messages_store.init()
    application = FastAPI()
    application.add_middleware(orch.BearerAuthMiddleware)
    application.include_router(routes_light.router)
    application.include_router(routes_light_messages.router)
    application.include_router(routes_light_messages.admin_router)
    yield application
    _reset()


@pytest.fixture
def phone(app):
    light_push.open_pairing(600)
    out = light_push.register_device(DEVICE, "Light - Comms", "1.0.0", None, "comms")
    # A pairing window never approves the Comms app (LOCKED_TOOLS): the owner approves it.
    assert out["error"] is None and not out["device"]["approved"]
    assert light_push.approve_device(DEVICE)
    return TestClient(app, client=EDGE_CLIENT)


def _seed(n: int = 2, ref: str = DM, name: str = "Mom", group: bool = False) -> str:
    now = time.time()
    messages_store.ingest(
        "imessage",
        [
            {
                "thread_ref": ref,
                "thread_name": name,
                "is_group": group,
                "msg_id": f"{ref}-{i}",
                "from_me": False,
                "sender": None,
                "text": f"text {i}",
                "at": now - 100 + i,
            }
            for i in range(n)
        ],
    )
    return messages_store.thread_id("imessage", ref)


class TestGate:
    def test_needs_light_token(self, phone):
        assert phone.get("/light/v1/messages/threads", headers=_h(API)).status_code == 401
        assert phone.get("/light/v1/messages/threads", headers={"X-Light-Device": DEVICE}).status_code == 401

    def test_needs_approved_device(self, app):
        client = TestClient(app, client=EDGE_CLIENT)
        r = client.get("/light/v1/messages/threads", headers=_h(device=OTHER))
        assert r.status_code == 409 and r.json()["error"] == "not_registered"

    @pytest.mark.parametrize("tool", ["shopping", "jess", None], ids=["another-app", "jess", "pairing-without-a-tool"])
    def test_only_the_comms_pairing_gets_in(self, phone, tool):
        """Any other approved pairing (a leaked token, a lost phone with only Shopping) is refused."""
        light_push.open_pairing(600)
        assert light_push.register_device(OTHER, "Light - Other", "1.0.0", None, tool)["device"]["approved"]
        tid = _seed(1)
        calls = [
            ("get", "/light/v1/messages/threads", None),
            ("get", f"/light/v1/messages/threads/{tid}", None),
            ("post", f"/light/v1/messages/threads/{tid}/read", {}),
            ("post", f"/light/v1/messages/threads/{tid}/mute", {"muted": True}),
            ("post", _reply_url(tid), {"client_msg_id": "c-90000000", "text": "hi"}),
        ]
        for method, url, body in calls:
            r = getattr(phone, method)(url, headers=_h(device=OTHER), **({"json": body} if body is not None else {}))
            assert r.status_code == 403 and r.json()["error"] == "tool_not_allowed", url
        assert messages_store.get_outgoing(tid, "c-90000000") is None  # nothing was sent
        # The count on Jess's Home stays open to every approved pairing.
        assert phone.get("/light/v1/status", headers=_h(device=OTHER)).json()["messages_unread"] == 1

    def test_a_budget_pairing_is_refused_too(self, phone):
        light_push.register_device(OTHER, "Light - Budget", "1.0.0", None, "budget")
        assert light_push.approve_device(OTHER)
        r = phone.get("/light/v1/messages/threads", headers=_h(device=OTHER))
        assert r.status_code == 403 and r.json()["error"] == "tool_not_allowed"

    def test_refused_before_anything_else_is_told(self, phone, monkeypatch):
        """A pairing that isn't Comms learns nothing: not whether messaging is on, nor whether an id is valid."""
        light_push.open_pairing(600)
        assert light_push.register_device(OTHER, "Light - Shopping", "1.1.0", None, "shopping")["device"]["approved"]
        monkeypatch.setattr(settings, "imessage_enabled", False)
        for url in (
            "/light/v1/messages/threads",
            "/light/v1/messages/threads/not-an-id",
            f"/light/v1/messages/threads/{'0' * 20}",
        ):
            r = phone.get(url, headers=_h(device=OTHER))
            assert r.status_code == 403 and r.json()["error"] == "tool_not_allowed", url

    def test_a_waiting_comms_device_gets_nothing(self, phone):
        """Registered as Comms outside the owner's approve: 409, and a later window doesn't approve it."""
        assert light_push.register_device(OTHER, "Light - Comms", "1.0.0", None, "comms")["error"] is None
        r = phone.get("/light/v1/messages/threads", headers=_h(device=OTHER))
        assert r.status_code == 409 and r.json()["error"] == "not_approved"
        light_push.open_pairing(600)
        assert not light_push.register_device(OTHER, "Light - Comms", "1.0.0", None, "comms")["device"]["approved"]
        # Already waiting, it doesn't end the window either (it can't close the owner's windows).
        assert light_push.pairing_open()

    def test_an_old_pairing_cant_become_comms(self, phone):
        light_push.open_pairing(600)
        assert light_push.register_device(OTHER, "Light - Shopping", "1.1.0", None, None)["device"]["approved"]
        assert light_push.register_device(OTHER, "Light - Shopping", "1.1.0", None, "comms")["error"] is None
        assert light_push.device_tool(OTHER) == ""
        r = phone.get("/light/v1/messages/threads", headers=_h(device=OTHER))
        assert r.status_code == 403 and r.json()["error"] == "tool_not_allowed"

    def test_refusals_are_logged_once_per_device(self, phone, caplog):
        light_push.open_pairing(600)
        assert light_push.register_device(OTHER, "Light - Shopping", "1.1.0", None, "shopping")["device"]["approved"]
        with caplog.at_level("WARNING", logger="orchestrator.routes_light_messages"):
            for _ in range(3):
                phone.get("/light/v1/messages/threads", headers=_h(device=OTHER))
        assert sum("not the Comms app's pairing" in r.getMessage() for r in caplog.records) == 1

    def test_feature_off(self, phone, monkeypatch):
        monkeypatch.setattr(settings, "imessage_enabled", False)
        r = phone.get("/light/v1/messages/threads", headers=_h())
        assert r.status_code == 404 and r.json()["error"] == "feature_off"

    def test_admin_status_not_from_edge(self, phone):
        r = phone.get("/api/messages/status", headers={"Authorization": f"Bearer {API}"})
        assert r.status_code == 404  # the edge reaches /light/v1 only

    def test_admin_status_survives_a_broken_store(self, app, monkeypatch):
        def broken():
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(messages_store, "counts", broken)
        r = TestClient(app).get("/api/messages/status", headers={"Authorization": f"Bearer {API}"})
        assert r.status_code == 200 and r.json()["store_error"] == "OperationalError"

    def test_admin_status(self, app):
        _seed(3)
        r = TestClient(app).get("/api/messages/status", headers={"Authorization": f"Bearer {API}"})
        body = r.json()
        assert r.status_code == 200 and body["counts"]["imessage"] == {"threads": 1, "messages": 3}
        assert body["unread"] == 3 and "text 0" not in r.text and "Mom" not in r.text


class TestReads:
    def test_threads_and_thread(self, phone):
        tid = _seed(3)
        r = phone.get("/light/v1/messages/threads", headers=_h())
        body = r.json()
        assert r.status_code == 200 and body["items"][0]["id"] == tid and body["items"][0]["unread"] == 3
        assert body["items"][0]["name"] == "Mom" and body["sources"]["imessage"]["up"] is None
        assert "ref" not in body["items"][0] and DM not in r.text
        r = phone.get(f"/light/v1/messages/threads/{tid}?limit=2", headers=_h())
        body = r.json()
        assert [m["text"] for m in body["items"]] == ["text 1", "text 2"] and body["next_before"]
        assert "ref" not in body["thread"]
        r = phone.get(f"/light/v1/messages/threads/{tid}?limit=2&before={body['next_before']}", headers=_h())
        assert [m["text"] for m in r.json()["items"]] == ["text 0"] and r.json()["next_before"] is None

    @pytest.mark.parametrize(
        "query",
        [
            "?limit=0",
            "?limit=51",
            "?limit=abc",
            "?before=nan",
            "?before=-1",
            "?before=1e30",
            "?limit=1e1",
            "?before=1.5",
        ],
    )
    def test_bad_paging(self, phone, query):
        assert phone.get(f"/light/v1/messages/threads{query}", headers=_h()).status_code == 400

    @pytest.mark.parametrize("tid", ["0" * 20, "../../etc", "ABCDEF0123456789abcd", "x" * 20])
    def test_unknown_or_malformed_thread(self, phone, tid):
        assert phone.get(f"/light/v1/messages/threads/{tid}", headers=_h()).status_code == 404
        assert phone.post(f"/light/v1/messages/threads/{tid}/read", headers=_h()).status_code == 404

    def test_read_and_mute_update_counts(self, phone):
        tid = _seed(2)
        other = _seed(1, ref="iMessage;+;chat9", name="Club", group=True)
        assert phone.get("/light/v1/status", headers=_h()).json()["messages_unread"] == 3
        assert phone.post(f"/light/v1/messages/threads/{tid}/read", headers=_h()).status_code == 200
        r = phone.post(f"/light/v1/messages/threads/{other}/mute", headers=_h(), json={"muted": True})
        assert r.status_code == 200 and r.json()["muted"] is True
        assert phone.get("/light/v1/sync", headers=_h()).json()["messages_unread"] == 0
        listing = phone.get("/light/v1/messages/threads", headers=_h()).json()
        assert {t["id"]: t["muted"] for t in listing["items"]} == {tid: False, other: True}

    @pytest.mark.parametrize("body", [{}, {"muted": "yes"}, {"muted": 1}, []])
    def test_mute_bad_body(self, phone, body):
        tid = _seed(1)
        assert phone.post(f"/light/v1/messages/threads/{tid}/mute", headers=_h(), json=body).status_code == 400

    def test_device_features(self, phone, monkeypatch):
        r = phone.post("/light/v1/device", headers=_h(), json={"name": "Light", "app_version": "1.3.0"})
        features = r.json()["features"]
        assert features["messaging"] is True and features["sources"] == ["imessage"]
        monkeypatch.setattr(settings, "messages_enabled", False)
        r = phone.post("/light/v1/device", headers=_h(), json={"name": "Light", "app_version": "1.3.0"})
        assert r.json()["features"]["messaging"] is False and r.json()["features"]["sources"] == []
        assert phone.get("/light/v1/status", headers=_h()).json()["messages_unread"] is None


def _bb_send(router, response=None, side_effect=None):
    route = router.post(f"{BB}/api/v1/message/text")
    if side_effect is not None:
        route.mock(side_effect=side_effect)
    else:
        route.mock(return_value=response or httpx.Response(200, json={"status": 200, "data": {"guid": "g-1"}}))
    return route


@pytest.fixture
async def aphone(phone, app):
    """The phone on the test's own event loop, so reply sends (background
    tasks) can be awaited with drain_tasks."""
    transport = httpx.ASGITransport(app=app, client=EDGE_CLIENT)
    async with httpx.AsyncClient(transport=transport, base_url="http://jupiter") as client:
        yield client


def _reply_url(tid: str) -> str:
    return f"/light/v1/messages/threads/{tid}/reply"


async def _mine(aphone, tid: str) -> list:
    items = (await aphone.get(f"/light/v1/messages/threads/{tid}", headers=_h())).json()["items"]
    return [(m["text"], m["status"]) for m in items if m["from_me"]]


class TestReply:
    async def test_reply_sent_and_idempotent(self, aphone):
        tid = _seed(1)
        with respx.mock() as router:
            route = _bb_send(router)
            r = await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-00000001", "text": " ok "})
            assert r.status_code == 202 and r.json()["status"] == "sending"
            await drain_tasks()
            again = await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-00000001", "text": "ok"})
        assert again.status_code == 200 and again.json() == {"ok": True, "id": r.json()["id"], "status": "sent"}
        assert route.call_count == 1
        sent = route.calls[0].request
        assert b'"message":"ok"' in sent.content.replace(b" ", b"")
        assert DM.encode() in sent.content and sent.url.params["guid"] == PASSWORD
        assert await _mine(aphone, tid) == [("ok", "sent")]

    async def test_failed_send_then_retry_sends_the_stored_text(self, aphone):
        tid = _seed(1)
        body = {"client_msg_id": "c-00000002", "text": "running late"}
        with respx.mock() as router:
            _bb_send(router, response=httpx.Response(400))  # definitely not sent
            await aphone.post(_reply_url(tid), headers=_h(), json=body)
            await drain_tasks()
        assert await _mine(aphone, tid) == [("running late", "failed")]
        with respx.mock() as router:
            route = _bb_send(router)
            r = await aphone.post(_reply_url(tid), headers=_h(), json={**body, "text": "edited on retry"})
            assert r.status_code == 202
            await drain_tasks()
        assert route.call_count == 1 and b"running late" in route.calls[0].request.content
        assert await _mine(aphone, tid) == [("running late", "sent")]

    @pytest.mark.parametrize(
        "outcome",
        [
            pytest.param(httpx.Response(500), id="5xx-while-sending"),
            pytest.param(httpx.ReadError("reset"), id="dropped-mid-answer"),
            pytest.param(httpx.Response(200, text="garbage"), id="bad-answer"),
        ],
    )
    async def test_maybe_sent_stays_sending(self, aphone, outcome):
        """It may have gone out: no 'tap to retry' that would send it twice."""
        tid = _seed(1)
        with respx.mock() as router:
            if isinstance(outcome, Exception):
                _bb_send(router, side_effect=outcome)
            else:
                _bb_send(router, response=outcome)
            await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-00000009", "text": "x"})
            await drain_tasks()
        assert await _mine(aphone, tid) == [("x", "sending")]
        assert routes_light_messages._in_flight[DEVICE] == set()

    async def test_timeout_stays_sending(self, aphone):
        tid = _seed(1)
        with respx.mock() as router:
            _bb_send(router, side_effect=httpx.ReadTimeout("slow"))
            await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-00000003", "text": "x"})
            await drain_tasks()
        assert await _mine(aphone, tid) == [("x", "sending")]

    @pytest.mark.parametrize(
        ("body", "status", "error"),
        [
            pytest.param({"text": "hi"}, 400, "bad_client_msg_id", id="no-id"),
            pytest.param({"client_msg_id": "short", "text": "hi"}, 400, "bad_client_msg_id", id="short-id"),
            pytest.param({"client_msg_id": "c-00000004"}, 400, "empty_message", id="no-text"),
            pytest.param({"client_msg_id": "c-00000004", "text": " \x00 "}, 400, "empty_message", id="blank"),
            pytest.param({"client_msg_id": "c-00000004", "text": 5}, 400, "empty_message", id="not-str"),
            pytest.param({"client_msg_id": "c-00000004", "text": "x" * 1001}, 413, "message_too_long", id="long"),
        ],
    )
    def test_bad_reply(self, phone, body, status, error):
        tid = _seed(1)
        r = phone.post(_reply_url(tid), headers=_h(), json=body)
        assert r.status_code == status and r.json()["error"] == error

    def test_reply_to_unknown_thread(self, phone):
        r = phone.post(_reply_url("0" * 20), headers=_h(), json={"client_msg_id": "c-00000005", "text": "x"})
        assert r.status_code == 404

    def test_source_off(self, phone, monkeypatch):
        tid = _seed(1)
        monkeypatch.setattr(messages_store, "get_thread", lambda t: {"source": "signal", "ref": "x", "id": t})
        r = phone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-00000006", "text": "x"})
        assert r.status_code == 409 and r.json()["error"] == "source_off"

    async def test_limits(self, aphone, monkeypatch):
        tid = _seed(1)
        monkeypatch.setattr(routes_light_messages, "REPLIES_PER_MINUTE", 3)

        async def never_send(*args):
            return None  # leaves the reply in flight

        monkeypatch.setattr(routes_light_messages, "_send", never_send)

        async def post(client_msg_id):
            return await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": client_msg_id, "text": "x"})

        answers = [await post(f"c-1000000{i}") for i in range(3)]
        codes = [a.status_code for a in answers]
        await drain_tasks()
        assert codes == [202, 202, 429]  # two in flight: busy
        # The phone waits Retry-After (else 30 s for every call): a busy slot frees in seconds.
        assert answers[2].headers["retry-after"] == str(routes_light_messages.BUSY_RETRY_AFTER_S)
        assert len(routes_light_messages._in_flight[DEVICE]) == 2
        assert (await post("c-10000000")).status_code == 202  # a retry of one in flight is not a new send
        routes_light_messages._in_flight.clear()
        assert (await post("c-20000000")).status_code == 202
        r = await post("c-20000001")
        assert r.status_code == 429 and r.json()["error"] == "rate_limited"
        assert 1 <= int(r.headers["retry-after"]) <= 60

    async def test_racing_retries_send_once_and_both_say_sending(self, aphone, monkeypatch):
        tid = _seed(1)
        row, _ = messages_store.add_outgoing(tid, "c-40000000", "x")
        messages_store.set_failed(row["id"])
        sends = []

        async def record(*args):
            sends.append(args)

        monkeypatch.setattr(routes_light_messages, "_send", record)
        body = {"client_msg_id": "c-40000000", "text": "x"}
        a, b = await asyncio.gather(*(aphone.post(_reply_url(tid), headers=_h(), json=body) for _ in range(2)))
        await drain_tasks()
        assert len(sends) == 1 and a.json()["status"] == b.json()["status"] == "sending"

    async def test_concurrent_requests_respect_the_in_flight_cap(self, aphone, monkeypatch):
        tid = _seed(1)
        real_add = messages_store.add_outgoing

        def slow_add(*args):
            time.sleep(0.05)  # all requests are past the check before any row exists
            return real_add(*args)

        async def never_send(*args):
            return None

        monkeypatch.setattr(messages_store, "add_outgoing", slow_add)
        monkeypatch.setattr(routes_light_messages, "_send", never_send)
        results = await asyncio.gather(
            *(
                aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": f"c-3000000{i}", "text": "x"})
                for i in range(5)
            )
        )
        assert sorted(r.status_code for r in results) == [202, 202, 429, 429, 429]


class TestUnreadNeverBreaksSync:
    def test_store_error_leaves_sync_working(self, phone, monkeypatch, caplog):
        def broken():
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(messages_store, "unread_total", broken)
        for _ in range(2):
            r = phone.get("/light/v1/sync", headers=_h())
            assert r.status_code == 200 and r.json()["messages_unread"] is None
        assert phone.get("/light/v1/status", headers=_h()).status_code == 200
        assert sum("Message store unreadable" in rec.getMessage() for rec in caplog.records) == 1
