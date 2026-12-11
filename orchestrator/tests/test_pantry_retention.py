"""Tests for the pantry_events retention prune (pantry_consumption.prune_events,
run by the daily pantry_decay job) and its PANTRY_EVENTS_RETENTION_DAYS setting.

The undo-safety cases are the point: undo_cook (14 days), undo_other (48 h)
and recent_other (14 days) read ledger rows, so all three must stay inside
the 30-day floor, and a prune must never leave an undo reading the wrong rows.

Shared fixtures + helpers: fixtures_pantry (temp DB, no model, no HA, no
push). Food names are invented/generic.
"""

import re
from datetime import datetime, timedelta

import pytest

from orchestrator import pantry_consumption as pc
from orchestrator import pantry_manager as pm
from orchestrator import shared, state_store
from orchestrator.tests._helpers import capture_logs, metric_value
from orchestrator.tests.fixtures_memory import make_settings
from orchestrator.tests.fixtures_pantry import add, cooks, db, entry, insert_plan, item, set_cooked_at

pytestmark = pytest.mark.usefixtures("pantry_env")


def _ago(days=0, hours=0):
    return (datetime.now() - timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


def _age_events(days, where="1 = 1", params=()):
    """Move matching ledger rows ``days`` into the past."""
    with db() as conn:
        conn.execute(f"UPDATE pantry_events SET at = ? WHERE {where}", (_ago(days), *params))


def _event_ids():
    with db() as conn:
        return [r[0] for r in conn.execute("SELECT id FROM pantry_events ORDER BY id")]


def _new_ids(before):
    return [i for i in _event_ids() if i not in before]


def _runs(result):
    return metric_value(pc.PANTRY_EVENTS_PRUNE_RUNS, result=result)


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


class TestWindow:
    def test_deletes_only_rows_older_than_the_window(self):
        beans = add("Black beans", qty=5)  # add row, ref_type NULL
        old_ids = _event_ids()
        pm.consume_item(beans["id"])  # 4
        edge_ids = _new_ids(old_ids)
        pm.consume_item(beans["id"])  # 3
        recent_ids = _new_ids(old_ids + edge_ids)
        assert len(old_ids) == len(edge_ids) == len(recent_ids) == 1
        _age_events(400, "id = ?", old_ids)
        _age_events(366, "id = ?", edge_ids)
        _age_events(364, "id = ?", recent_ids)
        pruned0, ok0 = metric_value(pc.PANTRY_EVENTS_PRUNED), _runs("ok")

        assert pc.prune_events() == len(old_ids) + 1
        assert _event_ids() == recent_ids
        assert metric_value(pc.PANTRY_EVENTS_PRUNED) == pruned0 + len(old_ids) + 1
        assert _runs("ok") == ok0 + 1
        # The inventory itself is untouched: only history goes.
        assert item(beans["id"])["qty"] == 3
        # Nothing left to do: idempotent.
        assert pc.prune_events() == 0
        assert _event_ids() == recent_ids

    def test_empty_ledger(self):
        ok0 = _runs("ok")
        assert pc.prune_events() == 0
        assert _runs("ok") == ok0 + 1

    def test_setting_moves_the_window(self, monkeypatch):
        beans = add("Black beans", qty=5)
        _age_events(100)
        assert pc.prune_events() == 0  # 365-day default
        monkeypatch.setattr(shared, "PANTRY_EVENTS_RETENTION_DAYS", 90)
        assert pc.prune_events() == 1
        assert item(beans["id"])["qty"] == 5

    def test_floor_reapplied_even_if_setting_is_patched_low(self, monkeypatch):
        add("Black beans", qty=5)
        add("Olive oil", level="full")
        first, second = _event_ids()
        _age_events(pc.RETENTION_MIN_DAYS + 1, "id = ?", (first,))
        _age_events(pc.RETENTION_MIN_DAYS - 1, "id = ?", (second,))
        monkeypatch.setattr(shared, "PANTRY_EVENTS_RETENTION_DAYS", 1)
        assert pc.prune_events() == 1  # a 1-day window would have taken both
        assert _event_ids() == [second]

    def test_explicit_now(self):
        add("Black beans", qty=5)
        assert pc.prune_events(now=datetime.now() + timedelta(days=366)) == 1
        assert _event_ids() == []


# ---------------------------------------------------------------------------
# Undo safety
# ---------------------------------------------------------------------------


class TestUndoSafety:
    def test_a_cook_inside_the_undo_window_survives_a_prune_at_the_floor(self, monkeypatch):
        """undo_cook works for UNDO_COOK_DAYS, under the 30-day floor, so its
        rows never go. An older cook → undo cycle of the same entry is history:
        its rows and its uncook marker go together, and the undo still gives
        back only the latest cook."""
        beans = add("Black beans", qty=5)
        oil = add("Olive oil", level="full")
        p = insert_plan(dinner=[("black beans", "2 cans"), ("olive oil", "1 tbsp")])
        pc.cook_entry(p["dinner_id"])  # beans 3, oil half
        pc.undo_cook(p["dinner_id"])  # beans 5, oil full
        history = _event_ids()
        pc.cook_entry(p["dinner_id"])  # beans 3, oil half
        latest_cook = _new_ids(history)
        assert len(history) == 7 and len(latest_cook) == 2  # 2 adds, 2 consume, 2 adjust, marker
        _age_events(400, f"id <= {history[-1]}")
        recent = pc.UNDO_COOK_DAYS - 1
        _age_events(recent, f"id > {history[-1]}")
        set_cooked_at(p["dinner_id"], recent)
        monkeypatch.setattr(shared, "PANTRY_EVENTS_RETENTION_DAYS", 1)  # below the floor: 30 applies

        assert pc.prune_events() == 7
        assert _event_ids() == latest_cook
        assert pc.undo_cook(p["dinner_id"]) == {"ok": True, "restored": 2}
        assert item(beans["id"])["qty"] == 5  # not 7: the first cook isn't given back twice
        assert item(oil["id"])["level"] == "full"

    def test_a_cook_past_the_undo_window_is_history(self):
        """Nothing is kept past the window: a year-old cook's rows go, and its
        undo is refused by age (not by missing rows)."""
        beans = add("Black beans", qty=5)
        p = insert_plan(dinner=[("black beans", "2 cans")])
        pc.cook_entry(p["dinner_id"])  # 3
        with db() as conn:
            conn.execute(
                "INSERT INTO pantry_events (item_id, kind, source, ref_type, ref_id, at) "
                "VALUES (1, 'consume', 'cook', 'cook_other', ?, ?)",
                (p["dinner_id"], _ago(1)),
            )
        _age_events(400)
        set_cooked_at(p["dinner_id"], 400)
        assert pc.prune_events() == 3  # beans add, the cook's consume row, the cook_other row
        assert _event_ids() == []
        res = pc.undo_cook(p["dinner_id"])
        assert res["ok"] is False and res["status_code"] == 409
        assert entry(p["dinner_id"])["status"] == "cooked"
        assert item(beans["id"])["qty"] == 3

    def test_uncooked_entry_rows_go_and_a_recook_undo_stays_exact(self):
        """Once undone, an entry's old rows are history; a later re-cook's
        undo reads only its own rows."""
        beans = add("Black beans", qty=5)
        p = insert_plan(dinner=[("black beans", "2 cans")])
        pc.cook_entry(p["dinner_id"])
        pc.undo_cook(p["dinner_id"])
        assert entry(p["dinner_id"])["status"] == "planned"
        n = len(_event_ids())  # add, consume, adjust, undo marker
        _age_events(400)
        assert pc.prune_events() == n == 4
        assert _event_ids() == []

        pc.cook_entry(p["dinner_id"])  # 5 → 3
        assert item(beans["id"])["qty"] == 3
        assert pc.undo_cook(p["dinner_id"]) == {"ok": True, "restored": 1}
        assert item(beans["id"])["qty"] == 5

    def test_undo_other_survives_a_prune_at_the_floor(self, monkeypatch):
        """undo_other reads rows up to OTHER_UNDO_HOURS old: even at the
        30-day floor they're never pruned."""
        beans = add("Black beans", qty=5)
        res = pc.cook_other(item_ids=[beans["id"]], dish="Bean bowl")
        assert res["ok"] and item(beans["id"])["qty"] == 4
        stamp = _ago(hours=pc.OTHER_UNDO_HOURS - 1)
        with db() as conn:
            conn.execute("UPDATE pantry_cooks SET cooked_at = ? WHERE id = ?", (stamp, res["cook_id"]))
            conn.execute("UPDATE pantry_events SET at = ?", (stamp,))
        monkeypatch.setattr(shared, "PANTRY_EVENTS_RETENTION_DAYS", 1)  # below the floor: 30 applies

        assert pc.prune_events() == 0
        assert pc.recent_other()[0]["items"] == ["Black beans"]
        assert pc.undo_other(res["cook_id"])["restored"] == 1
        assert item(beans["id"])["qty"] == 5
        assert cooks()[0]["status"] == "undone"

    def test_floor_stays_above_every_time_limited_reader(self):
        """If someone raises UNDO_COOK_DAYS, OTHER_UNDO_HOURS or
        RECENT_OTHER_MAX_DAYS past the floor, the prune could eat rows those
        still read: raise the floor too (here and in
        config.validate_pantry_config)."""
        assert pc.RETENTION_MIN_DAYS > pc.UNDO_COOK_DAYS
        assert pc.RETENTION_MIN_DAYS * 24 > pc.OTHER_UNDO_HOURS
        assert pc.RETENTION_MIN_DAYS > pc.RECENT_OTHER_MAX_DAYS
        assert pc.recent_other(days=10_000) == []  # clamped, not an error


# ---------------------------------------------------------------------------
# The walk: strict id prefix, batches, cap
# ---------------------------------------------------------------------------


class TestWalk:
    def test_stops_at_first_row_inside_the_window(self):
        """Clock went back (DST): an older-dated row after a newer one waits,
        so an uncook marker is never deleted before the cook rows it closes."""
        for name in ("Black beans", "Olive oil", "Rolled oats"):
            add(name, qty=1)
        a, b, c = _event_ids()
        _age_events(400, "id = ?", (a,))
        _age_events(10, "id = ?", (b,))
        _age_events(400, "id = ?", (c,))
        assert pc.prune_events() == 1
        assert _event_ids() == [b, c]

    def test_future_dated_row_holds_back_with_a_warning(self):
        add("Black beans", qty=1)
        add("Olive oil", qty=1)
        a, b = _event_ids()
        with db() as conn:
            conn.execute(
                "UPDATE pantry_events SET at = ? WHERE id = ?",
                ((datetime.now() + timedelta(days=5)).isoformat(timespec="seconds"), a),
            )
        _age_events(400, "id = ?", (b,))
        held0, ok0 = _runs("held_back"), _runs("ok")
        with capture_logs("orchestrator.pantry_consumption") as logs:
            assert pc.prune_events() == 0
        assert f"held back by out-of-order row {a}" in logs.text
        assert _event_ids() == [a, b]
        assert (_runs("held_back"), _runs("ok")) == (held0 + 1, ok0)

    def test_future_dated_row_alone_is_reported(self):
        """Dated in the future with nothing old behind it: still a hold."""
        add("Black beans", qty=1)
        add("Olive oil", qty=1)
        a, b = _event_ids()
        with db() as conn:
            conn.execute(
                "UPDATE pantry_events SET at = ? WHERE id = ?",
                ((datetime.now() + timedelta(days=3)).isoformat(timespec="seconds"), a),
            )
        held0 = _runs("held_back")
        with capture_logs("orchestrator.pantry_consumption") as logs:
            assert pc.prune_events() == 0
        assert _runs("held_back") == held0 + 1
        assert f"held back by out-of-order row {a}" in logs.text
        assert _event_ids() == [a, b]

    def test_fast_clock_row_holding_older_rows_is_reported(self):
        """A row written while the clock ran 30 days fast sits inside the window
        with older rows behind it: they wait until it ages out (fails safe),
        and the run says so instead of "ok"."""
        for i in range(4):
            add(f"Spice {i}", qty=1)
        first, skewed, *behind = _event_ids()
        _age_events(400, "id = ?", (first,))
        _age_events(350, "id = ?", (skewed,))  # really ~380 days old
        _age_events(375, f"id IN ({behind[0]}, {behind[1]})")
        held0, ok0 = _runs("held_back"), _runs("ok")
        with capture_logs("orchestrator.pantry_consumption") as logs:
            assert pc.prune_events() == 1
        assert _event_ids() == [skewed, *behind]
        assert (_runs("held_back"), _runs("ok")) == (held0 + 1, ok0)
        assert re.search(rf"held back by out-of-order row {skewed}; .* leaves the window in ~1[56] day", logs.text)

    def test_dst_sized_disorder_is_not_reported(self):
        for i in range(3):
            add(f"Spice {i}", qty=1)
        a, b, c = _event_ids()
        _age_events(400, "id = ?", (a,))
        _age_events(364, "id = ?", (b,))
        _age_events(366, "id = ?", (c,))  # behind b, but within HOLD_SLACK_DAYS
        held0, ok0 = _runs("held_back"), _runs("ok")
        assert pc.prune_events() == 1
        assert (_runs("held_back"), _runs("ok")) == (held0, ok0 + 1)

    def test_days_until(self):
        cut = datetime(2026, 1, 1)
        assert pc._days_until("2026-01-10T00:00:00", cut) == 10
        assert pc._days_until("2025-12-31T00:00:00", cut) == 1
        assert pc._days_until("not a date", cut) == -1

    def test_batches_and_per_run_cap(self, monkeypatch):
        for i in range(10):
            add(f"Spice {i}", qty=1)
        _age_events(400)
        monkeypatch.setattr(pc, "PRUNE_BATCH", 3)
        monkeypatch.setattr(pc, "PRUNE_MAX_BATCHES", 2)
        capped0, ok0 = _runs("capped"), _runs("ok")
        with capture_logs("orchestrator.pantry_consumption") as logs:
            assert pc.prune_events() == 6
        assert _runs("capped") == capped0 + 1
        assert "per-run cap hit" in logs.text
        assert len(_event_ids()) == 4
        assert pc.prune_events() == 4
        assert _runs("ok") == ok0 + 1
        assert _event_ids() == []

    def test_real_batch_size(self, monkeypatch):
        """The unpatched PRUNE_BATCH: a full batch binds that many ids in one DELETE."""
        n = pc.PRUNE_BATCH + 1
        with db() as conn:
            conn.executemany(
                "INSERT INTO pantry_events (item_id, kind, source, at) VALUES (1, 'add', 'manual', ?)",
                [(_ago(400),)] * n,
            )
        opened = []
        real = state_store.get_db

        def counting():
            opened.append(1)
            return real()

        monkeypatch.setattr(state_store, "get_db", counting)
        assert pc.prune_events() == n
        assert len(opened) == 2
        assert _event_ids() == []

    def test_one_transaction_per_batch(self, monkeypatch):
        for i in range(7):
            add(f"Spice {i}", qty=1)
        _age_events(400)
        monkeypatch.setattr(pc, "PRUNE_BATCH", 3)
        opened = []
        real = state_store.get_db

        def counting():
            opened.append(1)
            return real()

        monkeypatch.setattr(state_store, "get_db", counting)
        assert pc.prune_events() == 7
        assert len(opened) == 3  # 3 + 3 + 1


# ---------------------------------------------------------------------------
# Errors, the daily job, logs
# ---------------------------------------------------------------------------


class TestJob:
    def test_error_counted_not_raised(self, monkeypatch):
        def boom():
            raise RuntimeError("disk")

        monkeypatch.setattr(state_store, "get_db", boom)
        err0 = _runs("error")
        assert pc.prune_events() == 0
        assert _runs("error") == err0 + 1

    def test_failure_mid_walk_reports_what_was_deleted(self, monkeypatch):
        for i in range(5):
            add(f"Spice {i}", qty=1)
        _age_events(400)
        monkeypatch.setattr(pc, "PRUNE_BATCH", 2)
        real, calls = state_store.get_db, []

        def flaky():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("database is locked")
            return real()

        monkeypatch.setattr(state_store, "get_db", flaky)
        err0, pruned0 = _runs("error"), metric_value(pc.PANTRY_EVENTS_PRUNED)
        with capture_logs("orchestrator.pantry_consumption") as logs:
            assert pc.prune_events() == 2
        assert "Ledger prune failed after 2 row(s): RuntimeError" in logs.text
        assert _runs("error") == err0 + 1
        assert metric_value(pc.PANTRY_EVENTS_PRUNED) == pruned0 + 2
        assert len(_event_ids()) == 3  # the first batch stayed committed

    def test_run_decay_prunes(self):
        add("Black beans", qty=1)
        _age_events(400)
        assert pc.run_decay() == {"items": 0, "batches": 0}
        assert _event_ids() == []

    def test_prune_runs_even_when_decay_fails(self, monkeypatch):
        add("Black beans", qty=1)
        _age_events(400)

        def boom():
            raise RuntimeError("decay bug")

        monkeypatch.setattr(pc, "_run_decay", boom)
        assert pc.run_decay() == {"items": 0, "batches": 0}
        assert _event_ids() == []

    def test_decay_result_kept_when_prune_fails(self, monkeypatch):
        spinach = add("Spinach", location="fridge", qty=1, shelf_life_days=3)
        with db() as conn:
            conn.execute("UPDATE pantry_items SET last_confirmed_at = ? WHERE id = ?", (_ago(5), spinach["id"]))

        def boom(now, progress):
            raise RuntimeError("prune bug")

        monkeypatch.setattr(pc, "_prune_events", boom)
        err0 = _runs("error")
        assert pc.run_decay() == {"items": 1, "batches": 0}
        assert _runs("error") == err0 + 1

    def test_logs_counts_never_item_names(self):
        add("Saffron threads", qty=1)
        _age_events(400)
        with capture_logs("orchestrator.pantry_consumption") as logs:
            assert pc.prune_events() == 1
        assert "Ledger prune: 1 row(s) older than 365 days deleted" in logs.text
        assert "Saffron" not in logs.text


# ---------------------------------------------------------------------------
# PANTRY_EVENTS_RETENTION_DAYS
# ---------------------------------------------------------------------------


class TestConfig:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            pytest.param(None, 365, id="default"),
            pytest.param("90", 90, id="in-range"),
            pytest.param(str(pc.RETENTION_MIN_DAYS), pc.RETENTION_MIN_DAYS, id="floor-kept"),
            pytest.param(str(pc.RETENTION_MIN_DAYS - 1), 365, id="below-floor-default"),
            pytest.param("0", 365, id="zero-is-not-delete-everything"),
            pytest.param("-5", 365, id="negative"),
            pytest.param("3650", 3650, id="max-kept"),
            pytest.param("99999", 3650, id="above-max-clamped"),
            pytest.param("forever", 365, id="not-a-number"),
            pytest.param(" 120 ", 120, id="whitespace"),
            pytest.param("", 365, id="empty"),
        ],
    )
    def test_parse_and_clamp(self, raw, expected):
        env = {} if raw is None else {"PANTRY_EVENTS_RETENTION_DAYS": raw}
        assert make_settings(**env).pantry_events_retention_days == expected

    def test_shared_reexports_setting(self):
        from orchestrator.config import settings

        assert isinstance(settings.pantry_events_retention_days, int)
        assert hasattr(shared, "PANTRY_EVENTS_RETENTION_DAYS")
