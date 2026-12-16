"""Tests for the task-backlog REST routes (/api/tasks)."""

import pytest

from orchestrator.routes_tasks import router
from orchestrator.tests.fixtures_selfcare import router_client


@pytest.fixture
def client():
    return router_client(router)


def test_add_list_complete_flow(client, tmp_db):
    # empty list
    assert client.get("/api/tasks").json() == []

    # add
    r = client.post("/api/tasks", json={"text": "call the dentist", "priority": "high"})
    assert r.status_code == 201
    task = r.json()
    assert task["text"] == "call the dentist"
    assert task["priority"] == "high"
    assert task["status"] == "open"
    tid = task["id"]

    # list shows it
    tasks = client.get("/api/tasks").json()
    assert len(tasks) == 1 and tasks[0]["id"] == tid

    # complete
    assert client.post(f"/api/tasks/{tid}/complete").json()["ok"] is True
    assert client.get("/api/tasks").json() == []  # gone from open
    assert len(client.get("/api/tasks?status=done").json()) == 1


def test_add_requires_text(client, tmp_db):
    assert client.post("/api/tasks", json={"text": "   "}).status_code == 400


def test_priority_ordering_high_first(client, tmp_db):
    client.post("/api/tasks", json={"text": "normal one"})
    client.post("/api/tasks", json={"text": "urgent one", "priority": "high"})
    order = [t["text"] for t in client.get("/api/tasks").json()]
    assert order[0] == "urgent one"


def test_drop_removes_from_open(client, tmp_db):
    tid = client.post("/api/tasks", json={"text": "reorganize garage"}).json()["id"]
    assert client.post(f"/api/tasks/{tid}/drop").json()["ok"] is True
    assert client.get("/api/tasks").json() == []
    assert client.get("/api/tasks?status=dropped").json()[0]["id"] == tid


def test_patch_priority(client, tmp_db):
    tid = client.post("/api/tasks", json={"text": "x", "priority": "normal"}).json()["id"]
    assert client.patch(f"/api/tasks/{tid}", json={"priority": "high"}).json()["ok"] is True
    assert client.get("/api/tasks").json()[0]["priority"] == "high"
    # invalid priority rejected
    assert client.patch(f"/api/tasks/{tid}", json={"priority": "bogus"}).status_code == 400


def test_complete_unknown_id_is_false(client, tmp_db):
    assert client.post("/api/tasks/nope/complete").json()["ok"] is False


# ---------------------------------------------------------------------------
# Work / personal area
# ---------------------------------------------------------------------------


@pytest.fixture
def work_first(monkeypatch):
    from orchestrator import work_hours

    monkeypatch.setattr(work_hours, "preferred_area", lambda now=None: "work")


def test_add_with_area(client, tmp_db):
    assert client.post("/api/tasks", json={"text": "Q3 numbers", "area": "work"}).json()["area"] == "work"
    assert client.post("/api/tasks", json={"text": "milk"}).json()["area"] == "personal"
    # Only the two area words: the dashboard sends nothing else.
    assert client.post("/api/tasks", json={"text": "x", "area": "banana"}).status_code == 400
    assert client.post("/api/tasks", json={"text": "x", "area": "job"}).status_code == 400


def test_patch_area(client, tmp_db):
    tid = client.post("/api/tasks", json={"text": "Q3 numbers"}).json()["id"]
    assert client.patch(f"/api/tasks/{tid}", json={"area": "work"}).json()["ok"] is True
    assert client.get("/api/tasks").json()[0]["area"] == "work"
    assert client.patch(f"/api/tasks/{tid}", json={"area": "banana"}).status_code == 400


def test_open_list_puts_work_first_during_work_hours(client, tmp_db, work_first):
    client.post("/api/tasks", json={"text": "personal high", "priority": "high"})
    client.post("/api/tasks", json={"text": "work normal", "area": "work"})
    assert [t["text"] for t in client.get("/api/tasks").json()] == ["work normal", "personal high"]
