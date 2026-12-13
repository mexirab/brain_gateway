"""whatsapp_source against GOWA's shapes (v10.2.0): the webhook events
(``{event, device_id, device_jid, timestamp, payload}``, from
event_message.go / event_receipt.go / event_device.go), the REST answers
(``{code, message, results}``, respx), its Prometheus text and chat store.
Covers the event mapping (messages, the owner's from the iPhone, edits and
deletes in and out of order, read receipts, timers, skips), the first run,
names (the owner's > number > ~push name), device health and poll, the
catch-up from GOWA's chat store, sending, jobs_messages wiring (wake, health),
and that no JID, number, name or text reaches a log line."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime

import httpx
import pytest
import respx

from orchestrator import jobs_messages, light_push, whatsapp_hook
from orchestrator import messages_store as store
from orchestrator import whatsapp_source as wa
from orchestrator.config import settings
from orchestrator.metrics import (
    MESSAGES_CONTACT_LOOKUPS_TOTAL,
    MESSAGES_RECONNECTS_TOTAL,
    MESSAGES_SKIPPED_TOTAL,
    MESSAGES_SOURCE_UP,
)
from orchestrator.tests._helpers import metric_value

API = "http://10.213.253.2:3000"
OWN = "15550001111@s.whatsapp.net"
MUM = "15552223333@s.whatsapp.net"
MUM_LID = "123456789012345@lid"
STRANGER = "777666555444333@lid"
BOB = "15554445555@s.whatsapp.net"
GROUP = "120363012345678901@g.us"
SECRET = "meet me at the blue door"
PASSWORD = "p" * 30
HOOK_SECRET = "s" * 40

CONTACTS = [{"jid": MUM, "lid": MUM_LID, "full_name": "Mum", "push_name": "Margaret"}]
GROUPS = [{"jid": GROUP, "name": "Book club", "participant_count": 5}]


@pytest.fixture
def wa_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "messages_db_path", str(tmp_path / "messages" / "messages.db"))
    monkeypatch.setattr(settings, "messages_enabled", True)
    monkeypatch.setattr(settings, "imessage_enabled", False)
    monkeypatch.setattr(settings, "signal_enabled", False)
    monkeypatch.setattr(settings, "whatsapp_enabled", True)
    monkeypatch.setattr(settings, "whatsapp_api_url", API)
    monkeypatch.setattr(settings, "whatsapp_api_password", PASSWORD)
    monkeypatch.setattr(settings, "whatsapp_webhook_secret", HOOK_SECRET)
    monkeypatch.setattr(settings, "whatsapp_device_id", "jess")
    store.reset_for_tests()
    wa.reset_for_tests()
    whatsapp_hook.reset_for_tests()
    jobs_messages.reset_for_tests()
    store.init()
    # Linked an hour ago: what arrives now is news.
    store.set_cursor("whatsapp", str(int(time.time() - 3600)))
    yield
    store.reset_for_tests()
    wa.reset_for_tests()
    whatsapp_hook.reset_for_tests()
    jobs_messages.reset_for_tests()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event(name: str, payload: dict, at: float | None = None) -> dict:
    stamp = _iso(at or time.time())
    return {"event": name, "device_id": "jess", "device_jid": OWN, "timestamp": stamp, "payload": payload}


def _msg(text=SECRET, *, chat=MUM, sender=None, from_me=False, at=None, wa_id="3EB0AAAA0001", push="Margaret", **extra):
    payload = {
        "id": wa_id,
        "timestamp": _iso(at or time.time()),
        "is_from_me": from_me,
        "chat_id": chat,
        "from": OWN if from_me else (sender or chat),
        "sender_display_name": push,
        "body": text,
        **extra,
    }
    if push and not from_me:
        payload["from_name"] = push
    if text is None:
        del payload["body"]
    return _event("message", payload, at)


def _page(data):
    return {"code": "SUCCESS", "results": {"data": data, "pagination": {"limit": 100, "offset": 0, "total": len(data)}}}


def _mount(router, contacts=CONTACTS, groups=GROUPS, status=None, metrics_text="", chats=(), messages=None):
    router.get(url__startswith=f"{API}/user/my/contacts/detailed", name="contacts").mock(
        return_value=httpx.Response(200, json=_page(contacts))
    )
    router.get(url__startswith=f"{API}/user/my/groups", name="groups").mock(
        return_value=httpx.Response(200, json=_page(groups))
    )
    router.get(f"{API}/devices/jess/status", name="status").mock(
        return_value=status
        or httpx.Response(
            200, json={"results": {"device_id": "jess", "is_connected": True, "is_logged_in": True, "jid": OWN}}
        )
    )
    router.get(f"{API}/metrics", name="metrics").mock(return_value=httpx.Response(200, text=metrics_text))
    router.get(url__startswith=f"{API}/chats", name="chats").mock(
        return_value=httpx.Response(200, json=_page(list(chats)))
    )
    for jid, rows in (messages or {}).items():
        router.get(url__startswith=f"{API}/chat/{jid}/messages").mock(
            return_value=httpx.Response(200, json=_page(rows))
        )


async def _handle(*events, contacts=CONTACTS, groups=GROUPS):
    with respx.mock(assert_all_called=False) as router:
        _mount(router, contacts, groups)
        for event in events:
            await wa.handle_event(event)


def _thread(ref):
    return store.get_thread(store.thread_id("whatsapp", ref))


def _texts(ref):
    tid = store.thread_id("whatsapp", ref)
    return [(m["text"], m["from_me"]) for m in store.thread_messages(tid)["items"]]


class TestMessages:
    async def test_incoming_dm_stored_unread_and_named(self, wa_on):
        await _handle(_msg())
        thread = _thread(f"dm:{MUM}")
        assert thread["name"] == "Mum" and thread["unread"] == 1 and thread["source"] == "whatsapp"
        assert _texts(f"dm:{MUM}") == [(SECRET, False)]
        assert wa._pending["unread"] == 1 and wa._pending["incoming"] == 1

    async def test_group_message_names_group_and_sender(self, wa_on):
        await _handle(_msg("who brings snacks?", chat=GROUP, sender=MUM))
        thread = _thread(f"group:{GROUP}")
        assert thread["is_group"] and thread["name"] == "Book club"
        assert store.thread_messages(thread["id"])["items"][0]["sender"] == "Mum"

    async def test_owner_message_from_the_iphone_reads_the_thread(self, wa_on):
        now = time.time()
        await _handle(_msg(at=now - 5), _msg("on my way", from_me=True, at=now, wa_id="3EB0AAAA0002"))
        assert _thread(f"dm:{MUM}")["unread"] == 0
        assert _texts(f"dm:{MUM}") == [(SECRET, False), ("on my way", True)]

    async def test_media_shows_as_attachment(self, wa_on):
        await _handle(
            _msg(None, image={"url": "https://mmg.example/x"}, wa_id="3EB0AAAA0003"),
            _msg("look", video={"url": "https://mmg.example/y"}, wa_id="3EB0AAAA0004"),
        )
        assert sorted(t for t, _ in _texts(f"dm:{MUM}")) == ["[attachment]", "look [attachment]"]

    @pytest.mark.parametrize(
        "event, reason",
        [
            pytest.param(_msg(chat="status@broadcast"), "status", id="status"),
            pytest.param(_msg(chat="1203630@newsletter"), "status", id="channel"),
            pytest.param(_msg("Lunch?", poll={"question": "Lunch?"}), "poll", id="poll"),
            pytest.param(_msg(None), "empty", id="empty"),
            pytest.param(_msg(wa_id="bad id!"), "malformed", id="bad-id"),
            pytest.param(_msg(sender="not-a-jid", chat=GROUP), "malformed", id="bad-sender"),
            pytest.param(_event("message.reaction", {"reaction": "👍"}), "event", id="reaction"),
        ],
    )
    async def test_skipped(self, wa_on, event, reason):
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason=reason)
        await _handle(event)
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason=reason) == before + 1
        assert store.counts().get("whatsapp", {}).get("messages", 0) == 0

    async def test_another_slots_event_is_ignored(self, wa_on):
        event = _msg()
        event["device_id"] = "someone-else"
        await _handle(event)
        assert _thread(f"dm:{MUM}") is None

    async def test_retry_of_the_same_message_is_stored_once(self, wa_on):
        await _handle(_msg(), _msg())
        assert _texts(f"dm:{MUM}") == [(SECRET, False)]

    async def test_future_timestamp_is_clamped_to_now(self, wa_on):
        await _handle(_msg(at=time.time() + 86400))
        assert _thread(f"dm:{MUM}")["last_at"] <= time.time()


class TestFirstRun:
    async def test_messages_dated_before_linking_are_stored_read(self, wa_on):
        store.set_cursor("whatsapp", str(int(time.time())))
        await _handle(_msg(at=time.time() - 600))
        assert _thread(f"dm:{MUM}")["unread"] == 0
        assert wa._pending.get("backfill") == 1 and not wa._pending.get("unread")

    async def test_first_event_writes_the_cursor_and_its_message_is_new(self, wa_on):
        store.reset_cursor("whatsapp")
        await _handle(_msg(at=time.time() - 2))  # the owner's first test message, sent a moment ago
        assert store.get_cursor("whatsapp").isdigit()
        assert _thread(f"dm:{MUM}")["unread"] == 1


class TestEditsAndDeletes:
    async def test_edit_replaces_the_text(self, wa_on):
        await _handle(_msg())
        await _handle(
            _event("message.edited", {"original_message_id": "3EB0AAAA0001", "from": MUM, "body": "the red door"})
        )
        assert _texts(f"dm:{MUM}") == [("the red door", False)]

    async def test_revoke_by_its_author_deletes(self, wa_on):
        await _handle(_msg())
        await _handle(
            _event("message.revoked", {"revoked_message_id": "3EB0AAAA0001", "revoked_from_me": True, "from": MUM})
        )
        assert _texts(f"dm:{MUM}") == []

    async def test_owner_revoke_deletes_their_own(self, wa_on):
        await _handle(_msg("oops", from_me=True, wa_id="3EB0AAAA0009"))
        await _handle(
            _event(
                "message.revoked",
                {"revoked_message_id": "3EB0AAAA0009", "revoked_from_me": True, "is_from_me": True, "from": OWN},
            )
        )
        assert _texts(f"dm:{MUM}") == []

    async def test_someone_else_cannot_revoke_mums_message(self, wa_on):
        await _handle(_msg(chat=GROUP, sender=MUM))
        await _handle(
            _event("message.revoked", {"revoked_message_id": "3EB0AAAA0001", "revoked_from_me": True, "from": BOB})
        )
        assert _texts(f"group:{GROUP}") == [(SECRET, False)]

    async def test_admin_delete_is_left_to_the_iphone(self, wa_on):
        await _handle(_msg(chat=GROUP, sender=MUM))
        await _handle(
            _event("message.revoked", {"revoked_message_id": "3EB0AAAA0001", "revoked_from_me": False, "from": BOB})
        )
        assert _texts(f"group:{GROUP}") == [(SECRET, False)]

    async def test_edit_and_delete_before_their_message_apply_when_it_arrives(self, wa_on):
        # GOWA sends events concurrently: an edit can overtake its message.
        await _handle(_event("message.edited", {"original_message_id": "3EB0AAAA0001", "from": MUM, "body": "edited"}))
        await _handle(
            _event("message.revoked", {"revoked_message_id": "3EB0AAAA0005", "revoked_from_me": True, "from": MUM})
        )
        await _handle(_msg(), _msg("to be deleted", wa_id="3EB0AAAA0005"))
        assert _texts(f"dm:{MUM}") == [("edited", False)]
        assert not wa._waiting

    async def test_waiting_edit_expires(self, wa_on):
        await _handle(_event("message.edited", {"original_message_id": "3EB0AAAA0001", "from": MUM, "body": "edited"}))
        key = f"{MUM}:3EB0AAAA0001"
        kind, text, _ = wa._waiting[key]
        wa._waiting[key] = (kind, text, time.monotonic() - wa.PENDING_SECONDS - 1)
        await _handle(_msg())
        assert _texts(f"dm:{MUM}") == [(SECRET, False)]

    async def test_a_waiting_delete_wins_over_a_later_edit(self, wa_on):
        # The revoke overtook an earlier edit, and both overtook the message.
        await _handle(
            _event("message.revoked", {"revoked_message_id": "3EB0AAAA0001", "revoked_from_me": True, "from": MUM}),
            _event("message.edited", {"original_message_id": "3EB0AAAA0001", "from": MUM, "body": "edited"}),
        )
        await _handle(_msg())
        assert _texts(f"dm:{MUM}") == []

    async def test_revoke_matches_the_hidden_number_id_too(self, wa_on):
        # GOWA couldn't resolve the sender's number when the message came, but could for the revoke.
        await _handle(_msg(chat=GROUP, sender=MUM_LID))
        await _handle(
            _event(
                "message.revoked",
                {"revoked_message_id": "3EB0AAAA0001", "revoked_from_me": True, "from": MUM, "from_lid": MUM_LID},
            )
        )
        assert _texts(f"group:{GROUP}") == []

    async def test_waiting_list_is_bounded(self, wa_on, monkeypatch):
        monkeypatch.setattr(wa, "PENDING_MAX", 2)
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="waiting_full")
        for n in range(3):
            await _handle(
                _event(
                    "message.revoked", {"revoked_message_id": f"3EB0WAIT000{n}", "revoked_from_me": True, "from": MUM}
                )
            )
        assert len(wa._waiting) == 2
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="waiting_full") == before + 1

    async def test_delete_for_me_on_the_iphone(self, wa_on):
        await _handle(_msg())
        await _handle(
            _event(
                "message.deleted",
                {"deleted_message_id": "3EB0AAAA0001", "chat_id": MUM, "was_from_me": False, "original_sender": MUM},
            )
        )
        assert _texts(f"dm:{MUM}") == []


class TestReads:
    async def test_owner_read_on_the_iphone_reads_here(self, wa_on):
        now = time.time()
        await _handle(_msg(at=now - 10), _msg("two", at=now - 5, wa_id="3EB0AAAA0002"))
        assert store.unread_total() == 2
        await _handle(
            _event("message.ack", {"ids": ["3EB0AAAA0002"], "chat_id": MUM, "from": OWN, "receipt_type": "read"})
        )
        assert store.unread_total() == 0

    async def test_read_self_counts_too(self, wa_on):
        await _handle(_msg(at=time.time() - 5))
        await _handle(_event("message.ack", {"ids": ["x"], "chat_id": MUM, "from": OWN, "receipt_type": "read-self"}))
        assert store.unread_total() == 0

    async def test_contact_reading_the_owners_message_changes_nothing(self, wa_on):
        await _handle(_msg(at=time.time() - 5))
        await _handle(_event("message.ack", {"ids": ["x"], "chat_id": MUM, "from": MUM, "receipt_type": "read"}))
        assert store.unread_total() == 1

    async def test_delivered_receipt_changes_nothing(self, wa_on):
        await _handle(_msg(at=time.time() - 5))
        await _handle(_event("message.ack", {"ids": ["x"], "chat_id": MUM, "from": OWN, "receipt_type": "delivered"}))
        assert store.unread_total() == 1


class TestTimers:
    async def test_disappearing_message_keeps_its_timer_and_the_threads(self, wa_on):
        await _handle(_msg(expiration=86400))
        assert store.thread_timer("whatsapp", f"dm:{MUM}") == 86400

    async def test_a_group_members_timer_never_sets_the_threads(self, wa_on):
        await _handle(_msg(chat=GROUP, sender=MUM, expiration=604800))
        assert store.thread_timer("whatsapp", f"group:{GROUP}") == 0
        await _handle(_msg("ok", chat=GROUP, from_me=True, expiration=86400, wa_id="3EB0AAAA0002"))
        assert store.thread_timer("whatsapp", f"group:{GROUP}") == 86400


class TestNames:
    async def test_stranger_is_marked_with_their_push_name(self, wa_on):
        await _handle(_msg(chat=STRANGER, push="Mum"))
        assert _thread(f"dm:{STRANGER}")["name"] == "~Mum"

    async def test_number_when_not_in_contacts(self, wa_on):
        await _handle(_msg(chat=BOB, push="Bobby"))
        assert _thread(f"dm:{BOB}")["name"] == "+15554445555"

    async def test_contact_added_later_renames_the_thread(self, wa_on):
        await _handle(_msg(chat=BOB, push="Bobby"), contacts=[])
        async with wa.new_client() as client:
            with respx.mock(assert_all_called=False) as router:
                _mount(router, contacts=[{"jid": BOB, "full_name": "Bob Smith"}])
                assert await wa.refresh_names(client)
        assert await wa.rename_threads() == 1
        assert _thread(f"dm:{BOB}")["name"] == "Bob Smith"

    async def test_failed_lookup_keeps_numbers_and_warns_once(self, wa_on, caplog):
        with respx.mock(assert_all_called=False) as router:
            router.get(f"{API}/user/my/contacts/detailed").mock(return_value=httpx.Response(500, json={}))
            async with wa.new_client() as client:
                caplog.set_level(logging.WARNING)
                assert not await wa.refresh_names(client)
                assert not await wa.refresh_names(client)
        assert sum("contact lookup failed" in r.getMessage() for r in caplog.records) == 1


class TestDeviceHealth:
    async def test_logged_out_event_makes_poll_fail_not_linked(self, wa_on):
        await _handle(_event("device.logged_out", {"code": 401, "reason": "logged out", "on_connect": False}))
        with pytest.raises(wa.WhatsAppError) as e:
            await wa.poll()
        assert e.value.code == "not_linked"

    async def test_temporary_ban_stops_sends(self, wa_on):
        await _handle(_event("device.temporary_ban", {"code": 101, "reason": "spam", "expires_in_seconds": 3600}))
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            send = router.post(f"{API}/send/message").mock(return_value=httpx.Response(200, json={}))
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
            assert e.value.code == "banned"
            async with wa.new_client() as client:
                with pytest.raises(wa.WhatsAppError) as e:
                    await wa.send(client, f"dm:{MUM}", "hi", "row1")
            assert e.value.code == "banned" and not send.called

    async def test_disconnected_only_after_the_grace(self, wa_on):
        await _handle(_event("device.connected", {}), _event("device.disconnected", {}))
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            wa._device["last_check"] = time.monotonic()  # no check now
            await wa.poll()  # within the grace: still up
            wa._device["down_since"] = time.monotonic() - wa.DISCONNECTED_GRACE - 1
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
        assert e.value.code == "disconnected"

    async def test_an_event_newer_than_the_checks_answer_wins(self, wa_on):
        # A logout lands while the status call is on its way: the older "linked" answer must not undo it.
        async def answer(request):
            await wa._device_event("device.logged_out", {"code": 401})
            return httpx.Response(200, json={"results": {"is_logged_in": True, "is_connected": True}})

        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            router.get(f"{API}/devices/jess/status").mock(side_effect=answer)
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
        assert e.value.code == "not_linked"

    async def test_a_ban_survives_a_restart(self, wa_on):
        await _handle(_event("device.temporary_ban", {"code": 101, "expires_in_seconds": 3600}))
        wa.reset_for_tests()  # the orchestrator restarted; the store stays
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
        assert e.value.code == "banned"

    async def test_metrics_404_never_unlinks(self, wa_on):
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            router.get(f"{API}/metrics").mock(return_value=httpx.Response(404, text="not found"))
            await wa.poll()
        assert wa._device["linked"] is True and wa._reason() is None

    @pytest.mark.parametrize(
        "answer, code",
        [
            pytest.param(httpx.Response(200, json={"results": {"is_logged_in": False}}), "not_linked", id="logged-out"),
            pytest.param(httpx.Response(404, json={"code": "DEVICE_NOT_FOUND"}), "not_linked", id="no-slot"),
            pytest.param(httpx.Response(401, text="Unauthorized"), "bad_password", id="password"),
            pytest.param(httpx.ConnectError("refused"), "unreachable", id="down"),
        ],
    )
    async def test_status_check(self, wa_on, answer, code):
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            route = router.get(f"{API}/devices/jess/status")
            if isinstance(answer, Exception):
                route.mock(side_effect=answer)
            else:
                route.mock(return_value=answer)
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
        assert e.value.code == code

    async def test_three_inconclusive_checks_a_minute_apart_are_check_failed(self, wa_on):
        with respx.mock(assert_all_called=False) as router:
            _mount(router, status=httpx.Response(500, json={"code": "INTERNAL_SERVER_ERROR"}))
            for _ in range(wa.INCONCLUSIVE_LIMIT - 1):
                await wa.poll()  # inconclusive: still up
                assert not wa._due()
                # A minute later (not CHECK_SECONDS) the next check is due.
                wa._device["last_check"] = time.monotonic() - wa.RETRY_SECONDS - 1
                assert wa._due()
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
        assert e.value.code == "check_failed"

    async def test_webhook_refused_reads_down_until_one_is_accepted(self, wa_on):
        whatsapp_hook._refused["at"] = time.monotonic()
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
            assert e.value.code == "webhook_refused"
            whatsapp_hook._refused["ok_at"] = time.monotonic() + 1
            await wa.poll()

    async def test_healthy_poll_hands_over_counts(self, wa_on):
        await _handle(_msg())
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            out = await wa.poll()
        assert out["unread"] == 1 and out["new"] == 1
        assert wa._pending == {}

    async def test_status_reports_the_device(self, wa_on):
        await _handle(_event("device.connected", {}), _msg())
        status = wa.status()
        assert status["linked"] is True and status["connected"] is True and status["reason"] is None
        assert status["last_event_age_s"] is not None and status["catch_up_due"] is True


class TestStoreFailure:
    async def test_a_refusing_store_reads_down_and_retries(self, wa_on, monkeypatch):
        def refuse(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(store, "ingest", refuse)
        with pytest.raises(wa.StoreFailed):
            await _handle(_msg())
        monkeypatch.setattr(store, "write_probe", refuse)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(wa.WhatsAppError) as e:
                await wa.poll()
        assert e.value.code == "store_failed"

    async def test_logged_once_while_it_keeps_failing(self, wa_on, monkeypatch, caplog):
        monkeypatch.setattr(store, "ingest", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        caplog.set_level(logging.ERROR)
        for n in range(3):
            with pytest.raises(wa.StoreFailed):
                await _handle(_msg(wa_id=f"3EB0FAIL000{n}"))
        assert sum("store refused" in r.getMessage() for r in caplog.records) == 1

    async def test_a_working_probe_starts_a_catch_up_and_a_message_clears_it(self, wa_on, monkeypatch):
        real_ingest = store.ingest
        monkeypatch.setattr(store, "ingest", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        with pytest.raises(wa.StoreFailed):
            await _handle(_msg())
        monkeypatch.setattr(store, "ingest", real_ingest)
        wa._catch_up["due"] = False
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(wa.WhatsAppError):
                await wa.poll()  # the probe works: a catch-up is read, the failure still stands
            assert router.routes["chats"].called
        await _handle(_msg("next one", wa_id="3EB0AAAA0002"))  # a message goes in: up again
        assert not wa._store_failing()


class TestGowaMetrics:
    async def test_dropped_deliveries_are_counted_and_read_back(self, wa_on):
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} 2\nprocess_start_time_seconds 100\n')
        wa._catch_up["due"] = False
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="webhook_dropped")
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} 5\nprocess_start_time_seconds 100\n')
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="webhook_dropped") == before + 3
        # Read back from before the mark could have moved past the dropped deliveries.
        assert wa._catch_up["due"] and wa._catch_up["floor"] <= time.time() - wa.DROP_LOOKBACK + 5

    async def test_unparseable_numbers_are_ignored(self, wa_on):
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} e\nprocess_start_time_seconds 1e\n')
        assert wa._device["gowa_failures"] == 0.0

    async def test_a_gowa_restart_starts_the_count_again(self, wa_on):
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} 9\nprocess_start_time_seconds 100\n')
        wa._catch_up["due"] = False
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} 0\nprocess_start_time_seconds 200\n')
        assert not wa._catch_up["due"]  # a restart with nothing dropped yet: nothing to read back


def _row(wa_id, text, at, *, sender=MUM, chat=MUM, **extra):
    return {
        "id": wa_id,
        "chat_jid": chat,
        "sender_jid": sender,
        "content": text,
        "timestamp": _iso(at),
        "is_from_me": False,
        **extra,
    }


class TestCatchUp:
    async def test_reads_back_what_the_webhook_never_delivered(self, wa_on):
        now = time.time()
        await _handle(_msg("first", at=now - 600))
        rows = [
            _row("3EB0AAAA0002", "missed", now - 60),
            _row("3EB0AAAA0001", "first", now - 600),
            _row("3EB0CALL", "Incoming call", now - 30, media_type="call"),
        ]
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 30)}], messages={MUM: rows})
            async with wa.new_client() as client:
                assert await wa.catch_up(client, time.monotonic() + 10) == (1, True)
        assert sorted(t for t, _ in _texts(f"dm:{MUM}")) == ["first", "missed"]

    async def test_starts_at_the_mark_not_at_the_newest_stored_message(self, wa_on):
        # The gap: delivered through `mark`; then a message the webhook stored after the restart.
        now = time.time()
        store.set_cursor(wa.THROUGH_KEY, str(int(now - 3000)))
        await _handle(_msg("after the restart", at=now - 10, wa_id="3EB0AAAA0009"))
        rows = [_row("3EB0AAAA0009", "after the restart", now - 10), _row("3EB0GAP00001", "in the gap", now - 1500)]
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 10)}], messages={MUM: rows})
            async with wa.new_client() as client:
                assert await wa.catch_up(client, time.monotonic() + 10) == (1, True)
        assert "in the gap" in [t for t, _ in _texts(f"dm:{MUM}")]

    async def test_never_reads_history_from_before_linking(self, wa_on):
        now = time.time()
        store.set_cursor("whatsapp", str(int(now)))
        rows = [_row("3EB0OLD1", "old", now - 86400)]
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 86400)}], messages={MUM: rows})
            async with wa.new_client() as client:
                assert await wa.catch_up(client, time.monotonic() + 10) == (0, True)
        assert _thread(f"dm:{MUM}") is None

    async def test_an_expired_disappearing_message_is_never_read_back(self, wa_on):
        now = time.time()
        rows = [_row("3EB0GONE0001", "vanished", now - 1800)]
        chat = {"jid": MUM, "last_message_time": _iso(now - 1800), "ephemeral_expiration": 600}
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[chat], messages={MUM: rows})
            async with wa.new_client() as client:
                assert await wa.catch_up(client, time.monotonic() + 10) == (0, True)
        assert _thread(f"dm:{MUM}") is None

    async def test_out_of_time_stays_due_and_goes_on_from_the_same_mark(self, wa_on):
        now = time.time()
        chats = [{"jid": BOB, "last_message_time": _iso(now - 20)}, {"jid": MUM, "last_message_time": _iso(now - 30)}]
        messages = {
            BOB: [_row("3EB0BOB00001", "bob", now - 20, sender=BOB, chat=BOB)],
            MUM: [_row("3EB0MUM00001", "mum", now - 30)],
        }
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=chats, messages=messages)
            async with wa.new_client() as client:
                assert await wa.catch_up(client, time.monotonic() - 1) == (0, False)  # out of time at once
                since = wa._catch_up["since"]
                await _handle(_msg("new", at=time.time(), wa_id="3EB0NEW00001"))  # the webhook stores something
                assert await wa.catch_up(client, time.monotonic() + 10) == (2, True)
        assert wa._catch_up["since"] == since  # storing never moved it

    async def test_a_failing_chat_keeps_it_due(self, wa_on):
        now = time.time()
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 30)}])
            router.get(url__startswith=f"{API}/chat/{MUM}/messages").mock(return_value=httpx.Response(500, json={}))
            async with wa.new_client() as client:
                assert await wa.catch_up(client, time.monotonic() + 10) == (0, False)

    async def test_poll_reads_back_at_start_then_moves_the_mark(self, wa_on):
        now = time.time()
        rows = [_row("3EB0AAAA0002", "missed", now - 60)]
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 60)}], messages={MUM: rows})
            out = await wa.poll()
        assert out["caught_up"] == 1 and not wa._catch_up["due"]
        assert int(store.get_cursor(wa.THROUGH_KEY)) >= int(now) - wa.THROUGH_LAG - 5

    async def test_a_failing_catch_up_logs_once_and_waits_a_minute(self, wa_on, caplog):
        caplog.set_level(logging.WARNING)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            router.get(url__startswith=f"{API}/chats").mock(return_value=httpx.Response(500, json={}))
            await wa.poll()
            await wa.poll()  # within the minute: not tried again
            wa._catch_up["last_try"] = float("-inf")
            await wa.poll()
        assert sum("catch-up failed" in r.getMessage() for r in caplog.records) == 1
        assert wa._catch_up["due"] and wa._catch_up["failing"]
        assert not store.get_cursor(wa.THROUGH_KEY)  # never moved while a gap is open


class TestSend:
    async def test_send_posts_the_reply_with_its_timer_and_key(self, wa_on):
        await _handle(_msg(expiration=604800))
        with respx.mock(assert_all_called=False) as router:
            route = router.post(f"{API}/send/message").mock(
                return_value=httpx.Response(
                    200, json={"code": "SUCCESS", "results": {"message_id": "3EB0SENT01", "status": "ok"}}
                )
            )
            async with wa.new_client() as client:
                assert await wa.send(client, f"dm:{MUM}", "on my way", "row-1") == "me:3EB0SENT01"
        request = route.calls.last.request
        assert request.headers["Idempotency-Key"] == "row-1" and request.headers["X-Device-Id"] == "jess"
        assert request.headers["Authorization"].startswith("Basic ")
        assert json.loads(request.content) == {"phone": MUM, "message": "on my way", "duration": 604800}

    async def test_dm_sends_its_timer_even_when_off(self, wa_on):
        await _handle(_msg())
        with respx.mock(assert_all_called=False) as router:
            route = router.post(f"{API}/send/message").mock(
                return_value=httpx.Response(200, json={"results": {"message_id": "3EB0SENT03"}})
            )
            async with wa.new_client() as client:
                await wa.send(client, f"dm:{MUM}", "hi", "row-4")
        assert json.loads(route.calls.last.request.content)["duration"] == 0

    async def test_group_with_no_known_timer_leaves_it_to_gowa(self, wa_on):
        await _handle(_msg(chat=GROUP, sender=MUM, expiration=604800))  # a member's timer: not the thread's
        with respx.mock(assert_all_called=False) as router:
            route = router.post(f"{API}/send/message").mock(
                return_value=httpx.Response(200, json={"results": {"message_id": "3EB0SENT04"}})
            )
            async with wa.new_client() as client:
                await wa.send(client, f"group:{GROUP}", "yes", "row-5")
        assert "duration" not in json.loads(route.calls.last.request.content)

    async def test_group_reply_goes_to_the_group(self, wa_on):
        with respx.mock(assert_all_called=False) as router:
            route = router.post(f"{API}/send/message").mock(
                return_value=httpx.Response(200, json={"results": {"message_id": "3EB0SENT02"}})
            )
            async with wa.new_client() as client:
                await wa.send(client, f"group:{GROUP}", "yes", "row-2")
        assert json.loads(route.calls.last.request.content)["phone"] == GROUP

    @pytest.mark.parametrize(
        "answer, code, definite",
        [
            pytest.param(httpx.Response(400, json={"code": "INVALID_JID"}), "send_failed", True, id="invalid"),
            pytest.param(httpx.Response(409, json={"code": "DEVICE_NOT_READY"}), "disconnected", True, id="not-ready"),
            pytest.param(httpx.Response(429, json={"code": "WA_REACHOUT_TIMELOCK"}), "timelock", True, id="timelock"),
            pytest.param(httpx.Response(401, text="no"), "bad_password", True, id="password"),
            pytest.param(httpx.Response(504, json={"code": "GATEWAY_TIMEOUT"}), "timeout", False, id="timeout"),
            pytest.param(httpx.Response(500, json={"code": "INTERNAL_SERVER_ERROR"}), "http_5xx", False, id="5xx"),
        ],
    )
    async def test_send_errors(self, wa_on, answer, code, definite):
        with respx.mock(assert_all_called=False) as router:
            router.post(f"{API}/send/message").mock(return_value=answer)
            async with wa.new_client() as client:
                with pytest.raises(wa.WhatsAppError) as e:
                    await wa.send(client, f"dm:{MUM}", "hi", "row-3")
        assert e.value.code == code and (code in wa.DEFINITE_SEND_FAILURES) == definite

    @pytest.mark.parametrize("ref", ["dm:not-a-jid", "group:15550001111@s.whatsapp.net", "x:y", "dm:status@broadcast"])
    def test_recipient_refuses_what_it_cant_name(self, ref):
        with pytest.raises(wa.WhatsAppError):
            wa.recipient(ref)


class TestWiring:
    async def test_enabled_sources_and_poll_wake(self, wa_on, monkeypatch):
        wakes = []
        monkeypatch.setattr(light_push, "fire_wake", lambda reason, jess_only=False: wakes.append(reason))
        monkeypatch.setattr(jobs_messages, "_do_not_disturb", lambda: False)
        assert jobs_messages.enabled_sources() == ["whatsapp"]
        await _handle(_msg())
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            await jobs_messages.poll_messages()
        assert wakes == ["messages"]
        assert metric_value(MESSAGES_SOURCE_UP, source="whatsapp") == 1

    async def test_down_reason_is_recorded(self, wa_on):
        await _handle(_event("device.logged_out", {"code": 401}))
        with respx.mock(assert_all_called=False) as router:
            _mount(router, status=httpx.Response(200, json={"results": {"is_logged_in": False, "is_connected": False}}))
            await jobs_messages.poll_messages()
        assert jobs_messages.sources_status()["whatsapp"]["error"] == "not_linked"

    def test_off_without_secrets(self, wa_on, monkeypatch):
        monkeypatch.setattr(settings, "whatsapp_webhook_secret", "")
        assert not wa.configured()


class TestLogs:
    async def test_no_jid_number_name_or_text_in_logs(self, wa_on, caplog):
        caplog.set_level(logging.DEBUG)
        now = time.time()
        await _handle(
            _msg(at=now - 5),
            _msg("in the group", chat=GROUP, sender=BOB, push="Bobby", wa_id="3EB0AAAA0007"),
            _event("message.edited", {"original_message_id": "3EB0AAAA0001", "from": MUM, "body": "secret edit"}),
            _event("device.temporary_ban", {"code": 101, "expires_in_seconds": 60}),
            _event("device.logged_out", {"code": 401}),
        )
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            await jobs_messages.poll_messages()
        text = "\n".join(r.getMessage() for r in caplog.records)
        for needle in ("1555", "@s.whatsapp.net", "@g.us", "@lid", "Mum", "Bobby", "Book club", SECRET, "secret edit"):
            assert needle not in text, needle


class TestLateMessageUnderTheHiddenId:
    async def test_a_waiting_revoke_applies_when_the_message_arrives_under_the_lid(self, wa_on):
        # The revoke (with both ids) overtakes the message, which GOWA then stores under the LID.
        await _handle(
            _event(
                "message.revoked",
                {"revoked_message_id": "3EB0AAAA0001", "revoked_from_me": True, "from": MUM, "from_lid": MUM_LID},
            )
        )
        await _handle(_msg(chat=GROUP, sender=MUM_LID))
        assert _texts(f"group:{GROUP}") == []


class TestReviewRound2:
    async def test_a_working_probe_never_hides_a_store_that_refuses_messages(self, wa_on, monkeypatch, caplog):
        # The probe table takes writes, message writes don't: the source stays down, no flip-flop.
        monkeypatch.setattr(store, "ingest", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        caplog.set_level(logging.INFO)
        with pytest.raises(wa.StoreFailed):
            await _handle(_msg())
        now = time.time()
        rows = [_row("3EB0AAAA0001", SECRET, now - 30)]
        codes = []
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 30)}], messages={MUM: rows})
            for _ in range(4):
                wa._catch_up["last_try"] = float("-inf")
                with pytest.raises(wa.WhatsAppError) as e:
                    await wa.poll()
                codes.append(e.value.code)
        assert codes == ["store_failed"] * 4
        assert sum("the store refused an event" in r.getMessage() for r in caplog.records) == 1
        assert not any("takes events again" in r.getMessage() for r in caplog.records)

    async def test_a_chat_that_keeps_failing_is_given_up_after_three_passes(self, wa_on, caplog):
        now = time.time()
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="catch_up_failed")
        caplog.set_level(logging.WARNING)
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 30)}])
            router.get(url__startswith=f"{API}/chat/{MUM}/messages").mock(return_value=httpx.Response(500, json={}))
            async with wa.new_client() as client:
                results = [await wa._run_catch_up(client, time.monotonic() + 10) for _ in range(3)]
        assert results == [0, 0, 0]
        assert not wa._catch_up["due"]  # the third pass gave up on it and finished
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="catch_up_failed") == before + 1
        assert sum("chats failed" in r.getMessage() for r in caplog.records) == 1

    async def test_failed_chats_wait_a_minute_between_passes(self, wa_on):
        now = time.time()
        with respx.mock(assert_all_called=False) as router:
            _mount(router, chats=[{"jid": MUM, "last_message_time": _iso(now - 30)}])
            messages = router.get(url__startswith=f"{API}/chat/{MUM}/messages").mock(
                return_value=httpx.Response(500, json={})
            )
            await wa.poll()
            await wa.poll()  # within the minute: no second pass
            assert messages.call_count == 1 and wa._catch_up["failing"]

    async def test_a_new_drop_reads_every_chat_again(self, wa_on):
        wa._catch_up.update(due=True, since=time.time() - 100, done={MUM})
        wa._start_catch_up(time.time() - 50)
        assert wa._catch_up["done"] == set()

    async def test_a_saved_ban_holds_for_a_reply_before_the_first_poll(self, wa_on):
        store.set_cursor(wa.BAN_KEY, str(int(time.time() + 3600)))
        with respx.mock(assert_all_called=False) as router:
            send = router.post(f"{API}/send/message").mock(return_value=httpx.Response(200, json={}))
            async with wa.new_client() as client:
                with pytest.raises(wa.WhatsAppError) as e:
                    await wa.send(client, f"dm:{MUM}", "hi", "row-9")
            assert e.value.code == "banned" and not send.called

    async def test_unreadable_metrics_warn_once_and_show_in_status(self, wa_on, caplog):
        caplog.set_level(logging.WARNING)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            router.get(f"{API}/metrics").mock(return_value=httpx.Response(500, text="x"))
            for _ in range(3):
                wa._device["last_check"] = float("-inf")
                await wa.poll()
        assert sum("/metrics unreadable" in r.getMessage() for r in caplog.records) == 1
        assert wa.status()["metrics_readable"] is False

    async def test_drops_while_the_orchestrator_was_down_are_counted(self, wa_on):
        store.set_cursor(wa.GOWA_KEY, "100:2")  # what the previous process last saw
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="webhook_dropped")
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} 6\nprocess_start_time_seconds 100\n')
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="webhook_dropped") == before + 4
        assert store.get_cursor(wa.GOWA_KEY) == "100:6"

    async def test_a_gowa_restart_is_counted(self, wa_on):
        store.set_cursor(wa.GOWA_KEY, "100:2")
        before = metric_value(MESSAGES_RECONNECTS_TOTAL, source="whatsapp", reason="gowa_restarted")
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} 0\nprocess_start_time_seconds 200\n')
        assert metric_value(MESSAGES_RECONNECTS_TOTAL, source="whatsapp", reason="gowa_restarted") == before + 1

    async def test_a_name_lookup_cut_by_time_is_no_failure(self, wa_on):
        before = metric_value(MESSAGES_CONTACT_LOOKUPS_TOTAL, source="whatsapp", result="error")
        many = [{"jid": f"1555000{n:04d}@s.whatsapp.net", "full_name": f"P{n}"} for n in range(100)]
        page = {"results": {"data": many, "pagination": {"limit": 100, "offset": 0, "total": 250}}}
        with respx.mock(assert_all_called=False) as router:
            router.get(url__startswith=f"{API}/user/my/contacts/detailed").mock(
                return_value=httpx.Response(200, json=page)
            )
            async with wa.new_client() as client:
                assert not await wa.refresh_names(client, time.monotonic() - 1)
        assert metric_value(MESSAGES_CONTACT_LOOKUPS_TOTAL, source="whatsapp", result="error") == before
        assert not wa._names_failing and wa._names_loaded_at == float("-inf")


class TestReviewRound3:
    async def test_one_poison_message_in_catch_up_is_given_up_not_a_store_failure(self, wa_on, monkeypatch):
        # The store refuses this one message but takes others (the probe works).
        real_ingest = store.ingest

        def picky(source, items, history_before=None):
            if any(i["msg_id"].endswith("POISON00001") for i in items):
                raise ValueError("this one")
            return real_ingest(source, items, history_before)

        monkeypatch.setattr(store, "ingest", picky)
        now = time.time()
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="catch_up_refused")
        with respx.mock(assert_all_called=False) as router:
            _mount(
                router,
                chats=[{"jid": MUM, "last_message_time": _iso(now - 30)}],
                messages={MUM: [_row("3EB0POISON00001", "bad", now - 30)]},
            )
            async with wa.new_client() as client:
                for _ in range(wa.CATCH_UP_CHAT_TRIES):
                    await wa._run_catch_up(client, time.monotonic() + 10)
        assert not wa._catch_up["due"]
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="catch_up_refused") == before + 1
        assert not wa._store_failing()  # the store takes writes: one message isn't the store's failure

    async def test_only_a_message_insert_clears_a_store_failure(self, wa_on, monkeypatch):
        monkeypatch.setattr(store, "ingest", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        with pytest.raises(wa.StoreFailed):
            await _handle(_msg())
        await _handle(_event("message.ack", {"ids": ["x"], "chat_id": MUM, "from": OWN, "receipt_type": "read"}))
        assert wa._store_failing()  # a receipt that wrote nothing proves nothing

    async def test_a_finished_pass_clears_it_only_after_a_quiet_spell(self, wa_on):
        wa._store["failed_at"] = time.monotonic()
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            async with wa.new_client() as client:
                await wa._run_catch_up(client, time.monotonic() + 10)
            assert wa._store_failing()  # failed a moment ago: not yet
            wa._store["failed_at"] = time.monotonic() - wa.STORE_QUIET_SECONDS - 1
            wa._catch_up["due"] = True
            async with wa.new_client() as client:
                await wa._run_catch_up(client, time.monotonic() + 10)
        assert not wa._store_failing()

    async def test_failures_of_a_restarted_gowa_count_from_zero(self, wa_on):
        store.set_cursor(wa.GOWA_KEY, "100:9")
        before = metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="webhook_dropped")
        await wa._gowa_metrics('gowa_webhook_deliveries_total{result="failure"} 4\nprocess_start_time_seconds 200\n')
        assert metric_value(MESSAGES_SKIPPED_TOTAL, source="whatsapp", reason="webhook_dropped") == before + 4

    async def test_a_missing_delivery_counter_warns_once(self, wa_on, caplog):
        caplog.set_level(logging.WARNING)
        wa._device["last_event"] = time.monotonic()
        for _ in range(3):
            await wa._gowa_metrics("process_start_time_seconds 100\n")
        assert sum("delivery counter is missing" in r.getMessage() for r in caplog.records) == 1

    async def test_a_cut_lookup_still_waits_a_minute_before_the_next(self, wa_on):
        many = [{"jid": f"1555000{n:04d}@s.whatsapp.net", "full_name": f"P{n}"} for n in range(100)]
        page = {"results": {"data": many, "pagination": {"limit": 100, "offset": 0, "total": 250}}}
        with respx.mock(assert_all_called=False) as router:
            contacts = router.get(url__startswith=f"{API}/user/my/contacts/detailed").mock(
                return_value=httpx.Response(200, json=page)
            )
            async with wa.new_client() as client:
                await wa.refresh_names(client, time.monotonic() - 1)
            await wa._refresh_for(
                [
                    wa._item(
                        ref=f"dm:{BOB}",
                        msg_id="x:1",
                        from_me=False,
                        sender=BOB,
                        text="t",
                        at=time.time(),
                        expire=0,
                        push=None,
                    )
                ]
            )
            assert contacts.call_count == 1  # throttled: the next attempt waits its minute


class TestPoisonOnAQuietAccount:
    async def test_a_lost_message_clears_the_failure_and_is_never_read_back(self, wa_on, monkeypatch):
        real_ingest = store.ingest
        monkeypatch.setattr(store, "ingest", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
        poison = _msg("bad", wa_id="3EB0POISON00002")
        with pytest.raises(wa.StoreFailed):
            await _handle(poison)
        wa.count_lost(poison)  # the hook dropped it after its tries, the probe working
        monkeypatch.setattr(store, "ingest", real_ingest)
        assert not wa._store_failing()
        now = time.time()
        with respx.mock(assert_all_called=False) as router:
            _mount(
                router,
                chats=[{"jid": MUM, "last_message_time": _iso(now - 5)}],
                messages={MUM: [_row("3EB0POISON00002", "bad", now - 5)]},
            )
            async with wa.new_client() as client:
                assert await wa.catch_up(client, time.monotonic() + 10) == (0, True)
        assert _thread(f"dm:{MUM}") is None
