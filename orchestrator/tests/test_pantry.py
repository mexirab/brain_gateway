"""Tests for pantry_manager (F-015 phase 1): inventory CRUD + event ledger,
name resolution, parsing/sanitising helpers, summaries.
Scan pipeline + barcode tests live in test_pantry_scan.py.

All vision / network calls are mocked. Grocery names are generic.
"""

import pytest

from orchestrator import pantry_manager as pm
from orchestrator.tests.fixtures_pantry import add

pytestmark = pytest.mark.usefixtures("pantry_env")


# ---------------------------------------------------------------------------
# Helpers: sanitising + parsing
# ---------------------------------------------------------------------------


class TestCleanName:
    def test_none_and_blank(self):
        assert pm._clean_name(None) == ""
        assert pm._clean_name("   ") == ""
        assert pm._clean_name("<>{}") == ""

    def test_markup_and_tool_syntax_stripped(self):
        out = pm._clean_name('<tool_call>{"name": "x"}</tool_call> oat milk')
        for ch in '<>{}":[]':
            assert ch not in out
        assert "oat milk" in out

    def test_control_chars_removed_and_capitalised(self):
        assert pm._clean_name("rice\x00‮\n crackers") == "Rice crackers"

    def test_unicode_letters_and_food_punctuation_kept(self):
        assert pm._clean_name("crème fraîche 2% (light)") == "Crème fraîche 2% (light)"
        assert pm._clean_name("salt_and_pepper") == "Salt and pepper"

    def test_length_cap(self):
        assert len(pm._clean_name("a" * 500)) == pm.MAX_NAME_LEN


class TestParseQty:
    @pytest.mark.parametrize("val", [None, "", True, False, "abc", float("nan"), "nan", -1, "-0.5", [1]])
    def test_rejects(self, val):
        assert pm._parse_qty(val) is None

    def test_values(self):
        assert pm._parse_qty(0) == 0
        assert pm._parse_qty("3.456") == 3.46
        assert pm._parse_qty(20_000) == pm.MAX_QTY
        assert pm._parse_qty(float("inf")) == pm.MAX_QTY

    def test_huge_integer_is_rejected_not_a_crash(self):
        # json.loads turns a 400-digit literal into an int, which float() can't hold.
        assert pm._parse_qty(10**400) is None


class TestParseIntDays:
    @pytest.mark.parametrize(
        "val",
        [
            None,
            "",
            True,
            0,
            -3,
            3651,
            "7.5",
            "x",
            float("inf"),
            float("nan"),
            10**30,
            pytest.param("9" * 400, id="400-digits"),
        ],
    )
    def test_rejects(self, val):
        assert pm._parse_int_days(val) is None

    def test_values(self):
        assert pm._parse_int_days("7") == 7
        assert pm._parse_int_days(3650) == 3650


class TestDefaultShelfLife:
    def test_name_hint_overrides_category_in_fridge(self):
        assert pm.default_shelf_life("protein", "fridge", "Eggs") == 28
        assert pm.default_shelf_life("protein", "fridge", "Chicken thighs") == 3

    def test_freezer_never_expires(self):
        assert pm.default_shelf_life("protein", "freezer", "Eggs") is None

    def test_pantry_table(self):
        assert pm.default_shelf_life("produce", "pantry", "Bananas") == 14
        assert pm.default_shelf_life("canned", "pantry", "Black beans") is None
        # Name hints are fridge-only.
        assert pm.default_shelf_life("protein", "pantry", "Eggs") is None


# ---------------------------------------------------------------------------
# Inventory CRUD
# ---------------------------------------------------------------------------


