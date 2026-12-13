"""/light/v1/messages/* end to end (middleware + routers): auth and approval,
feature gate, threads / thread / read / mute / remove, replies (idempotency, resend,
limits, send outcome), the unread count in /status and /sync, features on POST
/device (approved devices only), the owner's /api/messages/status, and the
Comms series of bgw_light_tool_actions_total."""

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
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.tests._helpers import metric_value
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


def _count(action: str, result: str) -> float:
    return metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="comms", action=action, result=result)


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
            ("post", f"/light/v1/messages/threads/{tid}/remove", None),
            ("post", _reply_url(tid), {"client_msg_id": "c-90000000", "text": "hi"}),
        ]
        for method, url, body in calls:
            r = getattr(phone, method)(url, headers=_h(device=OTHER), **({"json": body} if body is not None else {}))
            assert r.status_code == 403 and r.json()["error"] == "tool_not_allowed", url
        assert messages_store.get_outgoing(tid, "c-90000000") is None  # nothing was sent
        assert messages_store.get_thread(tid) is not None  # nor removed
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
        tid = _seed(1)
        r = phone.post(f"/light/v1/messages/threads/{tid}/remove", headers=_h(device=OTHER))
        assert r.status_code == 409 and messages_store.get_thread(tid) is not None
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
        assert phone.post(f"/light/v1/messages/threads/{tid}/remove", headers=_h()).status_code == 404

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
        resent = _count("reply", "resent")
        with respx.mock() as router:
            route = _bb_send(router)
            r = await aphone.post(
                _reply_url(tid), headers=_h(), json={**body, "text": "edited on retry", "resend": True}
            )
            assert r.status_code == 202
            await drain_tasks()
        assert route.call_count == 1 and b"running late" in route.calls[0].request.content
        assert await _mine(aphone, tid) == [("running late", "sent")]
        assert _count("reply", "resent") == resent + 1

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
        before = _count("reply", error)
        r = phone.post(_reply_url(tid), headers=_h(), json=body)
        assert r.status_code == status and r.json()["error"] == error
        assert _count("reply", error) == before + 1

    def test_reply_to_unknown_thread(self, phone):
        before = _count("reply", "not_found")
        r = phone.post(_reply_url("0" * 20), headers=_h(), json={"client_msg_id": "c-00000005", "text": "x"})
        assert r.status_code == 404 and _count("reply", "not_found") == before + 1

    def test_source_off(self, phone, monkeypatch):
        tid = _seed(1)
        monkeypatch.setattr(messages_store, "get_thread", lambda t: {"source": "signal", "ref": "x", "id": t})
        before = _count("reply", "source_off")
        r = phone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-00000006", "text": "x"})
        assert r.status_code == 409 and r.json()["error"] == "source_off"
        assert _count("reply", "source_off") == before + 1

    async def test_limits(self, aphone, monkeypatch):
        tid = _seed(1)
        monkeypatch.setattr(routes_light_messages, "REPLIES_PER_MINUTE", 3)

        async def never_send(*args):
            return None  # leaves the reply in flight

        monkeypatch.setattr(routes_light_messages, "_send", never_send)

        async def post(client_msg_id):
            return await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": client_msg_id, "text": "x"})

        busy, limited = _count("reply", "busy"), _count("reply", "rate_limited")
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
        assert _count("reply", "busy") == busy + 1 and _count("reply", "rate_limited") == limited + 1

    async def test_racing_retries_send_once_and_both_say_sending(self, aphone, monkeypatch):
        tid = _seed(1)
        row, _ = messages_store.add_outgoing(tid, "c-40000000", "x")
        messages_store.set_failed(row["id"])
        sends = []

        async def record(*args):
            sends.append(args)

        monkeypatch.setattr(routes_light_messages, "_send", record)
        body = {"client_msg_id": "c-40000000", "text": "x", "resend": True}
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


def _backdate(message_id: str, seconds: float) -> None:
    with messages_store._db() as conn:
        conn.execute("UPDATE msg_messages SET at = at - ? WHERE id = ?", (seconds, message_id))


