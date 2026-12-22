"""Light Phone bridge (/light/v1 + /api/light): config gate, auth + edge
confinement, pairing approval, push wake-ups, chat relay jobs, HA shortcuts,
reminder delivery, and the routes end to end."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from orchestrator import inbox, light_auth, light_chat, light_push, light_shortcuts, routes_light, state_store
from orchestrator.config import Settings, settings
from orchestrator.tests._helpers import capture_logs
from orchestrator.tests.fixtures_delivery import drain_tasks

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
OLD_LIGHT = "old-light-token-0123456789-abcdefghijk"  # nosec B105
DEVICE = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
OTHER_DEVICE = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)
PUSH_HOST = "push.lightphone.test"
PUSH_URL = f"https://{PUSH_HOST}/up/abc123"
PUSH_URL_2 = f"https://{PUSH_HOST}/up/def456"
SELF = "http://127.0.0.1:8888"


def _headers(token: str = LIGHT, device: str = DEVICE) -> dict:
    return {"Authorization": f"Bearer {token}", "X-Light-Device": device}


def _reset_all():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    routes_light.reset_for_tests()


@pytest.fixture
def light_on(monkeypatch):
    monkeypatch.setattr(settings, "light_enabled", True)
    monkeypatch.setattr(settings, "light_token", LIGHT)
    monkeypatch.setattr(settings, "light_previous_token", "")
    monkeypatch.setattr(settings, "light_edge_subnet", "10.213.251.0/29")
    monkeypatch.setattr(settings, "light_edge_address", "10.213.251.2")
    monkeypatch.setattr(settings, "light_push_allowed_hosts", PUSH_HOST)
    monkeypatch.setattr(settings, "light_push_min_interval_seconds", 20)
    monkeypatch.setattr(settings, "light_self_url", SELF)
    monkeypatch.setattr(settings, "api_token", API)
    _reset_all()
    yield
    _reset_all()


def _pair(device: str = DEVICE, endpoint=PUSH_URL) -> dict:
    """Register an approved device (pairing window open)."""
    light_push.open_pairing(600)
    out = light_push.register_device(device, "Light", "0.1.0", endpoint)
    assert out["error"] is None and out["device"]["approved"]
    return out


# ===========================================================================
# Config gate
# ===========================================================================


def _settings_from(env: dict) -> Settings:
    with patch.dict(os.environ, {"API_TOKEN": API, "PIHOLE_PASSWORD": "x", **env}, clear=False):
        return Settings()


class TestConfig:
    def test_good_config_stays_on(self):
        s = _settings_from({"LIGHT_ENABLED": "true", "LIGHT_TOKEN": LIGHT})
        assert (s.light_enabled, s.light_off_reason) == (True, "")

    @pytest.mark.parametrize(
        "env",
        [
            pytest.param({"LIGHT_TOKEN": ""}, id="empty"),
            pytest.param({"LIGHT_TOKEN": "short-token"}, id="short"),
            pytest.param({"LIGHT_TOKEN": API}, id="equals-api-token"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "LIGHT_PREVIOUS_TOKEN": API}, id="previous-equals-api-token"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "LIGHT_PREVIOUS_TOKEN": "short"}, id="previous-short"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "SELF_AUDIT_WEBHOOK_TOKEN": LIGHT}, id="equals-webhook-token"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "LIGHT_EDGE_SUBNET": "not-a-subnet"}, id="bad-subnet"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "LIGHT_EDGE_SUBNET": "10.0.0.0/8"}, id="wide-subnet"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "LIGHT_EDGE_ADDRESS": "10.9.9.9"}, id="address-outside"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "HA_TOKEN": LIGHT}, id="equals-ha-token"),
            pytest.param({"LIGHT_TOKEN": LIGHT, "LIGHT_SELF_URL": "https://evil.example"}, id="self-url-not-loopback"),
        ],
    )
    def test_unsafe_config_disables(self, env, caplog):
        s = _settings_from({"LIGHT_ENABLED": "true", **env})
        assert s.light_enabled is False
        # LightBridgeOff still knows .env asked for the bridge, and why it's off.
        assert s.light_requested is True
        # The runbook's grep: every cause's ERROR line ends "bridge OFF".
        assert f"LIGHT_ENABLED=true but {s.light_off_reason}; Light Phone bridge OFF." in caplog.text

    @pytest.mark.parametrize(
        "env, requested",
        [
            pytest.param({"LIGHT_ENABLED": "true", "LIGHT_TOKEN": LIGHT}, True, id="on"),
            pytest.param({"LIGHT_ENABLED": "false", "LIGHT_TOKEN": LIGHT}, False, id="off"),
            pytest.param({}, False, id="unset"),
        ],
    )
    def test_requested_follows_env(self, env, requested):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LIGHT_ENABLED", None)
            s = _settings_from(env)
        assert (s.light_requested, s.light_enabled) == (requested, requested)

    def test_requested_is_not_an_env_setting(self):
        """Guards against a refactor that makes it a public (env-settable) field
        or drops the validator's assignment; the validator overwrites it anyway."""
        s = _settings_from({"LIGHT_REQUESTED": "true", "_LIGHT_REQUESTED": "true", "LIGHT_ENABLED": "false"})
        assert s.light_requested is False

    def test_clamps(self):
        s = _settings_from({"LIGHT_CHAT_SYNC_SECONDS": "600", "LIGHT_PUSH_MIN_INTERVAL_SECONDS": "0"})
        assert s.light_chat_sync_seconds == 25
        assert s.light_push_min_interval_seconds == 5


# ===========================================================================
# Middleware: token scoping, limits, edge confinement
# ===========================================================================


@pytest.fixture
def auth_app(monkeypatch, light_on):
    import orchestrator.orchestrator as orch

    monkeypatch.setattr(orch, "API_TOKEN", API)
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)

    @app.get("/api/private")
    def private():
        return {"ok": True}

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/api/audio/{name}")
    def audio(name: str):
        return {"ok": True}

    @app.get("/light/v1/ping")
    def ping():
        return {"ok": True}

    @app.get("/light/ping")
    def outside():
        return {"ok": True}

    return app


class TestAuth:
    def test_light_token_opens_light(self, auth_app):
        assert TestClient(auth_app).get("/light/v1/ping", headers=_headers()).status_code == 200

    def test_previous_token_still_opens_light(self, auth_app, monkeypatch):
        monkeypatch.setattr(settings, "light_previous_token", OLD_LIGHT)
        assert TestClient(auth_app).get("/light/v1/ping", headers=_headers(OLD_LIGHT)).status_code == 200

    def test_api_token_never_opens_light(self, auth_app):
        r = TestClient(auth_app).get("/light/v1/ping", headers=_headers(API))
        assert r.status_code == 401 and r.json()["error"] == "bad_token"

    def test_light_token_never_opens_api(self, auth_app):
        assert TestClient(auth_app).get("/api/private", headers=_headers()).status_code == 401

    def test_api_token_still_opens_api(self, auth_app):
        r = TestClient(auth_app).get("/api/private", headers={"Authorization": f"Bearer {API}"})
        assert r.status_code == 200

    def test_missing_token(self, auth_app):
        assert TestClient(auth_app).get("/light/v1/ping", headers={"X-Light-Device": DEVICE}).status_code == 401

    @pytest.mark.parametrize("device", ["", "not-a-uuid", DEVICE.upper(), DEVICE + "0"])
    def test_device_header_required(self, auth_app, device):
        r = TestClient(auth_app).get("/light/v1/ping", headers=_headers(device=device))
        assert r.status_code == 400 and r.json()["error"] == "bad_device"

    def test_disabled_is_404_even_with_token(self, auth_app, monkeypatch):
        monkeypatch.setattr(settings, "light_enabled", False)
        assert TestClient(auth_app).get("/light/v1/ping", headers=_headers()).status_code == 404

    def test_outside_v1_is_404(self, auth_app):
        assert TestClient(auth_app).get("/light/ping", headers=_headers()).status_code == 404

    def test_lockout_never_locks_a_valid_token(self, auth_app):
        c = TestClient(auth_app)
        for _ in range(light_auth.FAIL_LIMIT + 1):
            c.get("/light/v1/ping", headers=_headers("wrong-token"))
        locked = c.get("/light/v1/ping", headers=_headers("wrong-token"))
        assert locked.status_code == 429 and locked.json()["error"] == "locked_out"
        assert int(locked.headers["retry-after"]) > 0
        assert c.get("/light/v1/ping", headers=_headers()).status_code == 200

    def test_per_device_limit(self, auth_app, monkeypatch):
        monkeypatch.setattr(light_auth, "DEVICE_RATE_LIMIT", 3)
        c = TestClient(auth_app)
        assert [c.get("/light/v1/ping", headers=_headers()).status_code for _ in range(3)] == [200] * 3
        r = c.get("/light/v1/ping", headers=_headers())
        assert r.status_code == 429 and r.json()["error"] == "rate_limited"
        assert c.get("/light/v1/ping", headers=_headers(device=OTHER_DEVICE)).status_code == 200


