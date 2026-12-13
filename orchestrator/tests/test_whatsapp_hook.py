"""whatsapp_hook: the webhook GOWA pushes every WhatsApp event to.

Three guards, each tested on its own and through BearerAuthMiddleware (the
order the app runs them in): the network (a request that came over
whatsapp-net reaches the webhook and nothing else; the webhook exists nowhere
else), the peer (arrived on the orchestrator's hook address, from
whatsapp-api's own address), and the signature (HMAC over timestamp + body
with WHATSAPP_WEBHOOK_SECRET, fresh). Requests "arrive" on an address through
TestClient's base_url (scope["server"]) and come from one through its
``client`` (scope["client"])."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import jobs_messages, whatsapp_hook, whatsapp_source
from orchestrator import messages_store as store
from orchestrator.config import settings
from orchestrator.metrics import MESSAGES_WEBHOOK_TOTAL, WHATSAPP_GUARD_BLOCKED_TOTAL
from orchestrator.tests._helpers import metric_value

API_IP = "10.213.253.2"
HOOK_IP = "10.213.253.3"
SECRET = "w" * 40
API_TOKEN = "t" * 40
MUM = "15552223333@s.whatsapp.net"


@pytest.fixture
def hook_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "messages_db_path", str(tmp_path / "messages" / "messages.db"))
    monkeypatch.setattr(settings, "messages_enabled", True)
    monkeypatch.setattr(settings, "whatsapp_enabled", True)
    monkeypatch.setattr(settings, "whatsapp_api_url", f"http://{API_IP}:3000")
    monkeypatch.setattr(settings, "whatsapp_hook_address", HOOK_IP)
    monkeypatch.setattr(settings, "whatsapp_net_subnet", "10.213.253.0/29")
    monkeypatch.setattr(settings, "whatsapp_api_password", "p" * 30)
    monkeypatch.setattr(settings, "whatsapp_webhook_secret", SECRET)
    store.reset_for_tests()
    whatsapp_source.reset_for_tests()
    whatsapp_hook.reset_for_tests()
    jobs_messages.reset_for_tests()
    store.init()
    store.set_cursor("whatsapp", str(int(time.time() - 3600)))
    # Names are looked up for an unknown sender: none here (a failed lookup keeps numbers).
    monkeypatch.setattr(whatsapp_source, "_names_loaded_at", time.monotonic())
    yield
    store.reset_for_tests()
    whatsapp_source.reset_for_tests()
    whatsapp_hook.reset_for_tests()


@pytest.fixture
def app(hook_on, monkeypatch):
    import orchestrator.orchestrator as orch

    monkeypatch.setattr(orch, "API_TOKEN", API_TOKEN)
    application = FastAPI()
    application.add_middleware(orch.BearerAuthMiddleware)
    application.include_router(whatsapp_hook.router)

    @application.get("/api/private")
    async def private():
        return {"ok": True}

    @application.get("/health")
    async def health():
        return {"ok": True}

    return application


def _client(app, client_ip=API_IP, server=HOOK_IP):
    return TestClient(app, base_url=f"http://{server}:8888", client=(client_ip, 50000))


def _sign(body: bytes, stamp: int | None = None, secret: str = SECRET) -> dict:
    stamp = int(time.time()) if stamp is None else stamp
    digest = hmac.new(secret.encode(), str(stamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"X-Webhook-Timestamp": str(stamp), "X-Webhook-Signature-256": f"sha256={digest}"}


def _event(text="hello", wa_id="3EB0HOOK0001") -> bytes:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return json.dumps(
        {
            "event": "message",
            "device_id": "jess",
            "device_jid": "15550001111@s.whatsapp.net",
            "timestamp": stamp,
            "payload": {
                "id": wa_id,
                "timestamp": stamp,
                "is_from_me": False,
                "chat_id": MUM,
                "from": MUM,
                "body": text,
            },
        }
    ).encode()


def _post(client, body: bytes, headers=None, request_id="req-1"):
    headers = {**(_sign(body) if headers is None else headers), "Content-Type": "application/json"}
    if request_id:
        headers["X-Webhook-Request-Id"] = request_id
    return client.post(whatsapp_hook.PATH, content=body, headers=headers)


def _stored():
    return store.counts().get("whatsapp", {}).get("messages", 0)


class TestVerify:
    def test_good_signature(self, hook_on):
        body = b'{"event":"message"}'
        assert whatsapp_hook.verify(_lower(_sign(body)), body) is None

    @pytest.mark.parametrize(
        "mutate",
        [
            pytest.param(lambda h, b: ({**h, "x-webhook-signature-256": "sha256=" + "0" * 64}, b), id="wrong-sig"),
            pytest.param(lambda h, b: (h, b + b" "), id="body-changed"),
            pytest.param(lambda h, b: ({k: v for k, v in h.items() if "signature" not in k}, b), id="no-sig"),
            pytest.param(lambda h, b: ({k: v for k, v in h.items() if "timestamp" not in k}, b), id="no-stamp"),
            pytest.param(lambda h, b: ({**h, "x-webhook-timestamp": "12a"}, b), id="bad-stamp"),
        ],
    )
    def test_refused(self, hook_on, mutate):
        body = b'{"event":"message"}'
        headers, body = mutate(_lower(_sign(body)), body)
        assert whatsapp_hook.verify(headers, body) == "bad_signature"

    def test_other_secret_refused(self, hook_on):
        body = b"{}"
        assert whatsapp_hook.verify(_lower(_sign(body, secret="x" * 40)), body) == "bad_signature"

    def test_stale_refused(self, hook_on):
        body = b"{}"
        old = int(time.time()) - whatsapp_hook.MAX_SKEW - 5
        assert whatsapp_hook.verify(_lower(_sign(body, stamp=old)), body) == "stale"

    def test_empty_secret_refuses_everything(self, hook_on, monkeypatch):
        body = b"{}"
        headers = _lower(_sign(body, secret=""))
        monkeypatch.setattr(settings, "whatsapp_webhook_secret", "")
        assert whatsapp_hook.verify(headers, body) == "bad_signature"


def _lower(headers: dict) -> dict:
    return {k.lower(): v for k, v in headers.items()}


class TestNetworkGuards:
    @pytest.mark.parametrize(
        "server, client, on_net, from_api",
        [
            pytest.param(HOOK_IP, API_IP, True, True, id="api"),
            pytest.param(HOOK_IP, "10.213.253.5", True, False, id="other-on-net"),
            pytest.param("10.0.0.248", API_IP, True, False, id="api-ip-other-door"),
            pytest.param("10.0.0.248", "10.0.0.50", False, False, id="lan"),
            pytest.param(HOOK_IP, "10.213.253.1", True, False, id="host-gateway"),
        ],
    )
    def test_scopes(self, hook_on, server, client, on_net, from_api):
        scope = {"server": (server, 8888), "client": (client, 50000)}
        assert whatsapp_hook.on_hook_net(scope) is on_net
        assert whatsapp_hook.arrived_from_api(scope) is from_api

    def test_unparseable_subnet_still_confines_the_default(self, hook_on, monkeypatch):
        monkeypatch.setattr(settings, "whatsapp_net_subnet", "nonsense")
        assert whatsapp_hook.on_hook_net({"server": ("10.0.0.248", 8888), "client": ("10.213.253.6", 1)})


class TestRoute:
    def test_signed_event_from_the_api_is_stored(self, app):
        answer = _post(_client(app), _event())
        assert answer.status_code == 200 and answer.json()["result"] == "ok"
        assert _stored() == 1

    def test_retry_of_a_stored_delivery_is_answered_not_stored_again(self, app):
        client = _client(app)
        before = metric_value(MESSAGES_WEBHOOK_TOTAL, source="whatsapp", result="duplicate")
        assert _post(client, _event()).status_code == 200
        assert _post(client, _event(text="changed", wa_id="3EB0HOOK0002")).json()["result"] == "duplicate"
        assert _stored() == 1
        assert metric_value(MESSAGES_WEBHOOK_TOTAL, source="whatsapp", result="duplicate") == before + 1

    def test_wrong_peer_on_the_net_is_404(self, app):
        answer = _post(_client(app, client_ip="10.213.253.5"), _event())
        assert answer.status_code == 404 and _stored() == 0

    def test_bad_signature_is_401_and_remembered(self, app):
        body = _event()
        answer = _post(_client(app), body, headers=_sign(body, secret="x" * 40))
        assert answer.status_code == 401 and _stored() == 0
        assert whatsapp_hook.refusal_state()[0] is not None

    def test_replayed_old_delivery_is_refused(self, app):
        body = _event()
        answer = _post(_client(app), body, headers=_sign(body, stamp=int(time.time()) - 3600))
        assert answer.status_code == 401 and answer.json() == {"ok": False, "error": "stale"}
        # Signed with the right secret: not a secret mismatch.
        assert whatsapp_hook.refusal_state()[0] is None

    def test_non_ascii_digits_in_the_timestamp_are_refused_not_a_crash(self, app):
        body = _event()
        headers = {**_sign(body), "X-Webhook-Timestamp": "²³¹".encode("latin-1")}  # headers decode as latin-1
        answer = _client(app).post(
            whatsapp_hook.PATH, content=body, headers={**headers, "Content-Type": "application/json"}
        )
        assert answer.status_code == 401

    def test_not_json_is_400(self, app):
        body = b"not json"
        assert _post(_client(app), body).status_code == 400

    def test_too_deep_is_400(self, app):
        body = (b"[" * 100) + (b"]" * 100)
        assert _post(_client(app), body).status_code == 400

    def test_whatsapp_off_is_503(self, app, monkeypatch):
        monkeypatch.setattr(settings, "whatsapp_enabled", False)
        assert _post(_client(app), _event()).status_code == 503

    def test_store_refusing_is_503_so_gowa_retries(self, app, monkeypatch):
        def refuse(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(store, "ingest", refuse)
        answer = _post(_client(app), _event())
        assert answer.status_code == 503
        # Not remembered as delivered: GOWA's retry is stored once the store works.
        assert not whatsapp_hook._seen

    def test_bug_is_500_and_logged_without_content(self, app, monkeypatch, caplog):
        async def boom(event):
            raise RuntimeError("payload " + MUM)

        monkeypatch.setattr(whatsapp_source, "handle_event", boom)
        answer = _post(_client(app), _event())
        assert answer.status_code == 500
        assert MUM not in caplog.text and "15552223333" not in caplog.text


class TestMiddlewareGuard:
    def test_from_whatsapp_net_nothing_else_is_reachable(self, app):
        before = metric_value(WHATSAPP_GUARD_BLOCKED_TOTAL)
        client = _client(app)
        for path in ("/api/private", "/health"):
            assert client.get(path, headers={"Authorization": f"Bearer {API_TOKEN}"}).status_code == 404
        assert metric_value(WHATSAPP_GUARD_BLOCKED_TOTAL) == before + 2

    def test_peer_in_the_subnet_on_another_door_is_confined_too(self, app):
        client = _client(app, client_ip="10.213.253.5", server="10.0.0.248")
        assert client.get("/api/private", headers={"Authorization": f"Bearer {API_TOKEN}"}).status_code == 404

    def test_the_webhook_does_not_exist_from_the_lan(self, app):
        lan = _client(app, client_ip="10.0.0.50", server="10.0.0.248")
        body = _event()
        answer = _post(lan, body, headers={**_sign(body), "Authorization": f"Bearer {API_TOKEN}"})
        assert answer.status_code == 404 and _stored() == 0

    def test_lan_still_reaches_the_rest(self, app):
        lan = _client(app, client_ip="10.0.0.50", server="10.0.0.248")
        assert lan.get("/api/private", headers={"Authorization": f"Bearer {API_TOKEN}"}).status_code == 200


class TestStartupCheck:
    def test_an_address_this_container_holds(self, hook_on, monkeypatch):
        monkeypatch.setattr(settings, "whatsapp_hook_address", "127.0.0.1")
        monkeypatch.setattr(settings, "messages_config_problems", 0)
        whatsapp_hook.startup_check()
        assert settings.messages_config_problems == 0

    def test_an_address_it_doesnt_is_a_config_problem(self, hook_on, monkeypatch, caplog):
        monkeypatch.setattr(settings, "whatsapp_hook_address", "10.213.253.3")
        monkeypatch.setattr(settings, "messages_config_problems", 0)
        whatsapp_hook.startup_check()
        assert settings.messages_config_problems == 1
        assert "WHATSAPP_HOOK_ADDRESS" in caplog.text

    def test_nothing_while_whatsapp_is_off(self, hook_on, monkeypatch):
        monkeypatch.setattr(settings, "whatsapp_enabled", False)
        monkeypatch.setattr(settings, "messages_config_problems", 0)
        whatsapp_hook.startup_check()
        assert settings.messages_config_problems == 0


class TestAccessLog:
    @pytest.mark.parametrize(
        "path, status, kept",
        [
            pytest.param("/whatsapp/events", 200, False, id="accepted"),
            pytest.param("/whatsapp/events", 401, True, id="refused"),
            pytest.param("/api/messages/status", 200, True, id="other"),
        ],
    )
    def test_accepted_events_leave_no_line(self, path, status, kept):
        import logging

        from orchestrator.log_config import StripQueryStringFilter

        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "x",
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("10.213.253.2:1", "POST", path, "1.1", status),
            None,
        )
        assert StripQueryStringFilter().filter(record) is kept


class TestChunkedBody:
    def test_a_chunked_webhook_body_is_refused(self, hook_on, monkeypatch):
        import orchestrator.orchestrator as orch

        application = FastAPI()
        application.add_middleware(orch.RequestSizeLimitMiddleware)
        application.include_router(whatsapp_hook.router)
        client = _client(application)
        body = _event()
        answer = client.post(
            whatsapp_hook.PATH,
            content=body,
            headers={**_sign(body), "Transfer-Encoding": "chunked", "Content-Length": str(len(body))},
        )
        assert answer.status_code == 411


class TestPoisonEvent:
    def test_an_event_the_store_keeps_refusing_is_dropped_as_lost(self, app, monkeypatch):
        from orchestrator.metrics import MESSAGES_SKIPPED_TOTAL

        def refuse(*a, **k):
            raise ValueError("this message")

        monkeypatch.setattr(store, "ingest", refuse)  # the probe write still works
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="store_failed")
        client, body = _client(app), _event()
        answers = [_post(client, body, request_id="req-poison").status_code for _ in range(whatsapp_hook.POISON_TRIES)]
        assert answers == [503] * (whatsapp_hook.POISON_TRIES - 1) + [200]
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="store_failed") == before + 1
        assert _post(client, body, request_id="req-poison").json()["result"] == "duplicate"

    def test_a_store_refusing_everything_keeps_it_retrying(self, app, monkeypatch):
        def refuse(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(store, "ingest", refuse)
        monkeypatch.setattr(store, "write_probe", refuse)
        client, body = _client(app), _event()
        answers = [
            _post(client, body, request_id="req-full").status_code for _ in range(whatsapp_hook.POISON_TRIES + 1)
        ]
        assert answers == [503] * (whatsapp_hook.POISON_TRIES + 1)
