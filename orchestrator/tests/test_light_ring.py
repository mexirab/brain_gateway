"""Find my Light Phone (light_ring.py): one ring request in app_state, sent
to the Jess app by /light/v1/sync, confirmed by /light/v1/ring/ringing,
closed by FOUND IT (/light/v1/ring/found), rung or cancelled by the owner
route (/api/light/ring) and the find_phone tool; plus the estimate from the
app's last check-in and the metric.

``test_contract_*`` pin the JSON the jess-light app decodes and sends."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import light_auth, light_chat, light_push, light_ring, light_shortcuts, routes_light, state_store
from orchestrator.config import settings
from orchestrator.metrics import LIGHT_RING_EVENTS_TOTAL
from orchestrator.tests._helpers import metric_value

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
JESS = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
SHOPPING = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)


def _headers(device: str = JESS) -> dict:
    return {"Authorization": f"Bearer {LIGHT}", "X-Light-Device": device}


def _reset():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    routes_light.reset_for_tests()


@pytest.fixture
def bridge_on(tmp_db, monkeypatch):
    import orchestrator.orchestrator as orch

    monkeypatch.setattr(settings, "light_enabled", True)
    monkeypatch.setattr(settings, "light_token", LIGHT)
    monkeypatch.setattr(settings, "light_previous_token", "")
    monkeypatch.setattr(settings, "light_edge_subnet", "10.213.251.0/29")
    monkeypatch.setattr(settings, "light_edge_address", "10.213.251.2")
    monkeypatch.setattr(settings, "api_token", API)
    monkeypatch.setattr(orch, "API_TOKEN", API)
    monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
    _reset()
    light_ring.reset_for_tests()
    yield
    _reset()


@pytest.fixture
def app(bridge_on):
    import orchestrator.orchestrator as orch

    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light.router)
    app.include_router(routes_light.admin_router)
    return app


@pytest.fixture
def phone(app):
    return TestClient(app, client=EDGE_CLIENT)


@pytest.fixture
def owner(app):
    return TestClient(app, headers={"Authorization": f"Bearer {API}"})


def _approve(device: str = JESS, name: str = "TLP301", version: str = "1.2.3") -> None:
    light_push.open_pairing(600)
    out = light_push.register_device(device, name, version, None)
    assert out["error"] is None and out["device"]["approved"]


def _seen(minutes_ago: float, device: str = JESS) -> None:
    """Set a device's last check-in (light_push stamps naive local time)."""
    when = (datetime.now() - timedelta(minutes=minutes_ago)).isoformat()
    with state_store.get_db() as conn:
        conn.execute("UPDATE light_devices SET last_seen_at = ? WHERE id = ?", (when, device))


def _later(monkeypatch, minutes: float) -> None:
    moved = datetime.now(UTC) + timedelta(minutes=minutes)
    monkeypatch.setattr(light_ring, "_now", lambda: moved)


def _events(event: str) -> float:
    return metric_value(LIGHT_RING_EVENTS_TOTAL, event=event)


def _device(device_id: str = JESS) -> dict:
    return light_push.get_device(device_id) or {"id": device_id, "app_version": "1.2.3"}


# ===========================================================================
# light_ring
# ===========================================================================