class TestEdgeConfinement:
    """A request through the light-edge proxy reaches /light/v1/* only."""

    def test_edge_reaches_light(self, auth_app):
        assert TestClient(auth_app, client=EDGE_CLIENT).get("/light/v1/ping", headers=_headers()).status_code == 200

    @pytest.mark.parametrize("path", ["/api/private", "/health", "/api/audio/clip.wav", "/light/ping"])
    def test_edge_blocked_elsewhere_even_with_api_token(self, auth_app, path):
        r = TestClient(auth_app, client=EDGE_CLIENT).get(path, headers={"Authorization": f"Bearer {API}"})
        assert r.status_code == 404

    def test_edge_blocked_while_disabled(self, auth_app, monkeypatch):
        monkeypatch.setattr(settings, "light_enabled", False)
        c = TestClient(auth_app, client=EDGE_CLIENT)
        assert c.get("/health").status_code == 404
        assert c.get("/light/v1/ping", headers=_headers()).status_code == 404

    def test_lan_client_unaffected(self, auth_app):
        assert TestClient(auth_app, client=("10.0.0.20", 40000)).get("/health").status_code == 200

    def test_server_address_counts_as_edge(self, light_on):
        assert light_auth.on_edge_net({"server": ("10.213.251.2", 8888), "client": ("172.18.0.5", 1)})
        assert not light_auth.on_edge_net({"server": ("172.18.0.2", 8888), "client": ("172.18.0.5", 1)})

    def test_ipv4_mapped_ipv6_peer_is_edge(self, light_on):
        assert light_auth.on_edge_net({"client": ("::ffff:10.213.251.4", 1)})
        assert not light_auth.on_edge_net({"client": ("10.213.252.4", 1)})
        assert not light_auth.on_edge_net({"client": None})

    def test_bad_subnet_setting_fails_closed(self, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_edge_subnet", "")
        assert light_auth.on_edge_net({"client": ("10.213.251.4", 1)})


class TestRateLimitExemption:
    def test_edge_light_skips_per_ip_limiter(self, light_on, monkeypatch):
        import orchestrator.orchestrator as orch

        monkeypatch.setattr(orch, "RATE_LIMIT_MAX", 2)
        orch._rate_limit_store.clear()
        app = FastAPI()
        app.add_middleware(orch.RateLimitMiddleware)

        @app.get("/light/v1/ping")
        def ping():
            return {"ok": True}

        @app.get("/api/x")
        def other():
            return {"ok": True}

        edge = TestClient(app, client=EDGE_CLIENT)
        assert [edge.get("/light/v1/ping").status_code for _ in range(5)] == [200] * 5
        lan = TestClient(app, client=("10.0.0.20", 1))
        assert [lan.get("/api/x").status_code for _ in range(3)] == [200, 200, 429]
        orch._rate_limit_store.clear()


# ===========================================================================
# Devices + pairing
# ===========================================================================


class TestDevices:
    def test_new_device_waits_for_approval(self, tmp_db, light_on):
        out = light_push.register_device(DEVICE, "Light", "0.1.0", None)
        assert out["error"] is None and out["new_pending"] is True
        assert out["device"]["approved"] == 0
        assert light_push.touch(DEVICE) == "pending"
        assert light_push.approve_device(DEVICE)
        assert light_push.touch(DEVICE) == "approved"

    def test_pairing_window_admits_one_device(self, tmp_db, light_on):
        light_push.open_pairing(600)
        first = light_push.register_device(DEVICE, "", "", None)
        second = light_push.register_device(OTHER_DEVICE, "", "", None)
        assert first["device"]["approved"] == 1 and first["new_pending"] is False
        assert second["device"]["approved"] == 0 and second["new_pending"] is True

    def test_reregister_keeps_approval_and_isnt_new(self, tmp_db, light_on):
        _pair()
        again = light_push.register_device(DEVICE, "Light", "0.2.0", PUSH_URL_2)
        assert again["device"]["approved"] == 1 and again["new_pending"] is False
        assert again["device"]["push_endpoint"] == PUSH_URL_2

    def test_pending_device_approved_by_a_later_window(self, tmp_db, light_on):
        assert light_push.register_device(DEVICE, "", "", None)["device"]["approved"] == 0
        light_push.open_pairing(600)
        again = light_push.register_device(DEVICE, "", "", None)
        assert again["device"]["approved"] == 1 and again["new_pending"] is False
        assert light_push.pairing_open() is False

    def test_new_endpoint_starts_without_push_history(self, tmp_db, light_on):
        _pair()
        light_push._set_push_result(DEVICE, PUSH_URL, "timeout")
        same = light_push.register_device(DEVICE, "Light", "0.1.0", PUSH_URL)
        assert same["device"]["last_push_result"] == "timeout"
        moved = light_push.register_device(DEVICE, "Light", "0.1.0", PUSH_URL_2)
        assert moved["device"]["last_push_result"] is None
        assert light_push.has_reachable_device() is True

    def test_new_device_budget(self, tmp_db, light_on, monkeypatch):
        monkeypatch.setattr(light_push, "MAX_PENDING", 100)
        for i in range(light_push.NEW_DEVICES_PER_HOUR):
            assert light_push.register_device(f"{i:08x}-5b4a-4392-8170-6f5e4d3c2b1a", "", "", None)["error"] is None
        assert light_push.register_device(DEVICE, "", "", None)["error"] == "pairing_rate_limited"

    def test_pending_cap(self, tmp_db, light_on):
        for i in range(light_push.MAX_PENDING):
            assert light_push.register_device(f"{i:08x}-5b4a-4392-8170-6f5e4d3c2b1a", "", "", None)["error"] is None
        assert light_push.register_device(DEVICE, "", "", None)["error"] == "too_many_pending"
        # A window still admits the owner's phone.
        light_push.open_pairing(600)
        assert light_push.register_device(DEVICE, "", "", None)["device"]["approved"] == 1

    def test_second_device_after_a_used_window_is_suspicious(self, tmp_db, light_on):
        light_push.open_pairing(600)
        assert light_push.register_device(DEVICE, "", "", None)["suspicious"] is False
        second = light_push.register_device(OTHER_DEVICE, "", "", None)
        assert second["new_pending"] is True and second["suspicious"] is True

    def test_unknown_device(self, tmp_db, light_on):
        assert light_push.touch(DEVICE) is None

    @pytest.mark.parametrize(
        "endpoint,code",
        [
            ("http://push.lightphone.test/up/x", "bad_endpoint"),
            ("https://evil.example/up/x", "push_service_not_allowed"),
            ("https://10.0.0.1/up/x", "push_service_not_allowed"),
            ("https://push.lightphone.test:8443/up/x", "bad_endpoint"),
            ("https://user@push.lightphone.test/up/x", "bad_endpoint"),
            ("https://10.0.0.1\\.push.lightphone.test/x", "bad_endpoint"),
            (12, "bad_endpoint"),
        ],
    )
    def test_unsafe_endpoint_registers_without_push(self, tmp_db, light_on, endpoint, code):
        out = light_push.register_device(DEVICE, "Light", "0.1.0", endpoint)
        assert out["error"] is None and out["push_error"] == code
        assert out["device"]["push_state"] == "none" and out["device"]["push_endpoint"] is None

    def test_push_not_configured_still_registers(self, tmp_db, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_push_allowed_hosts", "")
        out = light_push.register_device(DEVICE, "Light", "0.1.0", PUSH_URL)
        assert out["error"] is None and out["push_error"] == "push_not_configured"

    def test_bad_name_refused(self, tmp_db, light_on):
        assert light_push.register_device(DEVICE, "<script>", "0.1.0", None)["error"] == "bad_name"

    def test_device_cap(self, tmp_db, light_on, monkeypatch):
        monkeypatch.setattr(light_push, "NEW_DEVICES_PER_HOUR", 100)
        monkeypatch.setattr(light_push, "MAX_PENDING", 100)
        for i in range(light_push.MAX_DEVICES):
            assert light_push.register_device(f"{i:08x}-5b4a-4392-8170-6f5e4d3c2b1a", "", "", None)["error"] is None
        assert light_push.register_device(DEVICE, "", "", None)["error"] == "too_many_devices"

    def test_reachable_needs_approval_push_recent_sync_and_good_push(self, tmp_db, light_on):
        light_push.register_device(DEVICE, "", "", PUSH_URL)
        assert light_push.has_reachable_device() is False  # pending
        light_push.approve_device(DEVICE)
        assert light_push.has_reachable_device() is True
        light_push._set_push_result(DEVICE, PUSH_URL, "http_5xx")
        assert light_push.has_reachable_device() is False  # last wake failed
        light_push._set_push_result(DEVICE, PUSH_URL, "ok")
        with state_store.get_db() as conn:
            conn.execute("UPDATE light_devices SET last_seen_at = '2020-01-01T00:00:00'")
        assert light_push.has_reachable_device() is False  # silent phone

    def test_list_devices_hides_endpoint(self, tmp_db, light_on):
        _pair()
        (row,) = light_push.list_devices()
        assert "push_endpoint" not in row and row["push_host"] == PUSH_HOST and row["approved"] is True


# ===========================================================================
# Device gauges (LightPhoneSilent's inputs)
# ===========================================================================


def _gauge(name: str) -> float | None:
    return REGISTRY.get_sample_value(name)


def _set_seen(device: str, when: str) -> None:
    with state_store.get_db() as conn:
        conn.execute("UPDATE light_devices SET last_seen_at = ? WHERE id = ?", (when, device))


class TestDeviceGauges:
    def test_approved_gauge_ignores_push_state(self, tmp_db, light_on):
        # The live phone: approved, no push endpoint (LightOS offered none).
        _pair(endpoint=None)
        assert _gauge("bgw_light_devices") == 0
        assert _gauge("bgw_light_devices_approved") == 1
        assert light_push.has_reachable_device() is False  # delivery still needs push

    def test_approved_gauge_follows_approve_and_remove(self, tmp_db, light_on):
        light_push.register_device(DEVICE, "", "", PUSH_URL)
        assert (_gauge("bgw_light_devices_approved"), _gauge("bgw_light_devices")) == (0, 0)  # pending
        light_push.approve_device(DEVICE)
        assert (_gauge("bgw_light_devices_approved"), _gauge("bgw_light_devices")) == (1, 1)
        light_push.clear_push(DEVICE)
        assert (_gauge("bgw_light_devices_approved"), _gauge("bgw_light_devices")) == (1, 0)
        light_push.delete_device(DEVICE)
        assert (_gauge("bgw_light_devices_approved"), _gauge("bgw_light_devices")) == (0, 0)

    def test_gone_wake_keeps_the_phone_approved(self, tmp_db, light_on):
        _pair()
        light_push._set_push_result(DEVICE, PUSH_URL, "gone")
        assert (_gauge("bgw_light_devices_approved"), _gauge("bgw_light_devices")) == (1, 0)

    def test_approval_seeds_last_seen_from_the_table(self, tmp_db, light_on):
        # A pending phone's calls stamp the row but not the gauge; approving it
        # must not leave LightPhoneSilent reading "never seen".
        light_push.register_device(DEVICE, "", "", None)
        _set_seen(DEVICE, "2026-12-09T08:00:00")
        light_push.LIGHT_LAST_SEEN.set(0)
        light_push.approve_device(DEVICE)
        assert _gauge("bgw_light_last_seen_timestamp_seconds") == datetime(2026, 12, 9, 8).timestamp()

    def test_last_seen_is_the_newest_approved_phone(self, tmp_db, light_on):
        _pair(DEVICE, None)
        _pair(OTHER_DEVICE, None)
        _set_seen(DEVICE, "2026-12-09T08:00:00")
        _set_seen(OTHER_DEVICE, "2026-12-09T09:30:00")
        light_push.init()
        assert _gauge("bgw_light_last_seen_timestamp_seconds") == datetime(2026, 12, 9, 9, 30).timestamp()
        # Removing the newest falls back to the other phone; removing both zeroes it.
        light_push.delete_device(OTHER_DEVICE)
        assert _gauge("bgw_light_last_seen_timestamp_seconds") == datetime(2026, 12, 9, 8).timestamp()
        light_push.delete_device(DEVICE)
        assert _gauge("bgw_light_last_seen_timestamp_seconds") == 0
        assert _gauge("bgw_light_devices_approved") == 0

    def test_pending_phone_is_not_counted_or_seen(self, tmp_db, light_on):
        _pair(DEVICE, None)
        _set_seen(DEVICE, "2026-12-09T08:00:00")
        light_push.register_device(OTHER_DEVICE, "", "", None)  # pending, seen now
        assert _gauge("bgw_light_devices_approved") == 1
        assert _gauge("bgw_light_last_seen_timestamp_seconds") == datetime(2026, 12, 9, 8).timestamp()

    def test_touch_moves_last_seen_for_approved_only(self, tmp_db, light_on):
        light_push.register_device(DEVICE, "", "", None)
        light_push.LIGHT_LAST_SEEN.set(0)
        light_push.touch(DEVICE)
        assert _gauge("bgw_light_last_seen_timestamp_seconds") == 0
        light_push.approve_device(DEVICE)
        light_push.LIGHT_LAST_SEEN.set(0)
        light_push.touch(DEVICE)
        assert _gauge("bgw_light_last_seen_timestamp_seconds") > 0

    def test_refresh_failure_never_breaks_the_write_or_the_call(self, tmp_db, light_on, caplog):
        # An unreadable last_seen_at makes every refresh fail (MAX picks it).
        _pair(DEVICE, None)
        _pair(OTHER_DEVICE, None)
        _set_seen(DEVICE, "not-a-time")
        assert light_push.touch(OTHER_DEVICE) == "approved"
        assert light_push.clear_push(OTHER_DEVICE) is True
        assert "Device gauge refresh failed: ValueError" in caplog.text
        assert "not-a-time" not in caplog.text  # class only, never the row

    def test_gauges_set_all_or_nothing(self, tmp_db, light_on):
        # A bad row must not pair approved=1 with a stale last-seen ("silent
        # for 56 years"): nothing moves until a refresh succeeds. Approving
        # would move all three (push 0->1, approved 0->1, last-seen 0->t).
        light_push.register_device(DEVICE, "", "", PUSH_URL)  # pending
        names = ("bgw_light_devices", "bgw_light_devices_approved", "bgw_light_last_seen_timestamp_seconds")
        assert [_gauge(n) for n in names] == [0, 0, 0]
        _set_seen(DEVICE, "not-a-time")
        light_push.approve_device(DEVICE)
        assert [_gauge(n) for n in names] == [0, 0, 0]

    def test_failed_startup_seed_heals_on_the_next_call(self, tmp_db, light_on):
        # A failed init() must not hold the alert's gate at 0 until the next
        # approval or removal (possibly weeks): the phone's next call fixes it.
        _pair(endpoint=None)
        _set_seen(DEVICE, "not-a-time")
        light_push.LIGHT_DEVICES_APPROVED.set(0)
        light_push.LIGHT_LAST_SEEN.set(0)
        light_push.init()
        assert _gauge("bgw_light_devices_approved") == 0
        assert light_push.touch(DEVICE) == "approved"  # rewrites last_seen_at
        assert _gauge("bgw_light_devices_approved") == 1
        assert abs(_gauge("bgw_light_last_seen_timestamp_seconds") - datetime.now().timestamp()) < 60

    def test_last_seen_comes_from_the_table(self, tmp_db, light_on):
        # A call never sets "now" on its own: a phone removed while its call
        # was in flight can't leave a fresh last-seen behind.
        _pair(DEVICE, None)
        _pair(OTHER_DEVICE, None)
        _set_seen(OTHER_DEVICE, "2026-12-09T08:00:00")
        light_push.delete_device(DEVICE)
        assert light_push.touch(DEVICE) is None
        assert _gauge("bgw_light_last_seen_timestamp_seconds") == datetime(2026, 12, 9, 8).timestamp()


# ===========================================================================
# Bridge startup: configured vs effective (LightBridgeOff's inputs)
# ===========================================================================


def _bridge_gauges() -> tuple[float | None, float | None]:
    return (
        REGISTRY.get_sample_value("bgw_light_enabled", {"state": "configured"}),
        REGISTRY.get_sample_value("bgw_light_enabled", {"state": "effective"}),
    )


def _env_said(monkeypatch, requested: bool, reason: str = "") -> None:
    """What .env / the config validator said. Patched on the class: the values
    live in pydantic private attributes, which monkeypatch (pytest >= 9.2)
    can't restore on the instance — its undo deletes them."""
    monkeypatch.setattr(Settings, "light_requested", property(lambda self: requested))
    monkeypatch.setattr(Settings, "light_off_reason", property(lambda self: reason))


@pytest.fixture
def bridge_start(monkeypatch, tmp_db, light_on):
    """light_on as .env would have it (requested + enabled), an approved
    phone in the table, the device gauges and both bridge gauges at a value
    start_bridge must overwrite, and the edge address held unless a test says not."""
    _env_said(monkeypatch, True)
    monkeypatch.setattr(light_auth, "_address_is_local", lambda address: True)
    _pair(endpoint=None)
    light_push.LIGHT_DEVICES_APPROVED.set(0)
    from orchestrator.metrics import LIGHT_BRIDGE_STATE

    for state in ("configured", "effective"):
        LIGHT_BRIDGE_STATE.labels(state=state).set(-1)
    yield
    for state in ("configured", "effective"):
        LIGHT_BRIDGE_STATE.labels(state=state).set(0)


class TestBridgeStartup:
    def test_bridge_on(self, bridge_start, caplog):
        caplog.set_level("INFO", logger="orchestrator.light_auth")
        light_auth.start_bridge()
        assert settings.light_enabled is True
        assert _bridge_gauges() == (1, 1)
        assert _gauge("bgw_light_devices_approved") == 1  # light_push.init seeded it
        assert "Light Phone bridge on" in caplog.text
        assert "bridge OFF" not in caplog.text

    def test_failed_device_seed_keeps_the_bridge_on(self, bridge_start, caplog):
        # light_push.init catches its own DB errors: the bridge serves, the
        # seed is retried on the phone's next call (not LightBridgeOff).
        with patch.object(light_push, "get_db", side_effect=RuntimeError("db gone")):
            light_auth.start_bridge()
        assert settings.light_enabled is True
        assert _bridge_gauges() == (1, 1)
        assert "Device gauge refresh failed: RuntimeError" in caplog.text
        assert "bridge OFF" not in caplog.text

    def test_edge_check_fails(self, bridge_start, monkeypatch, caplog):
        monkeypatch.setattr(light_auth, "_address_is_local", lambda address: False)
        light_auth.start_bridge()
        assert settings.light_enabled is False
        assert _bridge_gauges() == (1, 0)  # LightBridgeOff
        assert _gauge("bgw_light_devices_approved") == 0  # init never ran: LightPhoneSilent is blind
        assert "is not an address of this container; Light Phone bridge OFF" in caplog.text
        assert caplog.text.count("bridge OFF") == 1  # the validator's repeat is for its own cause only
        assert light_auth.check("/light/v1/status", _headers()) == (404, "not_found", None)

    def test_init_raises(self, bridge_start, monkeypatch, caplog):
        def boom():
            raise RuntimeError("db gone")

        monkeypatch.setattr(light_push, "init", boom)
        light_auth.start_bridge()  # never raises into startup
        assert settings.light_enabled is False  # fails closed
        assert _bridge_gauges() == (1, 0)
        assert "Startup init failed, bridge OFF: RuntimeError" in caplog.text
        assert caplog.text.count("bridge OFF") == 1

    def test_config_validator_turned_it_off(self, bridge_start, monkeypatch, caplog):
        # .env said true, validate_light_config said no: startup_check returns
        # early and nothing is initialised, but the gauge still tells the two apart.
        monkeypatch.setattr(settings, "light_enabled", False)
        _env_said(monkeypatch, True, "LIGHT_TOKEN is missing or shorter than 32 characters")
        light_auth.start_bridge()
        assert _bridge_gauges() == (1, 0)
        assert _gauge("bgw_light_devices_approved") == 0
        # Said again through JSON logging (the validator's own line predates it).
        assert (
            "[LIGHT] LIGHT_ENABLED=true but LIGHT_TOKEN is missing or shorter than 32 characters;"
            " Light Phone bridge OFF." in caplog.text
        )

    def test_off_in_env(self, bridge_start, monkeypatch, caplog):
        _env_said(monkeypatch, False)
        monkeypatch.setattr(settings, "light_enabled", False)
        light_auth.start_bridge()
        assert _bridge_gauges() == (0, 0)  # off on purpose: no alert
        assert "bridge OFF" not in caplog.text

    def test_startup_calls_start_bridge_unconditionally(self):
        """orchestrator._startup_logic calls light_auth.start_bridge() at its own
        top level, not under an `if`: it is the only setter of both series (and
        runs the edge check), so a gated or dropped call would leave
        LightBridgeOff reading 0/0 forever. (Structural: running _startup_logic
        needs the whole app.)"""
        import ast
        from pathlib import Path

        tree = ast.parse(Path(light_auth.__file__).with_name("orchestrator.py").read_text(encoding="utf-8"))
        (startup,) = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_startup_logic"]
        calls = [
            s
            for s in startup.body
            if isinstance(s, ast.Expr)
            and isinstance(s.value, ast.Call)
            and ast.unparse(s.value) == "light_auth.start_bridge()"
        ]
        assert len(calls) == 1

    def test_alert_reads_the_states_start_bridge_sets(self):
        """LightBridgeOff (monitoring/prometheus/alert-rules.yml) must name the
        series start_bridge sets, or it silently never fires."""
        import re

        import yaml

        from orchestrator.tests._helpers import REPO_ROOT

        rules = REPO_ROOT / "monitoring" / "prometheus" / "alert-rules.yml"
        if not rules.is_file():
            pytest.skip("monitoring/ not mounted")
        expr = next(
            rule["expr"]
            for group in yaml.safe_load(rules.read_text())["groups"]
            for rule in group.get("rules") or []
            if rule.get("alert") == "LightBridgeOff"
        )
        assert re.findall(r'bgw_light_enabled\{state="(\w+)"\} == 1', expr) == ["configured", "effective"]
        assert "unless ignoring(state)" in expr


# ===========================================================================
# Wake-ups
# ===========================================================================


class TestWake:
    async def test_wake_is_empty_post_without_content_type(self, tmp_db, light_on):
        _pair()
        with respx.mock:
            route = respx.post(PUSH_URL).mock(return_value=httpx.Response(201))
            assert await light_push.wake_all("test") == 1
        req = route.calls.last.request
        assert req.content == b""
        assert "content-type" not in req.headers
        assert req.headers["ttl"] == str(settings.light_push_ttl_seconds)
        assert light_push.get_device(DEVICE)["last_push_result"] == "ok"

    async def test_pending_device_never_woken(self, tmp_db, light_on):
        light_push.register_device(DEVICE, "", "", PUSH_URL)
        with respx.mock:  # no route: any request would raise
            assert await light_push.wake_all("test") == 0

    async def test_gone_endpoint_is_dropped(self, tmp_db, light_on):
        _pair()
        with respx.mock:
            respx.post(PUSH_URL).mock(return_value=httpx.Response(410))
            await light_push.wake_all("test")
        assert light_push.get_device(DEVICE)["push_state"] == "gone"
        with respx.mock:
            assert await light_push.wake_all("test") == 0

    async def test_old_endpoint_410_cannot_drop_new_endpoint(self, tmp_db, light_on):
        """The phone re-registers while a wake to its old endpoint is in flight."""
        _pair()
        with respx.mock:

            async def slow_gone(request):
                light_push.register_device(DEVICE, "Light", "0.1.0", PUSH_URL_2)
                return httpx.Response(410)

            respx.post(PUSH_URL).mock(side_effect=slow_gone)
            await light_push.wake_all("test")
        device = light_push.get_device(DEVICE)
        assert device["push_state"] == "ok" and device["push_endpoint"] == PUSH_URL_2

    async def test_trailing_wake_goes_to_the_current_endpoint(self, tmp_db, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_push_min_interval_seconds", 0.2)
        _pair()
        with respx.mock:
            old = respx.post(PUSH_URL).mock(return_value=httpx.Response(201))
            new = respx.post(PUSH_URL_2).mock(return_value=httpx.Response(201))
            await light_push.wake_all("first")
            trailing = asyncio.create_task(light_push.wake_all("second"))
            await asyncio.sleep(0.05)
            light_push.register_device(DEVICE, "Light", "0.1.0", PUSH_URL_2)
            await trailing
        assert old.call_count == 1 and new.call_count == 1

    async def test_trailing_wake_dropped_for_a_removed_device(self, tmp_db, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_push_min_interval_seconds", 0.2)
        _pair()
        with respx.mock:
            route = respx.post(PUSH_URL).mock(return_value=httpx.Response(201))
            await light_push.wake_all("first")
            trailing = asyncio.create_task(light_push.wake_all("second"))
            await asyncio.sleep(0.05)
            light_push.delete_device(DEVICE)
            await trailing
        assert route.call_count == 1

    async def test_redirect_not_followed(self, tmp_db, light_on):
        _pair()
        with respx.mock:
            route = respx.post(PUSH_URL).mock(
                return_value=httpx.Response(302, headers={"Location": "http://10.0.0.1/"})
            )
            await light_push.wake_all("test")
        assert route.call_count == 1
        assert light_push.get_device(DEVICE)["last_push_result"] == "redirect"

    async def test_burst_is_one_wake_plus_one_trailing(self, tmp_db, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_push_min_interval_seconds", 0.2)
        _pair()
        with respx.mock:
            route = respx.post(PUSH_URL).mock(return_value=httpx.Response(201))
            await asyncio.gather(*(light_push.wake_all("burst") for _ in range(5)))
        assert route.call_count == 2

    async def test_wake_one_device(self, tmp_db, light_on):
        _pair()
        _pair(OTHER_DEVICE, PUSH_URL_2)
        with respx.mock:
            mine = respx.post(PUSH_URL).mock(return_value=httpx.Response(201))
            other = respx.post(PUSH_URL_2).mock(return_value=httpx.Response(201))
            assert await light_push.wake_all("reply", DEVICE) == 1
        assert mine.call_count == 1 and other.call_count == 0

    async def test_disabled_sends_nothing(self, tmp_db, light_on, monkeypatch):
        _pair()
        monkeypatch.setattr(settings, "light_enabled", False)
        with respx.mock:
            assert await light_push.wake_all("test") == 0

    async def test_jess_only_skips_single_purpose_tools(self, tmp_db, light_on):
        """A messages wake reaches the Jess app (an old pairing, tool ''), never a
        single-purpose tool, whether it's told apart by name or by its stored tool."""
        third = "2f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
        push_3 = f"https://{PUSH_HOST}/up/ghi789"
        _pair()  # "Light", tool '': the Jess app before the tool field
        light_push.open_pairing(600)
        assert light_push.register_device(OTHER_DEVICE, "TLP301 - Shopping", "1.1", PUSH_URL_2)["device"]["approved"]
        light_push.open_pairing(600)
        assert light_push.register_device(third, "TLP301", "1.0", push_3, tool="workout")["device"]["approved"]
        with respx.mock:
            jess = respx.post(PUSH_URL).mock(return_value=httpx.Response(201))
            shopping = respx.post(PUSH_URL_2).mock(return_value=httpx.Response(201))
            workout = respx.post(push_3).mock(return_value=httpx.Response(201))
            assert await light_push.wake_all("messages", jess_only=True) == 1
        assert (jess.call_count, shopping.call_count, workout.call_count) == (1, 0, 0)

    async def test_push_counted_by_reason(self, tmp_db, light_on):
        from orchestrator.tests._helpers import metric_value

        def count(reason, result):
            return metric_value(light_push.LIGHT_PUSH_TOTAL, reason=reason, result=result)

        before = (count("messages", "no_devices"), count("messages", "ok"), count("other", "ok"))
        assert await light_push.wake_all("messages", jess_only=True) == 0  # nothing paired yet
        _pair()
        with respx.mock:
            respx.post(PUSH_URL).mock(return_value=httpx.Response(201))
            await light_push.wake_all("messages", jess_only=True)
            light_push.reset_for_tests()  # past the debounce
            await light_push.wake_all("anything else")
        after = (count("messages", "no_devices"), count("messages", "ok"), count("other", "ok"))
        assert [a - b for a, b in zip(after, before, strict=True)] == [1, 1, 1]

    def test_every_reason_and_result_pre_created(self):
        """increase() sees a reason's first wake after a restart only if its series exist at 0."""
        from orchestrator.metrics import LIGHT_PUSH_RESULTS

        (family,) = light_push.LIGHT_PUSH_TOTAL.collect()
        have = {(x.labels["reason"], x.labels["result"]) for x in family.samples if x.name.endswith("_total")}
        assert {(r, res) for r in light_push.WAKE_REASONS for res in LIGHT_PUSH_RESULTS} <= have
        callers = {"inbox", "chat_reply", "messages"}  # inbox.notify, light_chat / light_voice, jobs_messages
        assert callers <= light_push.WAKE_REASONS

    @pytest.mark.parametrize(
        ("device", "jess"),
        [
            ({"name": "TLP301", "tool": ""}, True),
            ({"name": "TLP301", "tool": None}, True),
            ({"name": "TLP301 - Shopping", "tool": ""}, False),
            ({"name": "TLP301 - Comms", "tool": "jess"}, True),  # the stored tool wins over the name
            ({"name": "TLP301", "tool": "comms"}, False),
            ({"name": "TLP301", "tool": "budget"}, False),
        ],
    )
    def test_is_jess_app(self, device, jess):
        assert light_push.is_jess_app(device) is jess

    async def test_inbox_notify_wakes_light(self, tmp_db, light_on, monkeypatch):
        calls = []
        monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: calls.append(reason))
        inbox.notify(inbox.add_reminder_item("r1", "stretch"))
        assert calls == ["inbox"]


class TestReminderDelivery:
    """deliver_reminder_job counts a reachable Light Phone as phone delivery."""

    async def _deliver(self, rid, monkeypatch):
        from orchestrator import webpush_manager
        from orchestrator.tool_handlers import deliver_reminder_job

        async def _fail(*a, **kw):
            return {"success": False, "error": "ha down"}

        monkeypatch.setattr("orchestrator.tool_handlers._send_notification", _fail)
        monkeypatch.setattr(webpush_manager, "has_subscribers", lambda: False)
        monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
        state_store.save_reminder(rid, "stretch", "2026-10-19T09:00:00", target="phone")
        await deliver_reminder_job(rid)
        await drain_tasks()

    async def test_reachable_phone_completes(
        self, tmp_db, light_on, delivery_quiet, delivery_clean_scheduler, monkeypatch
    ):
        _pair()
        await self._deliver("r-light", monkeypatch)
        assert state_store.get_reminder("r-light")["status"] == "completed"

    async def test_failing_phone_retries(self, tmp_db, light_on, delivery_quiet, delivery_clean_scheduler, monkeypatch):
        _pair()
        light_push._set_push_result(DEVICE, PUSH_URL, "timeout")
        await self._deliver("r-light-bad", monkeypatch)
        assert state_store.get_reminder("r-light-bad")["status"] == "pending"
        assert delivery_clean_scheduler.get_job("reminder_r-light-bad_retry") is not None


# ===========================================================================
# Chat relay
# ===========================================================================


def _chat_reply(text: str, mode: str = "unified", wake: str | None = None) -> httpx.Response:
    routing = {"mode": mode}
    if wake:
        routing["helios_wake"] = wake
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": text}}], "_routing": routing},
    )


async def _drain():
    for _ in range(300):
        if not light_chat._bg_tasks:
            return
        await asyncio.sleep(0.01)


class TestChat:
    async def test_quick_reply_is_200(self, light_on):
        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("hi there"))
            status, body = await light_chat.submit(DEVICE, "msg-00000001", "hello")
        assert status == 200
        assert body["status"] == "done" and body["reply"] == "hi there"
        sent = json.loads(route.calls.last.request.content)
        assert sent["messages"][-1] == {"role": "user", "content": "hello"}
        assert sent["conversation_id"].startswith(f"light:{DEVICE[:8]}:")
        assert route.calls.last.request.headers["authorization"] == f"Bearer {API}"
        assert light_chat.history(DEVICE)[-1] == {"role": "assistant", "content": "hi there"}
        # Carried in the 200: not repeated by /sync.
        assert light_chat.unacked_replies(DEVICE) == []

    async def test_duplicate_client_msg_runs_once(self, light_on):
        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("once"))
            await light_chat.submit(DEVICE, "msg-00000002", "hello")
            status, body = await light_chat.submit(DEVICE, "msg-00000002", "hello")
        assert route.call_count == 1
        assert status == 200 and body["reply"] == "once"

    async def test_jobs_are_per_device(self, light_on):
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("x"))
            _, body = await light_chat.submit(DEVICE, "msg-00000003", "hello")
        assert light_chat.get_job(OTHER_DEVICE, body["job_id"]) is None

    async def test_asleep_then_woken_reply_stays_until_acked(self, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_chat_sync_seconds", 0.05)
        # The first probe fails, the wait outlasts the sync window → 202.
        monkeypatch.setattr(light_chat, "BRAIN_POLL_SECONDS", 0.15)
        health = iter([False, True])

        async def fake_health():
            return next(health)

        monkeypatch.setattr("orchestrator.model_manager.check_model_health", fake_health)
        wakes = []
        monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: wakes.append((reason, device_id)))
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(
                side_effect=[_chat_reply("asleep, waking", "brain_asleep", "dispatched"), _chat_reply("good morning")]
            )
            status, body = await light_chat.submit(DEVICE, "msg-00000004", "hello")
            assert status == 202 and body["status"] == "waking"
            await _drain()
        assert wakes == [("chat_reply", DEVICE)]
        replies = light_chat.unacked_replies(DEVICE)
        assert [r["reply"] for r in replies] == ["good morning"]
        # Not acked yet: still there on the next sync.
        assert len(light_chat.unacked_replies(DEVICE)) == 1
        assert light_chat.ack(DEVICE, [replies[0]["job_id"]]) == 1
        assert light_chat.unacked_replies(DEVICE) == []
        # The asleep reply never enters the history.
        assert [m["content"] for m in light_chat.history(DEVICE)] == ["hello", "good morning"]

    async def test_retry_while_waiting_still_wakes(self, light_on, monkeypatch):
        """The first request's client gave up and retried: the retry gets 202
        and the reply must still wake the phone."""
        monkeypatch.setattr(settings, "light_chat_sync_seconds", 5)
        release = asyncio.Event()
        wakes = []
        monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: wakes.append(reason))

        async def held(request):
            await release.wait()
            return _chat_reply("finally")

        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(side_effect=held)
            first = asyncio.create_task(light_chat.submit(DEVICE, "msg-retry-0001", "hello"))
            await asyncio.sleep(0.05)
            status, body = await light_chat.submit(DEVICE, "msg-retry-0001", "hello")
            assert status == 202
            release.set()
            first_status, _ = await first
        assert first_status == 200
        assert wakes == ["chat_reply"]
        # The first request's client may be gone: the reply waits in /sync.
        assert [r["reply"] for r in light_chat.unacked_replies(DEVICE)] == ["finally"]

    async def test_asleep_without_dispatched_wake_returns_the_asleep_reply(self, light_on):
        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(
                return_value=_chat_reply("brain offline", "brain_asleep")
            )
            status, body = await light_chat.submit(DEVICE, "msg-00000005", "hello")
        assert route.call_count == 1
        assert status == 200 and body["reply"] == "brain offline"
        assert light_chat.history(DEVICE) == []

    async def test_brain_never_wakes(self, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_chat_wake_wait_seconds", 0)
        monkeypatch.setattr(light_chat, "BRAIN_POLL_SECONDS", 0.01)

        async def never():
            return False

        monkeypatch.setattr("orchestrator.model_manager.check_model_health", never)
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(
                return_value=_chat_reply("zzz", "brain_asleep", "dispatched")
            )
            status, body = await light_chat.submit(DEVICE, "msg-00000006", "hello")
        assert status == 200
        assert body["status"] == "error" and "couldn't wake" in body["reply"]

    async def test_relay_error_is_friendly(self, light_on):
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=httpx.Response(500))
            status, body = await light_chat.submit(DEVICE, "msg-00000007", "hello")
        assert status == 200 and body["status"] == "error"
        assert light_chat.history(DEVICE) == []

    @pytest.mark.parametrize(
        "client_msg_id,text,code",
        [
            ("short", "hi", "bad_client_msg_id"),
            ("msg-00000008", "   ", "empty_message"),
            ("msg-00000008", None, "empty_message"),
        ],
    )
    async def test_bad_input(self, light_on, client_msg_id, text, code):
        status, body = await light_chat.submit(DEVICE, client_msg_id, text)
        assert status == 400 and body["error"] == code

    async def test_too_long(self, light_on):
        status, _ = await light_chat.submit(DEVICE, "msg-00000009", "x" * (settings.light_chat_max_chars + 1))
        assert status == 413

    async def test_busy_when_two_turns_running(self, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_chat_sync_seconds", 0.01)
        release = asyncio.Event()

        async def held(request):
            await release.wait()
            return _chat_reply("ok")

        monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(side_effect=held)
            assert (await light_chat.submit(DEVICE, "msg-busy-0001", "a"))[0] == 202
            assert (await light_chat.submit(DEVICE, "msg-busy-0002", "b"))[0] == 202
            status, body = await light_chat.submit(DEVICE, "msg-busy-0003", "c")
            release.set()
            await _drain()
        assert status == 429 and body["error"] == "busy"

    async def test_rate_limited(self, light_on):
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("ok"))
            for i in range(light_chat.RATE_LIMIT_TURNS):
                await light_chat.submit(DEVICE, f"msg-rate-{i:04d}", "hi")
            status, _ = await light_chat.submit(DEVICE, "msg-rate-over", "hi")
        assert status == 429

    async def test_history_is_capped(self, light_on, monkeypatch):
        monkeypatch.setattr(settings, "light_chat_history_turns", 4)
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("ok"))
            for i in range(4):
                await light_chat.submit(DEVICE, f"msg-hist-{i:04d}", f"m{i}")
        assert len(light_chat.history(DEVICE)) == 4