class TestResend:
    """Only ``resend: true`` (the owner's "send again") sends a reply Jupiter already has again;
    the phone's automatic replay of a queued reply answers from its row and sends nothing."""

    async def test_a_replay_of_a_failed_reply_sends_nothing(self, aphone):
        tid = _seed(1)
        row, _ = messages_store.add_outgoing(tid, "c-50000000", "on my way")
        messages_store.set_failed(row["id"])
        replay = _count("reply", "replay")
        with respx.mock(assert_all_called=False) as router:
            route = _bb_send(router)
            r = await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-50000000", "text": "x"})
            await drain_tasks()
        assert r.status_code == 200 and r.json() == {"ok": True, "id": row["id"], "status": "failed"}
        assert route.call_count == 0 and _count("reply", "replay") == replay + 1
        assert await _mine(aphone, tid) == [("on my way", "failed")]

    async def test_a_stale_sending_reply_goes_again_only_on_resend(self, aphone):
        tid = _seed(1)
        row, _ = messages_store.add_outgoing(tid, "c-50000001", "maybe sent")
        _backdate(row["id"], messages_store.SENDING_EXPIRES_SECONDS + 5)
        body = {"client_msg_id": "c-50000001", "text": "maybe sent"}
        with respx.mock() as router:
            route = _bb_send(router)
            r = await aphone.post(_reply_url(tid), headers=_h(), json=body)
            assert r.status_code == 200 and r.json()["status"] == "failed" and route.call_count == 0
            r = await aphone.post(_reply_url(tid), headers=_h(), json={**body, "resend": True})
            await drain_tasks()
        assert r.status_code == 202 and route.call_count == 1
        assert await _mine(aphone, tid) == [("maybe sent", "sent")]

    async def test_a_replayed_resend_never_sends_a_second_copy(self, aphone, monkeypatch):
        """A "send again" whose answer was lost comes back with resend: true: it finds the reply
        sending (or sent), and nothing goes out again."""
        tid = _seed(1)
        row, _ = messages_store.add_outgoing(tid, "c-50000002", "on my way")
        messages_store.set_failed(row["id"])
        sends = []

        async def record(*args):
            sends.append(args)

        monkeypatch.setattr(routes_light_messages, "_send", record)
        body = {"client_msg_id": "c-50000002", "text": "on my way", "resend": True}
        resent, replay = _count("reply", "resent"), _count("reply", "replay")
        first = await aphone.post(_reply_url(tid), headers=_h(), json=body)
        again = await aphone.post(_reply_url(tid), headers=_h(), json=body)
        await drain_tasks()
        assert first.status_code == again.status_code == 202 and again.json()["status"] == "sending"
        messages_store.set_sent(row["id"], "imessage", None)
        done = await aphone.post(_reply_url(tid), headers=_h(), json=body)
        assert done.status_code == 200 and done.json()["status"] == "sent" and len(sends) == 1
        assert _count("reply", "resent") == resent + 1 and _count("reply", "replay") == replay + 2

    async def test_a_resend_that_loses_the_race_answers_from_the_row(self, aphone, monkeypatch):
        """retry_outgoing finds the row no longer retryable (another resend, or its copy came back
        between the read and the update): no send, the row as it now stands, the slot freed."""
        tid = _seed(1)
        row, _ = messages_store.add_outgoing(tid, "c-50000005", "on my way")
        messages_store.set_failed(row["id"])
        real_retry = messages_store.retry_outgoing

        def lost_race(*args):
            assert real_retry(*args) is not None  # the other request wins: the row is sending now
            return None

        monkeypatch.setattr(messages_store, "retry_outgoing", lost_race)
        replay = _count("reply", "replay")
        with respx.mock(assert_all_called=False) as router:
            route = _bb_send(router)
            body = {"client_msg_id": "c-50000005", "text": "x", "resend": True}
            r = await aphone.post(_reply_url(tid), headers=_h(), json=body)
            await drain_tasks()
        assert r.status_code == 202 and r.json() == {"ok": True, "id": row["id"], "status": "sending"}
        assert route.call_count == 0 and _count("reply", "replay") == replay + 1
        assert routes_light_messages._in_flight[DEVICE] == set()

    async def test_a_replay_is_answered_even_when_the_thread_cant_send_now(self, aphone, monkeypatch):
        """The row answers a replay before any thread check: a reply that went out never reads as
        gone because the thread's address can't be read any more."""
        tid = _seed(1)
        row, _ = messages_store.add_outgoing(tid, "c-50000006", "on my way")
        messages_store.set_sent(row["id"], "imessage", None)
        unreadable = {"id": tid, "source": "imessage", "ref": messages_store.UNREADABLE}
        monkeypatch.setattr(messages_store, "get_thread", lambda t: unreadable)
        r = await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-50000006", "text": "x"})
        assert r.status_code == 200 and r.json()["status"] == "sent"
        r = await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-50000007", "text": "x"})
        assert r.status_code == 404 and r.json()["error"] == "not_found"  # a new reply still can't go

    async def test_a_resend_jupiter_never_got_is_a_first_send(self, aphone):
        tid = _seed(1)
        ok = _count("reply", "ok")
        with respx.mock() as router:
            route = _bb_send(router)
            body = {"client_msg_id": "c-50000003", "text": "hi", "resend": True}
            r = await aphone.post(_reply_url(tid), headers=_h(), json=body)
            await drain_tasks()
        assert r.status_code == 202 and route.call_count == 1 and _count("reply", "ok") == ok + 1

    @pytest.mark.parametrize("resend", ["yes", 1, None, [True]], ids=["string", "int", "null", "list"])
    def test_resend_must_be_a_bool(self, phone, resend):
        tid = _seed(1)
        body = {"client_msg_id": "c-50000004", "text": "x", "resend": resend}
        r = phone.post(_reply_url(tid), headers=_h(), json=body)
        assert r.status_code == 400 and r.json()["error"] == "bad_body"


