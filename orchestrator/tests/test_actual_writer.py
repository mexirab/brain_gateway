"""actual_writer: the one write path into Actual Budget.

These drive the REAL actualpy ``Actual`` class (only its network calls are
stubbed, as in test_actual_sqlite_confinement.py): a fake server hands out a
small budget built from actualpy's own models, and ``commit`` is replaced by a
recorder that reads back what would have been sent. So the tests pin what the
writer really inserts, what it refuses, and that it never creates a category,
never makes a transfer and never commits a duplicate.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import sqlite3
import tempfile
import zipfile

import pytest

from orchestrator import actual_client, actual_writer, state_store

TODAY = dt.date(2026, 12, 11)


def _seed(db_path) -> None:
    import actual.database as m
    from sqlmodel import Session, create_engine

    engine = create_engine(f"sqlite:///{db_path}")
    with Session(engine) as s:
        s.add(m.CategoryGroups(id="grp-1", name="Everyday", is_income=0, tombstone=0, hidden=False))
        s.add(m.Categories(id="cat-food", name="Groceries", cat_group="grp-1", is_income=0, tombstone=0, hidden=False))
        s.add(m.Categories(id="cat-gone", name="Old", cat_group="grp-1", is_income=0, tombstone=1, hidden=False))
        s.add(m.Categories(id="cat-hid", name="Hidden", cat_group="grp-1", is_income=0, tombstone=0, hidden=True))
        s.add(m.Categories(id="cat-pay", name="Paycheck", cat_group="grp-1", is_income=1, tombstone=0, hidden=False))
        s.add(m.Accounts(id="acct-chk", name="Checking", offbudget=0, closed=0, tombstone=0, sort_order=1))
        s.add(m.Accounts(id="acct-old", name="Closed card", offbudget=0, closed=1, tombstone=0, sort_order=2))
        s.add(m.Accounts(id="acct-inv", name="Brokerage", offbudget=1, closed=0, tombstone=0, sort_order=3))
        s.add(m.Accounts(id="acct-del", name="Deleted", offbudget=0, closed=0, tombstone=1, sort_order=4))
        # An existing payee (matched case-insensitively) and a transfer payee with the same name,
        # which must never be picked (it would turn the purchase into a transfer).
        s.add(m.Payees(id="p-star", name="Starbucks", tombstone=0, learn_categories=True))
        s.add(m.PayeeMapping(id="p-star", target_id="p-star"))
        s.add(m.Payees(id="p-cafe", name="CAFÉ ROMA", tombstone=0, learn_categories=True))
        s.add(m.PayeeMapping(id="p-cafe", target_id="p-cafe"))
        s.add(m.Payees(id="p-xfer", name="Brokerage", transfer_acct="acct-inv", tombstone=0, learn_categories=True))
        s.add(m.PayeeMapping(id="p-xfer", target_id="p-xfer"))
        # Already sent once from the phone.
        s.add(
            m.Transactions(
                id="t-dup",
                acct="acct-chk",
                amount=-1250,
                date=20261210,
                financial_id="light:dup-0001",
                is_parent=0,
                is_child=0,
                tombstone=0,
                sort_order=1.0,
            )
        )
        s.commit()
    engine.dispose()


def _budget_zip(tmp_path) -> bytes:
    import actual.database  # noqa: F401 — registers actualpy's table models on SQLModel.metadata
    from sqlmodel import SQLModel, create_engine

    src = tmp_path / "server"
    src.mkdir(exist_ok=True)
    engine = create_engine(f"sqlite:///{src}/db.sqlite")
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    _seed(src / "db.sqlite")
    conn = sqlite3.connect(src / "db.sqlite")
    conn.execute("CREATE TABLE IF NOT EXISTS __migrations__ (id INT PRIMARY KEY NOT NULL)")
    conn.commit()
    conn.close()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.write(src / "db.sqlite", "db.sqlite")
        z.writestr("metadata.json", json.dumps({"id": "test-budget", "budgetName": "Test"}))
    return buf.getvalue()


@pytest.fixture
def budget(tmp_db, tmp_path, monkeypatch):
    """Real ``Actual``, fake network. ``commits`` collects one list of new transaction
    rows per commit() call (read back from the session the writer filled)."""
    from actual import Actual
    from actual.api.models import RemoteFileListDTO
    from actual.database import Payees, Transactions
    from sqlmodel import select

    zip_bytes = _budget_zip(tmp_path)
    server = {"commits": [], "payees": []}

    def login(self, *a, **k):
        self._token = "test-token"

    def set_file(self, file_id):
        self._file = RemoteFileListDTO(name="Test", fileId="f1", groupId="g1", deleted=0, encryptKeyId=None)
        return self._file

    def commit(self):
        self.session.flush()
        rows = self.session.exec(select(Transactions).where(Transactions.id != "t-dup")).all()
        server["commits"].append(
            [
                {
                    "acct": r.acct,
                    "category": r.category_id,
                    "amount": r.amount,
                    "date": r.date,
                    "financial_id": r.financial_id,
                    "payee": r.payee_id,
                    "notes": r.notes,
                    "transferred_id": r.transferred_id,
                }
                for r in rows
            ]
        )
        server["payees"] = [(p.id, p.name) for p in self.session.exec(select(Payees)).all()]

    monkeypatch.setattr(Actual, "login", login)
    monkeypatch.setattr(Actual, "set_file", set_file)
    monkeypatch.setattr(Actual, "download_user_file", lambda self, fid: zip_bytes)
    monkeypatch.setattr(Actual, "validate", lambda self: None)
    monkeypatch.setattr(Actual, "data_file_index", lambda self: ["default-db.sqlite"])
    monkeypatch.setattr(Actual, "data_file", lambda self, path: b"")
    monkeypatch.setattr(Actual, "sync", lambda self: [])
    monkeypatch.setattr(Actual, "commit", commit)

    for name, value in (
        ("actual_server_url", "http://actual-budget:5006"),
        ("actual_password", "p"),
        ("actual_budget_file", "Test"),
        ("actual_encryption_password", ""),
        ("actual_write_enabled", True),
    ):
        monkeypatch.setattr(actual_client.settings, name, value)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    server["work"] = work
    return server


def _add(**over):
    args = {
        "account_id": "acct-chk",
        "category_id": "cat-food",
        "payee": "starbucks",
        "amount_cents": -1250,
        "date": TODAY,
        "notes": "",
        "dedupe_key": "dev-1:new-0001",
    }
    args.update(over)
    return actual_writer.add_transaction(**args)


def test_inserts_one_transaction_with_the_existing_payee(budget):
    result = _add()
    assert result.duplicate is False and result.id
    assert len(budget["commits"]) == 1
    (row,) = budget["commits"][0]
    assert row == {
        "acct": "acct-chk",
        "category": "cat-food",
        "amount": -1250,
        "date": 20261211,
        # No imported id: a bank sync of the same purchase merges into it.
        "financial_id": None,
        "payee": "p-star",  # "starbucks" matched "Starbucks": no second payee
        "notes": None,
        "transferred_id": None,
    }
    # The temp copy of the budget is gone afterwards.
    assert list(budget["work"].iterdir()) == []


def test_new_payee_is_created_but_never_a_transfer(budget):
    _add(payee="Brokerage", dedupe_key="dev-1:new-0002")
    (row,) = budget["commits"][0]
    assert row["payee"] not in ("p-xfer", None)
    assert row["transferred_id"] is None
    assert ("p-xfer", "Brokerage") in budget["payees"]
    assert sum(1 for _, name in budget["payees"] if name == "Brokerage") == 2


def test_same_key_again_is_a_duplicate_without_contacting_actual(budget, monkeypatch):
    from actual import Actual

    first = _add()
    monkeypatch.setattr(Actual, "download_user_file", lambda self, fid: pytest.fail("downloaded for a duplicate"))
    again = _add()
    assert again == actual_writer.WriteResult(id=first.id, duplicate=True)
    assert len(budget["commits"]) == 1


def test_a_pending_record_whose_transaction_landed_is_a_duplicate(budget):
    """The commit failed or timed out after Actual took it: the resend finds it, writes nothing."""
    state_store.light_budget_write_put("dev-1:lost-0001", "t-dup", "pending")
    again = _add(dedupe_key="dev-1:lost-0001")
    assert again == actual_writer.WriteResult(id="t-dup", duplicate=True)
    assert budget["commits"] == []
    assert state_store.light_budget_write_get("dev-1:lost-0001") == {"txn_id": "t-dup", "state": "done"}


def test_a_pending_record_whose_transaction_never_landed_is_written(budget):
    state_store.light_budget_write_put("dev-1:lost-0002", "t-never", "pending")
    result = _add(dedupe_key="dev-1:lost-0002")
    assert result.duplicate is False and result.id != "t-never"
    assert len(budget["commits"]) == 1
    assert state_store.light_budget_write_get("dev-1:lost-0002") == {"txn_id": result.id, "state": "done"}


def test_the_record_is_pending_before_the_commit(budget, monkeypatch):
    from actual import Actual

    seen = []

    def failing_commit(self):
        seen.append(state_store.light_budget_write_get("dev-1:crash-0001"))
        raise ConnectionError("lost the answer")

    monkeypatch.setattr(Actual, "commit", failing_commit)
    with pytest.raises(ConnectionError):
        _add(dedupe_key="dev-1:crash-0001")
    assert seen and seen[0]["state"] == "pending"
    assert state_store.light_budget_write_get("dev-1:crash-0001")["state"] == "pending"


def test_keys_are_per_device(budget):
    _add(dedupe_key="dev-1:same-0001")
    other = _add(dedupe_key="dev-2:same-0001")
    assert other.duplicate is False and len(budget["commits"]) == 2


def test_payee_matches_beyond_ascii_case(budget):
    _add(payee="café roma", dedupe_key="dev-1:new-0009")
    (row,) = budget["commits"][0]
    assert row["payee"] == "p-cafe"


def test_no_sync_group_fails_instead_of_committing_locally(budget, monkeypatch):
    from actual import Actual
    from actual.api.models import RemoteFileListDTO

    def set_file(self, file_id):
        self._file = RemoteFileListDTO(name="Test", fileId="f1", groupId=None, deleted=0, encryptKeyId=None)
        return self._file

    monkeypatch.setattr(Actual, "set_file", set_file)
    with pytest.raises(RuntimeError, match="sync group"):
        _add()
    assert budget["commits"] == []
    assert state_store.light_budget_write_get("dev-1:new-0001") is None


@pytest.mark.parametrize(
    ("over", "code"),
    [
        pytest.param({"account_id": "acct-nope"}, "unknown_account", id="unknown-account"),
        pytest.param({"account_id": "acct-del"}, "unknown_account", id="deleted-account"),
        pytest.param({"account_id": "acct-old"}, "closed_account", id="closed-account"),
        pytest.param({"category_id": "cat-nope"}, "unknown_category", id="unknown-category"),
        pytest.param({"category_id": "cat-gone"}, "unknown_category", id="deleted-category"),
        pytest.param({"category_id": "cat-hid"}, "unknown_category", id="hidden-category"),
        pytest.param({"category_id": "cat-pay"}, "unknown_category", id="income-category"),
        pytest.param({"account_id": "acct-inv"}, "category_not_allowed", id="offbudget-with-category"),
    ],
)
def test_refusals_commit_nothing(budget, over, code):
    with pytest.raises(actual_writer.ActualWriteRefused) as e:
        _add(**over)
    assert e.value.code == code
    assert budget["commits"] == []


def test_offbudget_account_without_category_is_fine(budget):
    _add(account_id="acct-inv", category_id=None, amount_cents=5000, dedupe_key="dev-1:new-0003")
    (row,) = budget["commits"][0]
    assert row["acct"] == "acct-inv" and row["category"] is None and row["amount"] == 5000


def test_never_creates_a_category(budget, monkeypatch):
    import actual.queries as q

    def boom(*a, **k):
        raise AssertionError("the writer must never create a category")

    monkeypatch.setattr(q, "get_or_create_category", boom)
    monkeypatch.setattr(q, "create_category", boom)
    _add(dedupe_key="dev-1:new-0004")
    assert len(budget["commits"]) == 1


def test_disabled_refuses_before_any_download(budget, monkeypatch):
    from actual import Actual

    monkeypatch.setattr(actual_client.settings, "actual_write_enabled", False)
    monkeypatch.setattr(Actual, "download_user_file", lambda self, fid: pytest.fail("downloaded"))
    with pytest.raises(actual_writer.ActualWriteRefused) as e:
        _add()
    assert e.value.code == "writes_disabled"


def test_sandbox_runs_before_the_download(budget, monkeypatch):
    calls = []
    real = actual_client._confine_actualpy
    monkeypatch.setattr(actual_client, "_confine_actualpy", lambda cls: (calls.append("confine"), real(cls)))
    _add(dedupe_key="dev-1:new-0005")
    assert calls == ["confine"]


def test_sandbox_failure_fails_closed(budget, monkeypatch):
    def broken(cls):
        raise actual_client.ActualSandboxError("actualpy changed")

    monkeypatch.setattr(actual_client, "_confine_actualpy", broken)
    with pytest.raises(actual_client.ActualSandboxError):
        _add()
    assert budget["commits"] == []


def test_only_insert_helpers_are_used():
    """From actualpy the module imports only create_payee + create_transaction_from_ids, and the
    only session-changing call it makes is commit() (no delete, no rules, no update helpers)."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(actual_writer))
    from_queries = {
        a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module == "actual.queries"
        for a in n.names
    }
    assert from_queries == {"create_payee", "create_transaction_from_ids"}
    called = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not called & {"delete", "run_rules", "set_transaction_payee", "add_all", "execute"}