# ===========================================================================
# HA shortcuts
# ===========================================================================


class _Result:
    def __init__(self, success=True):
        self.success = success
        self.reason = "unknown" if success else "http_500"


class FakeHA:
    url = "http://ha.test:8123"
    token = "t"  # nosec B105

    def __init__(self, known=("light.kitchen", "light.bedroom", "climate.main", "lock.front_door")):
        self.known = set(known)
        self.calls = []
        self.last_refresh_ok = True
        self.fail = set()
        self.states = {}  # entity_id -> (state, attributes); default ("off", {})
        self.dead = {}  # entity_id -> live "unavailable" / "missing" (dead_target)
        self.checked = []

    def get_entity(self, entity_id):
        if entity_id not in self.known:
            return None
        state, attrs = self.states.get(entity_id, ("off", {}))
        return SimpleNamespace(state=state, attributes=attrs)

    async def refresh_entities(self, force=False, max_age_seconds=None):
        return len(self.known)

    async def dead_target(self, entity_id, path):
        self.checked.append((entity_id, path))
        return self.dead.get(entity_id)

    async def call_service(self, entity_id, service, data=None):
        self.calls.append((entity_id, service, data))
        return _Result(entity_id not in self.fail)


SHORTCUTS = """
shortcuts:
  - id: lights_off
    label: All lights off
    service: turn_off
    entity_id: [light.kitchen, light.bedroom]
  - id: heat_68
    label: Heat 68
    service: set_temperature
    entity_id: climate.main
    data: {temperature: 68, entity_id: light.kitchen}
  - id: unlock
    label: Unlock front door
    service: unlock
    entity_id: lock.front_door
  - id: ghost
    label: Ghost
    service: turn_on
    entity_id: light.does_not_exist
  - id: BAD ID
    label: x
    service: turn_on
    entity_id: light.kitchen
  - id: lights_off
    label: duplicate
    service: turn_on
    entity_id: light.kitchen
  - id: no_entities
    label: nothing
    service: turn_on
    entity_id: []
"""


@pytest.fixture
def shortcuts(tmp_path, light_on, monkeypatch):
    path = tmp_path / "light_shortcuts.yaml"
    path.write_text(SHORTCUTS)
    monkeypatch.setattr(settings, "light_shortcuts_path", str(path))
    ha = FakeHA()
    monkeypatch.setattr("orchestrator.shared.ha_client", ha)

    async def fresh(*a, **kw):
        return None

    monkeypatch.setattr("orchestrator.ha_registry.ensure_fresh", fresh)
    return ha