class TestClientMsgId:
    async def test_the_phones_replies_carry_their_client_msg_id(self, aphone):
        tid = _seed(1)
        with respx.mock() as router:
            _bb_send(router)
            await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-60000000", "text": "on my way"})
            await drain_tasks()
        # Sent from the Mac or the iPhone: the poll's copy has no client_msg_id.
        mac = {"thread_ref": DM, "thread_name": "Mom", "is_group": False, "msg_id": "mac-1", "from_me": True}
        messages_store.ingest("imessage", [{**mac, "sender": None, "text": "from the mac", "at": time.time()}])
        items = (await aphone.get(f"/light/v1/messages/threads/{tid}", headers=_h())).json()["items"]
        assert {m["text"]: m["client_msg_id"] for m in items} == {
            "text 0": None,
            "on my way": "c-60000000",
            "from the mac": None,
        }


def _remove_url(tid: str) -> str:
    return f"/light/v1/messages/threads/{tid}/remove"


class TestRemove:
    """The owner's "Remove from Light": only Jupiter's copy goes; BlueBubbles is never asked anything."""

    def test_removes_jupiters_copy_only(self, phone, caplog):
        tid = _seed(3)
        other = _seed(1, ref="iMessage;-;+15550000002", name="Dana")
        before = _count("remove", "ok")
        with respx.mock(assert_all_called=False) as router:
            bluebubbles = router.route(host="10.0.0.50")
            r = phone.post(_remove_url(tid), headers=_h())
        assert r.status_code == 200 and r.json() == {"ok": True} and _count("remove", "ok") == before + 1
        assert not bluebubbles.called  # the iPhone and the Mac keep everything
        assert phone.get(f"/light/v1/messages/threads/{tid}", headers=_h()).status_code == 404
        listing = phone.get("/light/v1/messages/threads", headers=_h()).json()["items"]
        assert [t["id"] for t in listing] == [other]
        assert phone.get("/light/v1/status", headers=_h()).json()["messages_unread"] == 1
        lines = [rec.getMessage() for rec in caplog.records if "conversation was removed" in rec.getMessage()]
        assert lines == [f"[MESSAGES] A conversation was removed from {DEVICE[:8]} (3 messages deleted)"]
        assert not any(tid[:8] in rec.getMessage() or "Mom" in rec.getMessage() for rec in caplog.records)

    def test_a_new_message_brings_it_back(self, phone):
        tid = _seed(2)
        assert phone.post(_remove_url(tid), headers=_h()).status_code == 200
        _seed(1)  # text 0 again: a copy of a removed message stays out
        assert phone.get(f"/light/v1/messages/threads/{tid}", headers=_h()).status_code == 404
        messages_store.ingest(
            "imessage",
            [
                {
                    "thread_ref": DM,
                    "thread_name": "Mom",
                    "is_group": False,
                    "msg_id": "new-1",
                    "from_me": False,
                    "sender": None,
                    "text": "call me",
                    "at": time.time(),
                }
            ],
        )
        body = phone.get(f"/light/v1/messages/threads/{tid}", headers=_h()).json()
        assert [m["text"] for m in body["items"]] == ["call me"] and body["thread"]["unread"] == 1

    @pytest.mark.parametrize("tid", ["0" * 20, "ABCDEF0123456789abcd", "x" * 20, "0" * 21])
    def test_unknown_or_malformed_thread(self, phone, tid):
        before = _count("remove", "not_found")
        r = phone.post(_remove_url(tid), headers=_h())
        assert r.status_code == 404 and r.json()["error"] == "not_found"
        assert _count("remove", "not_found") == before + 1

    def test_twice_is_not_found_the_second_time(self, phone):
        """A retry after a lost answer: the phone takes not_found as already gone."""
        tid = _seed(1)
        assert phone.post(_remove_url(tid), headers=_h()).status_code == 200
        r = phone.post(_remove_url(tid), headers=_h())
        assert r.status_code == 404 and r.json()["error"] == "not_found"

    async def test_waits_for_a_reply_on_its_way(self, aphone):
        tid = _seed(1)
        messages_store.add_outgoing(tid, "c-90000000", "on my way")
        before = _count("remove", "reply_sending")
        r = await aphone.post(_remove_url(tid), headers=_h())
        assert r.status_code == 409 and r.json()["error"] == "reply_sending"
        assert _count("remove", "reply_sending") == before + 1
        assert (await aphone.get(f"/light/v1/messages/threads/{tid}", headers=_h())).status_code == 200

    async def test_a_reply_or_its_replay_after_removal_sends_nothing(self, aphone):
        tid = _seed(1)
        with respx.mock(assert_all_called=False) as router:
            route = _bb_send(router)
            body = {"client_msg_id": "c-91000000", "text": "ok"}
            assert (await aphone.post(_reply_url(tid), headers=_h(), json=body)).status_code == 202
            await drain_tasks()
            assert (await aphone.post(_remove_url(tid), headers=_h())).status_code == 200
            replay = await aphone.post(_reply_url(tid), headers=_h(), json=body)
            fresh = await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-92000000", "text": "x"})
            await drain_tasks()
        assert replay.status_code == 404 and fresh.status_code == 404 and route.call_count == 1
        # The reply's own copy coming back through the poll doesn't bring the conversation back.
        echo = {"thread_ref": DM, "thread_name": "Mom", "is_group": False, "msg_id": "g-1", "from_me": True}
        out = messages_store.ingest("imessage", [{**echo, "sender": None, "text": "ok", "at": time.time()}])
        assert out["removed"] == 1
        assert (await aphone.get(f"/light/v1/messages/threads/{tid}", headers=_h())).status_code == 404

    async def test_a_late_replay_never_sends_twice_once_it_came_back(self, aphone):
        """The phone drops its queued replies on a removal; if one still comes (an older app, a
        crash between the answer and the drop) after the conversation came back, Jupiter refuses
        it: it may already have gone out. resend: true too."""
        tid = _seed(1)
        body = {"client_msg_id": "c-93000000", "text": "on my way"}
        with respx.mock(assert_all_called=False) as router:
            route = _bb_send(router)
            assert (await aphone.post(_reply_url(tid), headers=_h(), json=body)).status_code == 202
            await drain_tasks()
            assert (await aphone.post(_remove_url(tid), headers=_h())).status_code == 200
            new = {"thread_ref": DM, "thread_name": "Mom", "is_group": False, "msg_id": "n-1", "from_me": False}
            messages_store.ingest("imessage", [{**new, "sender": None, "text": "here?", "at": time.time()}])
            replay = await aphone.post(_reply_url(tid), headers=_h(), json=body)
            resend = await aphone.post(_reply_url(tid), headers=_h(), json={**body, "resend": True})
            fresh = await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-94000000", "text": "ok"})
            await drain_tasks()
        assert replay.status_code == 404 and replay.json()["error"] == "not_found"
        assert resend.status_code == 404 and fresh.status_code == 202
        assert route.call_count == 2  # the first send and the new reply, never the replay

    def test_only_the_comms_pairing(self, phone):
        light_push.open_pairing(600)
        assert light_push.register_device(OTHER, "Light - Shopping", "1.1.0", None, "shopping")["device"]["approved"]
        tid = _seed(1)
        before = _count("remove", "tool_not_allowed")
        r = phone.post(_remove_url(tid), headers=_h(device=OTHER))
        assert r.status_code == 403 and r.json()["error"] == "tool_not_allowed"
        assert _count("remove", "tool_not_allowed") == before + 1
        assert phone.get(f"/light/v1/messages/threads/{tid}", headers=_h()).status_code == 200

    def test_feature_off(self, phone, monkeypatch):
        tid = _seed(1)
        monkeypatch.setattr(settings, "imessage_enabled", False)
        r = phone.post(_remove_url(tid), headers=_h())
        assert r.status_code == 404 and r.json()["error"] == "feature_off"
        monkeypatch.setattr(settings, "imessage_enabled", True)
        assert phone.get(f"/light/v1/messages/threads/{tid}", headers=_h()).status_code == 200

    def test_a_store_failure_counts_error(self, phone, monkeypatch):
        def broken(*args):
            raise sqlite3.OperationalError("disk I/O error")

        tid = _seed(1)
        monkeypatch.setattr(messages_store, "remove_thread", broken)
        before = _count("remove", "error")
        with pytest.raises(sqlite3.OperationalError):
            phone.post(_remove_url(tid), headers=_h())
        assert _count("remove", "error") == before + 1


