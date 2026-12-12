"""Light Phone Budget tool (/light/v1/budget): the per-tool lock, the view built
from the sync's snapshot, adding a purchase (validation, replay, rate limit,
how writer outcomes map to status codes), and that no payee, category,
account or amount reaches the logs.

``test_contract_*`` pin the exact JSON the jess-light Budget tool decodes (its
``BudgetContractTest`` uses the same literals)."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import (
    actual_client,
    actual_writer,
    finance_manager,
    light_auth,
    light_chat,
    light_push,
    light_replay,
    light_shortcuts,
    routes_light,
    routes_light_budget,
)
from orchestrator.actual_client import ActualAccount, ActualCategory, ActualSnapshot, ActualTransaction
from orchestrator.config import settings
from orchestrator.metrics import ACTUAL_WRITES_TOTAL, LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.tests._helpers import metric_value

API = "test-api-token-0123456789-abcdefghij"  # nosec B105 — test-only constants
LIGHT = "light-token-0123456789-abcdefghijklmnop"  # nosec B105
BUDGET_DEVICE = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
SHOPPING_DEVICE = "1f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
OLD_DEVICE = "2f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
EDGE_CLIENT = ("10.213.251.4", 40000)
SECRET_PAYEE = "Dr Vasquez Psychiatry"  # must never show up in a log line
SECRET_CATEGORY = "Therapy copays"
SECRET_ACCOUNT = "Joint checking"
REAL_KICK = routes_light_budget._kick_sync  # the fixture stubs it; some tests put it back


def _headers(device: str = BUDGET_DEVICE) -> dict:
    return {"Authorization": f"Bearer {LIGHT}", "X-Light-Device": device}


def _today() -> dt.date:
    return dt.datetime.now(ZoneInfo(settings.tz)).date()


def _snapshot() -> ActualSnapshot:
    return ActualSnapshot(
        budget_name="Home",
        window_start="2026-10-01",
        categories=[
            ActualCategory(
                "Groceries", "Everyday", False, False, Decimal("400"), Decimal("257.5"), Decimal("142.5"), id="cat-food"
            ),
            ActualCategory(
                SECRET_CATEGORY, "Health", False, False, Decimal("60"), Decimal("72"), Decimal("-12"), id="cat-health"
            ),
            ActualCategory("Paycheck", "Income", True, False, id="cat-pay"),
            ActualCategory("Old stuff", "Everyday", False, True, id="cat-hidden"),
        ],
        accounts=[
            ActualAccount("acct-chk", SECRET_ACCOUNT, False, False, Decimal("1234.56")),
            ActualAccount("acct-old", "Closed card", False, True, Decimal("0")),
            ActualAccount("acct-inv", "Brokerage", True, False, Decimal("5000")),
        ],
        transactions=[
            ActualTransaction(
                "t2",
                "2026-12-10",
                Decimal("-12.5"),
                "Starbucks",
                "Groceries",
                "Everyday",
                "a note",
                account=SECRET_ACCOUNT,
                category_id="cat-food",
                account_id="acct-chk",
            ),
            ActualTransaction(
                "t1",
                "2026-12-09",
                Decimal("-72"),
                SECRET_PAYEE,
                SECRET_CATEGORY,
                "Health",
                "",
                account=SECRET_ACCOUNT,
                category_id="cat-health",
                account_id="acct-chk",
            ),
            ActualTransaction(
                "t0",
                "2026-12-08",
                Decimal("-3"),
                "starbucks",
                "Groceries",
                "Everyday",
                "",
                account=SECRET_ACCOUNT,
                category_id="cat-food",
                account_id="acct-chk",
            ),
        ],
    )


def _reset():
    light_auth.reset_for_tests()
    light_push.reset_for_tests()
    light_chat.reset_for_tests()
    light_shortcuts.reset_for_tests()
    light_replay.reset_for_tests()
    routes_light.reset_for_tests()
    routes_light_budget.reset_for_tests()


class FakeWriter:
    def __init__(self):
        self.calls = []
        self.outcome = None  # an exception to raise, or None

    async def __call__(self, **kw):
        self.calls.append(kw)
        if self.outcome is not None:
            raise self.outcome
        return actual_writer.WriteResult(id=f"txn-{len(self.calls):04d}-abcdef", duplicate=len(self.calls) > 99)


@pytest.fixture
def client(tmp_db, monkeypatch):
    import orchestrator.orchestrator as orch

    for name, value in (
        ("light_enabled", True),
        ("light_token", LIGHT),
        ("light_previous_token", ""),
        ("light_edge_subnet", "10.213.251.0/29"),
        ("light_edge_address", "10.213.251.2"),
        ("api_token", API),
        ("light_budget_enabled", True),
        ("actual_write_enabled", True),
        ("actual_server_url", "http://actual-budget:5006"),
        ("actual_password", "p"),
        ("actual_budget_file", "Home"),
    ):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(orch, "API_TOKEN", API)
    monkeypatch.setattr(light_push, "fire_wake", lambda reason, device_id=None: None)
    monkeypatch.setattr(finance_manager, "_category_cache", (time.monotonic(), _snapshot()))
    kicks = []
    monkeypatch.setattr(routes_light_budget, "_kick_sync", lambda: kicks.append(1))
    writer = FakeWriter()
    monkeypatch.setattr(actual_writer, "add_transaction_async", writer)
    _reset()
    app = FastAPI()
    app.add_middleware(orch.BearerAuthMiddleware)
    app.include_router(routes_light.router)
    app.include_router(routes_light_budget.router)
    tc = TestClient(app, client=EDGE_CLIENT)
    tc.writer = writer  # type: ignore[attr-defined]
    tc.kicks = kicks  # type: ignore[attr-defined]
    yield tc
    _reset()


def _register(device: str, tool, name: str = "Light - Budget") -> dict:
    light_push.open_pairing(600)
    return light_push.register_device(device, name, "1.0.0", None, tool)


@pytest.fixture
def paired(client):
    out = _register(BUDGET_DEVICE, "budget")
    # A pairing window never approves the Budget app: the owner approves it explicitly.
    assert out["error"] is None and not out["device"]["approved"]
    assert light_push.approve_device(BUDGET_DEVICE)
    return client


def _count(action: str, result: str) -> float:
    return metric_value(LIGHT_TOOL_ACTIONS_TOTAL, tool="budget", action=action, result=result)


def _body(**over) -> dict:
    body = {
        "account_id": "acct-chk",
        "category_id": "cat-food",
        "payee": "Starbucks",
        "amount_cents": -1250,
        "date": _today().isoformat(),
        "client_msg_id": "budget-add-0001",
    }
    body.update(over)
    return body


# ===========================================================================
# The per-tool lock (light_push)
# ===========================================================================


class TestToolLock:
    def test_first_registration_records_the_tool(self, client):
        _register(BUDGET_DEVICE, "budget")
        assert light_push.device_tool(BUDGET_DEVICE) == "budget"
        assert light_push.get_device(BUDGET_DEVICE)["tool"] == "budget"

    def test_a_different_tool_later_is_refused(self, client):
        _register(SHOPPING_DEVICE, "shopping", "Light - Shopping")
        out = light_push.register_device(SHOPPING_DEVICE, "Light - Shopping", "1.1.0", None, "budget")
        assert out["error"] == "tool_mismatch"
        assert light_push.device_tool(SHOPPING_DEVICE) == "shopping"

    def test_same_tool_or_none_reregisters_fine(self, client):
        _register(BUDGET_DEVICE, "budget")
        assert light_push.register_device(BUDGET_DEVICE, "Light - Budget", "1.0.1", None, "budget")["error"] is None
        assert light_push.register_device(BUDGET_DEVICE, "Light - Budget", "1.0.1", None, None)["error"] is None
        assert light_push.device_tool(BUDGET_DEVICE) == "budget"

    def test_an_old_pairing_never_takes_on_a_tool(self, client):
        """Registered before the field: it can't become the Budget app by declaring it later."""
        _register(OLD_DEVICE, None, "Light - Shopping")
        out = light_push.register_device(OLD_DEVICE, "Light - Shopping", "1.1.0", None, "budget")
        assert out["error"] is None
        assert light_push.device_tool(OLD_DEVICE) == ""

    def test_comms_registers_but_a_window_never_approves_it(self, client):
        """The Comms app (jess-light comms/) is a known tool, and a locked one, like Budget."""
        out = _register(SHOPPING_DEVICE, "comms", "Light - Comms")
        assert out["error"] is None and not out["device"]["approved"]
        assert light_push.device_tool(SHOPPING_DEVICE) == "comms"
        assert light_push.approve_device(SHOPPING_DEVICE)

    @pytest.mark.parametrize("tool", ["Budget", "admin", 3, ["budget"], "budget ", "x" * 17, "Comms", "messages"])
    def test_unknown_tools_refused(self, client, tool):
        assert _register(BUDGET_DEVICE, tool)["error"] == "bad_tool"
        assert light_push.get_device(BUDGET_DEVICE) is None

    def test_post_device_maps_tool_mismatch_to_409(self, client):
        _register(SHOPPING_DEVICE, "shopping", "Light - Shopping")
        r = client.post(
            "/light/v1/device",
            headers=_headers(SHOPPING_DEVICE),
            json={"name": "Light - Shopping", "app_version": "1.1.0", "push_endpoint": None, "tool": "budget"},
        )
        assert r.status_code == 409 and r.json()["error"] == "tool_mismatch"

    def test_post_device_advertises_budget(self, client):
        body = {"name": "Light - Budget", "app_version": "1.0.0", "push_endpoint": None, "tool": "budget"}
        r = client.post("/light/v1/device", headers=_headers(), json=body)
        # Waiting for the owner's approve: no feature list yet.
        assert r.status_code == 200 and r.json()["approved"] is False and "features" not in r.json()
        assert light_push.device_tool(BUDGET_DEVICE) == "budget"
        assert light_push.approve_device(BUDGET_DEVICE)
        r = client.post("/light/v1/device", headers=_headers(), json=body)
        assert r.json()["features"]["budget"] is True and r.json()["features"]["budget_write"] is True