class TestShortcuts:
    def test_bad_entries_skipped(self, shortcuts):
        assert [s["id"] for s in light_shortcuts.public_list()] == ["lights_off", "heat_68", "unlock", "ghost"]

    def test_missing_file_is_empty(self, light_on, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "light_shortcuts_path", str(tmp_path / "nope.yaml"))
        assert light_shortcuts.public_list() == []

    def test_non_utf8_file_is_empty_not_a_crash(self, light_on, monkeypatch, tmp_path):
        path = tmp_path / "latin1.yaml"
        path.write_bytes(
            "shortcuts:\n  - {id: heat, label: '68\xb0', service: turn_on, entity_id: light.x}\n".encode("latin-1")
        )
        monkeypatch.setattr(settings, "light_shortcuts_path", str(path))
        assert light_shortcuts.public_list() == []
        assert light_shortcuts.public_list() == []  # cached, no second read

    async def test_runs_every_entity(self, shortcuts):
        status, body = await light_shortcuts.run("lights_off")
        assert status == 200 and body == {"ok": True, "message": "Done: All lights off"}
        assert shortcuts.calls == [("light.kitchen", "turn_off", {}), ("light.bedroom", "turn_off", {})]

    async def test_targeting_keys_stripped(self, shortcuts):
        status, _ = await light_shortcuts.run("heat_68")
        assert status == 200
        assert shortcuts.calls == [("climate.main", "set_temperature", {"temperature": 68})]

    async def test_guard_refusal_calls_nothing(self, shortcuts):
        from orchestrator.metrics import HA_CALL_REFUSED

        before = HA_CALL_REFUSED.labels(path="light")._value.get()
        status, body = await light_shortcuts.run("unlock")
        assert status == 403 and body["error"] == "refused"
        assert shortcuts.calls == []
        assert HA_CALL_REFUSED.labels(path="light")._value.get() == before + 1

    async def test_unknown_entity_calls_nothing(self, shortcuts):
        status, body = await light_shortcuts.run("ghost")
        assert status == 404 and body["error"] == "unknown_entity"
        assert shortcuts.calls == []

    async def test_ha_unreachable_is_502(self, shortcuts):
        shortcuts.last_refresh_ok = False
        status, body = await light_shortcuts.run("ghost")
        assert status == 502 and body["error"] == "ha_error"

    async def test_partial_failure_is_502(self, shortcuts):
        shortcuts.fail = {"light.bedroom"}
        status, body = await light_shortcuts.run("lights_off")
        assert status == 502 and "1 of 2" in body["message"]

    async def test_ha_not_configured(self, shortcuts, monkeypatch):
        monkeypatch.setattr("orchestrator.shared.ha_client", None)
        status, body = await light_shortcuts.run("lights_off")
        assert status == 503 and body["error"] == "ha_not_configured"

    @pytest.mark.parametrize("sid", ["nope", "../etc", "LIGHTS_OFF", ""])
    async def test_unknown_shortcut(self, shortcuts, sid):
        status, body = await light_shortcuts.run(sid)
        assert status == 404 and body["error"] == "unknown_shortcut"

    async def test_reloads_on_change(self, shortcuts):
        assert len(light_shortcuts.public_list()) == 4
        with open(settings.light_shortcuts_path, "w") as f:
            f.write("shortcuts:\n  - {id: one, label: One, service: turn_on, entity_id: light.kitchen}\n")
        assert [s["id"] for s in light_shortcuts.public_list()] == ["one"]


# ---------------------------------------------------------------------------
# HA rooms (on / off and brightness)
# ---------------------------------------------------------------------------

ROOMS = """
shortcuts:
  - {id: lights_off, label: All lights off, service: turn_off, entity_id: light.kitchen}
rooms:
  - {id: kitchen, label: Kitchen, entity_id: light.kitchen}
  - {id: bedroom, label: ' Bedroom ', entity_id: light.bedroom}
  - {id: ghost, label: Ghost, entity_id: light.does_not_exist}
  - {id: heater, label: Heater, entity_id: climate.main}
  - {id: two, label: Two, entity_id: [light.kitchen, light.bedroom]}
  - {id: kitchen, label: Duplicate, entity_id: light.bedroom}
  - {id: BAD, label: Bad, entity_id: light.kitchen}
  - {id: nolabel, label: '', entity_id: light.kitchen}
"""


@pytest.fixture
def rooms(shortcuts):
    with open(settings.light_shortcuts_path, "w") as f:
        f.write(ROOMS)
    return shortcuts  # the FakeHA


class TestRooms:
    def test_bad_entries_skipped(self, rooms):
        assert [r["id"] for r in light_shortcuts.load_rooms()] == ["kitchen", "bedroom", "ghost"]
        assert light_shortcuts.load_rooms()[1]["label"] == "Bedroom"
        assert [s["id"] for s in light_shortcuts.public_list()] == ["lights_off"]

    def test_rooms_only_file(self, rooms, caplog):
        with open(settings.light_shortcuts_path, "w") as f:
            f.write("rooms:\n  - {id: kitchen, label: Kitchen, entity_id: light.kitchen}\n")
        with caplog.at_level(logging.WARNING, logger="orchestrator.light_shortcuts"):
            assert light_shortcuts.public_list() == []
            assert [r["id"] for r in light_shortcuts.load_rooms()] == ["kitchen"]
        assert "no 'shortcuts' list" not in caplog.text

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("foo: 1\n", id="unrelated"),
            pytest.param(
                "shortcut:\n  - {id: a, label: A, service: turn_on, entity_id: light.kitchen}\nrooms: []\n", id="typo"
            ),
        ],
    )
    def test_missing_shortcuts_list_still_warns(self, rooms, caplog, text):
        with open(settings.light_shortcuts_path, "w") as f:
            f.write(text)
        with caplog.at_level(logging.WARNING, logger="orchestrator.light_shortcuts"):
            assert light_shortcuts.public_list() == []
        assert "no 'shortcuts' list" in caplog.text

    def test_rooms_not_a_list(self, rooms, caplog):
        with open(settings.light_shortcuts_path, "w") as f:
            f.write("rooms: {id: kitchen}\n")
        with caplog.at_level(logging.WARNING, logger="orchestrator.light_shortcuts"):
            assert light_shortcuts.load_rooms() == []
        assert "'rooms' is not a list" in caplog.text

    def test_rooms_capped(self, rooms):
        lines = "".join(
            f"  - {{id: r{i}, label: R{i}, entity_id: light.kitchen}}\n" for i in range(light_shortcuts.MAX_ROOMS + 3)
        )
        with open(settings.light_shortcuts_path, "w") as f:
            f.write("rooms:\n" + lines)
        assert len(light_shortcuts.load_rooms()) == light_shortcuts.MAX_ROOMS

    def test_no_rooms_key(self, shortcuts):
        assert light_shortcuts.load_rooms() == []

    async def test_states(self, rooms):
        rooms.states = {
            "light.kitchen": ("on", {"brightness": 153, "supported_color_modes": ["color_temp", "xy"]}),
            "light.bedroom": ("off", {"supported_color_modes": ["onoff"]}),
        }
        items = await light_shortcuts.public_rooms()
        assert items == [
            {"id": "kitchen", "label": "Kitchen", "on": True, "brightness": 60, "dimmable": True},
            {"id": "bedroom", "label": "Bedroom", "on": False, "brightness": None, "dimmable": False},
            {"id": "ghost", "label": "Ghost", "on": None, "brightness": None, "dimmable": True},
        ]

    @pytest.mark.parametrize(
        ("raw", "pct"),
        [
            pytest.param(1, 1, id="dim-floor"),
            pytest.param(255, 100, id="full"),
            pytest.param(True, None, id="bool"),
            pytest.param(float("nan"), None, id="nan"),
            pytest.param(float("inf"), None, id="inf"),
            pytest.param(None, None, id="on-no-level"),
        ],
    )
    async def test_brightness_scale(self, rooms, raw, pct):
        rooms.states = {"light.kitchen": ("on", {"brightness": raw})}
        assert (await light_shortcuts.public_rooms())[0]["brightness"] == pct

    async def test_unavailable_light_has_no_state(self, rooms):
        rooms.states = {"light.kitchen": ("unavailable", {"brightness": 200})}
        assert (await light_shortcuts.public_rooms())[0]["on"] is None

    async def test_ha_unreachable_lists_without_state(self, rooms):
        rooms.states = {"light.kitchen": ("on", {"brightness": 255})}
        rooms.last_refresh_ok = False
        items = await light_shortcuts.public_rooms()
        assert [i["on"] for i in items] == [None, None, None]

    async def test_ha_not_configured_lists_without_state(self, rooms, monkeypatch):
        monkeypatch.setattr("orchestrator.shared.ha_client", None)
        assert [i["on"] for i in await light_shortcuts.public_rooms()] == [None, None, None]

    async def test_dim(self, rooms):
        from orchestrator.metrics import LIGHT_ROOM_CHANGES_TOTAL

        before = LIGHT_ROOM_CHANGES_TOTAL.labels(action="dim", result="ok")._value.get()
        status, body = await light_shortcuts.set_room("kitchen", None, 40)
        assert status == 200 and body == {"ok": True, "on": True, "brightness": 40}
        assert rooms.calls == [("light.kitchen", "turn_on", {"brightness_pct": 40})]
        assert LIGHT_ROOM_CHANGES_TOTAL.labels(action="dim", result="ok")._value.get() == before + 1

    async def test_zero_turns_off(self, rooms):
        status, body = await light_shortcuts.set_room("kitchen", None, 0)
        assert status == 200 and body == {"ok": True, "on": False, "brightness": None}
        assert rooms.calls == [("light.kitchen", "turn_off", {})]

    @pytest.mark.parametrize(("on", "service"), [(True, "turn_on"), (False, "turn_off")])
    async def test_on_off(self, rooms, on, service):
        status, body = await light_shortcuts.set_room("bedroom", on, None)
        assert status == 200 and body["on"] is on
        assert rooms.calls == [("light.bedroom", service, {})]

    @pytest.mark.parametrize("rid", ["nope", "../kitchen", "KITCHEN", "", None, 3])
    async def test_unknown_room(self, rooms, rid):
        status, body = await light_shortcuts.set_room(rid, True, None)
        assert status == 404 and body["error"] == "unknown_room"
        assert rooms.calls == []

    async def test_unknown_entity_calls_nothing(self, rooms):
        status, body = await light_shortcuts.set_room("ghost", True, None)
        assert status == 404 and body["error"] == "unknown_entity"
        assert rooms.calls == []

    async def test_guard_refusal_calls_nothing(self, rooms, monkeypatch):
        from orchestrator.metrics import HA_CALL_REFUSED, LIGHT_ROOM_CHANGES_TOTAL

        refused = HA_CALL_REFUSED.labels(path="light")._value.get()
        counted = LIGHT_ROOM_CHANGES_TOTAL.labels(action="dim", result="refused")._value.get()
        monkeypatch.setattr("orchestrator.ha_guard.ha_tool_denied", lambda e: e == "light.kitchen")
        status, body = await light_shortcuts.set_room("kitchen", None, 50)
        assert status == 403 and body["error"] == "refused"
        assert "light.kitchen" not in json.dumps(body)  # no HA entity id goes back over Funnel
        assert rooms.calls == []
        assert HA_CALL_REFUSED.labels(path="light")._value.get() == refused + 1
        assert LIGHT_ROOM_CHANGES_TOTAL.labels(action="dim", result="refused")._value.get() == counted + 1

    async def test_unknown_room_counted(self, rooms):
        from orchestrator.metrics import LIGHT_ROOM_CHANGES_TOTAL

        before = LIGHT_ROOM_CHANGES_TOTAL.labels(action="on", result="unknown_room")._value.get()
        await light_shortcuts.set_room("nope", True, None)
        assert LIGHT_ROOM_CHANGES_TOTAL.labels(action="on", result="unknown_room")._value.get() == before + 1

    async def test_ha_unreachable_is_502(self, rooms):
        rooms.last_refresh_ok = False
        status, body = await light_shortcuts.set_room("ghost", True, None)
        assert status == 502 and body["error"] == "ha_error"
        assert rooms.calls == []

    async def test_ha_failure_is_502_and_logged(self, rooms, caplog):
        rooms.fail = {"light.kitchen"}
        with caplog.at_level(logging.WARNING, logger="orchestrator.light_shortcuts"):
            status, body = await light_shortcuts.set_room("kitchen", False, None)
        assert status == 502 and body["error"] == "ha_error"
        assert "Room kitchen: off failed: http_500" in caplog.text

    @pytest.mark.parametrize(("on", "brightness"), [(None, None), (True, 50)])
    async def test_exactly_one_change(self, rooms, on, brightness):
        status, body = await light_shortcuts.set_room("kitchen", on, brightness)
        assert status == 400 and body["error"] == "bad_body"
        assert rooms.calls == []

    async def test_ha_not_configured(self, rooms, monkeypatch):
        monkeypatch.setattr("orchestrator.shared.ha_client", None)
        status, body = await light_shortcuts.set_room("kitchen", True, None)
        assert status == 503 and body["error"] == "ha_not_configured"


class TestShortcutsLiveState:
    """HA answers 200 to a call on an ``unavailable`` entity and does nothing,
    so a shortcut or room on a dead device used to come back "Done". Every
    device's live state is read before the first call (whole or nothing):
    unavailable → 409 ``offline``, gone (404) → 404 ``unknown_entity``,
    unreadable → run anyway. Counted on bgw_ha_target_check_total{path="light"}."""

    async def test_every_device_read_before_any_call(self, shortcuts):
        shortcuts.dead = {"light.bedroom": "unavailable"}  # the second one
        with capture_logs("orchestrator.light_shortcuts") as logs:
            status, body = await light_shortcuts.run("lights_off")
        assert status == 409
        assert body == {
            "ok": False,
            "error": "offline",
            "message": "A device in 'All lights off' is offline in Home Assistant right now. Nothing was changed.",
        }
        assert shortcuts.checked == [("light.kitchen", "light"), ("light.bedroom", "light")]
        assert shortcuts.calls == []  # not even the live first one
        assert "[LIGHT] Shortcut lights_off not run: 1 of 2 devices dead in HA (unavailable)" in logs.text
        assert "light.bedroom" not in logs.text

    async def test_one_device_shortcut_says_that_device(self, shortcuts):
        shortcuts.dead = {"climate.main": "unavailable"}
        status, body = await light_shortcuts.run("heat_68")
        assert status == 409 and body["message"].startswith("That device is offline")
        assert shortcuts.calls == []

    async def test_gone_device_is_unknown_entity(self, shortcuts):
        shortcuts.dead = {"light.kitchen": "missing", "light.bedroom": "unavailable"}
        status, body = await light_shortcuts.run("lights_off")
        assert status == 404 and body["error"] == "unknown_entity"
        assert shortcuts.calls == []

    async def test_offline_counted(self, shortcuts):
        from orchestrator.metrics import LIGHT_SHORTCUT_RUNS_TOTAL

        before = LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="offline")._value.get()
        shortcuts.dead = {"light.kitchen": "unavailable"}
        await light_shortcuts.run("lights_off")
        assert LIGHT_SHORTCUT_RUNS_TOTAL.labels(result="offline")._value.get() == before + 1

    async def test_guard_refusal_reads_nothing(self, shortcuts):
        status, _ = await light_shortcuts.run("unlock")
        assert status == 403 and shortcuts.checked == []

    async def test_room_offline_light(self, rooms):
        from orchestrator.metrics import LIGHT_ROOM_CHANGES_TOTAL

        before = LIGHT_ROOM_CHANGES_TOTAL.labels(action="dim", result="offline")._value.get()
        rooms.dead = {"light.kitchen": "unavailable"}
        with capture_logs("orchestrator.light_shortcuts") as logs:
            status, body = await light_shortcuts.set_room("kitchen", None, 40)
        assert status == 409 and body["error"] == "offline"
        assert body["message"] == "'Kitchen' is offline in Home Assistant right now. Nothing was changed."
        assert rooms.calls == []
        assert LIGHT_ROOM_CHANGES_TOTAL.labels(action="dim", result="offline")._value.get() == before + 1
        assert "[LIGHT] Room kitchen: dim not sent, its light is unavailable in HA" in logs.text

    async def test_room_gone_light(self, rooms):
        rooms.dead = {"light.kitchen": "missing"}
        status, body = await light_shortcuts.set_room("kitchen", True, None)
        assert status == 404 and body["error"] == "unknown_entity"
        assert rooms.calls == []

    async def test_real_client_dead_device_sends_nothing(self, shortcuts, ha_voice_ha_client, monkeypatch):
        """End to end over FakeHAServer: GET /api/states/<id> for each, no POST."""
        from orchestrator.metrics import HA_TARGET_CHECK

        client, fake = await ha_voice_ha_client(
            [
                {"entity_id": "light.kitchen", "state": "off", "attributes": {"friendly_name": "Kitchen"}},
                {"entity_id": "light.bedroom", "state": "unavailable", "attributes": {"friendly_name": "Bedroom"}},
            ]
        )
        monkeypatch.setattr("orchestrator.shared.ha_client", client)
        before = HA_TARGET_CHECK.labels(path="light", result="unavailable")._value.get()
        fake.paths.clear()

        status, body = await light_shortcuts.run("lights_off")

        assert status == 409 and body["error"] == "offline"
        assert fake.service_calls == []
        assert sorted(fake.paths) == ["GET /api/states/light.bedroom", "GET /api/states/light.kitchen"]
        assert HA_TARGET_CHECK.labels(path="light", result="unavailable")._value.get() == before + 1

    async def test_real_client_live_devices_run(self, rooms, ha_voice_ha_client, monkeypatch):
        client, fake = await ha_voice_ha_client(
            [
                {"entity_id": "light.kitchen", "state": "on", "attributes": {"friendly_name": "Kitchen"}},
                {"entity_id": "light.bedroom", "state": "off", "attributes": {"friendly_name": "Bedroom"}},
            ]
        )
        monkeypatch.setattr("orchestrator.shared.ha_client", client)
        status, _ = await light_shortcuts.run("lights_off")
        assert status == 200
        assert [d["entity_id"] for _, d in fake.service_calls] == ["light.kitchen"]  # ROOMS' lights_off
        status, body = await light_shortcuts.set_room("bedroom", None, 30)
        assert status == 200 and body["brightness"] == 30

    async def test_real_client_unreadable_state_runs_anyway(self, rooms, ha_voice_ha_client, monkeypatch):
        client, fake = await ha_voice_ha_client(
            [{"entity_id": "light.kitchen", "state": "unavailable", "attributes": {"friendly_name": "Kitchen"}}]
        )

        async def unknowable(entity_id):
            return None

        monkeypatch.setattr(client, "live_state", unknowable)
        monkeypatch.setattr("orchestrator.shared.ha_client", client)
        status, _ = await light_shortcuts.set_room("kitchen", False, None)
        assert status == 200 and len(fake.service_calls) == 1