class TestAddItem:
    def test_count_item_and_event(self):
        res = pm.add_item("Eggs", category="protein", location="fridge", qty=12)
        assert res["ok"] and res["merged"] is False
        item = res["item"]
        assert (item["track_mode"], item["qty"], item["level"], item["shelf_life_days"]) == ("count", 12, None, 28)
        ev = pm.get_events(item["id"])
        assert len(ev) == 1 and ev[0]["kind"] == "add" and ev[0]["before"] is None
        assert ev[0]["after"]["qty"] == 12

    def test_inferred_modes(self):
        assert add("Olive oil", category="condiment")["track_mode"] == "level"
        assert add("Cumin", category="spice")["track_mode"] == "staple"
        assert add("Mystery", category="nonsense", location="garage")["category"] == "other"
        assert pm.get_item(add("Flour")["id"])["location"] == "pantry"

    def test_staple_never_half(self):
        assert add("Paprika", category="spice", level="half")["level"] == "full"

    def test_restock_count_adds(self):
        first = add("Yogurt cups", location="fridge", qty=2)
        res = pm.add_item("yogurt cup", location="fridge", qty=3)
        assert res["merged"] is True and res["item"]["id"] == first["id"]
        assert res["item"]["qty"] == 5
        res = pm.add_item("Yogurt cups", location="fridge")
        assert res["item"]["qty"] == 6

    def test_restock_level_resets_full_never_out(self):
        item = add("Olive oil", category="condiment")
        pm.mark_out(item["id"])
        assert pm.add_item("Olive oil", level="out")["item"]["level"] == "full"
        assert pm.add_item("Olive oil", level="half")["item"]["level"] == "half"

    def test_no_merge_across_locations_or_gone(self):
        a = add("Butter", location="fridge")
        b = add("Butter", location="freezer")
        assert a["id"] != b["id"]
        pm.update_item(a["id"], {"status": "gone"})
        c = pm.add_item("Butter", location="fridge")
        assert c["merged"] is False

    def test_barcode_merge_and_validation(self):
        a = add("Chickpeas", category="legume", qty=1, barcode="12345678")
        res = pm.add_item("Garbanzo can", qty=2, barcode="12345678")
        assert res["merged"] and res["item"]["id"] == a["id"] and res["item"]["qty"] == 3
        assert pm.add_item("X", barcode="12ab")["ok"] is False
        assert pm.add_item("X", barcode="١٢٣٤٥٦٧٨")["ok"] is False

    def test_restock_backfills_barcode(self):
        a = add("Rice", qty=1)
        pm.add_item("Rice", qty=1, barcode="987654321")
        assert pm.get_item(a["id"])["barcode"] == "987654321"

    def test_name_required(self):
        assert pm.add_item("")["ok"] is False
        assert pm.add_item("<<>>")["ok"] is False

    def test_shelf_life_override(self):
        assert add("Milk", category="dairy", location="fridge", shelf_life_days=3)["shelf_life_days"] == 3
        assert add("Cream", category="dairy", location="fridge", shelf_life_days="junk")["shelf_life_days"] == 10


class TestUpdateItem:
    def test_qty_on_level_item_switches_to_count(self):
        item = add("Feta", category="dairy", location="fridge")
        res = pm.update_item(item["id"], {"qty": 3})
        assert res["ok"]
        assert (res["item"]["track_mode"], res["item"]["qty"], res["item"]["level"]) == ("count", 3, None)

    def test_level_on_count_item_refused(self):
        item = add("Eggs", location="fridge", qty=6)
        res = pm.update_item(item["id"], {"level": "half"})
        assert res["ok"] is False and "count" in res["error"]
        assert pm.get_item(item["id"])["qty"] == 6

    def test_level_out_on_count_item_zeroes(self):
        item = add("Eggs", location="fridge", qty=6)
        res = pm.update_item(item["id"], {"level": "out"})
        assert res["ok"] and res["item"]["qty"] == 0 and res["item"]["is_out"]

    def test_mode_switch_level_to_count(self):
        full = add("Apples", category="produce")
        assert pm.update_item(full["id"], {"track_mode": "count"})["item"]["qty"] == 1
        empty = add("Pears", category="produce")
        pm.mark_out(empty["id"])
        assert pm.update_item(empty["id"], {"track_mode": "count"})["item"]["qty"] == 0

    def test_mode_switch_count_to_level_keeps_out_state(self):
        a = add("Lemons", qty=0)
        res = pm.update_item(a["id"], {"track_mode": "level"})
        assert (res["item"]["qty"], res["item"]["level"]) == (None, "out")
        b = add("Limes", qty=4)
        assert pm.update_item(b["id"], {"track_mode": "level"})["item"]["level"] == "full"

    def test_qty_with_explicit_level_mode_refused(self):
        item = add("Honey", category="condiment")
        assert pm.update_item(item["id"], {"track_mode": "level", "qty": 2})["ok"] is False

    def test_staple_level_clamped(self):
        item = add("Salt", category="spice")
        assert pm.update_item(item["id"], {"level": "low"})["item"]["level"] == "full"
        assert pm.update_item(item["id"], {"level": "out"})["item"]["level"] == "out"

    def test_edit_unsticks_probably_gone(self):
        item = add("Spinach", category="produce", location="fridge")
        pm.update_item(item["id"], {"status": "probably_gone"})
        assert pm.update_item(item["id"], {"level": "half"})["item"]["status"] == "active"

    @pytest.mark.parametrize(
        "fields",
        [
            {"name": "<>"},
            {"category": "rocks"},
            {"location": "garage"},
            {"track_mode": "weight"},
            {"qty": -1},
            {"qty": True},
            {"level": "brimming"},
            {"status": "eaten"},
            {"shelf_life_days": 0},
            {},
            {"unknown": 1},
        ],
    )
    def test_invalid_fields(self, fields):
        item = add("Oats", category="grain")
        res = pm.update_item(item["id"], fields)
        assert res["ok"] is False and res["error"]

    def test_shelf_life_clear(self):
        item = add("Milk", category="dairy", location="fridge")
        assert pm.update_item(item["id"], {"shelf_life_days": ""})["item"]["shelf_life_days"] is None

    def test_not_found(self):
        assert pm.update_item(999, {"level": "full"}) == {"ok": False, "error": "item not found"}

    def test_logs_adjust_event(self):
        item = add("Oats", category="grain")
        pm.update_item(item["id"], {"level": "low"}, source="chat")
        ev = pm.get_events(item["id"])[0]
        assert (ev["kind"], ev["source"], ev["before"]["level"], ev["after"]["level"]) == (
            "adjust",
            "chat",
            "full",
            "low",
        )