def test_tool_column_migrates_onto_an_old_table(tmp_path, monkeypatch):
    import sqlite3

    from orchestrator import state_store

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE light_devices (id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', app_version TEXT NOT NULL"
        " DEFAULT '', approved INTEGER NOT NULL DEFAULT 0, push_endpoint TEXT, push_state TEXT NOT NULL DEFAULT"
        " 'none', created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, last_push_at TEXT, last_push_result TEXT)"
    )
    conn.execute("INSERT INTO light_devices (id, created_at, last_seen_at) VALUES ('old', 'x', 'x')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(state_store, "DB_PATH", str(db))
    state_store.init_db()
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT tool FROM light_devices WHERE id = 'old'").fetchone() == ("",)
    conn.close()


# ===========================================================================
# Gate
# ===========================================================================


@pytest.mark.parametrize(("method", "path"), [("get", "/light/v1/budget"), ("post", "/light/v1/budget/transactions")])
class TestGate:
    def test_other_tools_are_refused(self, client, method, path):
        _register(SHOPPING_DEVICE, "shopping", "Light - Shopping")
        before = _count("view" if method == "get" else "add", "not_allowed")
        r = getattr(client, method)(
            path, headers=_headers(SHOPPING_DEVICE), **({"json": _body()} if method == "post" else {})
        )
        assert r.status_code == 403 and r.json()["error"] == "tool_not_allowed"
        assert _count("view" if method == "get" else "add", "not_allowed") == before + 1
        assert client.writer.calls == []

    def test_old_pairings_are_refused(self, client, method, path):
        _register(OLD_DEVICE, None, "Light - Shopping")
        r = getattr(client, method)(
            path, headers=_headers(OLD_DEVICE), **({"json": _body()} if method == "post" else {})
        )
        assert r.status_code == 403

    def test_unpaired_is_409(self, client, method, path):
        r = getattr(client, method)(path, headers=_headers(), **({"json": _body()} if method == "post" else {}))
        assert r.status_code == 409 and r.json()["error"] == "not_registered"

    def test_no_token_is_401(self, client, method, path):
        r = getattr(client, method)(path, headers={"X-Light-Device": BUDGET_DEVICE})
        assert r.status_code == 401

    def test_feature_off_is_404(self, paired, monkeypatch, method, path):
        monkeypatch.setattr(settings, "light_budget_enabled", False)
        r = getattr(paired, method)(path, headers=_headers(), **({"json": _body()} if method == "post" else {}))
        assert r.status_code == 404 and r.json()["error"] == "budget_off"

    def test_actual_not_configured_is_404(self, paired, monkeypatch, method, path):
        monkeypatch.setattr(settings, "actual_server_url", "")
        r = getattr(paired, method)(path, headers=_headers(), **({"json": _body()} if method == "post" else {}))
        assert r.status_code == 404


def test_writes_off_is_404_and_view_says_so(paired, monkeypatch):
    monkeypatch.setattr(settings, "actual_write_enabled", False)
    r = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body())
    assert r.status_code == 404 and r.json()["error"] == "budget_write_off"
    assert paired.get("/light/v1/budget", headers=_headers()).json()["write"] is False
    assert paired.writer.calls == []


