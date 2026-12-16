"""
Tests for orchestrator/work_hours.py — when work items come first — and the
profile's `work:` section it reads.

Covers: area words, HH:MM parsing and window checks, the work window (start
inclusive, end exclusive, workdays only, empty days = never), the fallback for
an unusable hand-edited window, the per-day pick used by the evening briefing,
the stable area sort, and parsing of a malformed `work:` profile section.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from orchestrator import user_profile, work_hours
from orchestrator.user_profile import UserProfile

# 2026-12-14 is a Monday; 2026-12-19 a Saturday.
MON = date(2026, 12, 14)
SAT = date(2026, 12, 19)


def _at(day: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m)


@pytest.fixture
def profile(monkeypatch):
    """Install a profile singleton; returns a setter for its work window."""

    def _set(days=("mon", "tue", "wed", "thu", "fri"), start="09:00", end="17:00"):
        monkeypatch.setattr(user_profile, "_profile", UserProfile(work_days=list(days), work_start=start, work_end=end))

    _set()
    return _set


# ---------------------------------------------------------------------------
# Area words
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "area"),
    [
        ("work", "work"),
        ("WORK ", "work"),
        ("job", "work"),
        ("office", "work"),
        ("personal", "personal"),
        ("home", "personal"),
        ("", "personal"),
        (None, "personal"),
        ("banana", "personal"),
    ],
)
def test_normalize_area(word, area):
    assert work_hours.normalize_area(word) == area


def test_is_area_only_for_known_words():
    assert work_hours.is_area("work") and work_hours.is_area("Personal")
    assert not work_hours.is_area("banana")
    assert not work_hours.is_area(None)


# ---------------------------------------------------------------------------
# Times and windows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["9:00x", "24:00", "12:60", "noon", "", None, 900, "9"])
def test_parse_hhmm_rejects_junk(value):
    assert work_hours.parse_hhmm(value) is None


def test_parse_hhmm_reads_valid_times():
    assert work_hours.parse_hhmm("09:30").hour == 9
    assert work_hours.parse_hhmm("23:59").minute == 59


def test_window_problem():
    assert work_hours.window_problem("09:00", "17:00") is None
    assert "before" in work_hours.window_problem("17:00", "09:00")
    assert "before" in work_hours.window_problem("09:00", "09:00")
    assert "start" in work_hours.window_problem("nine", "17:00")
    assert "end" in work_hours.window_problem("09:00", "five")


# ---------------------------------------------------------------------------
# The work window
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (_at(MON, "09:00"), True),  # start is inside
        (_at(MON, "12:30"), True),
        (_at(MON, "16:59"), True),
        (_at(MON, "17:00"), False),  # end is outside
        (_at(MON, "08:59"), False),
        (_at(SAT, "12:00"), False),  # not a workday
    ],
)
def test_default_window_is_weekdays_nine_to_five(profile, when, expected):
    assert work_hours.is_work_time(when) is expected
    assert work_hours.preferred_area(when) == ("work" if expected else "personal")


def test_custom_days_and_hours(profile):
    profile(days=["sat"], start="10:00", end="14:00")
    assert work_hours.is_work_time(_at(SAT, "10:30"))
    assert not work_hours.is_work_time(_at(SAT, "14:00"))
    assert not work_hours.is_work_time(_at(MON, "11:00"))


def test_empty_days_means_never_work_time(profile):
    profile(days=[])
    assert not work_hours.is_work_time(_at(MON, "12:00"))
    assert work_hours.preferred_area_on(MON) == "personal"


def test_unusable_window_falls_back_to_default_times(profile):
    profile(start="17:00", end="09:00")
    assert work_hours.is_work_time(_at(MON, "12:00"))
    assert not work_hours.is_work_time(_at(MON, "18:00"))


def test_preferred_area_on_follows_workdays(profile):
    assert work_hours.preferred_area_on(MON) == "work"
    assert work_hours.preferred_area_on(SAT) == "personal"


def test_current_settings_reports_the_profile(profile):
    profile(days=["mon", "wed"], start="08:30", end="16:00")
    assert work_hours.current_settings() == {"days": ["mon", "wed"], "start": "08:30", "end": "16:00"}


# ---------------------------------------------------------------------------
# Sorting
# ---------------------------------------------------------------------------


def test_sort_by_area_moves_groups_and_keeps_order():
    items = [
        {"id": 1, "area": "personal"},
        {"id": 2, "area": "work"},
        {"id": 3, "area": None},
        {"id": 4, "area": "work"},
    ]
    work_first = work_hours.sort_by_area(items, "work", lambda i: i["area"])
    assert [i["id"] for i in work_first] == [2, 4, 1, 3]
    personal_first = work_hours.sort_by_area(items, "personal", lambda i: i["area"])
    assert [i["id"] for i in personal_first] == [1, 3, 2, 4]


# ---------------------------------------------------------------------------
# Profile `work:` section
# ---------------------------------------------------------------------------


def test_profile_defaults_without_a_work_section():
    p = UserProfile.from_dict({})
    assert p.work_days == ["mon", "tue", "wed", "thu", "fri"]
    assert (p.work_start, p.work_end) == ("09:00", "17:00")


def test_profile_reads_the_work_section():
    p = UserProfile.from_dict({"work": {"days": ["Sat", "sun"], "start": "07:00", "end": "15:30"}})
    assert p.work_days == ["sat", "sun"]
    assert (p.work_start, p.work_end) == ("07:00", "15:30")


@pytest.mark.parametrize(
    "work",
    [
        pytest.param("weekdays", id="string-section"),
        pytest.param({"days": "mon"}, id="string-days"),
        pytest.param(None, id="null-section"),
    ],
)
def test_profile_survives_a_malformed_work_section(work):
    p = UserProfile.from_dict({"work": work})
    assert p.work_days == ["mon", "tue", "wed", "thu", "fri"]
    assert p.work_start == "09:00"


def test_save_profile_partial_writes_work_keys(tmp_path, monkeypatch):
    import yaml

    overrides = tmp_path / "user_profile_overrides.yaml"
    monkeypatch.setattr(user_profile, "_OVERRIDES_PATH", str(overrides))
    monkeypatch.setattr(user_profile, "_profile", None)
    p = user_profile.save_profile_partial({"work_days": ["mon"], "work_start": "10:00", "work_end": "12:00"})
    assert yaml.safe_load(overrides.read_text())["work"] == {"days": ["mon"], "start": "10:00", "end": "12:00"}
    assert (p.work_days, p.work_start, p.work_end) == (["mon"], "10:00", "12:00")


@pytest.mark.parametrize(
    ("raw", "clock"),
    [
        pytest.param(1050, "17:30", id="yaml-base60-1730"),
        pytest.param(510, "08:30", id="yaml-base60-0830"),
        pytest.param(0, "00:00", id="midnight"),
        pytest.param("10:15", "10:15", id="quoted"),
    ],
)
def test_profile_reads_unquoted_yaml_times(raw, clock):
    """PyYAML reads an unquoted 17:30 as 1050 (base 60): it must still mean 17:30."""
    p = UserProfile.from_dict({"work": {"start": raw, "end": raw}})
    assert (p.work_start, p.work_end) == (clock, clock)


def test_unquoted_times_in_a_real_yaml_file():
    import yaml

    p = UserProfile.from_dict(yaml.safe_load("work:\n  start: 8:30\n  end: 17:30\n"))
    assert (p.work_start, p.work_end) == ("08:30", "17:30")


def test_profile_accepts_full_day_names_and_drops_unknown(caplog):
    p = UserProfile.from_dict({"work": {"days": ["Friday", "monday", "mon-fri", "wed"]}})
    assert p.work_days == ["mon", "wed", "fri"]
    assert "1 unrecognized day name" in caplog.text
    assert "mon-fri" not in caplog.text


def test_unusable_window_warns_once(profile, caplog, monkeypatch):
    monkeypatch.setattr(work_hours, "_warned_window", None)
    profile(start="17:00", end="09:00")
    for _ in range(3):
        work_hours.is_work_time(_at(MON, "12:00"))
    assert caplog.text.count("work window is unusable") == 1


def test_current_settings_shows_only_real_weekdays(profile):
    profile(days=["fri", "funday", "mon"])
    assert work_hours.current_settings()["days"] == ["mon", "fri"]