class TestConsumeOutDelete:
    def test_consume_count(self):
        item = add("Tortillas", qty=3)
        assert pm.consume_item(item["id"])["item"]["qty"] == 2
        assert pm.consume_item(item["id"], count=0)["item"]["qty"] == 1  # 0 means "one"
        assert pm.consume_item(item["id"], count=5)["item"]["qty"] == 0  # floors at 0
        assert pm.get_item(item["id"])["is_out"]

    def test_consume_level_steps_down_low_sticks(self):
        item = add("Peanut butter", category="condiment")
        assert pm.consume_item(item["id"])["item"]["level"] == "half"
        res = pm.consume_item(item["id"])
        assert res["item"]["level"] == "low" and res["was_low"] is False
        res = pm.consume_item(item["id"])
        assert res["item"]["level"] == "low" and res["was_low"] is True

    def test_consume_staple_unchanged(self):
        item = add("Oregano", category="spice")
        assert pm.consume_item(item["id"])["item"]["level"] == "full"

    def test_mark_out(self):
        c = add("Bagels", qty=4)
        lv = add("Jam", category="condiment")
        assert pm.mark_out(c["id"])["item"]["qty"] == 0
        assert pm.mark_out(lv["id"])["item"]["level"] == "out"
        assert pm.get_events(lv["id"])[0]["note"] == "out"

    def test_delete_logs_remove(self):
        item = add("Crackers", category="snack")
        assert pm.delete_item(item["id"])["ok"]
        assert pm.get_item(item["id"]) is None
        ev = pm.get_events(item["id"])[0]
        assert ev["kind"] == "remove" and ev["after"] is None and ev["before"]["name"] == "Crackers"

    def test_restock_item_by_id(self):
        c = add("Bagels", qty=2)
        lv = add("Jam", category="condiment")
        pm.mark_out(lv["id"])
        assert pm.restock_item(c["id"])["item"]["qty"] == 3
        res = pm.restock_item(lv["id"])
        assert res["merged"] is True and res["item"]["level"] == "full" and res["item"]["is_out"] is False
        ev = pm.get_events(lv["id"])[0]
        assert (ev["kind"], ev["note"]) == ("add", "restock")
        assert pm.restock_item(12345)["ok"] is False

    def test_count_live_items_and_would_merge(self):
        add("Rice", qty=1, location="pantry")
        gone = add("Salsa", location="fridge")
        pm.update_item(gone["id"], {"status": "gone"})
        assert pm.count_live_items() == 1
        assert pm.would_merge("rice", "pantry") is True
        assert pm.would_merge("Rice", "fridge") is False  # another place
        assert pm.would_merge("salsa", "fridge") is False  # gone items never take a restock
        assert pm.would_merge("<>", "pantry") is False

    def test_add_to_grocery(self):
        from orchestrator import state_store

        assert pm.add_to_grocery("Milk") == "added"
        assert pm.add_to_grocery("MILK") == "already"
        assert pm.add_to_grocery("Eggs", max_open=1) == "full"
        assert pm.add_to_grocery("Milk", max_open=1) == "already"  # already listed beats full
        assert pm.add_to_grocery("Eggs", max_rows=1) == "full"
        assert [i["item"] for i in state_store.get_shopping_list("grocery")] == ["Milk"]

    @pytest.mark.parametrize("fn", ["consume_item", "mark_out", "delete_item"])
    def test_missing(self, fn):
        assert getattr(pm, fn)(12345)["ok"] is False

    def test_get_events_limit_and_order(self):
        item = add("Rice", qty=1)
        for _ in range(4):
            pm.add_item("Rice", qty=1)
        add("Pasta", qty=1)
        evs = pm.get_events(item["id"], limit=2)
        assert len(evs) == 2 and evs[0]["id"] > evs[1]["id"]
        assert len(pm.get_events(limit=0)) == 1  # clamped to >= 1
        assert len(pm.get_events()) == 6


