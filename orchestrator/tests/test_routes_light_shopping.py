"""Light Phone Shopping tool (/light/v1/shopping): pairing gate, list shape,
add with dedup + replay, tick / untick / remove / clear, limits, and that
item text never reaches the logs.

``test_contract_*`` pin the exact JSON the jess-light Shopping tool decodes
(its ``ShoppingContractTest`` uses the same literals)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import (
    light_auth,
    light_chat,
    light_push,
    light_replay,
    light_shortcuts,
    routes_light,
    routes_light_shopping,
    state_store,
)
from orchestrator.config import settings
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.tests._helpers import metric_value

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
DEVICE = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
OTHER_DEVICE = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)
SECRET_ITEM = "Zyrtec for Nadim"  # must never show up in a log line


def _headers(device: str = DEVICE) -> dict:
    return {"Authorization": f"Bearer {LIGHT}", "X-Light-Device": device}


def _reset():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    routes_light.reset_for_tests()
    routes_light_shopping.reset_for_tests()


@pytest.fixture
def client(tmp_db, monkeypatch):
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
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light.router)
    app.include_router(routes_light_shopping.router)
    yield TestClient(app, client=EDGE_CLIENT)
    _reset()


def _approve(device: str = DEVICE) -> None:
    light_push.open_pairing(600)
    out = light_push.register_device(device, "Light - Shopping", "1.0.0", None)
    assert out["error"] is None and out["device"]["approved"]


@pytest.fixture
def paired(client):
    _approve()
    return client


def _count(action: str, result: str) -> float:
    return metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="shopping", action=action, result=result)


# ===========================================================================
# Gate
# ===========================================================================


class TestGate:
    @pytest.mark.parametrize(
        "method,path",
        [
            ("get", "/light/v1/shopping"),
            ("post", "/light/v1/shopping/items"),
            ("post", "/light/v1/shopping/items/1/check"),
            ("post", "/light/v1/shopping/items/1/uncheck"),
            ("delete", "/light/v1/shopping/items/1"),
            ("post", "/light/v1/shopping/clear-checked"),
        ],
    )
    def test_unregistered_and_pending_phones_get_409(self, client, method, path):
        kwargs = {"json": {"item": "eggs"}} if method == "post" else {}
        r = getattr(client, method)(path, headers=_headers(), **kwargs)
        assert r.status_code == 409 and r.json()["error"] == "not_registered"
        # Registered outside a pairing window: pending, still refused.
        light_push.register_device(OTHER_DEVICE, "Light", "1.0.0", None)
        r = getattr(client, method)(path, headers=_headers(OTHER_DEVICE), **kwargs)
        assert r.status_code == 409 and r.json()["error"] == "not_approved"

    def test_bridge_off_is_404(self, paired, monkeypatch):
        monkeypatch.setattr(settings, "light_enabled", False)
        assert paired.get("/light/v1/shopping", headers=_headers()).status_code == 404

    def test_api_token_opens_nothing(self, paired):
        r = paired.get("/light/v1/shopping", headers={"Authorization": f"Bearer {API}", "X-Light-Device": DEVICE})
        assert r.status_code == 401

    def test_device_advertises_shopping(self, client):
        light_push.open_pairing(600)
        r = client.post(
            "/light/v1/device",
            headers=_headers(),
            json={"name": "Light - Shopping", "app_version": "1.0.0", "push_endpoint": None},
        )
        assert r.status_code == 200 and r.json()["features"]["shopping"] is True


# ===========================================================================
# Reading a list
# ===========================================================================


class TestList:
    def test_empty_grocery_list(self, paired):
        r = paired.get("/light/v1/shopping", headers=_headers())
        assert r.status_code == 200
        assert r.json() == {
            "ok": True,
            "list": "grocery",
            "lists": [{"name": "grocery", "open": 0}],
            "items": [],
            "truncated": False,
        }

    def test_open_first_newest_first_then_recently_ticked(self, paired, monkeypatch):
        eggs = state_store.add_shopping_item("Eggs", "grocery", amount="1 dozen")
        milk = state_store.add_shopping_item("Milk", "grocery")
        bread = state_store.add_shopping_item("Bread", "grocery")
        old = state_store.add_shopping_item("Old ticked", "grocery")
        state_store.check_shopping_item(bread["id"], True)
        state_store.check_shopping_item(old["id"], True)
        stale = (datetime.now() - timedelta(hours=routes_light_shopping.TICKED_VISIBLE_HOURS + 1)).isoformat()
        with state_store.get_db() as conn:
            conn.execute("UPDATE shopping_list SET checked_at = ? WHERE id = ?", (stale, old["id"]))
            conn.execute("UPDATE shopping_list SET added_at = ? WHERE id = ?", ("2026-01-01T00:00:00", eggs["id"]))
        body = paired.get("/light/v1/shopping", headers=_headers()).json()
        assert [i["item"] for i in body["items"]] == ["Milk", "Eggs", "Bread"]
        assert [i["checked"] for i in body["items"]] == [False, False, True]
        assert body["items"][1]["amount"] == "1 dozen"
        assert body["items"][0]["amount"] is None
        assert milk["id"] == body["items"][0]["id"]

    def test_lists_count_open_items_grocery_first(self, paired):
        state_store.add_shopping_item("Nails", "hardware")
        state_store.add_shopping_item("Screws", "hardware")
        state_store.add_shopping_item("Card", "Birthday")
        body = paired.get("/light/v1/shopping?list=hardware", headers=_headers()).json()
        assert body["list"] == "hardware"
        assert body["lists"] == [
            {"name": "grocery", "open": 0},
            {"name": "Birthday", "open": 1},
            {"name": "hardware", "open": 2},
        ]
        assert {i["item"] for i in body["items"]} == {"Nails", "Screws"}

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("x" * 51, id="too-long"),
            pytest.param("a\x07b", id="bell"),
            pytest.param("\x00", id="nul"),
            pytest.param("a\u202eb", id="bidi-override"),
            pytest.param("a\x85b\x9b", id="c1-control"),
        ],
    )
    def test_bad_list_name(self, paired, name):
        r = paired.get("/light/v1/shopping", params={"list": name}, headers=_headers())
        assert r.status_code == 400 and r.json()["error"] == "bad_list"
        assert _count("list", "bad_request") >= 1

    @pytest.mark.parametrize("name", ["", " ", "\t"])
    def test_blank_list_name_is_grocery(self, paired, name):
        r = paired.get("/light/v1/shopping", params={"list": name}, headers=_headers())
        assert r.status_code == 200 and r.json()["list"] == "grocery"

    def test_list_name_whitespace_is_collapsed(self, paired):
        state_store.add_shopping_item("Nails", "hard ware")
        body = paired.get("/light/v1/shopping", params={"list": "  hard   ware "}, headers=_headers()).json()
        assert body["list"] == "hard ware" and [i["item"] for i in body["items"]] == ["Nails"]

    def test_answer_is_capped_and_says_so(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_shopping, "MAX_ITEMS", 3)
        for i in range(2):
            state_store.add_shopping_item(f"item {i}", "grocery")
        assert paired.get("/light/v1/shopping", headers=_headers()).json()["truncated"] is False
        for i in range(2, 5):
            state_store.add_shopping_item(f"item {i}", "grocery")
        body = paired.get("/light/v1/shopping", headers=_headers()).json()
        assert len(body["items"]) == 3 and body["truncated"] is True

    def test_ticked_rows_newest_first_and_12h_edge(self, paired):
        now = datetime.now()
        rows = {}
        for name, hours in (("a", 1), ("b", 3), ("c", 11.9), ("d", 12.1)):
            rows[name] = state_store.add_shopping_item(name, "grocery")
            state_store.check_shopping_item(rows[name]["id"], True)
            with state_store.get_db() as conn:
                conn.execute(
                    "UPDATE shopping_list SET checked_at = ? WHERE id = ?",
                    ((now - timedelta(hours=hours)).isoformat(), rows[name]["id"]),
                )
        body = paired.get("/light/v1/shopping", headers=_headers()).json()
        assert [i["item"] for i in body["items"]] == ["a", "b", "c"]

    def test_timezone_aware_checked_at_is_hidden_not_a_500(self, paired):
        row = state_store.add_shopping_item("Eggs", "grocery")
        state_store.add_shopping_item("Milk", "grocery")
        with state_store.get_db() as conn:
            conn.execute(
                "UPDATE shopping_list SET checked = 1, checked_at = ? WHERE id = ?",
                ("2026-12-09T18:30:00+00:00", row["id"]),
            )
        r = paired.get("/light/v1/shopping", headers=_headers())
        assert r.status_code == 200 and [i["item"] for i in r.json()["items"]] == ["Milk"]

    def test_lists_keep_the_current_list_and_sort_stably(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_shopping, "MAX_LISTS", 2)
        for name in ("costco", "Costco", "zoo"):
            state_store.add_shopping_item("x", name)
        body = paired.get("/light/v1/shopping", params={"list": "zoo"}, headers=_headers()).json()
        # grocery + the first by name (case ties broken by the name itself), then the one on screen.
        assert [n["name"] for n in body["lists"]] == ["grocery", "Costco", "zoo"]

    def test_lists_never_offer_a_name_the_phone_couldnt_ask_for(self, paired):
        state_store.add_shopping_item("x", "ok list")
        with state_store.get_db() as conn:
            conn.execute(
                "INSERT INTO shopping_list (item, list_name, added_at) VALUES ('y', ?, '2026-12-09T10:00:00')",
                ("bad\u202elist",),
            )
        names = [n["name"] for n in paired.get("/light/v1/shopping", headers=_headers()).json()["lists"]]
        assert names == ["grocery", "ok list"]


# ===========================================================================
# Writes
# ===========================================================================


class TestAdd:
    def test_add_then_duplicate_is_the_same_row(self, paired):
        before = _count("add", "duplicate")
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "  Oat   milk "})
        assert r.status_code == 200
        first = r.json()
        assert first["duplicate"] is False and first["item"]["item"] == "Oat milk"
        again = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "oat MILK"}).json()
        assert again["duplicate"] is True and again["item"]["id"] == first["item"]["id"]
        assert len(state_store.get_shopping_list("grocery")) == 1
        assert _count("add", "duplicate") == before + 1

    def test_ticked_item_is_added_again(self, paired):
        row = state_store.add_shopping_item("Eggs", "grocery")
        state_store.check_shopping_item(row["id"], True)
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "Eggs"}).json()
        assert r["duplicate"] is False and r["item"]["id"] != row["id"]

    def test_other_list(self, paired):
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "Nails", "list": "hardware"})
        assert r.status_code == 200
        assert [i["item"] for i in state_store.get_shopping_list("hardware")] == ["Nails"]
        assert state_store.get_shopping_list("grocery") == []

    def test_retry_with_same_client_msg_id_adds_once(self, paired):
        body = {"item": "Coffee", "client_msg_id": "abc12345-retry"}
        first = paired.post("/light/v1/shopping/items", headers=_headers(), json=body).json()
        # The first item is ticked meanwhile: a plain re-add would add a new row.
        state_store.check_shopping_item(first["item"]["id"], True)
        replay = paired.post("/light/v1/shopping/items", headers=_headers(), json=body).json()
        assert replay == first
        assert len(state_store.get_shopping_list("grocery", include_checked=True)) == 1
        # Another phone with the same id is a different request.
        _approve(OTHER_DEVICE)
        other = paired.post("/light/v1/shopping/items", headers=_headers(OTHER_DEVICE), json=body).json()
        assert other["item"]["id"] != first["item"]["id"]

    @pytest.mark.parametrize(
        "body,error",
        [
            pytest.param({}, "bad_item", id="missing"),
            pytest.param({"item": ""}, "bad_item", id="empty"),
            pytest.param({"item": "   "}, "bad_item", id="blank"),
            pytest.param({"item": 5}, "bad_item", id="number"),
            pytest.param({"item": "x" * 201}, "bad_item", id="too-long"),
            pytest.param({"item": "eggs", "list": "a\x1bb"}, "bad_list", id="list-control-char"),
            pytest.param({"item": "\x07\x00"}, "bad_item", id="only-controls"),
            pytest.param({"item": "eggs", "list": 3}, "bad_list", id="list-number"),
            pytest.param({"item": "eggs", "client_msg_id": "short"}, "bad_client_msg_id", id="id-short"),
            pytest.param({"item": "eggs", "client_msg_id": "has space 123"}, "bad_client_msg_id", id="id-space"),
        ],
    )
    def test_bad_bodies(self, paired, body, error):
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json=body)
        assert r.status_code == 400 and r.json()["error"] == error
        assert state_store.get_shopping_list(None, include_checked=True) == []

    def test_control_characters_dropped_from_items(self, paired):
        r = paired.post(
            "/light/v1/shopping/items", headers=_headers(), json={"item": "Eg\x07gs\x1b 👨\u200d👩\u200d👧"}
        )
        assert r.json()["item"]["item"] == "Eggs 👨\u200d👩\u200d👧"  # the emoji keeps its joiners

    def test_not_json_object(self, paired):
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json=["eggs"])
        assert r.status_code == 400 and r.json()["error"] == "bad_body"

    def test_full_list_refused(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_shopping, "MAX_OPEN_ITEMS", 2)
        before = _count("add", "list_full")
        for name in ("a", "b"):
            assert paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": name}).status_code == 200
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "c"})
        assert r.status_code == 409 and r.json() == {"ok": False, "error": "list_full", "max_items": 2}
        assert _count("add", "list_full") == before + 1
        # An item already on the full list is still answered as a duplicate.
        assert paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "A"}).json()["duplicate"]

    def test_ticking_doesnt_get_round_the_table_cap(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_shopping, "MAX_ROWS", 3)
        for name in ("a", "b", "c"):
            row = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": name}).json()["item"]
            paired.post(f"/light/v1/shopping/items/{row['id']}/check", headers=_headers())
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "d", "list": "other"})
        assert r.status_code == 409 and r.json()["error"] == "list_full"
        # Clearing the ticked ones makes room again.
        paired.post("/light/v1/shopping/clear-checked", headers=_headers())
        assert paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "d"}).status_code == 200

    def test_new_lists_are_capped(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_shopping, "MAX_LISTS", 2)
        state_store.add_shopping_item("x", "grocery")
        state_store.add_shopping_item("y", "hardware")
        before = _count("add", "too_many_lists")
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "z", "list": "garden"})
        assert r.status_code == 409 and r.json() == {"ok": False, "error": "too_many_lists", "max_lists": 2}
        assert _count("add", "too_many_lists") == before + 1
        # Existing lists still take items.
        assert (
            paired.post(
                "/light/v1/shopping/items", headers=_headers(), json={"item": "z", "list": "hardware"}
            ).status_code
            == 200
        )

    def test_a_refused_add_is_not_replayed(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_shopping, "MAX_OPEN_ITEMS", 1)
        first = state_store.add_shopping_item("a", "grocery")
        body = {"item": "b", "client_msg_id": "retry-after-full"}
        assert paired.post("/light/v1/shopping/items", headers=_headers(), json=body).status_code == 409
        state_store.check_shopping_item(first["id"], True)
        r = paired.post("/light/v1/shopping/items", headers=_headers(), json=body)
        assert r.status_code == 200 and r.json()["item"]["item"] == "b"
        before = _count("add", "replay")
        assert paired.post("/light/v1/shopping/items", headers=_headers(), json=body).json() == r.json()
        assert _count("add", "replay") == before + 1


class TestTickRemoveClear:
    def test_check_uncheck(self, paired):
        row = state_store.add_shopping_item("Eggs", "grocery")
        r = paired.post(f"/light/v1/shopping/items/{row['id']}/check", headers=_headers())
        assert r.json() == {"ok": True, "id": row["id"], "checked": True}
        assert state_store.get_shopping_list("grocery") == []
        r = paired.post(f"/light/v1/shopping/items/{row['id']}/uncheck", headers=_headers())
        assert r.json() == {"ok": True, "id": row["id"], "checked": False}
        assert [i["id"] for i in state_store.get_shopping_list("grocery")] == [row["id"]]

    @pytest.mark.parametrize(
        "item_id,status,error", [("999", 404, "not_found"), ("abc", 400, "bad_id"), ("-1", 400, "bad_id")]
    )
    def test_unknown_or_bad_ids(self, paired, item_id, status, error):
        for method, path in (
            ("post", f"/light/v1/shopping/items/{item_id}/check"),
            ("post", f"/light/v1/shopping/items/{item_id}/uncheck"),
            ("delete", f"/light/v1/shopping/items/{item_id}"),
        ):
            r = getattr(paired, method)(path, headers=_headers())
            assert r.status_code == status and r.json()["error"] == error, path

    def test_huge_id_is_bad_not_a_500(self, paired):
        r = paired.post("/light/v1/shopping/items/99999999999999999999/check", headers=_headers())
        assert r.status_code == 400

    def test_remove(self, paired):
        row = state_store.add_shopping_item("Eggs", "grocery")
        assert paired.delete(f"/light/v1/shopping/items/{row['id']}", headers=_headers()).json()["ok"] is True
        assert state_store.get_shopping_list(None, include_checked=True) == []

    def test_clear_checked_only_that_list(self, paired):
        a = state_store.add_shopping_item("Eggs", "grocery")
        b = state_store.add_shopping_item("Nails", "hardware")
        state_store.add_shopping_item("Milk", "grocery")
        state_store.check_shopping_item(a["id"], True)
        state_store.check_shopping_item(b["id"], True)
        r = paired.post("/light/v1/shopping/clear-checked", headers=_headers(), json={})
        assert r.json() == {"ok": True, "cleared": 1}
        left = state_store.get_shopping_list(None, include_checked=True)
        assert sorted(i["item"] for i in left) == ["Milk", "Nails"]

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b'{"list": "hardw', id="truncated-json"),
            pytest.param(b"[]", id="array"),
            pytest.param(b'"hardware"', id="string"),
        ],
    )
    def test_clear_with_a_garbled_body_clears_nothing(self, paired, content):
        a = state_store.add_shopping_item("Eggs", "grocery")
        state_store.check_shopping_item(a["id"], True)
        r = paired.post(
            "/light/v1/shopping/clear-checked",
            headers={**_headers(), "Content-Type": "application/json"},
            content=content,
        )
        assert r.status_code == 400 and r.json()["error"] == "bad_body"
        assert len(state_store.get_shopping_list("grocery", include_checked=True)) == 1

    def test_clear_with_no_body_is_the_grocery_list(self, paired):
        a = state_store.add_shopping_item("Eggs", "grocery")
        state_store.check_shopping_item(a["id"], True)
        assert paired.post("/light/v1/shopping/clear-checked", headers=_headers()).json()["cleared"] == 1


# ===========================================================================
# Logs + contract
# ===========================================================================


def test_item_text_never_logged(paired, caplog):
    caplog.set_level(logging.DEBUG)
    r = paired.post(
        "/light/v1/shopping/items",
        headers=_headers(),
        json={"item": SECRET_ITEM, "list": "Pharmacy run", "client_msg_id": "log-check-0001"},
    )
    item_id = r.json()["item"]["id"]
    paired.post(f"/light/v1/shopping/items/{item_id}/check", headers=_headers())
    paired.get("/light/v1/shopping?list=Pharmacy%20run", headers=_headers())
    paired.post("/light/v1/shopping/clear-checked", headers=_headers(), json={"list": "Pharmacy run"})
    paired.delete(f"/light/v1/shopping/items/{item_id}", headers=_headers())
    text = caplog.text
    assert "Zyrtec" not in text and "Pharmacy" not in text
    assert "[LIGHT] Shopping add from 0f8e7d6c" in text


@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        pytest.param("get", "/light/v1/shopping", {}, id="list"),
        pytest.param("post", "/light/v1/shopping/items", {"json": {"item": "eggs"}}, id="add"),
        pytest.param("post", "/light/v1/shopping/items/1/check", {}, id="check"),
        pytest.param("delete", "/light/v1/shopping/items/1", {}, id="remove"),
        pytest.param("post", "/light/v1/shopping/clear-checked", {}, id="clear"),
    ],
)
def test_database_errors_are_503_and_counted_never_logged_with_text(paired, monkeypatch, caplog, method, path, kwargs):
    import sqlite3

    def boom(*_a, **_k):
        raise sqlite3.OperationalError("database is locked: " + SECRET_ITEM)

    for name in (
        "get_shopping_list",
        "shopping_counts",
        "check_shopping_item",
        "remove_shopping_item",
        "clear_checked_items",
    ):
        monkeypatch.setattr(state_store, name, boom)
    action = path.rsplit("/", 1)[-1] if path.endswith("check") else {"get": "list", "delete": "remove"}.get(method)
    action = action or ("add" if path.endswith("items") else "clear")
    before = _count(action, "error")
    caplog.set_level(logging.DEBUG)
    r = getattr(paired, method)(path, headers=_headers(), **kwargs)
    assert r.status_code == 503 and r.json() == {"ok": False, "error": "server_error"}
    assert _count(action, "error") == before + 1
    assert "OperationalError" in caplog.text and "Zyrtec" not in caplog.text


def test_shopping_counts(tmp_db):
    state_store.add_shopping_item("a", "grocery")
    b = state_store.add_shopping_item("b", "grocery")
    c = state_store.add_shopping_item("c", "hardware")
    state_store.check_shopping_item(b["id"], True)
    state_store.check_shopping_item(c["id"], True)
    assert state_store.shopping_counts() == {"total": 3, "open_by_list": {"grocery": 1, "hardware": 0}}


def test_replay_scopes_devices_and_ttl(monkeypatch):
    light_replay.reset_for_tests()
    clock = [1000.0]
    monkeypatch.setattr(light_replay.time, "monotonic", lambda: clock[0])
    light_replay.put("a", DEVICE, "id-000001", {"n": 1})
    assert light_replay.get("a", DEVICE, "id-000001") == {"n": 1}
    assert light_replay.get("b", DEVICE, "id-000001") is None  # another route's ids
    assert light_replay.get("a", OTHER_DEVICE, "id-000001") is None  # another phone
    assert light_replay.get("a", DEVICE, None) is None
    clock[0] += light_replay.TTL_S + 1
    assert light_replay.get("a", DEVICE, "id-000001") is None
    light_replay.reset_for_tests()


def test_replay_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(light_replay, "MAX_ENTRIES", 3)
    light_replay.reset_for_tests()
    for i in range(5):
        light_replay.put("s", DEVICE, f"id-{i:06d}", {"n": i})
    assert light_replay.get("s", DEVICE, "id-000000") is None
    assert light_replay.get("s", DEVICE, "id-000004") == {"n": 4}
    light_replay.reset_for_tests()


CONTRACT_LIST = {
    "ok": True,
    "list": "grocery",
    "lists": [{"name": "grocery", "open": 1}, {"name": "hardware", "open": 1}],
    "items": [
        {"id": 2, "item": "Eggs", "amount": "1 dozen", "checked": False, "checked_at": None},
        {"id": 1, "item": "Milk", "amount": None, "checked": True, "checked_at": "2026-12-09T18:30:00"},
    ],
    "truncated": False,
}


def test_contract_list_shape(paired):
    """The literal jess-light's ShoppingContractTest decodes (keep the two in step)."""
    milk = state_store.add_shopping_item("Milk", "grocery")
    state_store.add_shopping_item("Eggs", "grocery", amount="1 dozen")
    state_store.add_shopping_item("Nails", "hardware")
    state_store.check_shopping_item(milk["id"], True)
    with state_store.get_db() as conn:
        conn.execute(
            "UPDATE shopping_list SET checked_at = ? WHERE id = ?",
            ((datetime.now() - timedelta(hours=1)).replace(microsecond=0).isoformat(), milk["id"]),
        )
    body = paired.get("/light/v1/shopping", headers=_headers()).json()
    assert set(body) == set(CONTRACT_LIST) and body["truncated"] is False
    assert body["lists"] == CONTRACT_LIST["lists"]
    for got, want in zip(body["items"], CONTRACT_LIST["items"], strict=True):
        assert set(got) == set(want)
        assert (got["item"], got["amount"], got["checked"]) == (want["item"], want["amount"], want["checked"])


def test_contract_add_and_errors(paired):
    added = paired.post("/light/v1/shopping/items", headers=_headers(), json={"item": "Eggs"}).json()
    assert set(added) == {"ok", "item", "duplicate"} and set(added["item"]) == set(CONTRACT_LIST["items"][0])
    tick = paired.post(f"/light/v1/shopping/items/{added['item']['id']}/check", headers=_headers()).json()
    assert set(tick) == {"ok", "id", "checked"}
    assert paired.post("/light/v1/shopping/clear-checked", headers=_headers()).json().keys() == {"ok", "cleared"}
    assert paired.post("/light/v1/shopping/items", headers=_headers(), json={}).json() == {
        "ok": False,
        "error": "bad_item",
    }