class TestPendingDevice:
    def test_a_pending_device_learns_no_features(self, phone):
        """Anyone holding LIGHT_TOKEN can register: until the owner approves, no feature list
        (messaging on, its sources)."""
        body = {"name": "Light - Comms", "app_version": "1.0.0", "tool": "comms"}
        r = phone.post("/light/v1/device", headers=_h(device=OTHER), json=body)
        assert r.status_code == 200 and r.json()["approved"] is False
        assert "features" not in r.json() and "imessage" not in r.text and "messaging" not in r.text
        assert light_push.approve_device(OTHER)
        r = phone.post("/light/v1/device", headers=_h(device=OTHER), json=body)
        assert r.json()["approved"] is True and r.json()["features"]["sources"] == ["imessage"]


class TestMetric:
    def test_every_comms_series_is_pre_created(self):
        seeded = {
            (s.labels["action"], s.labels["result"])
            for family in LIGHT_TOOL_ACTIONS_TOTAL.collect()
            for s in family.samples
            if s.name.endswith("_total") and s.labels.get("tool") == "comms"
        }
        wanted = {(a, r) for a, results in routes_light_messages._RESULTS.items() for r in results}
        assert seeded == wanted and len(wanted) == 42

    def test_reads_and_writes_are_counted(self, phone):
        tid = _seed(1)
        calls = [
            ("list", "ok", "get", "/light/v1/messages/threads", None),
            ("list", "bad_page", "get", "/light/v1/messages/threads?limit=0", None),
            ("thread", "ok", "get", f"/light/v1/messages/threads/{tid}", None),
            ("thread", "not_found", "get", f"/light/v1/messages/threads/{'0' * 20}", None),
            ("read", "ok", "post", f"/light/v1/messages/threads/{tid}/read", None),
            ("read", "not_found", "post", "/light/v1/messages/threads/nope/read", None),
            ("mute", "ok", "post", f"/light/v1/messages/threads/{tid}/mute", {"muted": True}),
            ("mute", "bad_body", "post", f"/light/v1/messages/threads/{tid}/mute", {"muted": "yes"}),
            ("remove", "ok", "post", f"/light/v1/messages/threads/{tid}/remove", None),
            ("remove", "not_found", "post", f"/light/v1/messages/threads/{tid}/remove", None),
        ]
        for action, result, method, url, body in calls:
            before = _count(action, result)
            kwargs = {"json": body} if body is not None else {}
            getattr(phone, method)(url, headers=_h(), **kwargs)
            assert _count(action, result) == before + 1, (action, result)

    def test_gate_refusals_are_counted_per_action(self, phone, monkeypatch):
        light_push.open_pairing(600)
        assert light_push.register_device(OTHER, "Light - Shopping", "1.1.0", None, "shopping")["device"]["approved"]
        tid = _seed(1)
        before = _count("reply", "tool_not_allowed")
        body = {"client_msg_id": "c-70000000", "text": "x"}
        assert phone.post(_reply_url(tid), headers=_h(device=OTHER), json=body).status_code == 403
        assert _count("reply", "tool_not_allowed") == before + 1
        monkeypatch.setattr(settings, "imessage_enabled", False)
        before = _count("list", "feature_off")
        assert phone.get("/light/v1/messages/threads", headers=_h()).status_code == 404
        assert _count("list", "feature_off") == before + 1

    def test_an_unapproved_device_is_not_counted(self, phone):
        before = metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="comms")
        assert phone.get("/light/v1/messages/threads", headers=_h(device=OTHER)).status_code == 409
        assert metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="comms") == before

    async def test_a_store_failure_in_a_reply_counts_error_once_and_frees_the_slot(self, aphone, monkeypatch):
        tid = _seed(1)

        def broken(*args):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(messages_store, "add_outgoing", broken)
        before = metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="comms", action="reply")
        errors = _count("reply", "error")
        with pytest.raises(sqlite3.OperationalError):
            await aphone.post(_reply_url(tid), headers=_h(), json={"client_msg_id": "c-80000000", "text": "x"})
        assert metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="comms", action="reply") == before + 1  # once
        assert _count("reply", "error") == errors + 1 and routes_light_messages._in_flight[DEVICE] == set()

    def test_a_store_failure_counts_error(self, phone, monkeypatch):
        def broken(*args):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(messages_store, "list_threads", broken)
        before = _count("list", "error")
        with pytest.raises(sqlite3.OperationalError):
            phone.get("/light/v1/messages/threads", headers=_h())
        assert _count("list", "error") == before + 1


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