# ===========================================================================
# View
# ===========================================================================


class TestView:
    def test_shape_from_the_snapshot(self, paired):
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert body["ok"] and body["stale"] is False and body["write"] is True
        # Income and hidden categories are left out; amounts in cents.
        assert body["groups"] == [
            {
                "name": "Everyday",
                "categories": [
                    {"id": "cat-food", "name": "Groceries", "budgeted": 40000, "spent": 25750, "balance": 14250}
                ],
            },
            {
                "name": "Health",
                "categories": [
                    {"id": "cat-health", "name": SECRET_CATEGORY, "budgeted": 6000, "spent": 7200, "balance": -1200}
                ],
            },
        ]
        # Closed accounts are left out.
        assert [a["id"] for a in body["accounts"]] == ["acct-chk", "acct-inv"]
        assert body["accounts"][0]["balance"] == 123456 and body["accounts"][1]["offbudget"] is True
        # Newest first, no notes.
        assert [r["amount"] for r in body["recent"]] == [-1250, -7200, -300]
        assert "notes" not in body["recent"][0]
        # Payees de-duplicated case-insensitively, most recent spelling, with their last category.
        assert body["payees"] == [
            {"name": "Starbucks", "category_id": "cat-food"},
            {"name": SECRET_PAYEE, "category_id": "cat-health"},
        ]
        assert body["month"] == body["as_of"][:7]

    def test_stale_snapshot_is_served_and_a_sync_started(self, paired, monkeypatch):
        old = time.monotonic() - finance_manager._CATEGORY_CACHE_TTL - 5
        monkeypatch.setattr(finance_manager, "_category_cache", (old, _snapshot()))
        before = _count("view", "stale")
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert body["stale"] is True and paired.kicks
        assert _count("view", "stale") == before + 1

    def test_no_snapshot_and_no_sync_is_503(self, paired, monkeypatch):
        monkeypatch.setattr(finance_manager, "_category_cache", None)
        monkeypatch.setattr(routes_light_budget, "FIRST_SYNC_WAIT_S", 0.01)

        async def never():
            await asyncio.sleep(10)

        def kick():
            routes_light_budget._refresh = asyncio.get_running_loop().create_task(never())
            return True

        monkeypatch.setattr(routes_light_budget, "_kick_sync", kick)
        r = paired.get("/light/v1/budget", headers=_headers())
        assert r.status_code == 503 and r.json()["error"] == "actual_unavailable"

    def test_first_view_waits_for_the_first_sync(self, paired, monkeypatch):
        monkeypatch.setattr(finance_manager, "_category_cache", None)
        monkeypatch.setattr(finance_manager, "_category_fail", None)
        monkeypatch.setattr(routes_light_budget, "_kick_sync", REAL_KICK)
        calls = []

        async def fake_sync():
            calls.append(1)
            await asyncio.sleep(0.05)
            finance_manager._category_cache = (time.monotonic(), _snapshot())
            return {"synced": 1}

        monkeypatch.setattr(finance_manager, "sync_budget_transactions", fake_sync)
        r = paired.get("/light/v1/budget", headers=_headers())
        assert r.status_code == 200 and r.json()["stale"] is False
        assert calls == [1]

    def test_view_after_an_add_shows_the_fresh_sync(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_budget, "_kick_sync", REAL_KICK)
        monkeypatch.setattr(finance_manager, "_category_fail", None)
        fresh = _snapshot()
        fresh.categories[0] = ActualCategory(
            "Groceries", "Everyday", False, False, Decimal("400"), Decimal("270"), Decimal("130"), id="cat-food"
        )

        async def fake_sync():
            await asyncio.sleep(0.05)
            finance_manager._category_cache = (time.monotonic(), fresh)
            return {"synced": 1}

        monkeypatch.setattr(finance_manager, "sync_budget_transactions", fake_sync)
        assert paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body()).status_code == 200
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert body["stale"] is False
        assert body["groups"][0]["categories"][0]["balance"] == 13000

    def test_a_recent_sync_failure_is_not_retried_on_every_view(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_budget, "_kick_sync", REAL_KICK)
        monkeypatch.setattr(finance_manager, "_category_fail", (time.monotonic(), "ConnectError"))
        old = time.monotonic() - finance_manager._CATEGORY_CACHE_TTL - 5
        monkeypatch.setattr(finance_manager, "_category_cache", (old, _snapshot()))

        async def boom():
            raise AssertionError("must not sync during the back-off")

        monkeypatch.setattr(finance_manager, "sync_budget_transactions", boom)
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert body["stale"] is True

    def test_names_are_one_line_without_control_or_bidi(self, paired, monkeypatch):
        snap = _snapshot()
        snap.categories[0] = ActualCategory("Gro‮ceries\n\tx", "Every\x07day", False, False, id="cat-food")
        monkeypatch.setattr(finance_manager, "_category_cache", (time.monotonic(), snap))
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert body["groups"][0]["name"] == "Everyday"
        assert body["groups"][0]["categories"][0]["name"] == "Groceries x"

    def test_invisible_characters_are_dropped(self, paired, monkeypatch):
        snap = _snapshot()
        snap.categories[0] = ActualCategory("\u200bGro\ufeffceries\u200e", "Everyday", False, False, id="cat-food")
        monkeypatch.setattr(finance_manager, "_category_cache", (time.monotonic(), snap))
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert body["groups"][0]["categories"][0]["name"] == "Groceries"

    def test_emoji_joiners_are_kept(self, paired, monkeypatch):
        snap = _snapshot()
        family = "\U0001f468\u200d\U0001f469\u200d\U0001f467 fund"
        snap.categories[0] = ActualCategory(family, "Everyday", False, False, id="cat-food")
        monkeypatch.setattr(finance_manager, "_category_cache", (time.monotonic(), snap))
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert body["groups"][0]["categories"][0]["name"] == family

    def test_only_offered_categories_are_suggested(self, paired, monkeypatch):
        snap = _snapshot()
        snap.transactions = [
            ActualTransaction(
                "t9", "2026-12-10", Decimal("2000"), "Employer", "Paycheck", "Income", "", category_id="cat-pay"
            ),
            ActualTransaction(
                "t8", "2026-12-09", Decimal("-5"), "Old shop", "Old stuff", "Everyday", "", category_id="cat-hidden"
            ),
        ]
        monkeypatch.setattr(finance_manager, "_category_cache", (time.monotonic(), snap))
        payees = paired.get("/light/v1/budget", headers=_headers()).json()["payees"]
        assert payees == [{"name": "Employer", "category_id": None}, {"name": "Old shop", "category_id": None}]

    def test_lists_are_capped(self, paired, monkeypatch):
        snap = _snapshot()
        snap.categories = [ActualCategory(f"c{i}", "G", False, False, id=f"c-{i}") for i in range(500)]
        snap.transactions = [
            ActualTransaction(f"t{i}", "2026-12-01", Decimal("-1"), f"P{i}", "c1", "G", "", category_id="c-1")
            for i in range(60)
        ]
        monkeypatch.setattr(finance_manager, "_category_cache", (time.monotonic(), snap))
        body = paired.get("/light/v1/budget", headers=_headers()).json()
        assert sum(len(g["categories"]) for g in body["groups"]) == routes_light_budget.MAX_CATEGORIES
        assert len(body["recent"]) == routes_light_budget.RECENT_SHOWN
        assert len(body["payees"]) == routes_light_budget.PAYEES_SHOWN