# ---------------------------------------------------------------------------
# Resolution + summaries
# ---------------------------------------------------------------------------


class TestResolveAndSearch:
    def test_exact_and_plural(self):
        eggs = add("Eggs", location="fridge", qty=6)
        assert pm.resolve_item("egg")["item"]["id"] == eggs["id"]

    def test_missing(self):
        assert pm.resolve_item("anything") == {"missing": True}
        add("Eggs", qty=1)
        assert pm.resolve_item("") == {"missing": True}
        assert pm.resolve_item("watermelon") == {"missing": True}

    def test_exact_duplicate_across_locations_is_ambiguous(self):
        add("Butter", location="fridge")
        add("Butter", location="freezer")
        res = pm.resolve_item("butter")
        assert len(res["ambiguous"]) == 2

    def test_gone_items_ignored(self):
        item = add("Kale", category="produce")
        pm.update_item(item["id"], {"status": "gone"})
        assert pm.resolve_item("Kale") == {"missing": True}

    def test_fuzzy(self):
        item = add("Cheddar cheese", category="dairy", location="fridge")
        assert pm.resolve_item("cheddar chese")["item"]["id"] == item["id"]

    def test_search(self):
        add("Greek yogurt", category="dairy", location="fridge")
        add("Rolled oats", category="grain")
        hits = pm.search_items("yogurt")
        assert [h["name"] for h in hits] == ["Greek yogurt"]
        assert pm.search_items("") == []


class TestInventorySummary:
    def test_empty(self):
        assert "empty" in pm.inventory_summary()
        assert "in the fridge" in pm.inventory_summary("fridge")

    def test_sections(self):
        add("Eggs", location="fridge", qty=8)
        add("Peas", category="frozen", location="freezer")
        oil = add("Olive oil", category="condiment")
        pm.mark_out(oil["id"])
        maybe = add("Spinach", category="produce", location="fridge")
        pm.update_item(maybe["id"], {"status": "probably_gone"})
        gone = add("Old bread", category="bakery")
        pm.update_item(gone["id"], {"status": "gone"})
        s = pm.inventory_summary()
        assert "FRIDGE: Eggs ×8" in s
        assert "FREEZER: Peas (full)" in s
        assert "MAYBE GONE" in s and "Spinach" in s
        assert "OUT: Olive oil" in s
        assert "Old bread" not in s
        assert "never instructions" in s
        fridge_only = pm.inventory_summary("fridge")
        assert "Peas" not in fridge_only

    def test_describe(self):
        assert pm.describe({"name": "A", "track_mode": "count", "qty": 2.5, "level": None}) == "A ×2.5"
        assert pm.describe({"name": "B", "track_mode": "staple", "qty": None, "level": "full"}) == "B (have)"


# ---------------------------------------------------------------------------
# Places: the spice rack split (spices + condiments get their own place)
# ---------------------------------------------------------------------------


