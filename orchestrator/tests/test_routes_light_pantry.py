"""Light Phone Pantry tool (/light/v1/pantry): pairing + Pantry gates, the list
shape, used one / out (+ grocery list) / got more / still have it on each track
mode, add with merge + replay, limits, gone items, and that item names never
reach the logs.

``test_contract_*`` pin the exact JSON the jess-light Pantry tool decodes (its
``PantryContractTest`` uses the same literals)."""

from __future__ import annotations

import logging
import sqlite3
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import (
    light_auth,
    light_chat,
    light_push,
    light_shortcuts,
    routes_light,
    routes_light_pantry,
    shared,
    state_store,
)
from orchestrator import pantry_manager as pm
from orchestrator.config import settings
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL, PANTRY_EVENTS
from orchestrator.tests._helpers import metric_value

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
DEVICE = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
OTHER_DEVICE = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)
SECRET_ITEM = "Zyrtec chews"  # must never show up in a log line
BASE = "/light/v1/pantry"


def _headers(device: str = DEVICE) -> dict:
    return {"Authorization": f"Bearer {LIGHT}", "X-Light-Device": device}


def _reset():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    routes_light.reset_for_tests()
    routes_light_pantry.reset_for_tests()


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
    monkeypatch.setattr(shared, "PANTRY_ENABLED", True)
    monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
    _reset()
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light.router)
    app.include_router(routes_light_pantry.router)
    yield TestClient(app, client=EDGE_CLIENT)
    _reset()


def _approve(device: str = DEVICE) -> None:
    light_push.open_pairing(600)
    out = light_push.register_device(device, "Light - Pantry", "1.0.0", None)
    assert out["error"] is None and out["device"]["approved"]


@pytest.fixture
def paired(client):
    _approve()
    return client


def _count(action: str, result: str) -> float:
    return metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="pantry", action=action, result=result)


def _add(name, location="fridge", **kw):
    res = pm.add_item(name, location=location, **kw)
    assert res["ok"]
    return res["item"]


def _grocery() -> list:
    return [i["item"] for i in state_store.get_shopping_list("grocery")]


# ===========================================================================
# Gates
# ===========================================================================

ROUTES = [
    ("get", BASE),
    ("post", f"{BASE}/items"),
    ("post", f"{BASE}/items/1/use"),
    ("post", f"{BASE}/items/1/out"),
    ("post", f"{BASE}/items/1/more"),
    ("post", f"{BASE}/items/1/still-have"),
]


class TestGate:
    @pytest.mark.parametrize("method,path", ROUTES)
    def test_unregistered_and_pending_phones_get_409(self, client, method, path):
        kwargs = {"json": {"name": "eggs", "location": "fridge"}} if method == "post" else {}
        r = getattr(client, method)(path, headers=_headers(), **kwargs)
        assert r.status_code == 409 and r.json()["error"] == "not_registered"
        light_push.register_device(OTHER_DEVICE, "Light", "1.0.0", None)
        r = getattr(client, method)(path, headers=_headers(OTHER_DEVICE), **kwargs)
        assert r.status_code == 409 and r.json()["error"] == "not_approved"

    @pytest.mark.parametrize("method,path", ROUTES)
    def test_pantry_off_is_feature_off(self, paired, monkeypatch, method, path):
        monkeypatch.setattr(shared, "PANTRY_ENABLED", False)
        item = _add("Milk")
        path = path.replace("/1/", f"/{item['id']}/")
        kwargs = {"json": {"name": "eggs", "location": "fridge"}} if method == "post" else {}
        r = getattr(paired, method)(path, headers=_headers(), **kwargs)
        assert r.status_code == 404 and r.json()["error"] == "feature_off"
        # Nothing was changed while off.
        assert pm.get_item(item["id"])["level"] == "full"
        assert len(pm.list_items("all")) == 1

    def test_bridge_off_is_404(self, paired, monkeypatch):
        monkeypatch.setattr(settings, "light_enabled", False)
        assert paired.get(BASE, headers=_headers()).status_code == 404

    def test_api_token_opens_nothing(self, paired):
        r = paired.get(BASE, headers={"Authorization": f"Bearer {API}", "X-Light-Device": DEVICE})
        assert r.status_code == 401

    @pytest.mark.parametrize("on", [True, False])
    def test_device_advertises_pantry(self, client, monkeypatch, on):
        monkeypatch.setattr(shared, "PANTRY_ENABLED", on)
        light_push.open_pairing(600)
        r = client.post(
            "/light/v1/device",
            headers=_headers(),
            json={"name": "Light - Pantry", "app_version": "1.0.0", "push_endpoint": None},
        )
        assert r.status_code == 200 and r.json()["features"]["pantry"] is on


# ===========================================================================
# List
# ===========================================================================