def test_cache_keeps_only_the_newest_transactions():
    txns = [ActualTransaction(f"t{i}", f"2026-{1 + i % 12:02d}-01", Decimal(-1), "", "", "", "") for i in range(100)]
    kept = finance_manager.recent_transactions(txns)
    assert len(kept) == finance_manager.RECENT_KEPT
    assert kept[0].date == "2026-12-01" and all(a.date >= b.date for a, b in zip(kept, kept[1:], strict=False))


# ===========================================================================
# Add
# ===========================================================================


class TestAdd:
    def test_adds_through_the_writer(self, paired):
        r = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body(notes="  latte \n"))
        assert r.status_code == 200
        assert r.json() == {"ok": True, "id": "txn-0001-abcdef", "duplicate": False}
        (call,) = paired.writer.calls
        assert call == {
            "dedupe_key": f"{BUDGET_DEVICE}:budget-add-0001",
            "account_id": "acct-chk",
            "category_id": "cat-food",
            "payee": "Starbucks",
            "notes": "latte",
            "amount_cents": -1250,
            "date": _today(),
        }
        # The next view syncs first (one sync, not one per add), so it shows the new money left.
        assert time.monotonic() - finance_manager._category_cache[0] > finance_manager._CATEGORY_CACHE_TTL
        assert paired.kicks == []

    def test_retry_is_answered_from_replay(self, paired):
        before = _count("add", "replay")
        first = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body())
        second = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body())
        assert second.json() == first.json() and len(paired.writer.calls) == 1
        assert _count("add", "replay") == before + 1

    def test_duplicate_from_actual_is_ok_and_not_a_new_sync(self, paired, monkeypatch):
        async def dup(**kw):
            return actual_writer.WriteResult(id="txn-old", duplicate=True)

        monkeypatch.setattr(actual_writer, "add_transaction_async", dup)
        before = metric_value(ACTUAL_WRITES_TOTAL, result="duplicate")
        r = paired.post(
            "/light/v1/budget/transactions", headers=_headers(), json=_body(client_msg_id="budget-add-0002")
        )
        assert r.json() == {"ok": True, "id": "txn-old", "duplicate": True}
        assert metric_value(ACTUAL_WRITES_TOTAL, result="duplicate") == before + 1
        assert paired.kicks == []

    def test_no_category_is_fine(self, paired):
        r = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body(category_id=None))
        assert r.status_code == 200 and paired.writer.calls[0]["category_id"] is None

    @pytest.mark.parametrize(
        ("over", "error"),
        [
            pytest.param({"client_msg_id": None}, "bad_client_msg_id", id="no-id"),
            pytest.param({"client_msg_id": "short"}, "bad_client_msg_id", id="short-id"),
            pytest.param({"account_id": ""}, "bad_account", id="no-account"),
            pytest.param({"account_id": "../x"}, "bad_account", id="odd-account"),
            pytest.param({"category_id": "a b"}, "bad_category", id="odd-category"),
            pytest.param({"payee": ""}, "bad_payee", id="no-payee"),
            pytest.param({"payee": "\x00‮"}, "bad_payee", id="only-control"),
            pytest.param({"payee": "x" * 51}, "bad_payee", id="long-payee"),
            pytest.param({"notes": "x" * 201}, "bad_notes", id="long-notes"),
            pytest.param({"amount_cents": 0}, "bad_amount", id="zero"),
            pytest.param({"amount_cents": 12.5}, "bad_amount", id="float"),
            pytest.param({"amount_cents": "1250"}, "bad_amount", id="string"),
            pytest.param({"amount_cents": True}, "bad_amount", id="bool"),
            pytest.param({"amount_cents": 500_001}, "bad_amount", id="too-big"),
            pytest.param({"amount_cents": -500_001}, "bad_amount", id="too-big-out"),
            pytest.param({"date": "2026-13-01"}, "bad_date", id="bad-month"),
            pytest.param({"date": "12/11/2026"}, "bad_date", id="us-format"),
            pytest.param({"date": None}, "bad_date", id="no-date"),
        ],
    )
    def test_bad_bodies(self, paired, over, error):
        r = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body(**over))
        assert r.status_code == 400 and r.json()["error"] == error
        assert paired.writer.calls == []

    def test_dates_allowed(self, paired):
        today = _today()
        for i, days in enumerate((0, -31, 1)):
            d = (today + dt.timedelta(days=days)).isoformat()
            r = paired.post(
                "/light/v1/budget/transactions", headers=_headers(), json=_body(date=d, client_msg_id=f"date-ok-000{i}")
            )
            assert r.status_code == 200, days
        for i, days in enumerate((-32, 2)):
            d = (today + dt.timedelta(days=days)).isoformat()
            r = paired.post(
                "/light/v1/budget/transactions", headers=_headers(), json=_body(date=d, client_msg_id=f"date-no-000{i}")
            )
            assert r.status_code == 400, days

    def test_max_amount_follows_the_setting(self, paired, monkeypatch):
        monkeypatch.setattr(settings, "light_budget_max_cents", 1000)
        assert paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body()).status_code == 400

    def test_lone_surrogates_and_invisible_payees_are_refused(self, paired):
        body = (
            '{"account_id":"acct-chk","payee":"\\ud800\\u200b","amount_cents":-100,'
            f'"date":"{_today().isoformat()}","client_msg_id":"surrogate-0001"}}'
        )
        r = paired.post("/light/v1/budget/transactions", headers=_headers(), content=body.encode())
        assert r.status_code == 400 and r.json()["error"] == "bad_payee"
        assert paired.writer.calls == []

    def test_not_a_json_object(self, paired):
        r = paired.post("/light/v1/budget/transactions", headers=_headers(), content=b"[1]")
        assert r.status_code == 400 and r.json()["error"] == "bad_body"

    def test_rate_limited_per_device(self, paired, monkeypatch):
        monkeypatch.setattr(routes_light_budget, "ADDS_PER_HOUR", 2)
        codes = [
            paired.post(
                "/light/v1/budget/transactions", headers=_headers(), json=_body(client_msg_id=f"rate-000{i}")
            ).status_code
            for i in range(3)
        ]
        assert codes == [200, 200, 429]
        assert len(paired.writer.calls) == 2

    @pytest.mark.parametrize(
        ("code", "status"),
        [
            ("unknown_account", 409),
            ("closed_account", 409),
            ("unknown_category", 409),
            ("category_not_allowed", 409),
            ("writes_disabled", 404),
        ],
    )
    def test_refusals(self, paired, code, status):
        paired.writer.outcome = actual_writer.ActualWriteRefused(code)
        before = metric_value(ACTUAL_WRITES_TOTAL, result="refused")
        r = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body())
        assert r.status_code == status and r.json()["error"] == code
        assert metric_value(ACTUAL_WRITES_TOTAL, result="refused") == before + 1
        # Not replayed: the next try asks Actual again.
        paired.writer.outcome = None
        assert paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body()).status_code == 200

    @pytest.mark.parametrize(
        ("exc", "result"),
        [
            (actual_client.ActualSyncBusy("x"), "busy"),
            (TimeoutError(), "timeout"),
            (actual_client.ActualSandboxError("x"), "error"),
            (ConnectionError("http://user:pw@actual-budget:5006 refused"), "error"),
        ],
    )
    def test_failures_are_503_to_retry_later(self, paired, exc, result, caplog):
        paired.writer.outcome = exc
        before = metric_value(ACTUAL_WRITES_TOTAL, result=result)
        r = paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body())
        assert r.status_code == 503 and r.json()["error"] == "actual_unavailable"
        assert metric_value(ACTUAL_WRITES_TOTAL, result=result) == before + 1
        assert "pw@" not in caplog.text


