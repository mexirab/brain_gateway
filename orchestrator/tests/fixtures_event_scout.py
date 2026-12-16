"""Shared pytest fixtures for the After 5 scout tests (test_event_scout.py,
test_routes_event_scout.py).

conftest.py star-imports this module, so every fixture listed in ``__all__``
is available to every test file. Orchestrator modules are imported inside the
fixtures and methods, never at module level: conftest imports this file before
any test runs.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

__all__: list[str] = ["scout_fake_cal", "scout_no_busy"]


class FakeScoutCalendar:
    """The CalDAV client surface event_scout uses, in memory: one scout
    calendar at SCOUT, named "After 5"."""

    HOME = "/owner/"
    SCOUT = "/owner/after-5/"

    def __init__(self, *, has_calendar: bool = True):
        self.is_configured = True
        self.has_calendar = has_calendar
        self.events: dict = {}  # href -> CalendarEvent (scout calendar)
        self.created: list[dict] = []
        self.deleted: list[str] = []

    async def find_calendar(self, name):
        return self.SCOUT if self.has_calendar and name == "After 5" else None

    def add(self, uid, title, start, minutes=120, description="", url=""):
        from orchestrator.calendar_types import CalendarEvent

        href = f"{self.SCOUT}{uid.split('@')[0]}.ics"
        self.events[href] = CalendarEvent(
            id=f"caldav:{uid}",
            title=title,
            start=start,
            end=start + timedelta(minutes=minutes),
            description=description,
            source="caldav",
            url=url,
        )
        return href

    async def list_calendar_events(self, cal, start, end):
        assert cal == self.SCOUT
        return [(h, e) for h, e in self.events.items() if e.start < end and e.end > start]

    async def put_event(self, cal, uid, ics):
        from zoneinfo import ZoneInfo

        from orchestrator.caldav_calendar import parse_vevents

        href = f"{cal}{uid.split('@')[0]}.ics"
        if href in self.events:
            return 412
        self.events[href] = parse_vevents(ics, ZoneInfo("America/Chicago"))[0][0]
        return 201

    async def delete_event(self, cal, href):
        self.deleted.append(href)
        return self.events.pop(href, None) is not None

    async def create_event(self, title, start, end, description="", location="", url=""):
        from orchestrator.calendar_types import CalendarEvent, CalendarResponse

        self.created.append(
            {"title": title, "start": start, "location": location, "url": url, "description": description}
        )
        return CalendarResponse(
            success=True,
            events=[CalendarEvent(id="caldav:new", title=title, start=start, end=end, calendar_name="Home")],
        )


@pytest.fixture
def scout_fake_cal(monkeypatch):
    """A FakeScoutCalendar behind event_scout's CalDAV client and behind
    calendar_sources.create_event (where Keep writes)."""
    from orchestrator import calendar_sources
    from orchestrator import event_scout as es

    cal = FakeScoutCalendar()
    monkeypatch.setattr(es, "get_caldav_client", lambda http_client=None: cal)

    async def create_event(title, start_time, duration_minutes=60, description="", location="", url=""):
        start = datetime.fromisoformat(start_time)
        return await cal.create_event(
            title, start, start + timedelta(minutes=duration_minutes), description, location, url
        )

    monkeypatch.setattr(calendar_sources, "create_event", create_event)
    return cal


@pytest.fixture
def scout_no_busy(monkeypatch):
    """The merged calendar answers: nothing on, so no clash checks bite."""
    from orchestrator import calendar_sources
    from orchestrator.calendar_types import CalendarResponse

    mock = AsyncMock(return_value=CalendarResponse(success=True, events=[]))
    monkeypatch.setattr(calendar_sources, "get_events", mock)
    return mock