class TestRingStore:
    def test_nothing_open_at_first(self, bridge_on):
        assert light_ring.deliver(_device()) is None
        assert light_ring.status()["state"] == "none"
        assert light_ring.stop() is False

    def test_lifecycle_waiting_sent_rang_found(self, bridge_on):
        record = light_ring.request("tool")
        assert light_ring.valid_id(record["id"])
        assert light_ring.status()["state"] == "waiting"
        assert light_ring.deliver(_device()) == {"id": record["id"], "expires_at": record["expires_at"]}
        assert light_ring.status()["state"] == "sent"
        assert light_ring.rang(record["id"], JESS) is True
        status = light_ring.status()
        assert status["state"] == "rang" and status["sounding"] is True
        assert light_ring.found(record["id"], JESS) is True
        assert light_ring.deliver(_device()) is None
        assert light_ring.status()["state"] == "found"
        assert light_ring.found(record["id"], JESS) is False  # already closed

    def test_it_sounds_only_for_the_first_minutes(self, bridge_on, monkeypatch):
        record = light_ring.request("tool")
        light_ring.deliver(_device())
        light_ring.rang(record["id"], JESS)
        _later(monkeypatch, light_ring.SOUND_MINUTES + 1)
        status = light_ring.status()
        assert status["state"] == "rang" and status["sounding"] is False
        assert status["rang_minutes_ago"] == light_ring.SOUND_MINUTES + 1

    def test_a_new_request_replaces_the_old_one(self, bridge_on):
        first = light_ring.request("tool")
        second = light_ring.request("api")
        assert first["id"] != second["id"]
        assert light_ring.deliver(_device())["id"] == second["id"]
        assert light_ring.found(first["id"], JESS) is False

    def test_stop_cancels(self, bridge_on):
        light_ring.request("tool")
        assert light_ring.stop() is True
        assert light_ring.deliver(_device()) is None
        assert light_ring.status()["state"] == "stopped"

    def test_it_runs_out(self, bridge_on, monkeypatch):
        record = light_ring.request("tool")
        _later(monkeypatch, light_ring.RING_MINUTES + 1)
        before = _events("expired")
        assert light_ring.deliver(_device()) is None
        assert light_ring.deliver(_device()) is None
        assert light_ring.found(record["id"], JESS) is False
        assert light_ring.status()["state"] == "expired"
        assert _events("expired") == before + 1  # counted once, not per sync

    def test_open_long_enough_for_a_dozing_phone(self):
        assert light_ring.RING_MINUTES >= 150  # 148 min measured between syncs

    def test_it_lives_in_the_database(self, bridge_on):
        record = light_ring.request("tool")
        raw = state_store.get_app_state(light_ring.KEY)
        assert raw and record["id"] in raw  # not module memory: survives a restart
        assert light_ring.deliver(_device())["id"] == record["id"]

    def test_a_corrupt_record_reads_as_none(self, bridge_on):
        state_store.set_app_state(light_ring.KEY, "{not json")
        assert light_ring.deliver(_device()) is None
        assert light_ring.status()["state"] == "none"

    def test_events_are_counted(self, bridge_on):
        names = ("requested", "sent", "rang", "found", "stopped", "replaced", "found_stale", "rang_stale")
        before = {e: _events(e) for e in names}
        record = light_ring.request("tool")
        light_ring.deliver(_device())
        light_ring.deliver(_device())  # a second sync is not a second send
        light_ring.rang(record["id"], JESS)
        light_ring.rang(record["id"], JESS)  # a retried confirmation is not a second ring
        light_ring.found(record["id"], JESS)
        light_ring.found(record["id"], JESS)  # closed: stale
        light_ring.rang("0" * 16, JESS)  # unknown: stale
        light_ring.request("tool")
        light_ring.request("tool")  # replaces the open one
        light_ring.stop()
        after = {e: _events(e) for e in names}
        assert {e: after[e] - before[e] for e in names} == {
            "requested": 3,
            "sent": 1,
            "rang": 1,
            "found": 1,
            "stopped": 1,
            "replaced": 1,
            "found_stale": 1,
            "rang_stale": 1,
        }

    def test_a_request_that_ran_out_is_counted_when_replaced(self, bridge_on, monkeypatch):
        light_ring.request("tool")
        before = (_events("expired"), _events("replaced"))
        _later(monkeypatch, light_ring.RING_MINUTES + 1)
        light_ring.request("tool")
        assert (_events("expired"), _events("replaced")) == (before[0] + 1, before[1])

    def test_logs_carry_ids_and_the_app_version_only(self, bridge_on, caplog):
        _approve(version="1.2.1")
        caplog.set_level("INFO", logger="orchestrator.light_ring")
        record = light_ring.request("tool")
        light_ring.deliver(_device())
        assert f"Ring {record['id'][:8]} requested (via tool)" in caplog.text
        assert f"sent to device {JESS[:8]} (app 1.2.1)" in caplog.text
        assert record["id"] not in caplog.text and JESS not in caplog.text

    @pytest.mark.parametrize("value", [None, "", "abc", "0123456789abcdeF", "0123456789abcdef0", 123])
    def test_valid_id_rejects(self, value):
        assert light_ring.valid_id(value) is False