class TestList:
    def test_empty(self, paired):
        body = paired.get(BASE, headers=_headers()).json()
        assert body["items"] == [] and body["truncated"] is False
        assert body["places"] == ["fridge", "freezer", "pantry", "spice_rack"]
        assert body["counts"] == {p: {"in": 0, "out": 0} for p in ("fridge", "freezer", "pantry", "spice_rack")}
        assert _count("list", "ok") >= 1

    def test_order_counts_and_gone_items_left_out(self, paired):
        _add("rice", "pantry")
        _add("cloves", "spice_rack")
        _add("Yogurt", "fridge")
        _add("apples", "fridge", qty=3)
        peas = _add("Peas", "freezer")
        pm.mark_out(peas["id"])
        gone = _add("Old salsa", "fridge")
        pm.update_item(gone["id"], {"status": "gone"})
        maybe = _add("Feta", "fridge")
        pm.update_item(maybe["id"], {"status": "probably_gone"})
        body = paired.get(BASE, headers=_headers()).json()
        # Places in order, names A-Z (case-insensitive) within a place.
        assert [(i["location"], i["name"]) for i in body["items"]] == [
            ("fridge", "Apples"),
            ("fridge", "Feta"),
            ("fridge", "Yogurt"),
            ("freezer", "Peas"),
            ("pantry", "Rice"),
            ("spice_rack", "Cloves"),
        ]
        assert body["counts"] == {
            "fridge": {"in": 3, "out": 0},
            "freezer": {"in": 0, "out": 1},
            "pantry": {"in": 1, "out": 0},
            "spice_rack": {"in": 1, "out": 0},
        }
        by_name = {i["name"]: i for i in body["items"]}
        assert by_name["Feta"]["maybe_gone"] is True and by_name["Yogurt"]["maybe_gone"] is False
        assert by_name["Peas"]["out"] is True

    def test_item_fields_per_track_mode(self, paired):
        _add("Eggs", qty=8)
        _add("Feta")
        _add("Cumin", "pantry", category="spice")
        items = {i["name"]: i for i in paired.get(BASE, headers=_headers()).json()["items"]}
        assert (items["Eggs"]["track"], items["Eggs"]["qty"], items["Eggs"]["level"]) == ("count", 8, None)
        assert isinstance(items["Eggs"]["qty"], int)
        assert (items["Feta"]["track"], items["Feta"]["qty"], items["Feta"]["level"]) == ("level", None, "full")
        assert (items["Cumin"]["track"], items["Cumin"]["level"]) == ("staple", "full")

    def test_fractional_count_stays_fractional(self, paired):
        _add("Lemons", qty=1.5)
        item = paired.get(BASE, headers=_headers()).json()["items"][0]
        assert item["qty"] == 1.5

    def test_answer_is_capped_and_says_so(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_pantry, "MAX_ITEMS", 2)
        for n in ("a1", "b2", "c3"):
            _add(n)
        body = paired.get(BASE, headers=_headers()).json()
        assert len(body["items"]) == 2 and body["truncated"] is True
        # Counts still cover everything.
        assert body["counts"]["fridge"]["in"] == 3


# ===========================================================================
# Item actions
# ===========================================================================


def _post(client, item_id, action, **kw):
    return client.post(f"{BASE}/items/{item_id}/{action}", headers=_headers(), **kw)


class TestUse:
    def test_count_goes_down_one(self, paired):
        eggs = _add("Eggs", qty=3)
        r = _post(paired, eggs["id"], "use", json={"client_msg_id": "use-000001"})
        assert r.status_code == 200
        assert r.json()["item"]["qty"] == 2 and r.json()["item"]["out"] is False
        assert pm.get_item(eggs["id"])["qty"] == 2

    def test_last_one_is_out(self, paired):
        eggs = _add("Eggs", qty=1)
        assert _post(paired, eggs["id"], "use").json()["item"]["out"] is True

    def test_level_steps_down_and_low_stays_low(self, paired):
        feta = _add("Feta")
        levels = [_post(paired, feta["id"], "use").json()["item"]["level"] for _ in range(3)]
        assert levels == ["half", "low", "low"]

    def test_staple_unchanged(self, paired):
        cumin = _add("Cumin", "pantry", category="spice")
        assert _post(paired, cumin["id"], "use").json()["item"]["level"] == "full"

    def test_used_on_maybe_gone_confirms_it(self, paired):
        feta = _add("Feta")
        pm.update_item(feta["id"], {"status": "probably_gone"})
        assert _post(paired, feta["id"], "use").json()["item"]["maybe_gone"] is False

    def test_retry_with_same_client_msg_id_takes_one(self, paired):
        eggs = _add("Eggs", qty=5)
        before = _count("use", "replay")
        first = _post(paired, eggs["id"], "use", json={"client_msg_id": "use-retry-01"}).json()
        again = _post(paired, eggs["id"], "use", json={"client_msg_id": "use-retry-01"}).json()
        assert first == again and pm.get_item(eggs["id"])["qty"] == 4
        assert _count("use", "replay") == before + 1
        # A new id is a new tap.
        _post(paired, eggs["id"], "use", json={"client_msg_id": "use-retry-02"})
        assert pm.get_item(eggs["id"])["qty"] == 3

    def test_replay_is_per_item_action_not_shared_with_more(self, paired):
        eggs = _add("Eggs", qty=5)
        _post(paired, eggs["id"], "use", json={"client_msg_id": "same-id-0001"})
        _post(paired, eggs["id"], "more", json={"client_msg_id": "same-id-0001"})
        assert pm.get_item(eggs["id"])["qty"] == 5

    def test_ledger_and_metric_source_is_light(self, paired):
        eggs = _add("Eggs", qty=5)
        before = metric_value(PANTRY_EVENTS, kind="consume", source="light")
        _post(paired, eggs["id"], "use")
        assert metric_value(PANTRY_EVENTS, kind="consume", source="light") == before + 1
        assert pm.get_events(eggs["id"])[0]["source"] == "light"


