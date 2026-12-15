"""Tests for the After 5 dashboard routes (orchestrator/routes_event_scout.py):
the card's read (picks, shows, calendar state, feature off) and Keep / Skip,
which run the same code as the event_scout chat tool."""

from datetime import datetime, timedelta

import pytest

from orchestrator import event_scout as es
from orchestrator import shared
from orchestrator.routes_event_scout import router
from orchestrator.tests.fixtures_event_scout import FakeScoutCalendar
from orchestrator.tests.fixtures_selfcare import router_client
from orchestrator.tests.test_event_scout import TZ

HEX_A = "a" * 24
HEX_B = "b" * 24


@pytest.fixture(autouse=True)
def _scout_on(monkeypatch, tmp_path):
    monkeypatch.setattr(es, "_dash_last", ("", ""))
    monkeypatch.setattr(shared, "TIMEZONE", "America/Chicago")
    monkeypatch.setattr(shared, "EVENT_SCOUT_ENABLED", True)
    monkeypatch.setattr(shared, "EVENT_SCOUT_CALENDAR", "After 5")
    monkeypatch.setattr(shared, "EVENT_SCOUT_CONFIG_PATH", str(tmp_path / "event_scout.yaml"))


@pytest.fixture
def client():
    return router_client(router)


def _two_picks(cal: FakeScoutCalendar):
    now = datetime.now(TZ)
    a = cal.add(
        f"scout-{HEX_A}@jess",
        "Pub trivia",
        now + timedelta(days=1),
        url="https://pub.example.com/trivia",
        description="Quiz night.\n\nPrice: $20\n\nSuggested by Jess's After 5 scout (from X). Keep it: …",
    )
    b = cal.add(f"scout-{HEX_B}@jess", "Salsa class", now + timedelta(days=2))
    cal.add("phone-made@iphone", "Something of the user's", now + timedelta(days=1))
    es._record([(f"scout-{HEX_A}@jess", now), (f"scout-{HEX_B}@jess", now)])
    return a, b


def test_off_says_so_and_refuses_actions(client, monkeypatch, tmp_db):
    monkeypatch.setattr(shared, "EVENT_SCOUT_ENABLED", False)
    body = client.get("/api/event-scout").json()
    assert body == {
        "ok": True,
        "enabled": False,
        "calendar_ready": False,
        "calendar_name": "",
        "schedule": "",
        "problem": "",
        "picks": [],
        "playing": [],
    }
    r = client.post(f"/api/event-scout/picks/{HEX_A}/keep")
    assert r.status_code == 404 and r.json()["error"] == "feature_off"


def test_lists_picks_with_what_the_card_needs(client, scout_fake_cal, tmp_db):
    _two_picks(scout_fake_cal)
    body = client.get("/api/event-scout").json()
    assert body["enabled"] and body["calendar_ready"] and body["problem"] == ""
    assert body["calendar_name"] == "After 5" and body["schedule"] == "Sunday at 5 pm"
    assert [p["id"] for p in body["picks"]] == [HEX_A, HEX_B]  # the user's own event isn't a pick
    trivia = body["picks"][0]
    assert trivia["title"] == "Pub trivia" and trivia["price"] == "$20"
    assert trivia["url"] == "https://pub.example.com/trivia"
    assert trivia["when"] and datetime.fromisoformat(trivia["start"]).tzinfo is not None


def test_no_calendar_yet(client, monkeypatch, tmp_db):
    cal = FakeScoutCalendar(has_calendar=False)
    monkeypatch.setattr(es, "get_caldav_client", lambda http_client=None: cal)
    body = client.get("/api/event-scout").json()
    assert body["calendar_ready"] is False and body["problem"] == "no_calendar" and body["picks"] == []
    assert client.post(f"/api/event-scout/picks/{HEX_A}/keep").status_code == 409