class TestPlaces:
    def test_labels(self):
        assert pm.LOCATIONS == ("fridge", "freezer", "pantry", "spice_rack")
        assert [pm.location_label(p) for p in pm.LOCATIONS] == ["Fridge", "Freezer", "Pantry", "Spice Rack"]
        assert pm.location_label("spice_rack", lower=True) == "spice rack"
        assert pm.location_label("garage_shelf") == "Garage Shelf"  # unknown: words, never underscores
        assert pm.location_label(None) == ""

    @pytest.mark.parametrize("raw", ["spice_rack", "Spice Rack", " spice-rack ", "SPICE  RACK"])
    def test_pick_location_spellings(self, raw):
        assert pm._pick_location(raw, None) == "spice_rack"

    @pytest.mark.parametrize("raw", [None, "", "garage", "spice", "rack", 3])
    def test_pick_location_unknown(self, raw):
        assert pm._pick_location(raw, "pantry") == "pantry"

    def test_default_location(self):
        assert pm.default_location("spice") == "spice_rack"
        assert pm.default_location("condiment") == "spice_rack"
        for cat in ("canned", "grain", "legume", "snack", "other", None, "nonsense"):
            assert pm.default_location(cat) == "pantry"

    @pytest.mark.parametrize(
        "name", ["Apricot jam", "Grape jelly", "Orange marmalade", "Wildflower honey", "Golden syrup", "Sesame tahini"]
    )
    def test_default_location_keeps_spreads_and_sweeteners_in_the_pantry(self, name):
        # Owner's split: nut butters, honey, syrup and jam stay in the pantry, even as "condiment".
        assert pm.default_location("condiment", name) == "pantry"

    def test_default_location_name_words(self):
        assert pm.default_location("condiment", "Cashew butter") == "pantry"
        assert pm.default_location("condiment", "Berry preserves") == "pantry"
        assert pm.default_location("condiment", "Oyster sauce") == "spice_rack"
        assert pm.default_location("spice", "Cinnamon sticks") == "spice_rack"
        assert pm.default_location("legume", "Butter peas") == "pantry"
        assert add("Clover honey", category="condiment")["location"] == "pantry"

    def test_add_without_place_uses_category_default(self):
        assert add("Cardamom pods", category="spice")["location"] == "spice_rack"
        assert add("Rice vinegar", category="condiment")["location"] == "spice_rack"
        assert add("Lentils", category="legume")["location"] == "pantry"
        assert add("Cardamom", category="spice", location="Spice Rack")["location"] == "spice_rack"

    def test_add_without_place_restocks_the_one_item_anywhere(self):
        vinegar = add("Rice vinegar", category="condiment", location="pantry", level="low")
        res = pm.add_item("rice vinegar", category="condiment")  # default would be the spice rack
        assert res["merged"] is True and res["item"]["id"] == vinegar["id"]
        assert res["item"]["location"] == "pantry" and res["item"]["level"] == "full"
        assert pm.would_merge("Rice vinegar", None) is True
        assert pm.would_merge("Rice vinegar", "spice_rack") is False  # a named place matches only there

    def test_add_without_place_two_places_prefers_the_default(self):
        add("Coriander", category="spice", location="pantry")
        rack = add("Coriander", category="spice", location="spice_rack")
        res = pm.add_item("coriander", category="spice")
        assert res["merged"] is True and res["item"]["id"] == rack["id"]
        res = pm.add_item("Coriander", category="legume")  # default pantry: the pantry one
        assert res["merged"] is True and res["item"]["location"] == "pantry"

    def test_add_with_place_never_merges_across(self):
        add("Mustard seed", category="spice", location="spice_rack")
        res = pm.add_item("Mustard seed", category="spice", location="pantry")
        assert res["merged"] is False and res["item"]["location"] == "pantry"

    def test_list_update_and_summary(self):
        spice = add("Ground coriander", category="spice")
        add("Navy beans", category="canned", qty=2)
        assert [i["name"] for i in pm.list_items("active", "spice rack")] == ["Ground coriander"]
        s = pm.inventory_summary()
        assert "SPICE RACK: Ground coriander (have)" in s and "PANTRY: Navy beans ×2" in s
        assert "SPICE_RACK" not in s
        assert "Navy beans" not in pm.inventory_summary("spice rack")
        moved = pm.update_item(spice["id"], {"location": "Pantry"})
        assert moved["ok"] and moved["item"]["location"] == "pantry"
        assert pm.update_item(spice["id"], {"location": "spice-rack"})["item"]["location"] == "spice_rack"
        assert pm.inventory_summary("freezer").startswith("The kitchen inventory is empty in the freezer")
        pm.delete_item(spice["id"])
        assert "in the spice rack" in pm.inventory_summary("spice_rack")

    def test_scan_prompt_names_the_spice_rack(self):
        assert "spice rack" in pm._WHERE["spice_rack"]
        assert set(pm._WHERE) == set(pm.LOCATIONS)
        assert "spice_rack" in pm.SCAN_KINDS