async def test_async_runs_on_the_sync_worker_and_waits_for_a_running_sync(budget, monkeypatch):
    threads = []
    real = actual_writer.add_transaction

    def spy(**kw):
        import threading

        threads.append(threading.current_thread().name)
        return real(**kw)

    monkeypatch.setattr(actual_writer, "add_transaction", spy)
    loop = asyncio.get_running_loop()
    running = loop.create_future()
    monkeypatch.setattr(actual_client, "_inflight", running)
    task = asyncio.create_task(
        actual_writer.add_transaction_async(
            account_id="acct-chk",
            category_id=None,
            payee="X",
            amount_cents=-100,
            date=TODAY,
            notes="",
            dedupe_key="dev-1:new-0006",
        )
    )
    await asyncio.sleep(0.05)
    assert not task.done() and threads == []  # waiting for the "sync"
    running.set_result(None)
    result = await task
    assert result.duplicate is False
    assert threads and threads[0].startswith("actual-sync")


async def test_async_busy_when_a_download_outlived_its_wait(budget, monkeypatch):
    # wait_until = deadline - MIN_WRITE_SECONDS = 0.05 s from now.
    monkeypatch.setattr(actual_writer, "DEADLINE_SECONDS", 1.05)
    monkeypatch.setattr(actual_writer, "MIN_WRITE_SECONDS", 1.0)
    monkeypatch.setattr(actual_client, "_inflight", asyncio.get_running_loop().create_future())
    with pytest.raises(actual_client.ActualSyncBusy):
        await actual_writer.add_transaction_async(
            account_id="acct-chk",
            category_id=None,
            payee="X",
            amount_cents=-100,
            date=TODAY,
            notes="",
            dedupe_key="dev-1:new-0007",
        )
    assert budget["commits"] == []