# ===========================================================================
# Routes end to end (middleware + routers)
# ===========================================================================


@pytest.fixture
def light_app(tmp_db, light_on, monkeypatch):
    import orchestrator.orchestrator as orch

    monkeypatch.setattr(orch, "API_TOKEN", API)
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light.router)
    app.include_router(routes_light.admin_router)
    monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
    return app


@pytest.fixture
def light_client(light_app):
    return TestClient(light_app, client=EDGE_CLIENT)


@pytest.fixture
def admin_client(light_app):
    return TestClient(light_app, headers={"Authorization": f"Bearer {API}"})


def _register(client, endpoint=PUSH_URL, device=DEVICE):
    r = client.post(
        "/light/v1/device",
        headers=_headers(device=device),
        json={"name": "Light", "app_version": "0.1.0", "push_endpoint": endpoint},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _register_approved(client, admin, endpoint=PUSH_URL):
    assert admin.post("/api/light/pairing").json()["ok"] is True
    body = _register(client, endpoint)
    assert body["approved"] is True
    return body


class TestRoutes:
    def test_unregistered_device(self, light_client):
        r = light_client.get("/light/v1/sync", headers=_headers())
        assert r.status_code == 409 and r.json()["error"] == "not_registered"

    async def test_pairing_outside_window_waits_and_notifies(self, light_client, admin_client, monkeypatch):
        posted = []

        async def fake_post(ref, text, push=True):
            posted.append(ref)

        monkeypatch.setattr(inbox, "post_message", fake_post)
        body = _register(light_client)
        assert body["approved"] is False
        assert posted == ["light_pairing"]
        r = light_client.get("/light/v1/sync", headers=_headers())
        assert r.status_code == 409 and r.json()["error"] == "not_approved"
        assert admin_client.post(f"/api/light/devices/{DEVICE}/approve").status_code == 200
        assert light_client.get("/light/v1/sync", headers=_headers()).status_code == 200

    def test_pairing_window_approves(self, light_client, admin_client):
        body = _register_approved(light_client, admin_client)
        assert body["push"] == "ok"
        assert body["features"]["chat"] is True and body["features"]["messaging"] is False

    def test_admin_routes_unreachable_from_edge(self, light_client):
        r = light_client.post("/api/light/pairing", headers={"Authorization": f"Bearer {API}"})
        assert r.status_code == 404

    def test_admin_list_and_remove(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        (row,) = admin_client.get("/api/light/devices").json()["devices"]
        assert row["id"] == DEVICE and "push_endpoint" not in row
        assert admin_client.delete(f"/api/light/devices/{DEVICE}").status_code == 200
        assert admin_client.delete(f"/api/light/devices/{DEVICE}").status_code == 404

    def test_pending_device_cannot_unpair(self, light_client, monkeypatch):
        async def fake_post(ref, text, push=True):
            return None

        monkeypatch.setattr(inbox, "post_message", fake_post)
        _register(light_client)
        r = light_client.delete("/light/v1/device", headers=_headers())
        assert r.status_code == 409 and r.json()["error"] == "not_approved"
        assert light_push.get_device(DEVICE) is not None

    def test_pairing_refused_during_rotation(self, admin_client, monkeypatch):
        monkeypatch.setattr(settings, "light_previous_token", OLD_LIGHT)
        r = admin_client.post("/api/light/pairing")
        assert r.status_code == 409 and r.json()["error"] == "previous_token_set"

    def test_pairing_card_at_most_hourly(self, light_client, monkeypatch):
        posted = []

        async def fake_post(ref, text, push=True):
            posted.append(ref)

        monkeypatch.setattr(inbox, "post_message", fake_post)
        _register(light_client)
        _register(light_client, device=OTHER_DEVICE)
        assert posted == ["light_pairing"]

    def test_second_device_after_window_posts_a_warning_card(self, light_client, admin_client, monkeypatch):
        texts = []

        async def fake_post(ref, text, push=True):
            texts.append(text)

        monkeypatch.setattr(inbox, "post_message", fake_post)
        _register_approved(light_client, admin_client)
        _register(light_client, device=OTHER_DEVICE)
        assert len(texts) == 1 and "Two Light Phones" in texts[0]

    def test_self_unpair(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        assert light_client.delete("/light/v1/device", headers=_headers()).status_code == 200
        assert light_client.get("/light/v1/sync", headers=_headers()).status_code == 409

    def test_register_bad_endpoint_still_pairs(self, light_client, admin_client):
        admin_client.post("/api/light/pairing")
        body = _register(light_client, "https://evil.example/x")
        assert body["push"] == "none" and body["push_error"] == "push_service_not_allowed"

    def test_sync_lists_cards_with_private_banner(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        inbox.add_selfcare_item("medication", "Take 20mg of something")
        body = light_client.get("/light/v1/sync", headers=_headers()).json()
        (card,) = body["cards"]
        assert card["kind"] == "selfcare" and card["actions"] == ["done", "dismiss"]
        assert "20mg" not in body["banner"]["text"]

    def test_sync_says_when_do_not_disturb_is_on(self, light_client, admin_client, monkeypatch):
        """The Jess app posts no new-message notification under Jess's DND (no night buzz).
        Only the Jess app is told: a single-purpose tool's pairing learns nothing about sleep."""
        from orchestrator import shared

        _register_approved(light_client, admin_client)
        monkeypatch.setattr(shared, "DND_ACTIVE", False)
        assert light_client.get("/light/v1/sync", headers=_headers()).json()["dnd"] is False
        monkeypatch.setattr(shared, "DND_ACTIVE", True)
        assert light_client.get("/light/v1/sync", headers=_headers()).json()["dnd"] is True
        light_push.open_pairing(600)
        shopping = light_push.register_device(OTHER_DEVICE, "TLP301", "1.2", None, tool="shopping")
        assert shopping["device"]["approved"]
        assert "dnd" not in light_client.get("/light/v1/sync", headers=_headers(device=OTHER_DEVICE)).json()

    def test_self_audit_card_stays_off_the_phone(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        inbox.add_message_item("self_audit", "3 error clusters in brain-orchestrator logs")
        body = light_client.get("/light/v1/sync", headers=_headers()).json()
        assert body["cards"] == [] and body["banner"] is None

    def test_sync_acks_replies(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        job = {
            "id": "a" * 32,
            "device": DEVICE,
            "client_msg_id": "msg-sync-0001",
            "status": "done",
            "reply": "hello",
            "created": 9e18,
            "acked": False,
            "waiting": False,
            "wake_on_done": False,
            "result": "done",
        }
        light_chat._jobs[job["id"]] = job
        first = light_client.get("/light/v1/sync", headers=_headers()).json()
        assert [r["job_id"] for r in first["chat_replies"]] == [job["id"]]
        assert first["banner"]["text"] == "Jess replied"
        again = light_client.get("/light/v1/sync", headers=_headers()).json()
        assert len(again["chat_replies"]) == 1  # not acked yet
        acked = light_client.get(f"/light/v1/sync?ack={job['id']}", headers=_headers()).json()
        assert acked["chat_replies"] == [] and acked["banner"] is None

    def test_dismiss_card_attributed_to_light(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        card = inbox.add_reminder_item("r-light", "stretch")
        assert light_client.post(f"/light/v1/inbox/{card['id']}/dismiss", headers=_headers()).status_code == 200
        item = inbox.get_item(card["id"])
        assert item["resolution"] == "dismissed" and item["resolved_via"] == "light"

    def test_done_reminder_card_acks_via_light(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        state_store.save_reminder("r-ack", "call mom", "2026-10-19T09:00:00")
        card = inbox.add_reminder_item("r-ack", "call mom")
        assert light_client.post(f"/light/v1/inbox/{card['id']}/done", headers=_headers()).status_code == 200
        assert state_store.get_reminder("r-ack")["acked_via"] == "light"

    def test_snooze_needs_an_object_body(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        card = inbox.add_reminder_item("r-sn", "stretch")
        r = light_client.post(f"/light/v1/inbox/{card['id']}/snooze", headers=_headers(), content=b"[1]")
        assert r.status_code == 400 and r.json()["error"] == "bad_body"

    def test_bad_card_id(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        assert light_client.post("/light/v1/inbox/not-an-id/done", headers=_headers()).status_code == 400

    @pytest.mark.parametrize(
        "when",
        ["whenever", "in 10 minutes take 20mg sertraline", "at 13pm", "at 5:99pm", "in 99999999999999 minutes", "mins"],
    )
    def test_reminder_when_must_be_exact(self, light_client, admin_client, when):
        _register_approved(light_client, admin_client)
        r = light_client.post("/light/v1/reminders", headers=_headers(), json={"text": "x", "when": when})
        assert r.status_code == 400 and r.json()["error"] == "bad_when"

    def test_reminder_create_is_idempotent(self, light_client, admin_client, monkeypatch):
        _register_approved(light_client, admin_client)
        calls = []

        async def fake_set(text, when, target):
            calls.append((text, when, target))
            return "OK, I'll remind you."

        monkeypatch.setattr("orchestrator.tool_handlers.tool_set_reminder", fake_set)
        body = {"text": "stretch", "when": "In 20 Minutes", "target": "phone", "client_msg_id": "rem-00000001"}
        r1 = light_client.post("/light/v1/reminders", headers=_headers(), json=body)
        r2 = light_client.post("/light/v1/reminders", headers=_headers(), json=body)
        assert r1.status_code == r2.status_code == 200
        assert calls == [("stretch", "in 20 minutes", "phone")]

    def test_reminder_bad_target(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        r = light_client.post(
            "/light/v1/reminders", headers=_headers(), json={"text": "x", "when": "at 3pm", "target": "everyone"}
        )
        assert r.status_code == 400 and r.json()["error"] == "bad_target"

    def test_cancel_unknown_reminder(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        assert light_client.delete("/light/v1/reminders/nope", headers=_headers()).status_code == 404

    def test_chat_goes_through_light_chat(self, light_client, admin_client, monkeypatch):
        _register_approved(light_client, admin_client)
        seen = {}

        async def fake_submit(device, client_msg_id, message, photo_id=None):
            seen.update(device=device, client_msg_id=client_msg_id, message=message, photo_id=photo_id)
            return 202, {"ok": True, "job_id": "j", "status": "waking", "note": "waking"}

        monkeypatch.setattr(light_chat, "submit", fake_submit)
        r = light_client.post(
            "/light/v1/chat", headers=_headers(), json={"client_msg_id": "m-12345678", "message": "hi"}
        )
        assert r.status_code == 202
        assert seen == {"device": DEVICE, "client_msg_id": "m-12345678", "message": "hi", "photo_id": None}

    def test_unknown_job_404(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        assert light_client.get("/light/v1/chat/jobs/nope", headers=_headers()).status_code == 404

    def test_brain_wake_disabled(self, light_client, admin_client, monkeypatch):
        _register_approved(light_client, admin_client)

        async def off():
            return {"ok": False, "skipped": "disabled"}

        monkeypatch.setattr("orchestrator.helios_power.wake_helios", off)
        r = light_client.post("/light/v1/brain/wake", headers=_headers())
        assert r.status_code == 409 and r.json()["error"] == "disabled"

    def test_shortcuts_listed(self, light_client, admin_client, shortcuts):
        _register_approved(light_client, admin_client)
        r = light_client.get("/light/v1/ha/shortcuts", headers=_headers())
        assert [s["id"] for s in r.json()["items"]] == ["lights_off", "heat_68", "unlock", "ghost"]

    def test_rooms_feature_listed_and_set(self, light_client, admin_client, rooms):
        body = _register_approved(light_client, admin_client)
        assert body["features"]["rooms"] is True
        rooms.states = {"light.kitchen": ("on", {"brightness": 255})}
        r = light_client.get("/light/v1/ha/rooms", headers=_headers())
        assert r.status_code == 200
        assert r.json()["items"][0] == {
            "id": "kitchen",
            "label": "Kitchen",
            "on": True,
            "brightness": 100,
            "dimmable": True,
        }
        r = light_client.post("/light/v1/ha/rooms/kitchen", headers=_headers(), json={"brightness": 25})
        assert r.status_code == 200 and r.json()["brightness"] == 25
        assert rooms.calls == [("light.kitchen", "turn_on", {"brightness_pct": 25})]

    @pytest.mark.parametrize(
        ("body", "service"),
        [pytest.param({"brightness": 0}, "turn_off", id="zero"), pytest.param({"on": False}, "turn_off", id="off")],
    )
    def test_room_off_routes(self, light_client, admin_client, rooms, body, service):
        _register_approved(light_client, admin_client)
        r = light_client.post("/light/v1/ha/rooms/kitchen", headers=_headers(), json=body)
        assert r.status_code == 200 and r.json() == {"ok": True, "on": False, "brightness": None}
        assert rooms.calls == [("light.kitchen", service, {})]

    def test_room_unknown_route(self, light_client, admin_client, rooms):
        _register_approved(light_client, admin_client)
        r = light_client.post("/light/v1/ha/rooms/nope", headers=_headers(), json={"on": True})
        assert r.status_code == 404 and r.json()["error"] == "unknown_room"

    def test_rooms_feature_off_without_rooms(self, light_client, admin_client, shortcuts):
        assert _register_approved(light_client, admin_client)["features"]["rooms"] is False

    @pytest.mark.parametrize(
        ("body", "code"),
        [
            pytest.param({}, "bad_body", id="empty"),
            pytest.param({"on": 1}, "bad_body", id="on-int"),
            pytest.param({"on": "true"}, "bad_body", id="on-str"),
            pytest.param({"brightness": True}, "bad_brightness", id="bri-bool"),
            pytest.param({"brightness": 101}, "bad_brightness", id="bri-high"),
            pytest.param({"brightness": -1}, "bad_brightness", id="bri-neg"),
            pytest.param({"brightness": 50.5}, "bad_brightness", id="bri-float"),
            pytest.param({"on": True, "brightness": 50}, "bad_body", id="both"),
            pytest.param({"entity_id": "lock.front_door"}, "bad_body", id="entity"),
            pytest.param([True], "bad_body", id="list"),
        ],
    )
    def test_room_bad_bodies(self, light_client, admin_client, rooms, body, code):
        _register_approved(light_client, admin_client)
        r = light_client.post("/light/v1/ha/rooms/kitchen", headers=_headers(), json=body)
        assert r.status_code == 400 and r.json()["error"] == code
        assert rooms.calls == []

    def test_rooms_need_approval(self, light_client, rooms):
        r = light_client.post("/light/v1/ha/rooms/kitchen", headers=_headers(), json={"on": True})
        assert r.status_code == 409 and rooms.calls == []
        assert light_client.get("/light/v1/ha/rooms", headers=_headers()).status_code == 409

    def test_rooms_refused_while_pending(self, light_client, rooms):
        assert _register(light_client)["approved"] is False  # outside a pairing window
        r = light_client.get("/light/v1/ha/rooms", headers=_headers())
        assert r.status_code == 409 and r.json()["error"] == "not_approved"
        r = light_client.post("/light/v1/ha/rooms/kitchen", headers=_headers(), json={"on": True})
        assert r.status_code == 409 and rooms.calls == []

    def test_oversized_body_refused(self, light_on):
        import orchestrator.orchestrator as orch

        app = FastAPI()
        app.add_middleware(orch.RequestSizeLimitMiddleware)

        @app.post("/light/v1/chat")
        def chat():
            return {"ok": True}

        r = TestClient(app).post("/light/v1/chat", content=b"x" * (orch.LIGHT_MAX_BODY + 1))
        assert r.status_code == 413


# ===========================================================================
# Today (the merged calendar on the phone)
# ===========================================================================


def _cal_event(title: str, hour: int, source: str, all_day: bool = False):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from orchestrator import shared
    from orchestrator.calendar_types import CalendarEvent

    tz = ZoneInfo(shared.TIMEZONE)
    now = datetime.now(tz)
    start = now.replace(hour=0 if all_day else hour, minute=0, second=0, microsecond=0)
    end = start + (timedelta(days=1) if all_day else timedelta(minutes=30))
    return CalendarEvent(
        id=f"src-{title}", title=title, start=start, end=end, all_day=all_day, source=source, location=""
    )


@pytest.fixture
def calendar_stub(monkeypatch):
    """calendar_sources.get_events answering a set response; counts calls."""
    from orchestrator import calendar_sources
    from orchestrator.calendar_types import CalendarResponse

    state = {"calls": 0, "resp": CalendarResponse(success=True, events=[])}

    async def fake_get_events(start, end, timeout=8.0):
        state["calls"] += 1
        state["window"] = (start, end)
        return state["resp"]

    monkeypatch.setattr(calendar_sources, "get_events", fake_get_events)
    monkeypatch.setattr(calendar_sources, "health", lambda: {"phone_sync": {"expected": True, "age_minutes": 42}})
    return state


class TestToday:
    def test_merged_events_with_work_flag(self, light_client, admin_client, calendar_stub):
        from orchestrator import calendar_sources
        from orchestrator.calendar_types import CalendarResponse

        work = _cal_event("Standup", 9, "exchange")
        home = _cal_event("Dentist", 15, "caldav")
        calendar_stub["resp"] = CalendarResponse(success=True, events=[work, home])
        _register_approved(light_client, admin_client)
        r = light_client.get("/light/v1/today", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert [e["title"] for e in body["events"]] == ["Standup", "Dentist"]
        assert [e["work"] for e in body["events"]] == [True, False]
        assert body["events"][0]["id"] == calendar_sources.alert_key(work)
        assert body["unavailable"] == [] and body["work_synced_minutes"] == 42
        assert "description" not in body["events"][0]
        start, end = calendar_stub["window"]
        assert (end - start).days == 1 and start.hour == 0

    def test_complete_answer_cached_partial_not(self, light_client, admin_client, calendar_stub):
        from orchestrator.calendar_types import CalendarResponse

        _register_approved(light_client, admin_client)
        light_client.get("/light/v1/today", headers=_headers())
        light_client.get("/light/v1/today", headers=_headers())
        assert calendar_stub["calls"] == 1
        light_client.get("/light/v1/today?days=2", headers=_headers())
        assert calendar_stub["calls"] == 2  # its own cache entry
        routes_light.reset_for_tests()
        calendar_stub["resp"] = CalendarResponse(success=True, events=[], failed_sources=["exchange"])
        r1 = light_client.get("/light/v1/today", headers=_headers())
        light_client.get("/light/v1/today", headers=_headers())
        assert calendar_stub["calls"] == 4
        assert r1.json()["unavailable"] == ["work"]

    def test_no_calendar_configured(self, light_client, admin_client, calendar_stub):
        from orchestrator.calendar_types import CalendarResponse

        calendar_stub["resp"] = CalendarResponse(success=False, error="No calendar is configured")
        _register_approved(light_client, admin_client)
        assert light_client.get("/light/v1/today", headers=_headers()).status_code == 503

    def test_gates(self, light_client, admin_client, calendar_stub, monkeypatch):
        assert light_client.get("/light/v1/today", headers=_headers()).status_code == 409
        _register_approved(light_client, admin_client)
        assert light_client.get("/light/v1/today?days=3", headers=_headers()).status_code == 400
        monkeypatch.setattr(settings, "light_today_enabled", False)
        assert light_client.get("/light/v1/today", headers=_headers()).status_code == 404

    def test_device_answer_advertises_features(self, light_client, admin_client, monkeypatch):
        from orchestrator import calendar_sources, shared

        monkeypatch.setattr(settings, "light_show_text", False)
        monkeypatch.setattr(calendar_sources, "is_configured", lambda: True)
        monkeypatch.setattr(settings, "stt_url", "http://stt.test:8003")
        monkeypatch.setattr(shared, "tts_backend", _FakeTTS())
        features = _register_approved(light_client, admin_client)["features"]
        assert features["today"] is True and features["voice"] is True and features["show_text"] is False

    def test_features_off_when_they_could_never_work(self, light_client, admin_client, monkeypatch):
        from orchestrator import calendar_sources, shared

        monkeypatch.setattr(calendar_sources, "is_configured", lambda: False)
        monkeypatch.setattr(settings, "stt_url", "")
        monkeypatch.setattr(shared, "tts_backend", _FakeTTS())
        features = _register_approved(light_client, admin_client)["features"]
        assert features["today"] is False and features["voice"] is False


# ===========================================================================
# Voice (tap to talk + spoken replies)
# ===========================================================================


def _wav(seconds: float = 1.0, rate: int = 16000, channels: int = 1, width: int = 2, amp=3000) -> bytes:
    """A sine WAV; ``amp`` may be a list of amplitudes, one per equal slice."""
    import io
    import math
    import struct
    import wave

    amps = amp if isinstance(amp, list) else [amp]
    n = int(seconds * rate)
    frames = bytearray()
    for i in range(n):
        a = amps[min(len(amps) - 1, i * len(amps) // max(1, n))]
        v = int(a * math.sin(2 * math.pi * 220 * i / rate))
        sample = struct.pack("<h", v) if width == 2 else struct.pack("<B", (v >> 8) + 128)
        frames += sample * channels
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


class _FakeTTS:
    audio_format = "audio/wav"

    def __init__(self, fail: bool = False):
        self.calls: list = []
        self.fail = fail

    async def synthesize(self, text, voice=None, style=""):
        self.calls.append(text)
        if self.fail:
            raise httpx.ConnectError("tts down")
        return _wav(0.4, rate=24000)


async def _settle() -> None:
    from orchestrator import light_voice

    for _ in range(50):
        pending = [t for t in (*light_voice._bg_tasks, *light_chat._bg_tasks) if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.fixture
def voice_on(tmp_db, light_on, monkeypatch):
    """Paired device, STT up and saying ``state["text"]``, a fake TTS."""
    from orchestrator import light_voice, shared, stt_client

    _pair()
    light_voice.reset_for_tests()
    state = {"up": True, "text": "what's on my calendar today", "transcribed": 0, "wakes": 0}

    async def reachable(client):
        return state["up"]

    async def wait_ready(client, timeout_s):
        return state.get("wakes_up", False)

    async def transcribe(client, audio, filename, mime_type, timeout=60.0):
        state["transcribed"] += 1
        state["audio"] = audio
        return state["text"]

    async def wake():
        state["wakes"] += 1
        return {"ok": True}

    monkeypatch.setattr(stt_client, "reachable", reachable)
    monkeypatch.setattr(stt_client, "wait_ready", wait_ready)
    monkeypatch.setattr(stt_client, "transcribe", transcribe)
    monkeypatch.setattr("orchestrator.helios_power.wake_helios", wake)
    monkeypatch.setattr(
        light_push, "fire_wake", lambda reason, device_id=None: state.setdefault("pushed", []).append(reason)
    )
    tts = _FakeTTS()
    monkeypatch.setattr(shared, "tts_backend", tts)
    state["tts"] = tts
    yield state
    light_voice.reset_for_tests()


class TestVoiceAudio:
    def test_envelope_follows_loudness(self):
        from orchestrator import light_voice

        levels, duration_ms = light_voice.envelope(_wav(1.0, amp=[800, 8000]))
        assert duration_ms == 1000
        assert len(levels) == light_voice.ENVELOPE_FPS
        assert all(0 <= v <= 255 for v in levels)
        quiet, loud = levels[: len(levels) // 2 - 1], levels[len(levels) // 2 + 1 :]
        assert max(quiet) < min(loud) and max(loud) >= 240

    def test_envelope_of_silence_and_non_wav(self):
        from orchestrator import light_voice

        assert set(light_voice.envelope(_wav(0.5, amp=0))[0]) == {0}
        assert light_voice.envelope(b"ID3 not a wav") == ([], 0)

    @pytest.mark.parametrize(
        "kwargs,error",
        [
            pytest.param({"channels": 2}, "bad_audio_format", id="stereo"),
            pytest.param({"width": 1}, "bad_audio", id="8-bit"),
            pytest.param({"rate": 44100}, "bad_audio_format", id="44k"),
            pytest.param({"seconds": 0.1}, "too_short", id="short"),
            pytest.param({"seconds": 4.5}, "too_long", id="long"),
        ],
    )
    def test_clip_checks(self, kwargs, error, monkeypatch):
        from orchestrator import light_voice

        monkeypatch.setattr(settings, "light_voice_max_seconds", 3)
        assert light_voice._check_wav(_wav(**kwargs))[0] == error

    def test_good_clip(self):
        from orchestrator import light_voice

        error, seconds, clean = light_voice._check_wav(_wav(2.0))
        assert error is None and abs(seconds - 2.0) < 0.01
        assert clean == _wav(2.0)  # already canonical: rebuilt byte for byte

    def test_only_a_rebuilt_wav_is_forwarded(self):
        """A short first fmt chunk with a codec tag (ffmpeg would decode by it) and an
        extra chunk: parse_wav reads the later PCM fmt, and what goes to STT is a
        fresh 44-byte PCM header plus the samples, never the upload."""
        import struct

        from orchestrator import light_voice

        pcm = _wav(1.0)[44:]
        decoy_fmt = b"fmt " + struct.pack("<I", 14) + struct.pack("<HHIIH", 0x0055, 1, 16000, 2000, 1)
        pcm_fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
        extra = b"LIST" + struct.pack("<I", 4) + b"INFO"
        body = b"WAVE" + decoy_fmt + pcm_fmt + extra + b"data" + struct.pack("<I", len(pcm)) + pcm
        crafted = b"RIFF" + struct.pack("<I", len(body)) + body
        error, _, clean = light_voice._check_wav(crafted)
        assert error is None
        assert clean == light_voice._pcm16_wav(pcm, 16000)
        assert clean.count(b"fmt ") == 1 and b"LIST" not in clean and len(clean) == 44 + len(pcm)

    def test_body_cap_covers_the_longest_clip(self, monkeypatch):
        from orchestrator import light_voice

        monkeypatch.setattr(settings, "light_voice_max_seconds", 30)
        assert len(_wav(30.0)) <= light_voice.max_body() <= 1_000_000  # Caddy: max_size 1MB


class TestVoiceSizeLimits:
    @pytest.fixture
    def size_app(self, light_on):
        import orchestrator.orchestrator as orch

        app = FastAPI()
        app.add_middleware(orch.RequestSizeLimitMiddleware)

        @app.post("/light/v1/voice/turn")
        async def turn():
            return {"ok": True}

        @app.get("/light/v1/voice/turn")
        async def turn_get():
            return {"ok": True}

        @app.post("/light/v1/chat")
        async def chat():
            return {"ok": True}

        @app.get("/light/v1/status")
        async def status():
            return {"ok": True}

        @app.delete("/light/v1/device")
        async def unpair():
            return {"ok": True}

        @app.post("/api/chat")
        async def api_chat():
            return {"ok": True}

        @app.post("/api/light/devices")
        async def api_light():
            return {"ok": True}

        return TestClient(app)

    def test_voice_path_gets_its_own_cap(self, size_app):
        from orchestrator import light_voice

        assert size_app.post("/light/v1/voice/turn", content=b"x" * 200_000).status_code == 200
        assert size_app.post("/light/v1/voice/turn", content=b"x" * (light_voice.max_body() + 1)).status_code == 413

    def test_every_other_light_body_stays_small(self, size_app):
        import orchestrator.orchestrator as orch

        assert size_app.post("/light/v1/chat", content=b"x" * (orch.LIGHT_MAX_BODY + 1)).status_code == 413
        # The exception is POST-only and exact-path.
        r = size_app.request("GET", "/light/v1/voice/turn", content=b"x" * (orch.LIGHT_MAX_BODY + 1))
        assert r.status_code == 413

    def test_chunked_voice_upload_refused(self, size_app):
        def body():
            yield b"x" * 1000

        assert size_app.post("/light/v1/voice/turn", content=body()).status_code == 411

    def test_chunked_body_refused_on_every_light_route(self, size_app):
        # Without Content-Length the 16 KB cap can't be checked up front, and
        # a handler would read the whole stream (request.json()).
        def body():
            yield b"x" * (64 * 1024)

        assert size_app.post("/light/v1/chat", content=body()).status_code == 411
        assert size_app.request("DELETE", "/light/v1/device", content=body()).status_code == 411
        assert size_app.request("GET", "/light/v1/status", content=body()).status_code == 411
        # The exact-path voice route, spelled with a trailing newline (the chunked check goes by prefix).
        assert size_app.post("/light/v1/voice/turn%0a", content=body()).status_code == 411

    def test_transfer_encoding_beside_content_length_refused(self, size_app):
        # h11 reads the chunked body and ignores the length, so the cap would
        # check the stated number, not the real body: refuse the pair outright.
        r = size_app.post("/light/v1/chat", content=b"{}", headers={"Transfer-Encoding": "chunked"})
        assert r.status_code == 411

    def test_bodiless_light_requests_and_other_routes_unchanged(self, size_app):
        def body():
            yield b"{}"

        # No body, no length: a normal GET / DELETE from the phone.
        assert size_app.get("/light/v1/status").status_code == 200
        assert size_app.delete("/light/v1/device").status_code == 200
        # A sized empty JSON body (what the phone sends for "done" / "new chat").
        assert size_app.post("/light/v1/chat", json={}).status_code == 200
        # Outside /light/ chunked bodies keep working (only the listed uploads need a length),
        # including the dashboard's /api/light/* admin routes.
        assert size_app.post("/api/chat", content=body()).status_code == 200
        assert size_app.post("/api/light/devices", content=body()).status_code == 200


_REFUSED_SERIES = [(s, r) for s in ("light", "api") for r in ("length_required", "too_large", "bad_length")]


def _refused(surface: str, reason: str) -> float | None:
    return REGISTRY.get_sample_value("bgw_request_body_refused_total", {"surface": surface, "reason": reason})


class TestBodyRefusedCounter:
    """bgw_request_body_refused_total{surface, reason}: one count per refusal,
    by surface. Never alerted on (refusals happen before auth)."""

    @pytest.fixture
    def size_app(self, light_on, monkeypatch):
        import orchestrator.orchestrator as orch

        monkeypatch.setattr(orch, "MAX_BODY_SIZE", 1000)
        app = FastAPI()
        app.add_middleware(orch.RequestSizeLimitMiddleware)

        @app.api_route("/{rest:path}", methods=["GET", "POST", "PUT"])
        async def served(rest: str):
            return {"ok": True}

        return TestClient(app)

    def test_series_are_preseeded(self):
        assert [k for k in _REFUSED_SERIES if _refused(*k) is None] == []

    @pytest.mark.parametrize(
        "method,path,kwargs,status,surface,reason",
        [
            pytest.param(
                "POST", "/light/v1/chat", {"content": b"x" * (16 * 1024 + 1)}, 413, "light", "too_large", id="light-413"
            ),
            pytest.param(
                "POST",
                "/light/v1/chat",
                {"content": b"{}", "headers": {"Transfer-Encoding": "chunked"}},
                411,
                "light",
                "length_required",
                id="light-411",
            ),
            pytest.param(
                "PUT",
                "/light/v1/x",
                {"headers": {"content-length": "12abc"}},
                400,
                "light",
                "bad_length",
                id="light-400",
            ),
            pytest.param("POST", "/api/chat", {"content": b"x" * 1001}, 413, "api", "too_large", id="api-413"),
            pytest.param(
                "POST", "/api/pantry/scan", {"content": iter([b"x"])}, 411, "api", "length_required", id="api-411"
            ),
            pytest.param(
                "PUT", "/api/x", {"headers": {"content-length": "12abc"}}, 400, "api", "bad_length", id="api-400"
            ),
        ],
    )
    def test_each_refusal_counts_once_on_its_series(self, size_app, method, path, kwargs, status, surface, reason):
        before = {k: _refused(*k) for k in _REFUSED_SERIES}
        assert size_app.request(method, path, **kwargs).status_code == status
        after = {k: _refused(*k) for k in before}
        assert {k: after[k] - before[k] for k in before if after[k] != before[k]} == {(surface, reason): 1}

    def test_passing_requests_count_nothing(self, size_app):
        before = {k: _refused(*k) for k in _REFUSED_SERIES}
        assert size_app.post("/light/v1/chat", json={}).status_code == 200
        assert size_app.get("/light/v1/status").status_code == 200
        assert size_app.post("/api/chat", json={"m": 1}).status_code == 200
        assert {k: _refused(*k) for k in before} == before


class TestVoiceRoutes:
    def _post(self, client, audio, ctype="audio/wav", msg="voice-0000001"):
        return client.post(
            "/light/v1/voice/turn",
            headers={**_headers(), "Content-Type": ctype, "X-Client-Msg-Id": msg},
            content=audio,
        )

    def test_unpaired_and_feature_off(self, light_client, admin_client, monkeypatch):
        assert self._post(light_client, _wav()).status_code == 409
        _register_approved(light_client, admin_client)
        monkeypatch.setattr(settings, "light_voice_enabled", False)
        assert self._post(light_client, _wav()).status_code == 404
        r = light_client.post("/light/v1/voice/speak", headers=_headers(), json={"chat_job_id": "0" * 32})
        assert r.status_code == 404

    def test_wrong_type_and_oversize(self, light_client, admin_client, monkeypatch):
        from orchestrator import light_voice

        _register_approved(light_client, admin_client)
        assert self._post(light_client, _wav(), ctype="audio/mpeg").status_code == 415
        monkeypatch.setattr(light_voice, "max_body", lambda: 1000)
        assert self._post(light_client, _wav()).status_code == 413

    def test_bad_clip_and_msg_id(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        r = self._post(light_client, _wav(channels=2))
        assert r.status_code == 400 and r.json()["error"] == "bad_audio_format"
        assert self._post(light_client, _wav(), msg="x").status_code == 400

    def test_busy_and_retry_answered_before_reading(self, light_client, admin_client, monkeypatch):
        from orchestrator import light_voice

        _register_approved(light_client, admin_client)
        light_voice.reset_for_tests()
        job = light_voice._new_job(DEVICE, "turn", "voice-0000020")  # running
        reads = []
        real_read = routes_light._read_capped
        monkeypatch.setattr(routes_light, "_read_capped", lambda request, limit: reads.append(1))
        r = self._post(light_client, _wav(), msg="voice-0000020")
        assert r.status_code == 202 and r.json()["job_id"] == job["id"]
        r = self._post(light_client, _wav(), msg="voice-0000021")
        assert r.status_code == 429 and r.json()["error"] == "busy"
        assert reads == []
        light_voice.reset_for_tests()
        # Another upload from this phone still being read: also refused unread.
        assert light_voice.begin_upload(DEVICE)
        r = self._post(light_client, _wav(), msg="voice-0000022")
        assert r.status_code == 429 and reads == []
        light_voice.end_upload(DEVICE)
        monkeypatch.setattr(routes_light, "_read_capped", real_read)
        assert self._post(light_client, _wav(channels=2), msg="voice-0000023").status_code == 400
        assert light_voice.begin_upload(DEVICE)  # the slot was released after that read
        light_voice.reset_for_tests()

    def test_unknown_job_and_segment(self, light_client, admin_client):
        _register_approved(light_client, admin_client)
        assert light_client.get("/light/v1/voice/jobs/nope", headers=_headers()).status_code == 404
        assert light_client.get(f"/light/v1/voice/jobs/{'a' * 32}", headers=_headers()).status_code == 404
        r = light_client.get(f"/light/v1/voice/jobs/{'a' * 32}/audio/0", headers=_headers())
        assert r.status_code == 404


class TestVoicePipeline:
    async def test_turn_transcribes_relays_as_voice_and_speaks(self, voice_on):
        from orchestrator import light_voice

        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(
                return_value=_chat_reply("You have two meetings. Standup is at nine.")
            )
            status, body = light_voice.start_turn(DEVICE, "voice-0000001", _wav(1.0))
            assert status == 202
            await _settle()
        job = light_voice.get_job(DEVICE, body["job_id"])
        assert job["status"] == "done" and job["transcript"] == "what's on my calendar today"
        assert job["reply"].startswith("You have two meetings")
        assert job["segments"] and job["speech_done"]
        seg = job["segments"][0]
        assert seg["media_type"] == "audio/wav" and seg["duration_ms"] == 400
        assert len(seg["envelope"]) == 20
        audio, media_type = light_voice.segment_audio(DEVICE, body["job_id"], 0)
        assert audio.startswith(b"RIFF") and media_type == "audio/wav"
        # The relay carries the voice marker, and only this process's token passes.
        sent = route.calls.last.request
        assert light_chat.is_voice_relay(sent.headers)
        assert not light_chat.is_voice_relay({light_chat.VOICE_RELAY_HEADER: "guess"})
        assert not light_chat.is_voice_relay({light_chat.VOICE_RELAY_HEADER: "café"})  # no TypeError
        # STT got the rebuilt clip, not the upload.
        assert voice_on["audio"] == light_voice._check_wav(_wav(1.0))[2]
        assert json.loads(sent.content)["messages"][-1]["content"] == "what's on my calendar today"
        assert light_chat.history(DEVICE)[-2]["content"] == "what's on my calendar today"
        # Read while polling: the chat reply counts as seen, no wake needed.
        assert light_chat.unacked_replies(DEVICE) == []
        assert "pushed" not in voice_on

    async def test_retry_with_same_id_is_one_turn(self, voice_on):
        from orchestrator import light_voice

        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("once"))
            _, first = light_voice.start_turn(DEVICE, "voice-0000002", _wav())
            _, again = light_voice.start_turn(DEVICE, "voice-0000002", _wav())
            await _settle()
        assert first["job_id"] == again["job_id"]
        assert voice_on["transcribed"] == 1 and route.call_count == 1

    async def test_one_active_turn_per_device(self, voice_on):
        from orchestrator import light_voice

        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("x"))
            assert light_voice.start_turn(DEVICE, "voice-0000003", _wav())[0] == 202
            status, body = light_voice.start_turn(DEVICE, "voice-0000004", _wav())
            await _settle()
        assert status == 429 and body["error"] == "busy"

    async def test_nothing_heard(self, voice_on):
        from orchestrator import light_voice

        voice_on["text"] = ""
        _, body = light_voice.start_turn(DEVICE, "voice-0000005", _wav())
        await _settle()
        job = light_voice.get_job(DEVICE, body["job_id"])
        assert job["status"] == "empty" and job["reply"] is None

    async def test_stt_asleep_wakes_helios(self, voice_on, monkeypatch):
        from orchestrator import light_voice

        monkeypatch.setattr(settings, "helios_wake_enabled", True)
        voice_on["up"], voice_on["wakes_up"] = False, True
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("awake now"))
            _, body = light_voice.start_turn(DEVICE, "voice-0000006", _wav())
            await _settle()
        assert voice_on["wakes"] == 1
        assert light_voice.get_job(DEVICE, body["job_id"])["status"] == "done"

    @pytest.mark.parametrize("wake_on", [pytest.param(True, id="wake-times-out"), pytest.param(False, id="wake-off")])
    async def test_stt_unavailable(self, voice_on, monkeypatch, wake_on):
        from orchestrator import light_voice

        monkeypatch.setattr(settings, "helios_wake_enabled", wake_on)
        voice_on["up"], voice_on["wakes_up"] = False, False
        _, body = light_voice.start_turn(DEVICE, "voice-0000007", _wav())
        await _settle()
        job = light_voice.get_job(DEVICE, body["job_id"])
        assert job["status"] == "error" and job["error"] == "stt_down" and job["message"]
        assert voice_on["transcribed"] == 0

    async def test_tts_down_keeps_the_text_reply(self, voice_on, monkeypatch):
        from orchestrator import light_voice, shared

        monkeypatch.setattr(shared, "tts_backend", _FakeTTS(fail=True))
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("in text then"))
            _, body = light_voice.start_turn(DEVICE, "voice-0000008", _wav())
            await _settle()
        job = light_voice.get_job(DEVICE, body["job_id"])
        assert job["status"] == "error" and job["error"] == "tts_down"
        assert job["reply"] == "in text then"

    async def test_screen_closed_wakes_for_sync(self, voice_on, monkeypatch):
        from orchestrator import light_voice

        monkeypatch.setattr(light_voice, "POLL_GRACE_SECONDS", 0.0)
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("later"))
            light_voice.start_turn(DEVICE, "voice-0000009", _wav())
            await _settle()
        await asyncio.sleep(0.05)  # the grace timer
        assert voice_on["pushed"] == ["chat_reply"]
        assert [r["reply"] for r in light_chat.unacked_replies(DEVICE)] == ["later"]

    async def test_finished_job_read_in_time_needs_no_wake(self, voice_on, monkeypatch):
        from orchestrator import light_voice

        monkeypatch.setattr(light_voice, "POLL_GRACE_SECONDS", 0.02)
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("seen"))
            _, body = light_voice.start_turn(DEVICE, "voice-0000011", _wav())
            await _settle()
        light_voice.get_job(DEVICE, body["job_id"])
        await asyncio.sleep(0.05)
        assert "pushed" not in voice_on

    async def test_failed_wake_doesnt_wait(self, voice_on, monkeypatch):
        from orchestrator import light_voice

        async def wake_fails():
            return {"ok": False, "error": "ha_unreachable"}

        monkeypatch.setattr(settings, "helios_wake_enabled", True)
        monkeypatch.setattr("orchestrator.helios_power.wake_helios", wake_fails)
        voice_on["up"], voice_on["wakes_up"] = False, True  # would come up, but no wake was sent
        _, body = light_voice.start_turn(DEVICE, "voice-0000012", _wav())
        await _settle()
        job = light_voice.get_job(DEVICE, body["job_id"])
        assert job["status"] == "error" and job["error"] == "stt_down"
        assert voice_on["transcribed"] == 0

    async def test_brain_failure_is_spoken_but_counted(self, voice_on):
        from orchestrator import light_voice
        from orchestrator.tests._helpers import metric_value

        before = metric_value(light_voice.LIGHT_VOICE_TURNS_TOTAL, kind="turn", result="brain_error")
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=httpx.Response(500))
            _, body = light_voice.start_turn(DEVICE, "voice-0000013", _wav())
            await _settle()
        job = light_voice.get_job(DEVICE, body["job_id"])
        assert job["status"] == "done" and job["reply"] == light_chat._RELAY_FAILED and job["segments"]
        after = metric_value(light_voice.LIGHT_VOICE_TURNS_TOTAL, kind="turn", result="brain_error")
        assert after == before + 1

    async def test_jobs_are_per_device(self, voice_on):
        from orchestrator import light_voice

        voice_on["text"] = ""
        _, body = light_voice.start_turn(DEVICE, "voice-0000010", _wav())
        await _settle()
        assert light_voice.get_job(OTHER_DEVICE, body["job_id"]) is None
        assert light_voice.segment_audio(OTHER_DEVICE, body["job_id"], 0) is None

    async def test_hear_it_speaks_an_own_chat_reply(self, voice_on):
        from orchestrator import light_voice

        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("Typed answer."))
            _, chat = await light_chat.submit(DEVICE, "msg-00000099", "hello")
        assert light_voice.start_speak(OTHER_DEVICE, chat["job_id"])[0] == 404
        assert light_voice.start_speak(DEVICE, "f" * 32)[0] == 404
        assert light_voice.start_speak(DEVICE, "not-hex")[0] == 400
        status, body = light_voice.start_speak(DEVICE, chat["job_id"])
        assert status == 202
        await _settle()
        job = light_voice.get_job(DEVICE, body["job_id"])
        assert job["status"] == "done" and job["kind"] == "speak" and job["segments"]
        assert voice_on["tts"].calls == ["Typed answer."]
        assert voice_on["transcribed"] == 0

    async def test_brain_wake_shows_as_waking(self, voice_on):
        from orchestrator import light_voice

        job = light_voice._new_job(DEVICE, "turn", "voice-0000014")
        job["stage"], job["status"] = "thinking", "running"
        chat = {"id": "c" * 32, "status": "waking"}
        light_chat._jobs[chat["id"]] = chat
        job["chat_job_id"] = chat["id"]
        assert light_voice.get_job(DEVICE, job["id"])["stage"] == "waking"
        chat["status"] = "running"
        assert light_voice.get_job(DEVICE, job["id"])["stage"] == "thinking"
        light_chat._jobs.pop(chat["id"])

    def test_speakable_drops_markup_and_emoji(self):
        from orchestrator import light_voice

        out = light_voice._speakable("**Done** 🎉 see [the list](https://x.example) now")
        assert "*" not in out and "🎉" not in out and "https" not in out and "the list" in out


# ===========================================================================
# The chat route and the voice-relay marker
# ===========================================================================


@pytest.fixture
def relay_route(monkeypatch):
    """/v1/chat/completions with the brain stubbed; records is_voice and voice activity."""
    import orchestrator.orchestrator as orch

    seen: dict = {"chat": [], "beacon": 0, "activity": 0}

    async def chat(messages, **kwargs):
        seen["chat"].append(kwargs)
        return {"ok": True}

    def beacon():
        seen["beacon"] += 1
        return False

    monkeypatch.setattr(orch, "cloud_brain", SimpleNamespace(chat=chat))
    monkeypatch.setattr(orch.shared, "consume_voice_flag", beacon)
    monkeypatch.setattr(orch.shared, "mark_voice_activity", lambda: seen.__setitem__("activity", seen["activity"] + 1))
    app = FastAPI()
    app.post("/v1/chat/completions")(orch.chat_completions)
    return TestClient(app, raise_server_exceptions=False), seen


class TestVoiceRelayRoute:
    BODY = {"messages": [{"role": "user", "content": "what's on today"}]}

    def test_relay_token_makes_a_phone_voice_turn(self, relay_route):
        client, seen = relay_route
        r = client.post(
            "/v1/chat/completions",
            json=self.BODY,
            headers={light_chat.VOICE_RELAY_HEADER: light_chat._VOICE_RELAY_TOKEN},
        )
        assert r.status_code == 200
        assert seen["chat"][-1]["is_voice"] is True
        # Checked before the STT beacon (never consumes one), and not "voice in the
        # house": the speakers keep their announcements.
        assert seen["beacon"] == 0 and seen["activity"] == 0

    @pytest.mark.parametrize(
        "value", [pytest.param(b"guess", id="wrong"), pytest.param("café".encode("latin-1"), id="non-ascii")]
    )
    def test_wrong_token_is_a_typed_turn(self, relay_route, value):
        client, seen = relay_route
        r = client.post("/v1/chat/completions", json=self.BODY, headers={light_chat.VOICE_RELAY_HEADER: value})
        assert r.status_code == 200
        assert seen["chat"][-1]["is_voice"] is False


# ===========================================================================
# Photos from the phone (light_photo, POST /light/v1/photos, photo_id on chat
# and X-Light-Photo on voice turns)
# ===========================================================================

SECRET_MAKE = "SecretCam-Nadim"  # EXIF text that must never survive the re-encode


def _jpeg(size=(2000, 1500), orientation: int = 6, color=(30, 120, 200), quality: int = 80) -> bytes:
    """A camera-like JPEG: EXIF orientation (6 = rotate 90°) and a maker string."""
    import io

    from PIL import Image

    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x010F] = SECRET_MAKE
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="JPEG", quality=quality, exif=exif.tobytes())
    return out.getvalue()


def _photo_headers(msg_id: str = "photo-0000001", device: str = DEVICE, content_type: str = "image/jpeg") -> dict:
    return {**_headers(device=device), "Content-Type": content_type, "X-Client-Msg-Id": msg_id}


def _photo_count(result: str) -> float:
    return REGISTRY.get_sample_value("bgw_light_photo_uploads_total", {"result": result}) or 0.0


@pytest.fixture
def photos_on(light_client, monkeypatch):
    from orchestrator import light_photo

    monkeypatch.setattr(settings, "vision_enabled", True)
    monkeypatch.setattr(settings, "light_photos_enabled", True)
    monkeypatch.setattr(settings, "light_photo_max_bytes", 600_000)
    light_photo.reset_for_tests()
    _pair()
    yield light_client
    light_photo.reset_for_tests()


def _upload(client, data: bytes, msg_id: str = "photo-0000001", **kw):
    return client.post("/light/v1/photos", content=data, headers=_photo_headers(msg_id, **kw))


class TestPhotoUpload:
    def test_keeps_only_an_upright_small_copy_with_nothing_but_pixels(self, photos_on):
        import io

        from PIL import Image

        from orchestrator import light_photo

        before = _photo_count("ok")
        r = _upload(photos_on, _jpeg())
        assert r.status_code == 200
        photo_id = r.json()["photo_id"]
        assert len(photo_id) == 32 and all(c in "0123456789abcdef" for c in photo_id)
        kept = light_photo._photos[photo_id]["data"]
        img = Image.open(io.BytesIO(kept))
        assert img.format == "JPEG"
        assert img.size == (960, 1280)  # rotated upright (orientation 6), shrunk to 1280
        assert not img.getexif() and "exif" not in img.info
        assert SECRET_MAKE.encode() not in kept
        assert _photo_count("ok") == before + 1

    def test_a_retry_gets_the_same_photo_without_a_second_copy(self, photos_on):
        from orchestrator import light_photo

        first = _upload(photos_on, _jpeg()).json()["photo_id"]
        before = _photo_count("duplicate")
        again = _upload(photos_on, b"not even read")
        assert again.status_code == 200 and again.json()["photo_id"] == first
        assert light_photo.count() == 1
        assert _photo_count("duplicate") == before + 1

    @pytest.mark.parametrize(
        "body,content_type,status,error",
        [
            pytest.param(b"\x89PNG\r\n\x1a\n" + b"x" * 100, "image/jpeg", 400, "bad_image", id="png-as-jpeg"),
            pytest.param(b"\xff\xd8\xff\xe0" + b"\x00" * 50, "image/jpeg", 400, "bad_image", id="truncated"),
            pytest.param(b"\xff\xd8\xff", "image/png", 415, "bad_content_type", id="wrong-type"),
            pytest.param(b"\xff\xd8\xff", "text/plain", 415, "bad_content_type", id="text"),
        ],
    )
    def test_refuses_what_isnt_a_jpeg(self, photos_on, body, content_type, status, error):
        r = _upload(photos_on, body, content_type=content_type)
        assert r.status_code == status and r.json()["error"] == error

    def test_a_decompression_bomb_is_refused_from_its_header(self, photos_on):
        import io

        from PIL import Image

        out = io.BytesIO()
        Image.new("L", (2049, 2048)).save(out, format="JPEG", quality=10)  # just over 4 MP
        r = _upload(photos_on, out.getvalue())
        assert r.status_code == 400 and r.json()["error"] == "bad_image"

    def test_a_jpeg_with_thousands_of_scans_is_refused_before_decoding(self, photos_on, monkeypatch):
        from orchestrator import light_photo

        decoded = []
        monkeypatch.setattr("PIL.Image.open", lambda *a, **k: decoded.append(1))
        body = _jpeg() + b"\xff\xda\x00\x08" * (light_photo.MAX_SCANS + 1)
        r = _upload(photos_on, body)
        assert r.status_code == 400 and r.json()["error"] == "bad_image"
        assert decoded == []  # Pillow never saw it

    def test_a_progressive_photo_is_fine(self, photos_on):
        import io

        from PIL import Image

        out = io.BytesIO()
        Image.new("RGB", (1600, 1200), (10, 200, 10)).save(out, format="JPEG", progressive=True)
        assert _upload(photos_on, out.getvalue()).status_code == 200

    def test_too_large_is_413(self, photos_on, monkeypatch):
        monkeypatch.setattr(settings, "light_photo_max_bytes", 64 * 1024)
        r = _upload(photos_on, _jpeg(size=(1200, 1200), quality=100) + b"\x00" * 70_000)
        assert r.status_code == 413 and r.json()["error"] == "too_large"

    def test_bad_client_msg_id(self, photos_on):
        r = photos_on.post("/light/v1/photos", content=_jpeg(), headers={**_photo_headers(), "X-Client-Msg-Id": "x"})
        assert r.status_code == 400 and r.json()["error"] == "bad_client_msg_id"

    def test_off_without_vision_and_advertised_with_it(self, photos_on, monkeypatch):
        body = {"name": "Light", "app_version": "1.4.0"}
        assert photos_on.post("/light/v1/device", headers=_headers(), json=body).json()["features"]["photos"] is True
        monkeypatch.setattr(settings, "vision_enabled", False)
        assert photos_on.post("/light/v1/device", headers=_headers(), json=body).json()["features"]["photos"] is False
        r = _upload(photos_on, _jpeg())
        assert r.status_code == 404 and r.json()["error"] == "feature_off"

    def test_unpaired_phone_is_refused_before_anything(self, photos_on):
        r = _upload(photos_on, _jpeg(), device=OTHER_DEVICE)
        assert r.status_code == 409

    def test_one_upload_at_a_time_and_six_a_minute(self, photos_on):
        from orchestrator import light_photo

        assert light_photo.begin_upload(DEVICE)
        r = _upload(photos_on, _jpeg(), msg_id="photo-0000002")
        assert r.status_code == 429 and r.json()["error"] == "busy"
        light_photo.end_upload(DEVICE)
        for _ in range(light_photo.RATE_LIMIT - 1):
            assert light_photo.begin_upload(DEVICE)
            light_photo.end_upload(DEVICE)
        r = _upload(photos_on, _jpeg(), msg_id="photo-0000003")
        assert r.status_code == 429 and r.json()["error"] == "rate_limited"

    def test_at_most_two_kept_per_phone(self, photos_on):
        from orchestrator import light_photo

        ids = [_upload(photos_on, _jpeg(), msg_id=f"photo-000000{n}").json()["photo_id"] for n in range(3)]
        assert light_photo.count() == 2
        assert not light_photo.exists(DEVICE, ids[0]) and light_photo.exists(DEVICE, ids[2])

    def test_logs_carry_no_pixels_or_exif(self, photos_on, caplog):
        import logging

        from orchestrator.log_config import quiet_url_logging_libs

        with caplog.at_level(logging.DEBUG):
            photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]
        ours = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("PIL"))
        assert SECRET_MAKE not in ours
        assert photo_id not in ours and photo_id[:8] in ours
        assert "/9j/" not in ours  # no base64 JPEG
        # Pillow logs each EXIF tag it reads at DEBUG: the app's logging setup holds it at WARNING.
        pil = logging.getLogger("PIL")
        old = pil.level
        try:
            quiet_url_logging_libs()
            assert pil.getEffectiveLevel() == logging.WARNING
        finally:
            pil.setLevel(old)


class TestPhotoChat:
    async def test_photo_goes_with_the_words_and_history_keeps_the_marker(self, photos_on):
        import base64

        from orchestrator import light_photo
        from orchestrator.vision_handler import extract_images_from_messages

        photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]
        kept = light_photo._photos[photo_id]["data"]
        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("It's a blue square."))
            status, body = await light_chat.submit(DEVICE, "chat-00000001", "what is this?", photo_id)
            assert status == 200 and body["reply"] == "It's a blue square."
            content = json.loads(route.calls.last.request.content)["messages"][-1]["content"]
            assert content[0] == {"type": "text", "text": "what is this?"}
            assert content[1]["image_url"]["url"] == "data:image/jpeg;base64," + base64.b64encode(kept).decode()
            # The chat route's own vision step finds it, as it does the dashboard's.
            assert len(extract_images_from_messages(json.loads(route.calls.last.request.content)["messages"])) == 1
            assert light_chat.history(DEVICE)[-2]["content"] == "[Shared a photo] what is this?"
            assert light_photo.count() == 0  # used once
            # The next turn carries only the marker, so vision doesn't run on it again.
            route.mock(return_value=_chat_reply("Sure."))
            await light_chat.submit(DEVICE, "chat-00000002", "thanks")
            later = json.loads(route.calls.last.request.content)["messages"]
            assert not any(isinstance(m["content"], list) for m in later)
        job = light_chat._jobs[light_chat._by_client_msg[(DEVICE, "chat-00000001")]]
        assert job["photo"] is None  # not kept on the finished job

    async def test_a_photo_alone_needs_no_words(self, photos_on):
        photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]
        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("A blue square."))
            r = photos_on.post(
                "/light/v1/chat", headers=_headers(), json={"client_msg_id": "chat-00000003", "photo_id": photo_id}
            )
            assert r.status_code == 200
            content = json.loads(route.calls.last.request.content)["messages"][-1]["content"]
        assert [p["type"] for p in content] == ["image_url"]
        assert light_chat.history(DEVICE)[-2]["content"] == "[Shared a photo]"

    async def test_unknown_used_or_another_phones_photo_is_404(self, photos_on):
        from orchestrator import light_photo

        theirs = light_photo.store(OTHER_DEVICE, "photo-other01", b"\xff\xd8\xff")
        before = _photo_count("expired")
        for n, photo_id in enumerate(("a" * 32, theirs, "../etc/passwd")):
            status, body = await light_chat.submit(DEVICE, f"chat-expired-{n}", "hi", photo_id)
            assert status == 404 and body["error"] == "photo_expired"
        assert _photo_count("expired") == before + 3
        assert light_photo.exists(OTHER_DEVICE, theirs)  # never handed to this phone
        status, body = await light_chat.submit(DEVICE, "chat-00000004", "hi", 42)
        assert status == 400 and body["error"] == "bad_photo_id"

    @pytest.mark.parametrize("refusal", ["rate_limited", "busy"])
    async def test_a_refused_turn_leaves_the_photo(self, photos_on, monkeypatch, refusal):
        from orchestrator import light_photo

        photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]
        if refusal == "rate_limited":
            monkeypatch.setattr(light_chat, "_rate_limited", lambda device_id: True)
        else:
            monkeypatch.setattr(light_chat, "MAX_ACTIVE_TURNS", 0)
        status, body = await light_chat.submit(DEVICE, "chat-00000005", "what is this?", photo_id)
        assert status == 429 and body["error"] == refusal
        assert light_photo.exists(DEVICE, photo_id)

    async def test_a_retry_gets_its_job_back_after_the_photo_was_used(self, photos_on):
        photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("A blue square."))
            status, first = await light_chat.submit(DEVICE, "chat-00000007", "what is this?", photo_id)
            status2, again = await light_chat.submit(DEVICE, "chat-00000007", "what is this?", photo_id)
        assert status == 200 and status2 == 200
        assert again["job_id"] == first["job_id"] and again["reply"] == "A blue square."

    async def test_no_answer_puts_the_photo_back(self, photos_on):
        from orchestrator import light_photo

        photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]
        uploaded_at = light_photo._photos[photo_id]["created"]
        with respx.mock:
            respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("asleep", mode="brain_asleep"))
            await light_chat.submit(DEVICE, "chat-00000008", "what is this?", photo_id)
            await _settle()
        assert light_photo.exists(DEVICE, photo_id)  # the "try again" can name the same photo
        assert light_photo._photos[photo_id]["created"] == uploaded_at  # the 30 minutes don't restart

    def test_restore_keeps_the_per_phone_limit_and_drops_an_expired_photo(self, photos_on):
        import time

        from orchestrator import light_photo

        ids = [light_photo.store(DEVICE, f"photo-lim-{n}", b"\xff\xd8\xff") for n in range(2)]
        light_photo.restore(DEVICE, "d" * 32, b"\xff\xd8\xff", time.monotonic())
        assert light_photo.count() == 2 and not light_photo.exists(DEVICE, ids[0])
        light_photo.restore(DEVICE, "e" * 32, b"\xff\xd8\xff", time.monotonic() - light_photo.TTL_SECONDS - 1)
        assert not light_photo.exists(DEVICE, "e" * 32)

    async def test_a_photo_gone_between_check_and_take_is_404(self, photos_on, monkeypatch):
        from orchestrator import light_photo

        photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]
        monkeypatch.setattr(light_photo, "take", lambda device_id, pid: None)  # expired in between
        status, body = await light_chat.submit(DEVICE, "chat-00000009", "", photo_id)
        assert status == 404 and body["error"] == "photo_expired"

    @pytest.mark.parametrize("value,expected", [("flase", False), ("false", False), ("", True)])
    def test_a_typo_in_the_switch_reads_as_off(self, monkeypatch, value, expected):
        monkeypatch.setenv("LIGHT_PHOTOS_ENABLED", value)
        assert Settings().light_photos_enabled is expected

    async def test_wake_and_retry_resends_the_photo(self, photos_on, monkeypatch):
        photo_id = _upload(photos_on, _jpeg()).json()["photo_id"]

        async def awake(timeout_s):
            return True

        monkeypatch.setattr(light_chat, "_wait_for_brain", awake)
        with respx.mock:
            route = respx.post(f"{SELF}/v1/chat/completions").mock(
                side_effect=[_chat_reply("asleep", mode="brain_asleep", wake="dispatched"), _chat_reply("A square.")]
            )
            await light_chat.submit(DEVICE, "chat-00000006", "what is this?", photo_id)
            await _settle()
            assert route.call_count == 2
            for call in route.calls:
                assert isinstance(json.loads(call.request.content)["messages"][-1]["content"], list)