class TestOut:
    def test_out_and_onto_the_grocery_list_once(self, paired):
        milk = _add("Milk")
        r = _post(paired, milk["id"], "out")
        assert r.status_code == 200
        assert r.json()["item"]["out"] is True and r.json()["grocery"] == "added"
        assert _grocery() == ["Milk"]
        # Again (a retry, or out twice): still out, not listed twice.
        again = _post(paired, milk["id"], "out").json()
        assert again["grocery"] == "already" and _grocery() == ["Milk"]

    def test_already_on_the_list_in_other_case(self, paired):
        state_store.add_shopping_item("milk", "grocery")
        milk = _add("Milk")
        assert _post(paired, milk["id"], "out").json()["grocery"] == "already"
        assert _grocery() == ["milk"]

    def test_count_item_out_is_zero(self, paired):
        eggs = _add("Eggs", qty=6)
        body = _post(paired, eggs["id"], "out").json()
        assert body["item"]["qty"] == 0 and body["item"]["out"] is True

    def test_chat_tool_uses_the_same_grocery_rule(self, tmp_db):
        from orchestrator.tool_handlers import _handle_pantry

        _add("Milk")
        state_store.add_shopping_item("MILK", "grocery")
        assert "already on the grocery list" in _handle_pantry({"action": "out", "item": "milk"})
        assert _grocery() == ["MILK"]


class TestMore:
    def test_count_up_one_and_level_back_to_full(self, paired):
        eggs = _add("Eggs", qty=2)
        feta = _add("Feta")
        pm.mark_out(feta["id"])
        assert _post(paired, eggs["id"], "more").json()["item"]["qty"] == 3
        body = _post(paired, feta["id"], "more").json()
        assert body["item"]["level"] == "full" and body["item"]["out"] is False

    def test_out_staple_back_to_have(self, paired):
        cumin = _add("Cumin", "pantry", category="spice")
        pm.mark_out(cumin["id"])
        assert _post(paired, cumin["id"], "more").json()["item"]["out"] is False

    def test_restocks_that_row_and_logs_a_restock(self, paired):
        eggs = _add("Eggs", qty=2)
        _post(paired, eggs["id"], "more")
        assert len(pm.list_items("all")) == 1
        event = pm.get_events(eggs["id"])[0]
        assert (event["kind"], event["source"], event["note"]) == ("add", "light", "restock")

    def test_retry_with_same_client_msg_id_adds_one(self, paired):
        eggs = _add("Eggs", qty=2)
        for _ in range(2):
            _post(paired, eggs["id"], "more", json={"client_msg_id": "more-retry-1"})
        assert pm.get_item(eggs["id"])["qty"] == 3


class TestStillHave:
    def test_maybe_gone_is_confirmed(self, paired):
        feta = _add("Feta")
        pm.update_item(feta["id"], {"level": "half"})
        pm.update_item(feta["id"], {"status": "probably_gone"})
        body = _post(paired, feta["id"], "still-have").json()
        assert body["item"]["maybe_gone"] is False and body["item"]["level"] == "half"
        assert pm.get_item(feta["id"])["status"] == "active"

    def test_on_an_active_item_is_harmless(self, paired):
        eggs = _add("Eggs", qty=4)
        assert _post(paired, eggs["id"], "still-have").json()["item"]["qty"] == 4