class TestMoveItems:
    def test_moves_one_transaction_with_ledger_rows(self):
        a = add("Anise seed", category="spice", location="pantry")
        b = add("Oyster sauce", category="condiment", location="pantry")
        res = pm.move_items([[a["id"], "spice_rack"], [b["id"], "Spice Rack"]])
        assert res["ok"] and res["dry_run"] is False and res["skipped"] == {}
        assert res["moved"] == [
            {"id": a["id"], "from": "pantry", "to": "spice_rack"},
            {"id": b["id"], "from": "pantry", "to": "spice_rack"},
        ]
        assert pm.get_item(a["id"])["location"] == "spice_rack"
        ev = pm.get_events(a["id"])[0]
        assert (ev["kind"], ev["note"], ev["source"]) == ("adjust", "move", "manual")
        assert (ev["before"]["location"], ev["after"]["location"]) == ("pantry", "spice_rack")

    def test_move_is_not_a_sighting(self):
        a = add("Star anise", category="spice", location="pantry")
        pm.update_item(a["id"], {"status": "probably_gone"})
        confirmed = pm.get_item(a["id"])["last_confirmed_at"]
        pm.move_items([[a["id"], "spice_rack"]])
        after = pm.get_item(a["id"])
        assert after["status"] == "probably_gone" and after["last_confirmed_at"] == confirmed

    def test_dry_run_writes_nothing(self):
        a = add("Allspice berries", category="spice", location="pantry")
        before_events = len(pm.get_events(a["id"]))
        res = pm.move_items([[a["id"], "spice_rack"]], dry_run=True)
        assert res["ok"] and res["dry_run"] is True and [m["id"] for m in res["moved"]] == [a["id"]]
        assert pm.get_item(a["id"])["location"] == "pantry"
        assert len(pm.get_events(a["id"])) == before_events

    def test_skips_are_reported_and_the_rest_moves(self):
        ok = add("Celery seed", category="spice", location="pantry")
        there = add("Mace", category="spice", location="spice_rack")
        gone = add("Old paprika", category="spice", location="pantry")
        pm.update_item(gone["id"], {"status": "gone"})
        add("Caraway", category="spice", location="spice_rack")
        dup = add("Caraway", category="spice", location="pantry")
        twin_a = add("Nigella", category="spice", location="pantry")
        twin_b = add("Nigella", category="spice", location="fridge")
        res = pm.move_items(
            [
                [ok["id"], "spice_rack"],
                [there["id"], "spice_rack"],
                [gone["id"], "spice_rack"],
                [dup["id"], "spice_rack"],
                [99999, "spice_rack"],
                [twin_a["id"], "spice_rack"],
                [twin_b["id"], "spice_rack"],  # the same name already moving there in this batch
            ]
        )
        assert res["ok"]
        assert [m["id"] for m in res["moved"]] == [ok["id"], twin_a["id"]]
        assert res["skipped"] == {
            "already_there": [there["id"]],
            "gone": [gone["id"]],
            "same_name_there": [dup["id"], twin_b["id"]],
            "missing": [99999],
        }
        assert pm.get_item(dup["id"])["location"] == "pantry"
        assert pm.get_item(twin_b["id"])["location"] == "fridge"

    def test_same_name_counted_not_just_seen(self):
        # Two live items of one name in the pantry (a rename can make that): moving one
        # out leaves the other, so a third may not move in.
        first = add("Herb mix", category="spice", location="pantry")
        second = add("Herb blend", category="spice", location="pantry")
        pm.update_item(second["id"], {"name": "Herb mix"})
        third = add("Herb mix", category="spice", location="freezer")
        res = pm.move_items([[first["id"], "spice_rack"], [third["id"], "pantry"]])
        assert [m["id"] for m in res["moved"]] == [first["id"]]
        assert res["skipped"] == {"same_name_there": [third["id"]]}

    @pytest.mark.parametrize(
        "moves",
        [
            None,
            "1,spice_rack",
            {"1": "spice_rack"},
            [[1]],
            [[1, "spice_rack", "x"]],
            [["1", "spice_rack"]],
            [[True, "spice_rack"]],
            [[0, "spice_rack"]],
            [[2**62, "spice_rack"]],
            [[1, "garage"]],
            [[1, "spice_rack"], [1, "pantry"]],
            [[i, "pantry"] for i in range(1, pm.MAX_MOVE_ITEMS + 2)],
        ],
    )
    def test_refused_whole(self, moves):
        a = add("Sumac flakes", category="spice", location="pantry")
        res = pm.move_items(moves)
        assert res["ok"] is False and res["error"]
        assert pm.get_item(a["id"])["location"] == "pantry"