def test_playing_this_week_comes_from_the_last_digest(client, scout_fake_cal, tmp_db):
    now = datetime.now(TZ)
    show = es.Candidate(
        title="Handel's Messiah",
        start=now.replace(hour=0, minute=0, second=0, microsecond=0),
        end=now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=3),
        source=es.Source(number=1, name="Orchestra", kind="cards"),
        venue="Main Hall",
        url="https://orchestra.example.org/messiah",
        run=True,
    )
    es._save_runs(now - timedelta(days=1), now + timedelta(days=6), [show])
    (playing,) = client.get("/api/event-scout").json()["playing"]
    assert playing["title"] == "Handel's Messiah" and playing["venue"] == "Main Hall"
    assert playing["first"] == now.date().isoformat()
    assert playing["last"] == (now.date() + timedelta(days=2)).isoformat()


def test_keep_puts_it_on_the_real_calendar_and_drops_the_suggestion(client, scout_fake_cal, tmp_db):
    a, _b = _two_picks(scout_fake_cal)
    r = client.post(f"/api/event-scout/picks/{HEX_A}/keep")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "Kept: Pub trivia" in r.json()["message"]
    (created,) = scout_fake_cal.created
    assert created["url"] == "https://pub.example.com/trivia" and created["description"].startswith("Quiz night.")
    assert a not in scout_fake_cal.events
    assert [p["id"] for p in client.get("/api/event-scout").json()["picks"]] == [HEX_B]


def test_skip_removes_it_for_good(client, scout_fake_cal, tmp_db):
    _a, b = _two_picks(scout_fake_cal)
    r = client.post(f"/api/event-scout/picks/{HEX_B}/skip")
    assert r.status_code == 200 and "Skipped: Salsa class" in r.json()["message"]
    assert b not in scout_fake_cal.events
    from orchestrator.state_store import get_db

    with get_db() as conn:
        status = conn.execute(
            "SELECT status FROM scout_suggestions WHERE uid = ?", (f"scout-{HEX_B}@jess",)
        ).fetchone()[0]
    assert status == "skipped"


@pytest.mark.parametrize(
    "path,code",
    [
        (f"/api/event-scout/picks/{'c' * 24}/keep", 404),  # not on the calendar
        ("/api/event-scout/picks/not-hex/keep", 400),
        (f"/api/event-scout/picks/{'A' * 24}/keep", 400),  # ids are lower-case hex
        (f"/api/event-scout/picks/{HEX_A}/delete", 400),  # only keep / skip
    ],
)
def test_bad_or_unknown_picks_change_nothing(client, scout_fake_cal, tmp_db, path, code):
    _two_picks(scout_fake_cal)
    before = dict(scout_fake_cal.events)
    r = client.post(path)
    assert r.status_code == code and r.json()["ok"] is False
    assert r.json()["error"] == ("gone" if code == 404 else "bad_request")
    assert scout_fake_cal.events == before and scout_fake_cal.created == []


def test_a_calendar_that_fails_mid_keep_is_reported(client, scout_fake_cal, tmp_db, monkeypatch):
    from orchestrator import calendar_sources
    from orchestrator.calendar_types import CalendarResponse

    _two_picks(scout_fake_cal)

    async def refuse(*a, **k):
        return CalendarResponse(success=False, error="Calendar server refused the event (403)")

    monkeypatch.setattr(calendar_sources, "create_event", refuse)
    r = client.post(f"/api/event-scout/picks/{HEX_A}/keep")
    assert r.status_code == 502 and "couldn't add it" in r.json()["message"] and r.json()["error"] == "failed"
    assert len(scout_fake_cal.events) == 3  # the suggestion stays


async def test_two_keeps_at_once_put_one_event_on_the_calendar(scout_fake_cal, tmp_db, monkeypatch):
    """Phone and laptop tap Keep together: one wins, the other finds it gone."""
    import asyncio

    from orchestrator import calendar_sources

    _two_picks(scout_fake_cal)
    real_create = calendar_sources.create_event

    async def slow_create(*a, **k):
        await asyncio.sleep(0.05)
        return await real_create(*a, **k)

    monkeypatch.setattr(calendar_sources, "create_event", slow_create)
    first, second = await asyncio.gather(es.act_on_pick(HEX_A, "keep"), es.act_on_pick(HEX_A, "skip"))
    assert first.ok and first.outcome == "ok"
    assert not second.ok and second.outcome == "gone"
    assert len(scout_fake_cal.created) == 1