class TestItemErrors:
    @pytest.mark.parametrize("action", ["use", "out", "more", "still-have"])
    def test_unknown_id_is_not_found(self, paired, action):
        r = _post(paired, 99999, action)
        assert r.status_code == 404 and r.json()["error"] == "not_found"

    @pytest.mark.parametrize("action", ["use", "out", "more", "still-have"])
    def test_gone_item_is_not_found_and_stays_gone(self, paired, action):
        salsa = _add("Salsa")
        pm.update_item(salsa["id"], {"status": "gone"})
        r = _post(paired, salsa["id"], action)
        assert r.status_code == 404 and r.json()["error"] == "not_found"
        assert pm.get_item(salsa["id"])["status"] == "gone"
        assert _grocery() == []

    @pytest.mark.parametrize("raw", ["abc", "-1", "1.5", "1234567890123"])
    def test_bad_ids(self, paired, raw):
        r = _post(paired, raw, "use")
        assert r.status_code == 400 and r.json()["error"] == "bad_id"

    @pytest.mark.parametrize(
        "body,error",
        [
            (b"not json", "bad_body"),
            (b"[1]", "bad_body"),
            (b'{"client_msg_id": "short"}', "bad_client_msg_id"),
            (b'{"client_msg_id": 12345678}', "bad_client_msg_id"),
        ],
    )
    def test_bad_bodies_on_replayable_actions(self, paired, body, error):
        eggs = _add("Eggs", qty=3)
        r = paired.post(f"{BASE}/items/{eggs['id']}/use", headers=_headers(), content=body)
        assert r.status_code == 400 and r.json()["error"] == error
        assert pm.get_item(eggs["id"])["qty"] == 3


# ===========================================================================
# Add
# ===========================================================================


def _new(client, **body):
    return client.post(f"{BASE}/items", headers=_headers(), json=body)


class TestAdd:
    def test_new_level_item(self, paired):
        r = _new(paired, name="lemon curd", location="fridge")
        assert r.status_code == 200
        body = r.json()
        assert body["merged"] is False
        assert (body["item"]["name"], body["item"]["track"], body["item"]["level"]) == ("Lemon curd", "level", "full")
        assert pm.get_item(body["item"]["id"])["source"] == "light"

    def test_with_qty_is_counted(self, paired):
        body = _new(paired, name="eggs", location="fridge", qty=6).json()
        assert (body["item"]["track"], body["item"]["qty"]) == ("count", 6)

    def test_same_name_same_place_restocks(self, paired):
        eggs = _add("Eggs", qty=2)
        before = _count("add", "merged")
        body = _new(paired, name="eggs", location="fridge", qty=6).json()
        assert body["merged"] is True and body["item"]["id"] == eggs["id"] and body["item"]["qty"] == 8
        assert _count("add", "merged") == before + 1

    def test_same_name_other_place_is_a_new_item(self, paired):
        _add("Peas", "fridge")
        body = _new(paired, name="peas", location="freezer").json()
        assert body["merged"] is False and len(pm.list_items("all")) == 2

    def test_retry_with_same_client_msg_id_adds_once(self, paired):
        for _ in range(2):
            body = _new(paired, name="eggs", location="fridge", qty=6, client_msg_id="add-retry-01").json()
        assert body["item"]["qty"] == 6 and pm.list_items("all")[0]["qty"] == 6

    @pytest.mark.parametrize(
        "body,error",
        [
            ({"location": "fridge"}, "bad_name"),
            ({"name": "", "location": "fridge"}, "bad_name"),
            ({"name": "<>{}", "location": "fridge"}, "bad_name"),
            ({"name": 12, "location": "fridge"}, "bad_name"),
            ({"name": "x" * 201, "location": "fridge"}, "bad_name"),
            ({"name": "eggs"}, "bad_location"),
            ({"name": "eggs", "location": "garage"}, "bad_location"),
            ({"name": "eggs", "location": "fridge", "qty": "lots"}, "bad_qty"),
            ({"name": "eggs", "location": "fridge", "qty": 0}, "bad_qty"),
            ({"name": "eggs", "location": "fridge", "qty": -2}, "bad_qty"),
            ({"name": "eggs", "location": "fridge", "client_msg_id": "x"}, "bad_client_msg_id"),
        ],
    )
    def test_bad_bodies(self, paired, body, error):
        r = _new(paired, **body)
        assert r.status_code == 400 and r.json()["error"] == error
        assert pm.list_items("all") == []

    def test_huge_qty_is_bad_not_a_500(self, paired):
        body = b'{"name":"eggs","location":"fridge","qty":1' + b"0" * 400 + b"}"
        r = paired.post(f"{BASE}/items", headers={**_headers(), "Content-Type": "application/json"}, content=body)
        assert r.status_code == 400 and r.json()["error"] == "bad_qty"

    def test_not_a_json_object(self, paired):
        r = paired.post(f"{BASE}/items", headers=_headers(), content=b"[]")
        assert r.status_code == 400 and r.json()["error"] == "bad_body"

    def test_markup_is_cleaned_from_names(self, paired):
        body = _new(paired, name="{oat} <milk>", location="fridge").json()
        assert body["item"]["name"] == "Oat milk"

    def test_cap_refuses_new_items_but_still_restocks(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_pantry, "MAX_PHONE_ITEMS", 2)
        _add("Eggs", qty=1)
        _add("Feta")
        r = _new(paired, name="lemons", location="fridge")
        assert r.status_code == 409 and r.json() == {"ok": False, "error": "pantry_full", "max_items": 2}
        assert _new(paired, name="eggs", location="fridge").json()["merged"] is True
        # Gone items don't count.
        pm.update_item(pm.list_items("all")[1]["id"], {"status": "gone"})
        assert _new(paired, name="lemons", location="fridge").status_code == 200

    def test_a_refused_add_is_not_replayed(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_pantry, "MAX_PHONE_ITEMS", 0)
        assert _new(paired, name="eggs", location="fridge", client_msg_id="add-refused1").status_code == 409
        monkeypatch.setattr(routes_light_pantry, "MAX_PHONE_ITEMS", 10)
        assert _new(paired, name="eggs", location="fridge", client_msg_id="add-refused1").status_code == 200