class TestEstimate:
    def test_no_phone(self, bridge_on):
        before = _events("no_phone")
        status = light_ring.status()
        assert status["has_phone"] is False and status["last_seen_minutes"] is None
        assert status["eta_minutes"] is None
        assert light_ring.has_phone() is False
        assert _events("no_phone") == before + 1

    def test_from_the_jess_apps_last_check_in(self, bridge_on):
        _approve()
        _seen(4)
        status = light_ring.status()
        assert status["has_phone"] is True
        assert status["last_seen_minutes"] == 4 and status["eta_minutes"] == 11

    def test_never_below_zero(self, bridge_on):
        _approve()
        _seen(40)
        assert light_ring.status()["eta_minutes"] == 0

    def test_tool_devices_dont_count(self, bridge_on):
        _approve(SHOPPING, "TLP301 - Shopping")
        assert light_ring.has_phone() is False
        _approve()
        _seen(30)
        _seen(1, SHOPPING)
        assert light_ring.status()["last_seen_minutes"] == 30  # Shopping's fresh call isn't Jess's

    def test_unapproved_phone_doesnt_count(self, bridge_on):
        light_push.register_device(JESS, "TLP301", "1.2.3", None)  # no pairing window: pending
        assert light_ring.has_phone() is False

    def test_check_in_time_is_read_as_local_time(self, bridge_on, monkeypatch):
        """light_push stamps naive local time; the age is taken in UTC."""
        _approve()
        now = datetime(2027, 3, 14, 9, 5, tzinfo=UTC)  # 03:05 CDT, ten minutes after 01:55 CST
        monkeypatch.setattr(light_ring, "_now", lambda: now)
        local_seen = (now - timedelta(minutes=10)).astimezone().replace(tzinfo=None)
        with state_store.get_db() as conn:
            conn.execute("UPDATE light_devices SET last_seen_at = ? WHERE id = ?", (local_seen.isoformat(), JESS))
        assert light_ring.status()["last_seen_minutes"] == 10

    @pytest.mark.parametrize(
        ("name", "jess"),
        [
            ("TLP301", True),
            ("Light Phone", True),
            ("TLP301 - Shopping", False),
            ("TLP301 - Workout", False),
            ("Model - X 2", True),  # a dash inside the model isn't a tool suffix
            ("", True),
        ],
    )
    def test_is_jess_device(self, name, jess):
        assert light_ring.is_jess_device({"name": name}) is jess

    def test_stored_tool_decides_before_the_name(self):
        assert light_ring.is_jess_device({"name": "TLP301", "tool": "workout"}) is False
        assert light_ring.is_jess_device({"name": "TLP301 - Mine", "tool": "jess"}) is True


# ===========================================================================
# Routes
# ===========================================================================