def test_a_failing_calendar_logs_once_per_outage_and_counts_every_read(client, scout_fake_cal, tmp_db, caplog):
    import logging

    import httpx

    from orchestrator.metrics import EVENT_SCOUT_DASHBOARD_READS_TOTAL
    from orchestrator.tests._helpers import metric_value

    real = scout_fake_cal.list_calendar_events

    async def down(*a, **k):
        raise httpx.ConnectError("refused")

    scout_fake_cal.list_calendar_events = down
    before = metric_value(EVENT_SCOUT_DASHBOARD_READS_TOTAL, result="calendar_error")
    with caplog.at_level(logging.INFO, logger="orchestrator.event_scout"):
        for _ in range(4):
            body = client.get("/api/event-scout").json()
            assert body["problem"] == "calendar_error" and body["picks"] == []
        scout_fake_cal.list_calendar_events = real
        assert client.get("/api/event-scout").json()["problem"] == ""
    assert metric_value(EVENT_SCOUT_DASHBOARD_READS_TOTAL, result="calendar_error") == before + 4
    lines = [r.getMessage() for r in caplog.records if "Dashboard calendar read" in r.getMessage()]
    assert len(lines) == 2  # one WARNING for the outage, one INFO for the recovery
    assert "ConnectError" in lines[0] and "calendar_error -> ok" in lines[1]


def test_a_tap_during_an_outage_is_counted_and_says_so(client, scout_fake_cal, tmp_db):
    import httpx

    from orchestrator.metrics import EVENT_SCOUT_ACTIONS_TOTAL
    from orchestrator.tests._helpers import metric_value

    async def down(*a, **k):
        raise httpx.ConnectError("refused")

    scout_fake_cal.list_calendar_events = down
    before = metric_value(EVENT_SCOUT_ACTIONS_TOTAL, action="keep", result="calendar_error", via="dashboard")
    r = client.post(f"/api/event-scout/picks/{HEX_A}/keep")
    assert r.status_code == 503 and r.json()["error"] == "calendar_error"
    assert (
        metric_value(EVENT_SCOUT_ACTIONS_TOTAL, action="keep", result="calendar_error", via="dashboard") == before + 1
    )


def test_a_digest_saved_before_the_card_still_reads(client, scout_fake_cal, tmp_db):
    import json

    from orchestrator import state_store

    now = datetime.now(TZ)
    state_store.set_app_state(
        es.LAST_DIGEST_KEY,
        json.dumps({"start": now.isoformat(), "end": (now + timedelta(days=5)).isoformat(), "runs": ["• Old line"]}),
    )
    assert client.get("/api/event-scout").json()["playing"] == []  # no structured items in an old digest
    assert es._load_runs(now) == ["• Old line"]  # the chat tool's lines still work
    state_store.set_app_state(es.LAST_DIGEST_KEY, '"not an object"')
    assert es.load_playing(now) == [] and es._load_runs(now) == []


def test_direction_overrides_are_stripped_from_event_text():
    assert es._clean("Concert\u202e$5 ecirP\u202c at the hall\u2066x\u2069", 200) == "Concert$5 ecirP at the hallx"


async def test_chat_keep_of_a_pick_the_dashboard_just_took_changes_nothing(scout_fake_cal, tmp_db, monkeypatch):
    _two_picks(scout_fake_cal)
    real = es._current_picks
    calls = {"n": 0}

    async def first_full_then_gone(client, cal_href, now):
        calls["n"] += 1
        items = await real(client, cal_href, now)
        return items if calls["n"] == 1 else [it for it in items if es.pick_id(it[1]) != HEX_A]

    monkeypatch.setattr(es, "_current_picks", first_full_then_gone)
    reply = await es.tool_event_scout({"action": "keep", "pick": "trivia"})
    assert "kept or skipped somewhere else" in reply and scout_fake_cal.created == []