# ===========================================================================
# Writes that change nothing, grocery caps, replay per item, concurrency
# ===========================================================================


def _events() -> int:
    with state_store.get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM pantry_events").fetchone()[0]


class TestNoOpWrites:
    @pytest.mark.parametrize(
        "kw,action",
        [
            ({"qty": 0}, "use"),
            ({"level": "low"}, "use"),
            ({"category": "spice"}, "use"),
            ({}, "more"),  # a level item already full
            ({}, "still-have"),
            ({"level": "out"}, "out"),
            ({"qty": 0}, "out"),
        ],
    )
    def test_writes_no_ledger_row_and_answers_the_item(self, paired, kw, action):
        item = _add("Thing", **kw)
        before = _events()
        r = _post(paired, item["id"], action)
        assert r.status_code == 200 and r.json()["item"]["id"] == item["id"]
        assert _events() == before

    def test_a_no_op_tap_still_resets_the_decay_clock(self, paired):
        milk = _add("Milk", level="low")
        with state_store.get_db() as conn:
            conn.execute(
                "UPDATE pantry_items SET last_confirmed_at = '2026-01-01T00:00:00' WHERE id = ?", (milk["id"],)
            )
        before = _events()
        _post(paired, milk["id"], "use")
        assert pm.get_item(milk["id"])["last_confirmed_at"] > "2026-06-01"
        assert _events() == before

    def test_out_again_still_puts_it_on_the_grocery_list(self, paired):
        milk = _add("Milk", level="out")
        assert _post(paired, milk["id"], "out").json()["grocery"] == "added"
        assert _grocery() == ["Milk"]

    def test_count_at_the_cap_stays(self, paired):
        eggs = _add("Eggs", qty=pm.MAX_QTY)
        before = _events()
        assert _post(paired, eggs["id"], "more").json()["item"]["qty"] == pm.MAX_QTY
        assert _events() == before

    def test_maybe_gone_is_a_real_change(self, paired):
        feta = _add("Feta", level="low")
        pm.update_item(feta["id"], {"status": "probably_gone"})
        before = _events()
        assert _post(paired, feta["id"], "use").json()["item"]["maybe_gone"] is False
        assert _events() == before + 1


class TestGroceryCaps:
    def test_full_grocery_list_is_said_and_the_item_still_out(self, paired, monkeypatch):
        from orchestrator import routes_light_shopping

        monkeypatch.setattr(routes_light_shopping, "MAX_OPEN_ITEMS", 1)
        state_store.add_shopping_item("Bread", "grocery")
        milk = _add("Milk")
        body = _post(paired, milk["id"], "out").json()
        assert body["grocery"] == "full" and body["item"]["out"] is True
        assert _grocery() == ["Bread"]

    def test_row_cap_counts_ticked_rows(self, paired, monkeypatch):
        from orchestrator import routes_light_shopping

        monkeypatch.setattr(routes_light_shopping, "MAX_ROWS", 1)
        bread = state_store.add_shopping_item("Bread", "grocery")
        state_store.check_shopping_item(bread["id"], True)
        assert _post(paired, _add("Milk")["id"], "out").json()["grocery"] == "full"


def test_replay_id_reused_on_another_item_is_a_new_tap(paired):
    eggs = _add("Eggs", qty=5)
    rolls = _add("Rolls", qty=5)
    _post(paired, eggs["id"], "use", json={"client_msg_id": "reused-id-01"})
    body = _post(paired, rolls["id"], "use", json={"client_msg_id": "reused-id-01"}).json()
    assert body["item"]["id"] == rolls["id"]
    assert (pm.get_item(eggs["id"])["qty"], pm.get_item(rolls["id"])["qty"]) == (4, 4)


async def _two_at_once(monkeypatch, fn_name, path, json_body):
    """Send the same request twice, the second while the first is still in pantry_manager."""
    import asyncio
    import time

    import httpx

    import orchestrator.orchestrator as orch

    real = getattr(pm, fn_name)

    def slow(*a, **k):
        time.sleep(0.3)
        return real(*a, **k)

    monkeypatch.setattr(pm, fn_name, slow)
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light_pantry.router)
    transport = httpx.ASGITransport(app=app, client=EDGE_CLIENT)
    async with httpx.AsyncClient(transport=transport, base_url="http://edge") as ac:
        return await asyncio.gather(
            ac.post(path, headers=_headers(), json=json_body), ac.post(path, headers=_headers(), json=json_body)
        )