class TestPhoneRoutes:
    def test_contract_sync_carries_ring_while_open(self, phone):
        _approve()
        assert "ring" not in phone.get("/light/v1/sync", headers=_headers()).json()
        record = light_ring.request("tool")
        body = phone.get("/light/v1/sync", headers=_headers()).json()
        assert body["ring"] == {"id": record["id"], "expires_at": record["expires_at"]}
        assert len(body["ring"]["id"]) == 16
        datetime.fromisoformat(body["ring"]["expires_at"])  # ISO-8601, decodable on the phone
        assert light_ring.status()["state"] == "sent"

    def test_a_tool_device_never_gets_it(self, phone):
        _approve(SHOPPING, "TLP301 - Shopping")
        light_ring.request("tool")
        assert "ring" not in phone.get("/light/v1/sync", headers=_headers(SHOPPING)).json()
        assert light_ring.status()["state"] == "waiting"  # not marked sent by Shopping

    def test_contract_ringing_then_found(self, phone):
        _approve()
        record = light_ring.request("tool")
        r = phone.post("/light/v1/ring/ringing", headers=_headers(), json={"id": record["id"]})
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert light_ring.status()["state"] == "rang"
        r = phone.post("/light/v1/ring/found", headers=_headers(), json={"id": record["id"]})
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert light_ring.status()["state"] == "found"
        assert "ring" not in phone.get("/light/v1/sync", headers=_headers()).json()

    @pytest.mark.parametrize("path", ["/light/v1/ring/ringing", "/light/v1/ring/found"])
    def test_an_old_id_is_stale(self, phone, path):
        _approve()
        light_ring.request("tool")
        r = phone.post(path, headers=_headers(), json={"id": "0" * 16})
        assert r.status_code == 200 and r.json() == {"ok": True, "stale": True}
        assert light_ring.status()["state"] == "waiting"

    @pytest.mark.parametrize("body", [{}, {"id": "nope"}, {"id": 5}, ["0" * 16]])
    @pytest.mark.parametrize("path", ["/light/v1/ring/ringing", "/light/v1/ring/found"])
    def test_a_bad_id_is_refused(self, phone, path, body):
        _approve()
        r = phone.post(path, headers=_headers(), json=body)
        assert r.status_code == 400 and r.json()["error"] == "bad_id"

    @pytest.mark.parametrize("path", ["/light/v1/ring/ringing", "/light/v1/ring/found"])
    def test_needs_an_approved_phone(self, phone, path):
        record = light_ring.request("tool")
        r = phone.post(path, headers=_headers(), json={"id": record["id"]})
        assert r.status_code == 409
        assert light_ring.status()["state"] == "waiting"

    def test_needs_the_light_token(self, phone):
        _approve()
        record = light_ring.request("tool")
        r = phone.post(
            "/light/v1/ring/found",
            headers={"Authorization": f"Bearer {API}", "X-Light-Device": JESS},
            json={"id": record["id"]},
        )
        assert r.status_code == 401

    def test_a_failed_ring_lookup_never_breaks_a_sync(self, phone, monkeypatch, caplog):
        _approve()
        light_ring.request("tool")

        def boom(device):
            raise RuntimeError("secret detail")

        monkeypatch.setattr(light_ring, "deliver", boom)
        before = _events("error")
        r = phone.get("/light/v1/sync", headers=_headers())
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and "cards" in body and "ring" not in body
        assert _events("error") == before + 1
        assert "secret detail" not in caplog.text and "RuntimeError" in caplog.text

    def test_a_store_failure_answers_503(self, phone, monkeypatch):
        _approve()
        record = light_ring.request("tool")

        def boom(ring_id, device_id):
            raise RuntimeError("db down")

        monkeypatch.setattr(light_ring, "found", boom)
        r = phone.post("/light/v1/ring/found", headers=_headers(), json={"id": record["id"]})
        assert r.status_code == 503 and r.json() == {"ok": False, "error": "server_error"}

    def test_device_answer_advertises_ring(self, phone):
        light_push.open_pairing(600)
        r = phone.post("/light/v1/device", headers=_headers(), json={"name": "TLP301", "app_version": "1.2.3"})
        assert r.json()["features"]["ring"] is True


class TestOwnerRoutes:
    def test_ring_and_stop(self, owner):
        _approve()
        _seen(5)
        body = owner.post("/api/light/ring", json={"action": "ring"}).json()
        assert body["ok"] is True and body["state"] == "waiting" and body["eta_minutes"] == 10
        assert owner.get("/api/light/ring").json()["state"] == "waiting"
        assert owner.post("/api/light/ring", json={"action": "stop"}).json() == {"ok": True, "stopped": True}
        assert owner.post("/api/light/ring", json={"action": "stop"}).json() == {"ok": True, "stopped": False}

    def test_no_phone_is_refused(self, owner):
        r = owner.post("/api/light/ring", json={"action": "ring"})
        assert r.status_code == 409 and r.json()["error"] == "no_phone"
        assert light_ring.status()["state"] == "none"

    @pytest.mark.parametrize("body", [{}, {"action": "RING"}, {"action": "locate"}])
    def test_bad_action(self, owner, body):
        assert owner.post("/api/light/ring", json=body).status_code == 400

    def test_needs_the_api_token(self, app):
        anonymous = TestClient(app)
        assert anonymous.post("/api/light/ring", json={"action": "ring"}).status_code == 401
        assert anonymous.get("/api/light/ring").status_code == 401

    def test_not_from_the_edge(self, phone):
        _approve()
        r = phone.post("/api/light/ring", headers=_headers(), json={"action": "ring"})
        assert r.status_code == 404
        assert light_ring.status()["state"] == "none"

    def test_off_with_the_bridge(self, owner, monkeypatch):
        monkeypatch.setattr(settings, "light_enabled", False)
        assert owner.post("/api/light/ring", json={"action": "ring"}).status_code == 409