class TestPhotoVoice:
    async def test_a_voice_turn_carries_the_photo(self, voice_on, monkeypatch):
        from orchestrator import light_photo, light_voice

        monkeypatch.setattr(settings, "vision_enabled", True)
        try:
            photo_id = light_photo.store(DEVICE, "photo-voice01", _jpeg())
            with respx.mock:
                route = respx.post(f"{SELF}/v1/chat/completions").mock(return_value=_chat_reply("That's a lamp."))
                status, body = light_voice.start_turn(DEVICE, "voice-photo01", _wav(1.0), photo_id=photo_id)
                assert status == 202
                await _settle()
                content = json.loads(route.calls.last.request.content)["messages"][-1]["content"]
            assert content[0] == {"type": "text", "text": "what's on my calendar today"}
            assert content[1]["type"] == "image_url"
            assert light_chat.history(DEVICE)[-2]["content"] == "[Shared a photo] what's on my calendar today"
        finally:
            light_photo.reset_for_tests()

    async def test_a_photo_gone_before_thinking_says_so(self, voice_on, monkeypatch):
        from orchestrator import light_photo, light_voice

        try:
            photo_id = light_photo.store(DEVICE, "photo-voice03", _jpeg())
            status, body = light_voice.start_turn(DEVICE, "voice-photo03", _wav(1.0), photo_id=photo_id)
            assert status == 202 and voice_on["transcribed"] == 0
            light_photo.reset_for_tests()  # used or expired while the clip was transcribed
            await _settle()
            job = light_voice.get_job(DEVICE, body["job_id"])
            assert job["status"] == "error" and job["error"] == "photo_expired"
            assert "photo" in job["message"]
        finally:
            light_photo.reset_for_tests()

    def test_the_voice_route_checks_the_photo_before_reading_the_clip(self, light_client, voice_on, monkeypatch):
        monkeypatch.setattr(settings, "vision_enabled", True)
        r = light_client.post(
            "/light/v1/voice/turn",
            content=_wav(1.0),
            headers={
                **_headers(),
                "Content-Type": "audio/wav",
                "X-Client-Msg-Id": "voice-photo04",
                "X-Light-Photo": "c" * 32,
            },
        )
        assert r.status_code == 404 and r.json()["error"] == "photo_expired"
        assert voice_on["transcribed"] == 0

    def test_an_unknown_photo_is_refused_before_the_clip_runs(self, voice_on):
        from orchestrator import light_voice

        status, body = light_voice.start_turn(DEVICE, "voice-photo02", _wav(1.0), photo_id="b" * 32)
        assert status == 404 and body["error"] == "photo_expired"
        assert voice_on["transcribed"] == 0