def test_nothing_personal_is_logged(paired, caplog):
    caplog.set_level(logging.DEBUG)
    paired.get("/light/v1/budget", headers=_headers())
    paired.post(
        "/light/v1/budget/transactions",
        headers=_headers(),
        json=_body(payee=SECRET_PAYEE, notes=SECRET_CATEGORY, amount_cents=-98765),
    )
    paired.writer.outcome = actual_writer.ActualWriteRefused("unknown_category")
    paired.post(
        "/light/v1/budget/transactions", headers=_headers(), json=_body(payee=SECRET_PAYEE, client_msg_id="log-0002")
    )
    text = caplog.text
    for secret in (SECRET_PAYEE, SECRET_CATEGORY, SECRET_ACCOUNT, "98765", "987.65", "acct-chk", "cat-food"):
        assert secret not in text, secret


# ===========================================================================
# Contract with jess-light's BudgetContractTest
# ===========================================================================

CONTRACT_VIEW_KEYS = {"ok", "as_of", "month", "stale", "write", "groups", "accounts", "recent", "payees"}


def test_contract_view_keys(paired):
    body = paired.get("/light/v1/budget", headers=_headers()).json()
    assert set(body) == CONTRACT_VIEW_KEYS
    assert set(body["groups"][0]["categories"][0]) == {"id", "name", "budgeted", "spent", "balance"}
    assert set(body["accounts"][0]) == {"id", "name", "offbudget", "balance"}
    assert set(body["recent"][0]) == {"date", "payee", "category", "account", "amount"}
    assert set(body["payees"][0]) == {"name", "category_id"}