def test_snapshot_carries_accounts_and_ids(budget):
    snap = actual_client.fetch_snapshot(today=TODAY)
    accounts = {a.id: a for a in snap.accounts}
    assert set(accounts) == {"acct-chk", "acct-old", "acct-inv"}  # the deleted one is left out
    assert accounts["acct-chk"].balance == -12.5 and not accounts["acct-chk"].offbudget
    assert accounts["acct-old"].closed and accounts["acct-inv"].offbudget
    assert {c.id for c in snap.categories} == {"cat-food", "cat-hid", "cat-pay"}
    (t,) = snap.transactions
    assert (t.account, t.account_id, t.category_id) == ("Checking", "acct-chk", "")


def _blocking_write(monkeypatch, gate):
    """add_transaction waits on ``gate`` (a threading.Event) before doing the real write."""
    real = actual_writer.add_transaction

    def slow(**kw):
        gate.wait(10)
        return real(**kw)

    monkeypatch.setattr(actual_writer, "add_transaction", slow)


ARGS = {"account_id": "acct-chk", "category_id": None, "payee": "X", "amount_cents": -100, "date": TODAY, "notes": ""}


async def test_a_timed_out_write_finishes_and_its_resend_is_a_duplicate(budget, monkeypatch):
    import threading

    gate = threading.Event()
    _blocking_write(monkeypatch, gate)
    monkeypatch.setattr(actual_writer, "DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(actual_writer, "MIN_WRITE_SECONDS", 0.2)
    with pytest.raises(TimeoutError):
        await actual_writer.add_transaction_async(**ARGS, dedupe_key="dev-1:slow-0001")
    # The write's thread is still running and still counts as the Actual operation.
    assert actual_client._inflight is not None and not actual_client._inflight.done()
    gate.set()
    monkeypatch.setattr(actual_writer, "DEADLINE_SECONDS", 10.0)
    monkeypatch.setattr(actual_writer, "MIN_WRITE_SECONDS", 2.0)
    again = await actual_writer.add_transaction_async(**ARGS, dedupe_key="dev-1:slow-0001")
    assert again.duplicate is True
    assert len(budget["commits"]) == 1


async def test_the_sync_waits_for_a_short_write(budget, monkeypatch):
    import threading

    gate = threading.Event()
    _blocking_write(monkeypatch, gate)
    write = asyncio.create_task(actual_writer.add_transaction_async(**ARGS, dedupe_key="dev-1:short-0001"))
    await asyncio.sleep(0.1)
    sync = asyncio.create_task(actual_client.fetch_snapshot_async(today=TODAY))
    await asyncio.sleep(0.1)
    assert not sync.done()  # waiting, not refused as busy
    gate.set()
    assert (await write).duplicate is False
    snap = await sync
    assert snap.budget_name == "Test"


async def test_the_sync_is_refused_while_a_long_write_runs(budget, monkeypatch):
    import threading

    monkeypatch.setattr(actual_client, "SYNC_WAIT_SECONDS", 0.1)
    gate = threading.Event()
    _blocking_write(monkeypatch, gate)
    write = asyncio.create_task(actual_writer.add_transaction_async(**ARGS, dedupe_key="dev-1:busy-0001"))
    await asyncio.sleep(0.1)
    with pytest.raises(actual_client.ActualSyncBusy, match="download or write"):
        await actual_client.fetch_snapshot_async(today=TODAY)
    gate.set()
    assert (await write).duplicate is False


def test_accounts_failure_leaves_the_sync_working(budget, monkeypatch):
    def broken(session):
        raise RuntimeError("actualpy changed")

    monkeypatch.setattr(actual_client, "_accounts", broken)
    snap = actual_client.fetch_snapshot(today=TODAY)
    assert snap.accounts == [] and {c.id for c in snap.categories} >= {"cat-food"}


def test_only_the_budget_routes_import_the_writer():
    """No LLM tool (or anything else) may write to Actual: one importer, routes_light_budget."""
    import ast
    from pathlib import Path

    root = Path(actual_writer.__file__).parent
    importers = set()
    for path in root.rglob("*.py"):
        if "tests" in path.parts or path.name == "actual_writer.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            names = []
            if isinstance(n, ast.ImportFrom):
                names = [f"{n.module}.{a.name}" for a in n.names] + [n.module or ""]
            elif isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            if any(x.endswith("actual_writer") for x in names):
                importers.add(path.name)
    assert importers == {"routes_light_budget.py"}