# ===========================================================================
# find_phone tool
# ===========================================================================


async def _tool(action: str) -> str:
    from orchestrator.tool_registry import execute_tool

    return await execute_tool("find_phone", {"action": action})


class TestTool:
    async def test_ring_with_a_recent_check_in(self, bridge_on):
        _approve()
        _seen(3)
        reply = await _tool("ring")
        assert "within about 12 minutes" in reply and "Found it" in reply
        assert light_ring.status()["state"] == "waiting"

    async def test_ring_when_a_check_in_is_overdue(self, bridge_on):
        _approve()
        _seen(20)
        assert "a little overdue" in await _tool("ring")

    async def test_ring_when_the_phone_went_quiet(self, bridge_on):
        _approve()
        _seen(95)
        reply = await _tool("ring")
        assert "about 1 hour ago" in reply and "out of signal" in reply and "3 hours" in reply
        assert light_ring.status()["state"] == "waiting"  # still asked: it rings when it's back

    async def test_ring_without_a_phone(self, bridge_on):
        assert "no Light Phone paired" in await _tool("ring")
        assert light_ring.status()["state"] == "none"

    async def test_status_follows_the_request(self, bridge_on):
        _approve()
        _seen(2)
        assert "isn't set to ring" in await _tool("status")
        record = light_ring.request("tool")
        assert "hasn't checked in since you asked" in await _tool("status")
        light_ring.deliver(_device())
        assert "may be too old to ring" in await _tool("status")  # sent, never confirmed
        light_ring.rang(record["id"], JESS)
        assert "ringing right now" in await _tool("status")
        light_ring.found(record["id"], JESS)
        assert "tapped Found it" in await _tool("status")

    async def test_status_after_the_sound_stopped(self, bridge_on, monkeypatch):
        _approve()
        record = light_ring.request("tool")
        light_ring.deliver(_device())
        light_ring.rang(record["id"], JESS)
        _later(monkeypatch, 30)
        reply = await _tool("status")
        assert "rang 30 minutes ago" in reply and "ring it again" in reply

    async def test_status_without_a_phone(self, bridge_on):
        assert "no Light Phone paired" in await _tool("status")

    async def test_status_after_it_ran_out_points_to_the_lost_phone_steps(self, bridge_on, monkeypatch):
        _approve()
        light_ring.request("tool")
        _later(monkeypatch, light_ring.RING_MINUTES + 1)
        assert "remove it from Jess" in await _tool("status")

    async def test_stop(self, bridge_on):
        _approve()
        light_ring.request("tool")
        assert "cancelled the ring." in await _tool("stop")
        assert "isn't set to ring" in await _tool("stop")

    async def test_stop_after_the_phone_rang(self, bridge_on):
        _approve()
        record = light_ring.request("tool")
        light_ring.deliver(_device())
        light_ring.rang(record["id"], JESS)
        reply = await _tool("stop")
        assert "already rang" in reply and "Found it" in reply

    async def test_bridge_off(self, bridge_on, monkeypatch):
        monkeypatch.setattr(settings, "light_enabled", False)
        assert "bridge is off" in await _tool("ring")
        assert light_ring.status()["state"] == "none"

    def test_hidden_unless_the_bridge_serves(self, bridge_on, monkeypatch):
        from orchestrator.tool_definitions import get_all_tools, get_voice_tools

        def names(tools):
            return {t["function"]["name"] for t in tools}

        assert "find_phone" in names(get_all_tools())
        assert "find_phone" in names(get_voice_tools())  # asked out loud, the phone being lost
        monkeypatch.setattr(settings, "light_enabled", False)
        assert "find_phone" not in names(get_all_tools())