def test_contract_add_and_errors(paired):
    assert paired.post("/light/v1/budget/transactions", headers=_headers(), json=_body()).json() == {
        "ok": True,
        "id": "txn-0001-abcdef",
        "duplicate": False,
    }
    paired.writer.outcome = actual_writer.ActualWriteRefused("closed_account")
    assert paired.post(
        "/light/v1/budget/transactions", headers=_headers(), json=_body(client_msg_id="contract-0002")
    ).json() == {
        "ok": False,
        "error": "closed_account",
    }


# ===========================================================================
# Lock races and pairing windows (security review findings)
# ===========================================================================


def test_a_removal_between_read_and_write_never_recreates_the_row(client, monkeypatch):
    """A legacy pairing races its own DELETE /device against POST /device {tool: budget}:
    the registration must update the row it read, never insert a fresh approved one."""
    import contextlib

    _register(OLD_DEVICE, None, "Light - Shopping")
    light_push.reset_for_tests()  # window closed again
    real_get_db = light_push.get_db

    @contextlib.contextmanager
    def proxy_db():
        with real_get_db() as conn:

            class C:
                def execute(self, sql, *a):
                    r = conn.execute(sql, *a)
                    if sql.startswith("SELECT approved, tool FROM light_devices"):
                        row = r.fetchone()
                        conn.execute("DELETE FROM light_devices WHERE id = ?", (OLD_DEVICE,))  # in between

                        class R:
                            def fetchone(self_inner):
                                return row

                        return R()
                    return r

            yield C()

    monkeypatch.setattr(light_push, "get_db", proxy_db)
    out = light_push.register_device(OLD_DEVICE, "Light - Shopping", "1.1.0", None, "budget")
    monkeypatch.setattr(light_push, "get_db", real_get_db)
    assert out["error"] == "not_registered"
    assert light_push.get_device(OLD_DEVICE) is None