SIGNAL_API = "http://signal-api:8080"
SIGNAL_PEER = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def signal_thread(monkeypatch):
    """A Signal conversation, with Signal on (iMessage stays on too)."""
    from orchestrator import signal_source

    monkeypatch.setattr(settings, "signal_enabled", True)
    monkeypatch.setattr(settings, "signal_api_url", SIGNAL_API)
    monkeypatch.setattr(settings, "signal_number", "+15550001111")
    signal_source.reset_for_tests()
    ref = f"dm:{SIGNAL_PEER}"
    messages_store.ingest(
        "signal",
        [
            {
                "thread_ref": ref,
                "thread_name": "Mum",
                "is_group": False,
                "msg_id": f"{SIGNAL_PEER}:1",
                "from_me": False,
                "sender": None,
                "text": "home soon?",
                "at": time.time() - 60,
                "expire_seconds": 0,
            }
        ],
    )
    yield messages_store.thread_id("signal", ref)
    signal_source.reset_for_tests()


class TestSignalReply:
    """A reply goes out through its thread's own source, with the same client_msg_id / resend rules."""

    async def test_sent_through_signal(self, aphone, signal_thread):
        with respx.mock() as router:
            route = router.post(f"{SIGNAL_API}/v2/send").mock(
                return_value=httpx.Response(201, json=[{"timestamp": "1700000000123"}])
            )
            r = await aphone.post(
                _reply_url(signal_thread), headers=_h(), json={"client_msg_id": "c-60000000", "text": "yes"}
            )
            assert r.status_code == 202
            await drain_tasks()
        body = route.calls[0].request.content
        assert SIGNAL_PEER.encode() in body and b'"message":"yes"' in body.replace(b" ", b"")
        assert await _mine(aphone, signal_thread) == [("yes", "sent")]
        assert metric_value(routes_light_messages.MESSAGES_SENT_TOTAL, source="signal", result="sent") >= 1

    async def test_refused_is_failed_then_resend_sends_the_stored_text(self, aphone, signal_thread):
        body = {"client_msg_id": "c-60000001", "text": "running late"}
        with respx.mock() as router:
            router.post(f"{SIGNAL_API}/v2/send").mock(return_value=httpx.Response(400, json={"error": "nope"}))
            await aphone.post(_reply_url(signal_thread), headers=_h(), json=body)
            await drain_tasks()
        assert await _mine(aphone, signal_thread) == [("running late", "failed")]
        with respx.mock() as router:
            route = router.post(f"{SIGNAL_API}/v2/send").mock(
                return_value=httpx.Response(201, json=[{"timestamp": "9"}])
            )
            replay = await aphone.post(_reply_url(signal_thread), headers=_h(), json=body)
            assert replay.status_code == 200 and route.call_count == 0  # an automatic replay sends nothing
            await aphone.post(_reply_url(signal_thread), headers=_h(), json={**body, "text": "x", "resend": True})
            await drain_tasks()
        assert route.call_count == 1 and b"running late" in route.calls[0].request.content
        assert await _mine(aphone, signal_thread) == [("running late", "sent")]

    async def test_timeout_stays_sending(self, aphone, signal_thread):
        with respx.mock() as router:
            router.post(f"{SIGNAL_API}/v2/send").mock(side_effect=httpx.ReadTimeout("slow"))
            await aphone.post(
                _reply_url(signal_thread), headers=_h(), json={"client_msg_id": "c-60000002", "text": "x"}
            )
            await drain_tasks()
        assert await _mine(aphone, signal_thread) == [("x", "sending")]

    def test_signal_off_is_source_off(self, phone, signal_thread, monkeypatch):
        monkeypatch.setattr(settings, "signal_enabled", False)
        r = phone.post(_reply_url(signal_thread), headers=_h(), json={"client_msg_id": "c-60000003", "text": "x"})
        assert r.status_code == 409 and r.json()["error"] == "source_off"