class TestPhotoSizeLimits:
    @pytest.fixture
    def size_app(self, light_on, monkeypatch):
        import orchestrator.orchestrator as orch

        monkeypatch.setattr(settings, "light_photo_max_bytes", 600_000)
        app = FastAPI()
        app.add_middleware(orch.RequestSizeLimitMiddleware)

        @app.post("/light/v1/photos")
        async def photos():
            return {"ok": True}

        @app.get("/light/v1/photos")
        async def photos_get():
            return {"ok": True}

        return TestClient(app)

    def test_the_photo_path_gets_its_own_cap(self, size_app):
        assert size_app.post("/light/v1/photos", content=b"x" * 500_000).status_code == 200
        assert size_app.post("/light/v1/photos", content=b"x" * 600_001).status_code == 413

    def test_only_post_on_the_exact_path(self, size_app):
        r = size_app.request("GET", "/light/v1/photos", content=b"x" * 20_000)
        assert r.status_code == 413
        assert size_app.post("/light/v1/photos/", content=b"x" * 20_000).status_code == 413

    def test_a_chunked_photo_is_refused(self, size_app):
        def body():
            yield b"\xff\xd8\xff" + b"x" * 1000

        assert size_app.post("/light/v1/photos", content=body()).status_code == 411

    def test_the_setting_is_held_under_the_edge_cap(self, monkeypatch):
        monkeypatch.setenv("LIGHT_PHOTO_MAX_BYTES", "5000000")
        assert Settings().light_photo_max_bytes == 1_000_000
        monkeypatch.setenv("LIGHT_PHOTO_MAX_BYTES", "10")
        assert Settings().light_photo_max_bytes == 64 * 1024