def test_threaded_register_and_delete_never_make_a_budget_pairing(client):
    import threading

    for _ in range(50):
        _register(OLD_DEVICE, None, "Light - Shopping")
        light_push.reset_for_tests()
        barrier = threading.Barrier(2)

        def reg(barrier=barrier):
            barrier.wait()
            light_push.register_device(OLD_DEVICE, "Light - Shopping", "1.1.0", None, "budget")

        def dele(barrier=barrier):
            barrier.wait()
            light_push.delete_device(OLD_DEVICE)

        threads = [threading.Thread(target=reg), threading.Thread(target=dele)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        d = light_push.get_device(OLD_DEVICE)
        # Gone, still the legacy pairing, or a brand-new device waiting for the owner's approval:
        # never an approved Budget pairing.
        assert d is None or d["tool"] == "" or not d["approved"], d
        light_push.delete_device(OLD_DEVICE)


def test_a_budget_device_is_never_approved_by_a_window(client):
    """Even a brand-new id inside an open window waits for an explicit approve: anyone with
    LIGHT_TOKEN could otherwise register one the moment the owner opens a window."""
    light_push.reset_for_tests()
    light_push.open_pairing(600)
    out = light_push.register_device(BUDGET_DEVICE, "Light - Budget", "1.0.0", None, "budget")
    assert out["error"] is None and not out["device"]["approved"]
    # It ends the window, though: left open, it would quietly approve whoever registered next
    # (anyone with the token). The next new device waits, flagged as a second phone.
    assert not light_push.pairing_open()
    out = light_push.register_device(SHOPPING_DEVICE, "Light - Shopping", "1.1.0", None, "shopping")
    assert not out["device"]["approved"] and out["suspicious"]
    assert light_push.approve_device(BUDGET_DEVICE)
    assert light_push.get_device(BUDGET_DEVICE)["approved"]


def test_the_lock_reads_approval_and_tool_together(client):
    """approved_tool: a pairing removed and re-registered as a locked app (pending) has no tool
    yet as far as a locked route is concerned, so the race between two reads can't let it in."""
    light_push.reset_for_tests()
    light_push.open_pairing(600)
    light_push.register_device(SHOPPING_DEVICE, "Light - Shopping", "1.1.0", None, "shopping")
    assert light_push.approved_tool(SHOPPING_DEVICE) == "shopping"
    light_push.delete_device(SHOPPING_DEVICE)
    light_push.register_device(SHOPPING_DEVICE, "Light - Budget", "1.0.0", None, "budget")
    assert light_push.device_tool(SHOPPING_DEVICE) == "budget"  # recorded...
    assert light_push.approved_tool(SHOPPING_DEVICE) == ""  # ...but not approved: no tool for a gate


def test_a_waiting_budget_device_is_not_approved_by_a_later_window(client):
    light_push.reset_for_tests()  # no window: the token holder's device waits
    assert (
        light_push.register_device(BUDGET_DEVICE, "Light - Budget", "1.0.0", None, "budget")["device"]["approved"] == 0
    )
    light_push.open_pairing(600)  # the owner opens a window to pair something else
    again = light_push.register_device(BUDGET_DEVICE, "Light - Budget", "1.0.0", None, "budget")
    assert not again["device"]["approved"]
    # The window is still free for the owner's own new device.
    fresh = light_push.register_device(SHOPPING_DEVICE, "Light - Shopping", "1.1.0", None, "shopping")
    assert fresh["device"]["approved"]
    # An explicit approve still works.
    assert light_push.approve_device(BUDGET_DEVICE)


def test_a_waiting_shopping_device_is_still_approved_by_a_window(client):
    light_push.reset_for_tests()
    light_push.register_device(SHOPPING_DEVICE, "Light - Shopping", "1.1.0", None, "shopping")
    light_push.open_pairing(600)
    assert light_push.register_device(SHOPPING_DEVICE, "Light - Shopping", "1.1.0", None, "shopping")["device"][
        "approved"
    ]


def test_tool_mismatch_and_refusals_are_logged_but_not_flooded(client, caplog):
    caplog.set_level(logging.WARNING)
    _register(SHOPPING_DEVICE, "shopping", "Light - Shopping")
    light_push.register_device(SHOPPING_DEVICE, "Light - Shopping", "1.1.0", None, "budget")
    assert "registered as shopping, declared budget" in caplog.text
    for _ in range(5):
        client.get("/light/v1/budget", headers=_headers(SHOPPING_DEVICE))
    assert caplog.text.count("not the Budget app's pairing") == 1


async def test_kick_starts_one_sync_and_respects_the_back_off(monkeypatch):
    routes_light_budget.reset_for_tests()
    started = []

    async def fake_sync():
        started.append(1)
        await asyncio.sleep(0.05)
        return {}

    monkeypatch.setattr(finance_manager, "sync_budget_transactions", fake_sync)
    monkeypatch.setattr(finance_manager, "_category_fail", None)
    assert REAL_KICK() and REAL_KICK()
    await asyncio.sleep(0.1)
    assert started == [1]
    monkeypatch.setattr(finance_manager, "_category_fail", (time.monotonic(), "x"))
    assert REAL_KICK() is False
    routes_light_budget.reset_for_tests()