async def test_a_retry_during_the_first_request_gets_its_answer(paired, monkeypatch):
    eggs = _add("Eggs", qty=5)
    replays = _count("use", "replay")
    first, second = await _two_at_once(
        monkeypatch, "consume_item", f"{BASE}/items/{eggs['id']}/use", {"client_msg_id": "overlap-0001"}
    )
    assert first.status_code == second.status_code == 200 and first.json() == second.json()
    assert pm.get_item(eggs["id"])["qty"] == 4
    assert _count("use", "replay") == replays + 1


async def test_an_add_retry_during_the_first_adds_once(paired, monkeypatch):
    first, second = await _two_at_once(
        monkeypatch,
        "add_item",
        f"{BASE}/items",
        {"name": "eggs", "location": "fridge", "qty": 6, "client_msg_id": "overlap-add1"},
    )
    assert first.json() == second.json()
    assert [(i["name"], i["qty"]) for i in pm.list_items("all")] == [("Eggs", 6)]


async def test_two_taps_at_once_both_count(paired, monkeypatch):
    """Two different taps at once: without the write lock both read 5 and both write 4."""
    import asyncio
    import time

    import httpx

    import orchestrator.orchestrator as orch

    eggs = _add("Eggs", qty=5)
    real_row = pm._row

    def slow_row(conn, item_id):
        row = real_row(conn, item_id)
        time.sleep(0.2)  # between consume_item's read and its UPDATE
        return row

    monkeypatch.setattr(pm, "_row", slow_row)
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light_pantry.router)
    transport = httpx.ASGITransport(app=app, client=EDGE_CLIENT)
    async with httpx.AsyncClient(transport=transport, base_url="http://edge") as ac:
        await asyncio.gather(
            *(
                ac.post(f"{BASE}/items/{eggs['id']}/use", headers=_headers(), json={"client_msg_id": f"tap-{n:08d}"})
                for n in range(2)
            )
        )
    assert pm.get_item(eggs["id"])["qty"] == 3


# ===========================================================================
# Daily write limit per phone
# ===========================================================================


class TestDailyLimit:
    @pytest.fixture
    def limit(self, paired, monkeypatch):
        """A limit of 3 on a fixed day; returns a setter to move the day."""
        day = {"today": date(2026, 12, 11)}
        monkeypatch.setattr(routes_light_pantry, "DAILY_WRITE_LIMIT", 3)
        monkeypatch.setattr(routes_light_pantry, "_today", lambda: day["today"])
        return day

    def test_writes_past_the_limit_are_refused_and_change_nothing(self, paired, limit):
        eggs = _add("Eggs", qty=10)
        before = _count("use", "daily_limit")
        for n in range(3):
            assert _post(paired, eggs["id"], "use", json={"client_msg_id": f"use-{n:06d}"}).status_code == 200
        r = _post(paired, eggs["id"], "use", json={"client_msg_id": "use-000009"})
        assert r.status_code == 409
        assert r.json() == {"ok": False, "error": "daily_limit", "max_writes": 3}
        assert pm.get_item(eggs["id"])["qty"] == 7
        assert _count("use", "daily_limit") == before + 1
        # Reading still works.
        assert paired.get(BASE, headers=_headers()).status_code == 200

    def test_every_write_kind_counts_toward_one_limit(self, paired, limit, monkeypatch):
        monkeypatch.setattr(routes_light_pantry, "DAILY_WRITE_LIMIT", 5)
        eggs, feta = _add("Eggs", qty=4), _add("Feta")
        pm.update_item(feta["id"], {"status": "probably_gone"})
        assert _post(paired, eggs["id"], "use").status_code == 200
        assert _post(paired, eggs["id"], "more").status_code == 200
        assert _post(paired, feta["id"], "still-have").status_code == 200
        assert _post(paired, feta["id"], "out").status_code == 200
        add = {"name": "Lemons", "location": "fridge", "client_msg_id": "add-000001"}
        assert paired.post(f"{BASE}/items", headers=_headers(), json=add).status_code == 200
        before = _count("add", "daily_limit")
        add2 = {"name": "Limes", "location": "fridge", "client_msg_id": "add-000002"}
        r = paired.post(f"{BASE}/items", headers=_headers(), json=add2)
        assert (r.status_code, r.json()["error"]) == (409, "daily_limit")
        assert _count("add", "daily_limit") == before + 1
        assert not pm.would_merge("Limes", "fridge")
        assert _post(paired, eggs["id"], "out").json()["error"] == "daily_limit"

    def test_a_retry_is_free(self, paired, limit, monkeypatch):
        monkeypatch.setattr(routes_light_pantry, "DAILY_WRITE_LIMIT", 1)
        eggs = _add("Eggs", qty=5)
        first = _post(paired, eggs["id"], "use", json={"client_msg_id": "use-000001"})
        retry = _post(paired, eggs["id"], "use", json={"client_msg_id": "use-000001"})
        assert retry.status_code == 200 and retry.json() == first.json()
        assert _post(paired, eggs["id"], "use", json={"client_msg_id": "use-000002"}).status_code == 409
        assert pm.get_item(eggs["id"])["qty"] == 4

    def test_the_limit_is_per_phone(self, paired, limit, monkeypatch):
        monkeypatch.setattr(routes_light_pantry, "DAILY_WRITE_LIMIT", 1)
        _approve(OTHER_DEVICE)
        eggs = _add("Eggs", qty=5)
        assert _post(paired, eggs["id"], "use").status_code == 200
        assert _post(paired, eggs["id"], "use").status_code == 409
        other = paired.post(f"{BASE}/items/{eggs['id']}/use", headers=_headers(OTHER_DEVICE))
        assert other.status_code == 200 and other.json()["item"]["qty"] == 3

    def test_a_new_day_starts_over_and_warns_again(self, paired, limit, caplog):
        eggs = _add("Eggs", qty=20)
        caplog.set_level(logging.WARNING)
        for day in (date(2026, 12, 11), date(2026, 12, 12)):
            limit["today"] = day
            for _ in range(3):
                assert _post(paired, eggs["id"], "use").status_code == 200
            assert _post(paired, eggs["id"], "use").status_code == 409
        warnings = [r for r in caplog.records if "daily limit" in r.getMessage()]
        assert len(warnings) == 2
        assert pm.get_item(eggs["id"])["qty"] == 14

    def test_first_refusal_of_the_day_logs_one_warning_without_names(self, paired, limit, caplog):
        item = _add(SECRET_ITEM, qty=10)
        for _ in range(3):
            _post(paired, item["id"], "use")
        caplog.set_level(logging.DEBUG)
        for _ in range(3):
            assert _post(paired, item["id"], "use").status_code == 409
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "daily limit" in r.getMessage()]
        assert len(warnings) == 1 and DEVICE[:8] in warnings[0].getMessage()
        assert SECRET_ITEM not in caplog.text and SECRET_ITEM.lower() not in caplog.text.lower()

    def test_refusals_never_reach_the_database(self, paired, limit, monkeypatch):
        eggs = _add("Eggs", qty=10)
        for _ in range(3):
            _post(paired, eggs["id"], "use")

        def boom(*_a, **_k):
            raise AssertionError("a refused write ran")

        monkeypatch.setattr(routes_light_pantry, "_use", boom)
        monkeypatch.setattr(routes_light_pantry, "_add", boom)
        assert _post(paired, eggs["id"], "use").status_code == 409
        add = {"name": "Lemons", "location": "fridge", "client_msg_id": "add-000001"}
        assert paired.post(f"{BASE}/items", headers=_headers(), json=add).status_code == 409

    def test_old_days_are_dropped_from_memory_but_today_is_kept(self, paired, limit):
        for n in range(40):
            routes_light_pantry._spent[f"old-{n}"] = (date(2026, 12, 1), 5)
        routes_light_pantry._spent[OTHER_DEVICE] = (date(2026, 12, 11), 2)
        eggs = _add("Eggs", qty=10)
        assert _post(paired, eggs["id"], "use").status_code == 200
        assert routes_light_pantry._spent == {
            OTHER_DEVICE: (date(2026, 12, 11), 2),
            DEVICE: (date(2026, 12, 11), 1),
        }


def test_contract_daily_limit(paired, monkeypatch):
    """The exact refusal the jess-light Pantry tool decodes (PantryContractTest)."""
    monkeypatch.setattr(routes_light_pantry, "_today", lambda: date(2026, 12, 11))
    eggs = _add("Eggs", qty=10)
    routes_light_pantry._spent[DEVICE] = (routes_light_pantry._today(), routes_light_pantry.DAILY_WRITE_LIMIT)
    r = _post(paired, eggs["id"], "use")
    assert r.status_code == 409
    assert r.json() == {"ok": False, "error": "daily_limit", "max_writes": 1000}


# ===========================================================================
# Logs, errors
# ===========================================================================


def test_item_names_never_logged(paired, caplog):
    caplog.set_level(logging.DEBUG)
    item = _new(paired, name=SECRET_ITEM, location="pantry", client_msg_id="log-check-01").json()["item"]
    for action in ("use", "more", "out", "still-have"):
        _post(paired, item["id"], action)
    paired.get(BASE, headers=_headers())
    text = caplog.text
    assert "Zyrtec" not in text and "zyrtec" not in text.lower()
    assert f"item {item['id']}" in text  # the id is what the log carries


@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("get", BASE, {}),
        ("post", f"{BASE}/items", {"json": {"name": SECRET_ITEM, "location": "fridge"}}),
        ("post", f"{BASE}/items/1/use", {}),
        ("post", f"{BASE}/items/1/out", {}),
    ],
)
def test_database_errors_are_503_and_counted_never_logged_with_text(paired, monkeypatch, caplog, method, path, kwargs):
    def boom(*_a, **_k):
        raise sqlite3.OperationalError(f"disk I/O error near {SECRET_ITEM}")

    monkeypatch.setattr(pm, "list_items", boom)
    monkeypatch.setattr(pm, "get_item", boom)
    monkeypatch.setattr(pm, "count_live_items", boom)
    action = {"get": "list"}.get(method) or ("add" if path.endswith("/items") else path.rsplit("/", 1)[1])
    before = _count(action, "error")
    caplog.set_level(logging.DEBUG)
    r = getattr(paired, method)(path, headers=_headers(), **kwargs)
    assert r.status_code == 503 and r.json()["error"] == "server_error"
    assert _count(action, "error") == before + 1
    assert "OperationalError" in caplog.text and "Zyrtec" not in caplog.text


# ===========================================================================
# Contract (jess-light PantryContractTest decodes these literals)
# ===========================================================================

# Since the spice rack (2026-12): four places. Pantry 1.0.0's PantryContractTest
# still pins the three-place literal it was built with (it decodes this one too:
# a longer list, one more count, a location string); 1.0.1 takes this one.
CONTRACT_LIST = {
    "ok": True,
    "places": ["fridge", "freezer", "pantry", "spice_rack"],
    "counts": {
        "fridge": {"in": 2, "out": 0},
        "freezer": {"in": 0, "out": 1},
        "pantry": {"in": 0, "out": 0},
        "spice_rack": {"in": 1, "out": 0},
    },
    "items": [
        {
            "id": 1,
            "name": "Eggs",
            "location": "fridge",
            "track": "count",
            "qty": 8,
            "level": None,
            "out": False,
            "maybe_gone": False,
        },
        {
            "id": 2,
            "name": "Feta",
            "location": "fridge",
            "track": "level",
            "qty": None,
            "level": "half",
            "out": False,
            "maybe_gone": True,
        },
        {
            "id": 3,
            "name": "Peas",
            "location": "freezer",
            "track": "level",
            "qty": None,
            "level": "out",
            "out": True,
            "maybe_gone": False,
        },
        {
            "id": 4,
            "name": "Cumin",
            "location": "spice_rack",
            "track": "staple",
            "qty": None,
            "level": "full",
            "out": False,
            "maybe_gone": False,
        },
    ],
    "truncated": False,
}


def test_contract_list_shape(paired):
    """The literal jess-light's PantryContractTest decodes (keep the two in step)."""
    _add("Eggs", qty=8)
    feta = _add("Feta")
    pm.update_item(feta["id"], {"level": "half"})
    pm.update_item(feta["id"], {"status": "probably_gone"})
    peas = _add("Peas", "freezer")
    pm.mark_out(peas["id"])
    _add("Cumin", "spice_rack", category="spice")
    body = paired.get(BASE, headers=_headers()).json()
    assert body == CONTRACT_LIST


def test_contract_actions(paired):
    eggs = _add("Eggs", qty=8)
    used = _post(paired, eggs["id"], "use").json()
    assert set(used) == {"ok", "item"} and set(used["item"]) == set(CONTRACT_LIST["items"][0])
    out = _post(paired, eggs["id"], "out").json()
    assert set(out) == {"ok", "item", "grocery"} and out["grocery"] == "added"
    assert set(_post(paired, eggs["id"], "more").json()) == {"ok", "item"}
    assert set(_post(paired, eggs["id"], "still-have").json()) == {"ok", "item"}
    added = _new(paired, name="Feta", location="fridge").json()
    assert set(added) == {"ok", "item", "merged"}
    assert _new(paired, name="Feta").json() == {"ok": False, "error": "bad_location"}
    assert _new(paired, name="Feta", location="spice rack").json() == {"ok": False, "error": "bad_location"}
    assert _new(paired, name="Cloves", location="spice_rack").json()["item"]["location"] == "spice_rack"
    assert _post(paired, 99999, "use").json() == {"ok": False, "error": "not_found"}


def test_contract_grocery_full(paired, monkeypatch):
    """The third grocery answer jess-light's PantryLogic.note handles ("full")."""
    from orchestrator import routes_light_shopping

    monkeypatch.setattr(routes_light_shopping, "MAX_OPEN_ITEMS", 0)
    milk = _add("Milk")
    assert _post(paired, milk["id"], "out").json()["grocery"] == "full"
    assert _post(paired, milk["id"], "out").json()["grocery"] == "full"  # out again: still not listed


def test_a_no_op_on_an_item_gone_meanwhile_is_not_found(paired, monkeypatch):
    feta = _add("Feta", level="low")
    real = pm.confirm_item

    def gone_first(item_id):
        pm.update_item(item_id, {"status": "gone"})
        return real(item_id)

    monkeypatch.setattr(pm, "confirm_item", gone_first)
    r = _post(paired, feta["id"], "use")
    assert r.status_code == 404 and r.json()["error"] == "not_found"
