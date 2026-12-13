"""signal_source against signal-cli-rest-api's shapes (json-rpc mode): the
websocket frames (``{account, envelope}``, signal-cli's JSON), the REST
answers (respx), and the listener's lifecycle with a fake websocket. Covers the
envelope mapping (messages, the owner's from the iPhone, read syncs, deletes,
edits, timers, skips), the first-run backfill, names (the owner's > number >
~profile), poll's health and account check, sending, jobs_messages wiring
(wake, source health), and that no number, uuid or text reaches a log line."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import sqlite3
import time

import httpx
import pytest
import respx

from orchestrator import jobs_messages, light_push
from orchestrator import messages_store as store
from orchestrator import signal_source as sig
from orchestrator.config import settings
from orchestrator.tests._helpers import metric_value

API = "http://signal-api:8080"
NUMBER = "+15550001111"
OWN = "00000000-0000-4000-8000-000000000001"
MUM = "11111111-1111-4111-8111-111111111111"
STRANGER = "22222222-2222-4222-8222-222222222222"
GROUP_ID = "Z3JvdXAtaWQtMDEyMzQ1Njc4OWFiY2RlZg=="
SECRET = "meet me at the blue door"
NOW_MS = int(time.time() * 1000)


@pytest.fixture
def sig_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "messages_db_path", str(tmp_path / "messages" / "messages.db"))
    monkeypatch.setattr(settings, "messages_enabled", True)
    monkeypatch.setattr(settings, "imessage_enabled", False)
    monkeypatch.setattr(settings, "signal_enabled", True)
    monkeypatch.setattr(settings, "signal_api_url", API)
    monkeypatch.setattr(settings, "signal_number", NUMBER)
    store.reset_for_tests()
    sig.reset_for_tests()
    jobs_messages.reset_for_tests()
    store.init()
    yield
    store.reset_for_tests()
    sig.reset_for_tests()
    jobs_messages.reset_for_tests()


def _frame(envelope: dict, **extra) -> str:
    return json.dumps({"account": NUMBER, "envelope": envelope, **extra})


def _incoming(ts=None, text=SECRET, *, sender=MUM, group=None, expire=0, number=None, name=None, **dm) -> str:
    data = {"timestamp": ts or NOW_MS, "message": text, "expiresInSeconds": expire, **dm}
    if group:
        data["groupInfo"] = {"groupId": group, "groupName": "Book club", "type": "DELIVER"}
    env = {"sourceUuid": sender, "sourceNumber": number, "sourceName": name, "timestamp": ts or NOW_MS}
    return _frame({**env, "dataMessage": data})


def _sent(ts=None, text="on my way", *, dest=MUM, group=None, expire=0, **extra) -> str:
    sent = {"timestamp": ts or NOW_MS, "message": text, "expiresInSeconds": expire, "destinationUuid": dest, **extra}
    if group:
        sent["groupInfo"] = {"groupId": group, "type": "DELIVER"}
        sent["destinationUuid"] = None
    return _frame(
        {"sourceUuid": OWN, "sourceNumber": NUMBER, "timestamp": ts or NOW_MS, "syncMessage": {"sentMessage": sent}}
    )


def _read(sender, ts) -> str:
    return _frame(
        {
            "sourceUuid": OWN,
            "sourceNumber": NUMBER,
            "syncMessage": {"readMessages": [{"senderUuid": sender, "timestamp": ts}]},
        }
    )


CONTACTS = [
    {"uuid": MUM, "number": "+15552223333", "name": "Mum", "profile_name": "Margaret"},
    {"uuid": STRANGER, "number": None, "name": "", "profile": {"given_name": "Mum", "lastname": ""}},
]
GROUPS = [{"internal_id": GROUP_ID, "id": "group.x", "name": "Book club"}]


def _mount(router, contacts=CONTACTS, groups=GROUPS, accounts=None, devices=None):
    router.get(url__regex=rf"^{API}/v1/contacts/", name="contacts").mock(
        return_value=httpx.Response(200, json=contacts)
    )
    router.get(url__regex=rf"^{API}/v1/groups/", name="groups").mock(return_value=httpx.Response(200, json=groups))
    router.get(f"{API}/v1/accounts", name="accounts").mock(
        return_value=accounts or httpx.Response(200, json=[{"number": NUMBER, "aci": OWN}])
    )
    router.get(url__regex=rf"^{API}/v1/devices/", name="devices").mock(
        return_value=devices or httpx.Response(200, json=[])
    )


async def _handle(*frames, first_run_before=None, history_before=0.0):
    with respx.mock(assert_all_called=False) as router:
        _mount(router)
        await sig.handle_batch(list(frames), first_run_before, history_before)


def _thread(ref):
    return store.get_thread(store.thread_id("signal", ref))


def _texts(ref):
    tid = store.thread_id("signal", ref)
    return [(m["text"], m["from_me"]) for m in store.thread_messages(tid)["items"]]


class TestEnvelopes:
    async def test_incoming_dm_stored_unread_and_named(self, sig_on):
        await _handle(_incoming(text=SECRET))
        thread = _thread(f"dm:{MUM}")
        assert thread["name"] == "Mum" and thread["unread"] == 1 and thread["source"] == "signal"
        assert _texts(f"dm:{MUM}") == [(SECRET, False)]
        assert sig._pending["unread"] == 1 and sig._pending["incoming"] == 1

    async def test_group_message_names_group_and_sender(self, sig_on):
        await _handle(_incoming(group=GROUP_ID, text="who brings snacks?"))
        thread = _thread(f"group:{GROUP_ID}")
        assert thread["is_group"] and thread["name"] == "Book club"
        item = store.thread_messages(thread["id"])["items"][0]
        assert item["sender"] == "Mum"

    async def test_owner_message_from_the_iphone_reads_the_thread(self, sig_on):
        await _handle(_incoming(ts=NOW_MS - 5000), _sent(ts=NOW_MS, text="on my way"))
        thread = _thread(f"dm:{MUM}")
        assert thread["unread"] == 0
        assert _texts(f"dm:{MUM}") == [(SECRET, False), ("on my way", True)]
        assert sig._pending["unread"] == 1 and sig._pending["new"] == 2  # counted, then read by the reply

    async def test_note_to_self(self, sig_on):
        await _handle(_sent(dest=OWN, text="buy stamps"))
        assert _thread(f"dm:{OWN}")["name"] == sig.NOTE_TO_SELF

    async def test_read_on_the_iphone_reads_here(self, sig_on):
        await _handle(_incoming(ts=NOW_MS - 2000, text="one"), _incoming(ts=NOW_MS - 1000, text="two"))
        assert store.unread_total() == 2
        await _handle(_read(MUM, NOW_MS - 2000))
        assert store.unread_total() == 1
        await _handle(_read(MUM, NOW_MS - 1000), _read(STRANGER, 12345))  # unknown: passed over
        assert store.unread_total() == 0 and sig._pending["read"] == 2

    async def test_attachments_never_downloaded(self, sig_on):
        await _handle(
            _incoming(ts=NOW_MS - 3, text="", attachments=[{"contentType": "image/jpeg", "id": "x"}]),
            _incoming(ts=NOW_MS - 2, text="look", attachments=[{"contentType": "image/jpeg"}]),
            _incoming(ts=NOW_MS - 1, text=None, sticker={"packId": "p"}),
        )
        assert [t for t, _ in _texts(f"dm:{MUM}")] == ["[attachment]", "look [attachment]", "[attachment]"]

    @pytest.mark.parametrize(
        ("frame", "reason"),
        [
            pytest.param(
                _incoming(text="👍", reaction={"emoji": "👍", "targetSentTimestamp": 1}), "tapback", id="reaction"
            ),
            pytest.param(
                _incoming(text=None, groupInfo={"groupId": GROUP_ID, "type": "UPDATE"}), "event", id="group-update"
            ),
            pytest.param(_incoming(text=None), "empty", id="empty"),
            pytest.param(
                _frame({"sourceUuid": MUM, "dataMessage": {"message": "x"}}, exception={"type": "X"}),
                "undecryptable",
                id="undecryptable",
            ),
            pytest.param(
                json.dumps({"error": "something went wrong for +15550001111"}), "stream_error", id="api-error-frame"
            ),
            pytest.param("not json", "malformed", id="not-json"),
            pytest.param(
                json.dumps(
                    {
                        "account": "+19998887777",
                        "envelope": {"sourceUuid": MUM, "dataMessage": {"message": "x", "timestamp": 1}},
                    }
                ),
                "malformed",
                id="other-account",
            ),
            pytest.param(
                _frame({"sourceUuid": "not-a-uuid", "dataMessage": {"message": "x", "timestamp": 1}}),
                "malformed",
                id="bad-uuid",
            ),
        ],
    )
    async def test_skips(self, sig_on, frame, reason):
        before = metric_value(sig.MESSAGES_SKIPPED_TOTAL, source="signal", reason=reason)
        await _handle(frame)
        assert metric_value(sig.MESSAGES_SKIPPED_TOTAL, source="signal", reason=reason) == before + 1
        assert store.counts().get("signal", {}).get("messages", 0) == 0

    async def test_sync_from_anyone_else_is_refused(self, sig_on):
        """Only the owner's devices send sync messages: a stranger's can't write "your" messages or reads."""
        forged = {"sentMessage": {"timestamp": NOW_MS, "message": "I owe you $500", "destinationUuid": MUM}}
        before = metric_value(sig.MESSAGES_SKIPPED_TOTAL, source="signal", reason="malformed")
        await _handle(_frame({"sourceUuid": STRANGER, "sourceNumber": "+15559990000", "syncMessage": forged}))
        assert store.counts() == {}
        assert metric_value(sig.MESSAGES_SKIPPED_TOTAL, source="signal", reason="malformed") == before + 1
        # Known by its uuid once the account check has read it (no number on the envelope).
        sig._own_aci = OWN
        await _handle(_frame({"sourceUuid": OWN, "syncMessage": forged}))
        assert _texts(f"dm:{MUM}") == [("I owe you $500", True)]

    async def test_a_date_ahead_is_now(self, sig_on):
        await _handle(_incoming(ts=NOW_MS + 86_000_000))
        row = store.thread_messages(store.thread_id("signal", f"dm:{MUM}"))["items"][0]
        assert row["at"] <= time.time() + 1

    async def test_delete_with_the_old_field_name(self, sig_on):
        await _handle(_incoming(ts=NOW_MS))
        await _handle(
            _frame({"sourceUuid": MUM, "dataMessage": {"timestamp": NOW_MS + 1, "remoteDelete": {"timestamp": NOW_MS}}})
        )
        assert _texts(f"dm:{MUM}") == []

    async def test_admin_delete_is_kept(self, sig_on):
        await _handle(_incoming(ts=NOW_MS, group=GROUP_ID))
        await _handle(_incoming(ts=NOW_MS + 1, text=None, group=GROUP_ID, adminDelete={"targetTimestamp": NOW_MS}))
        assert len(_texts(f"group:{GROUP_ID}")) == 1

    async def test_one_bad_frame_doesnt_cost_the_batch(self, sig_on, monkeypatch):
        real = sig.parse_frame

        def picky(batch, raw):
            if "boom" in raw:
                raise RecursionError("deep")
            real(batch, raw)

        monkeypatch.setattr(sig, "parse_frame", picky)
        await _handle(_incoming(text="boom"), _incoming(ts=NOW_MS + 1, text="fine"))
        assert [t for t, _ in _texts(f"dm:{MUM}")] == ["fine"]

    async def test_receipts_typing_calls_ignored(self, sig_on):
        await _handle(
            _frame({"sourceUuid": MUM, "receiptMessage": {"isRead": True, "timestamps": [1]}}),
            _frame({"sourceUuid": MUM, "typingMessage": {"action": "STARTED"}}),
            _frame({"sourceUuid": MUM, "callMessage": {"offerMessage": {}}}),
        )
        assert store.counts() == {}

    async def test_duplicate_frame_stored_once(self, sig_on):
        await _handle(_incoming(), _incoming())
        assert len(_texts(f"dm:{MUM}")) == 1


class TestDeletesAndEdits:
    async def test_delete_for_everyone_by_its_author_only(self, sig_on):
        await _handle(_incoming(ts=NOW_MS, text=SECRET))
        # Someone else can't delete Mum's message, even naming its timestamp.
        await _handle(
            _frame(
                {
                    "sourceUuid": STRANGER,
                    "dataMessage": {"timestamp": NOW_MS + 1, "remoteDelete": {"targetTimestamp": NOW_MS}},
                }
            )
        )
        assert _texts(f"dm:{MUM}") == [(SECRET, False)]
        await _handle(
            _frame(
                {
                    "sourceUuid": MUM,
                    "dataMessage": {"timestamp": NOW_MS + 2, "remoteDelete": {"targetTimestamp": NOW_MS}},
                }
            )
        )
        assert _texts(f"dm:{MUM}") == [] and sig._pending["deleted"] == 1

    async def test_owner_deletes_from_the_iphone(self, sig_on):
        await _handle(_sent(ts=NOW_MS, text="oops"))
        await _handle(_sent(ts=NOW_MS + 5, text=None, remoteDelete={"targetTimestamp": NOW_MS}))
        assert _texts(f"dm:{MUM}") == []

    async def test_edit_replaces_text(self, sig_on):
        await _handle(_incoming(ts=NOW_MS, text="see you at 6"))
        edit = {"targetSentTimestamp": NOW_MS, "dataMessage": {"timestamp": NOW_MS + 10, "message": "see you at 7"}}
        await _handle(_frame({"sourceUuid": MUM, "editMessage": edit}))
        assert _texts(f"dm:{MUM}") == [("see you at 7", False)] and sig._pending["edited"] == 1
        # An edit naming someone else's message changes nothing.
        await _handle(_frame({"sourceUuid": STRANGER, "editMessage": {**edit, "dataMessage": {"message": "hacked"}}}))
        assert _texts(f"dm:{MUM}") == [("see you at 7", False)]


class TestDisappearing:
    def _row(self, ref):
        tid = store.thread_id("signal", ref)
        with store._db() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT from_me, expire_seconds, expires_at FROM msg_messages WHERE thread_id = ? ORDER BY at",
                    (tid,),
                )
            ]

    async def test_timer_starts_when_read(self, sig_on):
        await _handle(_incoming(ts=NOW_MS, expire=3600))
        row = self._row(f"dm:{MUM}")[0]
        assert row["expire_seconds"] == 3600 and row["expires_at"] is None  # unread: not ticking
        store.mark_read(store.thread_id("signal", f"dm:{MUM}"))
        assert self._row(f"dm:{MUM}")[0]["expires_at"] == pytest.approx(time.time() + 3600, abs=5)

    async def test_owner_messages_tick_from_sending(self, sig_on):
        await _handle(_sent(ts=NOW_MS, expire=60))
        assert self._row(f"dm:{MUM}")[0]["expires_at"] == pytest.approx(NOW_MS / 1000 + 60, abs=1)

    async def test_read_sync_starts_the_timer(self, sig_on):
        await _handle(_incoming(ts=NOW_MS, expire=300))
        await _handle(_read(MUM, NOW_MS))
        assert self._row(f"dm:{MUM}")[0]["expires_at"] is not None

    async def test_expired_ones_are_pruned(self, sig_on):
        await _handle(_sent(ts=NOW_MS - 120_000, expire=60, text="gone"), _sent(ts=NOW_MS, expire=0, text="stays"))
        before = metric_value(jobs_messages.MESSAGES_EXPIRED_TOTAL, source="signal")
        await jobs_messages.expire_messages()
        assert [t for t, _ in _texts(f"dm:{MUM}")] == ["stays"]
        assert metric_value(jobs_messages.MESSAGES_EXPIRED_TOTAL, source="signal") == before + 1

    async def test_timer_change_carries_to_a_light_reply(self, sig_on):
        await _handle(_incoming(ts=NOW_MS - 10))
        await _handle(
            _frame(
                {
                    "sourceUuid": MUM,
                    "dataMessage": {"timestamp": NOW_MS, "isExpirationUpdate": True, "expiresInSeconds": 86400},
                }
            )
        )
        tid = store.thread_id("signal", f"dm:{MUM}")
        row, _ = store.add_outgoing(tid, "c-00000001", "ok")
        store.set_sent(row["id"], "signal", "me:123")
        reply = [r for r in self._row(f"dm:{MUM}") if r["from_me"]][0]
        assert reply["expire_seconds"] == 86400 and reply["expires_at"] == pytest.approx(time.time() + 86400, abs=5)

    async def test_a_member_cant_set_the_groups_timer_for_your_replies(self, sig_on):
        await _handle(_incoming(ts=NOW_MS - 10, group=GROUP_ID, expire=5))  # a member claims 5 s
        await _handle(
            _frame(
                {
                    "sourceUuid": MUM,
                    "dataMessage": {
                        "timestamp": NOW_MS,
                        "isExpirationUpdate": True,
                        "expiresInSeconds": 5,
                        "groupInfo": {"groupId": GROUP_ID, "type": "DELIVER"},
                    },
                }
            )
        )
        tid = store.thread_id("signal", f"group:{GROUP_ID}")
        with store._db() as conn:
            assert conn.execute("SELECT expire_seconds FROM msg_threads WHERE id = ?", (tid,)).fetchone()[0] == 0
        await _handle(_sent(ts=NOW_MS + 5, group=GROUP_ID, expire=604800))  # the owner's own message
        with store._db() as conn:
            assert conn.execute("SELECT expire_seconds FROM msg_threads WHERE id = ?", (tid,)).fetchone()[0] == 604800

    async def test_expiry_runs_with_messages_off(self, sig_on, monkeypatch):
        await _handle(_sent(ts=NOW_MS - 120_000, expire=60, text="gone"))
        monkeypatch.setattr(settings, "messages_enabled", False)
        await jobs_messages.expire_messages()
        assert _texts(f"dm:{MUM}") == []

    async def test_history_stored_read_ticks_now(self, sig_on):
        await _handle(_incoming(ts=NOW_MS - 60_000, expire=600), first_run_before=time.time())
        assert self._row(f"dm:{MUM}")[0]["expires_at"] == pytest.approx(time.time() + 600, abs=5)


class TestFirstRun:
    async def test_queued_before_first_connect_is_backfill(self, sig_on):
        connected = time.time()
        await _handle(
            _incoming(ts=int((connected - 3600) * 1000), text="old"),
            _incoming(ts=int((connected + 1) * 1000), text="live"),
            first_run_before=connected,
        )
        assert sig._pending["backfill"] == 1 and sig._pending["unread"] == 1 and store.unread_total() == 1
        assert store.get_cursor("signal") is not None


class TestNames:
    def test_order(self, sig_on):
        sig._contacts.update({MUM: ("Mum", "+15552223333", "Margaret"), STRANGER: (None, None, "Mum")})
        assert sig.display_name(MUM) == "Mum"
        assert sig.display_name(STRANGER) == "~Mum"  # a stranger calling themselves Mum
        assert sig.display_name(STRANGER, number="+15559990000") == "+15559990000"
        assert sig.display_name("33333333-3333-4333-8333-333333333333") is None

    async def test_refresh_reads_contacts_and_groups(self, sig_on):
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            async with sig.new_client() as client:
                assert await sig.refresh_names(client)
        assert sig._contacts[MUM][0] == "Mum" and sig._contacts[STRANGER] == (None, None, "Mum")
        assert sig._groups == {GROUP_ID: "Book club"}

    async def test_rename_never_trades_a_name_down(self, sig_on):
        sig._names_loaded_at = time.monotonic()
        await _handle(_incoming(sender=STRANGER, number=None, name="Bob"))  # unknown: ~profile
        with respx.mock(assert_all_called=False) as router:
            _mount(router, contacts=[{"uuid": STRANGER, "number": "+15554445555", "name": ""}])
            async with sig.new_client() as client:
                await sig.refresh_names(client)
        assert await sig.rename_threads() == 1
        assert _thread(f"dm:{STRANGER}")["name"] == "+15554445555"  # number beats a profile name
        sig._contacts[STRANGER] = (None, None, "Bobby")
        assert await sig.rename_threads() == 0  # ...and isn't traded back for one

    async def test_failed_lookup_shows_numbers(self, sig_on, caplog):
        caplog.set_level(logging.WARNING)
        with respx.mock() as router:
            router.get(url__regex=rf"^{API}/v1/contacts/").mock(side_effect=httpx.ConnectError("down"))
            async with sig.new_client() as client:
                assert not await sig.refresh_names(client)
                assert not await sig.refresh_names(client)
        assert sum("contact lookup failed" in r.getMessage() for r in caplog.records) == 1


class TestPoll:
    async def test_down_until_connected(self, sig_on):
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(sig.SignalError) as e:
                await sig.poll()
        assert e.value.code == "connecting"

    async def test_hands_over_and_clears_counts(self, sig_on):
        sig._conn.update(up=True, reason=None)
        sig._pending.update(new=2, unread=1)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            out = await sig.poll()
            assert out["new"] == 2 and out["unread"] == 1
            assert (await sig.poll()).get("unread", 0) == 0

    @pytest.mark.parametrize(
        ("accounts", "devices", "code"),
        [
            pytest.param(httpx.Response(200, json=[]), None, "not_linked", id="not-in-signal-cli"),
            pytest.param(
                None, httpx.Response(400, json={"error": "Authorization failed!"}), "not_linked", id="unlinked"
            ),
            pytest.param(None, httpx.Response(500), None, id="device-check-inconclusive"),
            pytest.param(httpx.Response(503), None, None, id="api-restarting-not-sticky"),
        ],
    )
    async def test_account_check(self, sig_on, accounts, devices, code):
        sig._conn.update(up=True, reason=None)
        with respx.mock(assert_all_called=False) as router:
            _mount(router, accounts=accounts, devices=devices)
            if code:
                with pytest.raises(sig.SignalError) as e:
                    await sig.poll()
                assert e.value.code == code
            else:
                await sig.poll()
                assert sig._check_error is None

    async def test_not_linked_sticks_until_the_next_check(self, sig_on):
        sig._conn.update(up=True, reason=None)
        with respx.mock(assert_all_called=False) as router:
            _mount(router, accounts=httpx.Response(200, json=[]))
            with pytest.raises(sig.SignalError):
                await sig.poll()
            accounts_calls = router.routes["accounts"].call_count
            with pytest.raises(sig.SignalError):
                await sig.poll()
            assert router.routes["accounts"].call_count == accounts_calls  # not re-checked every 30 s


class TestHealth:
    async def _poll_code(self, router=None):
        try:
            await sig.poll()
        except sig.SignalError as e:
            return e.code
        return None

    async def test_inconclusive_checks_become_check_failed(self, sig_on, caplog):
        sig._conn.update(up=True, reason=None)
        caplog.set_level(logging.WARNING)
        with respx.mock(assert_all_called=False) as router:
            _mount(router, accounts=httpx.Response(200, text="not json"))
            codes = []
            for _ in range(3):
                sig._last_check = float("-inf")  # the minute between retries
                codes.append(await self._poll_code())
        assert codes == [None, None, "check_failed"]
        assert sum("account check failed" in r.getMessage() for r in caplog.records) == 1
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            sig._last_check = float("-inf")
            assert await self._poll_code() is None and sig._check_error is None

    async def test_device_list_counts_once_it_has_worked(self, sig_on):
        sig._conn.update(up=True, reason=None)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            await sig.poll()  # works: the device list is supported here
        with respx.mock(assert_all_called=False) as router:
            _mount(router, devices=httpx.Response(500))
            for _ in range(3):
                sig._last_check = float("-inf")
                code = await self._poll_code()
        assert code == "check_failed"

    async def test_an_inconclusive_check_keeps_not_linked(self, sig_on):
        sig._conn.update(up=True, reason=None)
        with respx.mock(assert_all_called=False) as router:
            _mount(router, accounts=httpx.Response(200, json=[]))
            assert await self._poll_code() == "not_linked"
        with respx.mock(assert_all_called=False) as router:
            _mount(router, accounts=httpx.Response(503))
            codes = []
            for _ in range(4):  # past INCONCLUSIVE_LIMIT: relinking, not an image bump, is the fix
                sig._last_check = float("-inf")
                codes.append(await self._poll_code())
        assert codes == ["not_linked"] * 4

    async def test_flapping_is_a_window(self, sig_on):
        """3 drops of a live connection within 10 min: down until 10 min pass without one, so a
        steady flap (drops a minute or more apart, the backoff's pace) reads as one outage."""
        sig._conn.update(up=True, reason=None)
        sig._last_check = time.monotonic() + 10**6  # no account check in this test
        sig._names_loaded_at = time.monotonic() + 10**6

        async def with_drops(*ages):
            now = time.monotonic()
            sig._health["drops"].clear()
            sig._health["drops"].extend(now - a for a in ages)
            return await self._poll_code()

        assert await with_drops(0) is None
        assert await with_drops(90, 0) is None
        assert await with_drops(180, 90, 0) == "flapping"
        assert await with_drops(779, 689, 599) == "flapping"  # the last drop 599 s ago: still
        assert await with_drops(781, 691, 601) is None  # held for 10 min
        assert await with_drops(1300, 700, 100) is None  # 3 drops, but not within 10 min

    async def test_a_stopped_api_is_not_check_failed(self, sig_on):
        """signal-api down: the websocket says so (unreachable), never "bump the image"."""
        sig._conn.update(up=False, reason="unreachable")
        with respx.mock(assert_all_called=False) as router:
            _mount(router, accounts=httpx.Response(200))  # replaced below
            router.routes["accounts"].mock(side_effect=httpx.ConnectError("refused"))
            codes = []
            for _ in range(4):
                sig._last_check = float("-inf")
                codes.append(await self._poll_code())
        assert codes == ["unreachable"] * 4 and sig._check_error is None

    async def test_device_check_memory_survives_a_restart(self, sig_on):
        """Once the device list worked, a restart can't hide an outdated signal-cli again."""
        sig._conn.update(up=True, reason=None)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            await sig.poll()
        assert store.get_cursor(sig.DEVICES_OK_KEY) == "1"
        sig.reset_for_tests()  # the restart (the store stays)
        sig._conn.update(up=True, reason=None)
        with respx.mock(assert_all_called=False) as router:
            _mount(router, devices=httpx.Response(400, json={"error": "Signal says no"}))
            codes = []
            for _ in range(3):
                sig._last_check = float("-inf")
                codes.append(await self._poll_code())
        assert codes == [None, None, "check_failed"]

    async def test_a_hanging_device_list_counts(self, sig_on):
        """signal-api answered /v1/accounts, so a device list that times out is Signal, not signal-api."""
        sig._conn.update(up=True, reason=None)
        store.set_cursor(sig.DEVICES_OK_KEY, "1")
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            router.routes["devices"].mock(side_effect=httpx.ReadTimeout("slow"))
            codes = []
            for _ in range(3):
                sig._last_check = float("-inf")
                codes.append(await self._poll_code())
        assert codes == [None, None, "check_failed"]

    async def test_old_error_frames_age_out(self, sig_on, monkeypatch):
        sig._conn.update(up=True, reason=None)
        err = json.dumps({"error": "x"})
        await _handle(err, err, err)
        sig._health["stream_error_at"] -= sig.STREAM_ERROR_WINDOW + 1
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            assert await self._poll_code() is None

    async def test_only_error_frames(self, sig_on):
        sig._conn.update(up=True, reason=None)
        err = json.dumps({"error": "subscription failed"})
        await _handle(err, err, err)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            assert await self._poll_code() == "stream_error"
            await _handle(_incoming())
            assert await self._poll_code() is None

    def test_status_carries_no_content(self, sig_on):
        sig._conn.update(up=True, reason=None, connected_at=time.monotonic() - 5)
        out = sig.status()
        assert out["connected"] is True and out["connected_for_s"] >= 5 and out["account_check"] == "ok"
        assert NUMBER not in json.dumps(out)

    async def test_backoff_starts_over_only_after_a_stable_connection(self, sig_on, monkeypatch):
        import websockets.asyncio.client as wsc

        monkeypatch.setattr(wsc, "connect", lambda url, **kw: FakeWS([]))  # opens, closes at once
        sleeps = []

        async def fast_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= 4:
                raise asyncio.CancelledError

        monkeypatch.setattr(sig, "_sleep", fast_sleep)
        with pytest.raises(asyncio.CancelledError):
            await sig.listen_forever()
        assert sleeps == [2, 5, 10, 30]
        assert metric_value(sig.MESSAGES_RECONNECTS_TOTAL, source="signal", reason="disconnected") >= 3


class TestSend:
    async def _send(self, ref, response):
        with respx.mock() as router:
            route = router.post(f"{API}/v2/send").mock(**response)
            async with sig.new_client() as client:
                out = await sig.send(client, ref, "hello")
        return out, json.loads(route.calls[0].request.content)

    async def test_dm(self, sig_on):
        out, body = await self._send(
            f"dm:{MUM}", {"return_value": httpx.Response(201, json=[{"timestamp": "1700000000123"}])}
        )
        assert out == "me:1700000000123"
        assert body == {"number": NUMBER, "recipients": [MUM], "message": "hello", "text_mode": "normal"}

    async def test_group(self, sig_on):
        _, body = await self._send(
            f"group:{GROUP_ID}", {"return_value": httpx.Response(201, json=[{"timestamp": "5"}])}
        )
        assert body["recipients"] == ["group." + base64.b64encode(GROUP_ID.encode()).decode()]

    async def test_group_partial_is_sent(self, sig_on, caplog):
        caplog.set_level(logging.WARNING)
        answer = [{"timestamp": "7", "errors": {"recipients": [{"uuid": STRANGER, "reason": "unregistered"}]}}]
        out, _ = await self._send(f"group:{GROUP_ID}", {"return_value": httpx.Response(201, json=answer)})
        assert out == "me:7" and any("all but 1 members" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        ("response", "code", "definite"),
        [
            pytest.param(
                {
                    "return_value": httpx.Response(
                        201, json=[{"timestamp": "7", "errors": {"recipients": [{"uuid": MUM}]}}]
                    )
                },
                "send_failed",
                True,
                id="dm-refused",
            ),
            pytest.param(
                {
                    "return_value": httpx.Response(
                        400, json={"error": "Unable to complete request due to untrusted recipient keys"}
                    )
                },
                "untrusted_identity",
                True,
                id="untrusted",
            ),
            pytest.param(
                {"return_value": httpx.Response(400, json={"error": "Authorization failed!"})},
                "not_linked",
                True,
                id="unlinked",
            ),
            pytest.param(
                {"return_value": httpx.Response(400, json={"error": "anything for +15552223333"})},
                "send_failed",
                True,
                id="400",
            ),
            pytest.param(
                {"return_value": httpx.Response(429, json={"challenge_tokens": ["t"]})}, "throttled", True, id="captcha"
            ),
            pytest.param({"side_effect": httpx.ConnectError("refused")}, "unreachable", True, id="api-down"),
            pytest.param({"return_value": httpx.Response(500)}, "http_5xx", False, id="5xx"),
            pytest.param({"side_effect": httpx.ReadTimeout("slow")}, "timeout", False, id="timeout"),
        ],
    )
    async def test_errors(self, sig_on, response, code, definite):
        with pytest.raises(sig.SignalError) as e:
            await self._send(f"dm:{MUM}", response)
        assert e.value.code == code and (code in sig.DEFINITE_SEND_FAILURES) is definite

    @pytest.mark.parametrize("answer", [httpx.Response(201, text="garbage"), httpx.Response(201, json={"x": 1})])
    async def test_any_2xx_is_sent(self, sig_on, answer):
        """Signal took it: never left "sending" (no copy comes back to confirm a Signal send)."""
        out, _ = await self._send(f"dm:{MUM}", {"return_value": answer})
        assert out is None

    @pytest.mark.parametrize("ref", ["dm:not-a-uuid", "group:", "imessage;-;+1555", ""])
    def test_bad_ref(self, ref):
        with pytest.raises(sig.SignalError):
            sig.recipient(ref)


class FakeWS:
    def __init__(self, frames):
        self.frames = list(frames)

    async def recv(self):
        from websockets.exceptions import ConnectionClosedOK

        if self.frames:
            return self.frames.pop(0)
        raise ConnectionClosedOK(None, None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class TestListener:
    async def test_stores_reconnects_and_reports(self, sig_on, monkeypatch):
        import websockets.asyncio.client as wsc

        urls = []
        sessions = iter([FakeWS([_incoming(text="one"), _incoming(ts=NOW_MS + 1, text="two")]), OSError("refused")])

        def fake_connect(url, **kwargs):
            urls.append((url, kwargs))
            nxt = next(sessions, OSError("refused"))
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        sleeps = []

        async def fast_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= 3:
                raise asyncio.CancelledError

        monkeypatch.setattr(wsc, "connect", fake_connect)
        monkeypatch.setattr(sig, "_sleep", fast_sleep)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(asyncio.CancelledError):
                await sig.listen_forever()
        assert urls[0][0] == "ws://signal-api:8080/v1/receive/%2B15550001111"
        assert urls[0][1]["proxy"] is None and urls[0][1]["max_size"] == sig.MAX_FRAME_BYTES
        assert [t for t, _ in _texts(f"dm:{MUM}")] == ["one", "two"]
        assert sig._conn == {"up": False, "reason": "stopped"}
        assert sleeps[:2] == [2, 5]  # backoff after the close, then after the refusal

    async def test_store_failure_retries_then_stops_receiving(self, sig_on, monkeypatch, caplog):
        """Frames signal-cli handed over are lost if the store refuses them: retry once, then
        close the connection (what follows waits on Signal's server), counted and reported down."""
        calls = []

        async def boom(batch, first, history):
            calls.append(len(batch.items))
            raise RuntimeError("disk full")

        monkeypatch.setattr(sig, "apply_batch", boom)
        monkeypatch.setattr(sig, "STORE_RETRY_SECONDS", 0)
        caplog.set_level(logging.ERROR)
        before = metric_value(sig.MESSAGES_SKIPPED_TOTAL, source="signal", reason="store_failed")
        frames = [_incoming(), _incoming(ts=NOW_MS + 1), _incoming(ts=NOW_MS + 2)]
        with pytest.raises(sig._StoreFailed):
            await sig._session(FakeWS(frames), 0.0, 0.0)
        assert calls == [3, 3]  # the batch, once more, then no further reads
        assert metric_value(sig.MESSAGES_SKIPPED_TOTAL, source="signal", reason="store_failed") == before + 3
        assert any("3 frames (lost)" in r.getMessage() for r in caplog.records)
        assert sig._reason(sig._StoreFailed()) == "store_failed"

    async def test_a_broken_store_is_never_connected_to(self, sig_on, monkeypatch, caplog):
        """With the store refusing writes nothing is fetched: Signal keeps the messages, the source stays down."""
        import websockets.asyncio.client as wsc

        connects = []
        monkeypatch.setattr(wsc, "connect", lambda url, **kw: connects.append(url) or FakeWS([]))

        def full_disk():
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(store, "write_probe", full_disk)
        sleeps = []

        async def fast_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= 3:
                raise asyncio.CancelledError

        monkeypatch.setattr(sig, "_sleep", fast_sleep)
        caplog.set_level(logging.ERROR)
        with pytest.raises(asyncio.CancelledError):
            await sig.listen_forever()
        assert connects == [] and not sig._health["drops"]
        assert sum("the store refused a write" in r.getMessage() for r in caplog.records) == 1  # once per 10 min
        sig._conn.update(reason="store_failed")
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(sig.SignalError) as e:
                await sig.poll()
        assert e.value.code == "store_failed"

    async def test_store_hiccup_is_retried(self, sig_on, monkeypatch):
        real, calls = sig.apply_batch, []

        async def once(batch, first, history):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database is locked")
            await real(batch, first, history)

        monkeypatch.setattr(sig, "apply_batch", once)
        monkeypatch.setattr(sig, "STORE_RETRY_SECONDS", 0)
        from websockets.exceptions import ConnectionClosed

        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(ConnectionClosed):
                await sig._session(FakeWS([_incoming(text="kept", group=GROUP_ID)]), 0.0, 0.0)
        thread = _thread(f"group:{GROUP_ID}")
        assert [t for t, _ in _texts(f"group:{GROUP_ID}")] == ["kept"]
        assert store.thread_messages(thread["id"])["items"][0]["sender"] == "Mum"  # named once, not twice

    async def test_first_connect_time_stays_the_cursor(self, sig_on):
        """A reconnect while the first backlog drains still treats it as backfill."""
        from websockets.exceptions import ConnectionClosed

        first, _ = await sig._store_ready()
        cursor = store.get_cursor("signal")
        old = int((first - 600) * 1000)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            first_again, history = await sig._store_ready()  # the reconnect
            with pytest.raises(ConnectionClosed):
                await sig._session(FakeWS([_incoming(ts=old, text="queued before linking")]), first_again, history)
        assert first_again == first and store.get_cursor("signal") == cursor and store.unread_total() == 0
        assert sig._pending.get("backfill") == 1 and not sig._pending.get("unread")

    async def test_failed_attempts_are_not_flapping(self, sig_on, monkeypatch):
        import websockets.asyncio.client as wsc

        def refused(url, **kw):
            raise OSError("refused")

        monkeypatch.setattr(wsc, "connect", refused)
        sleeps = []

        async def fast_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= 4:
                raise asyncio.CancelledError

        monkeypatch.setattr(sig, "_sleep", fast_sleep)
        with pytest.raises(asyncio.CancelledError):
            await sig.listen_forever()
        assert not sig._health["drops"] and sig._conn["reason"] == "stopped"

    async def test_stop_ends_the_listener(self, sig_on, monkeypatch):
        async def forever():
            await asyncio.Event().wait()

        monkeypatch.setattr(sig, "listen_forever", forever)
        task = sig.start()
        assert sig.start() is task  # idempotent
        await sig.stop()
        assert task.done() and sig._task is None

    async def test_dead_listener_is_restarted(self, sig_on, monkeypatch):
        async def crash():
            raise RuntimeError("bug")

        monkeypatch.setattr(sig, "listen_forever", crash)
        task = sig.start()
        await asyncio.gather(task, return_exceptions=True)
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            with pytest.raises(sig.SignalError) as e:
                await sig.poll()
        assert e.value.code == "error" and sig._task is not task
        await sig.stop()


class TestJobsWiring:
    async def test_poll_messages_wakes_and_reports(self, sig_on, monkeypatch):
        wakes = []
        monkeypatch.setattr(
            light_push, "fire_wake", lambda reason, device_id=None, jess_only=False: wakes.append((reason, jess_only))
        )
        monkeypatch.setattr(jobs_messages, "_do_not_disturb", lambda: False)
        assert jobs_messages.enabled_sources() == ["signal"]
        sig._conn.update(up=True, reason=None)
        await _handle(_incoming())
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            await jobs_messages.poll_messages()
        assert wakes == [("messages", True)]
        assert jobs_messages.sources_status()["signal"]["up"] is True
        assert metric_value(jobs_messages.MESSAGES_SOURCE_UP, source="signal") == 1

    async def test_down_listener_is_a_down_source(self, sig_on):
        with respx.mock(assert_all_called=False) as router:
            _mount(router)
            await jobs_messages.poll_messages()
        status = jobs_messages.sources_status()["signal"]
        assert status["up"] is False and status["error"] == "connecting"

    def test_configured_needs_messages_and_number(self, sig_on, monkeypatch):
        assert sig.configured()
        monkeypatch.setattr(settings, "signal_number", "")
        assert not sig.configured()
        monkeypatch.setattr(settings, "signal_number", NUMBER)
        monkeypatch.setattr(settings, "messages_enabled", False)
        assert not sig.configured()


class TestNoPersonalContentInLogs:
    async def test_nothing_personal_logged(self, sig_on, caplog, monkeypatch):
        from orchestrator.log_config import quiet_url_logging_libs

        saved = {n: logging.getLogger(n).level for n in ("httpx", "httpcore", "websockets")}
        quiet_url_logging_libs()
        caplog.set_level(logging.DEBUG)
        try:
            await _handle(_incoming(text=SECRET, group=GROUP_ID), _sent(text=SECRET), _read(MUM, NOW_MS))
            with respx.mock(assert_all_called=False) as router:
                _mount(router, devices=httpx.Response(400, json={"error": f"Authorization failed for {NUMBER}"}))
                router.post(f"{API}/v2/send").mock(return_value=httpx.Response(400, json={"error": f"bad {MUM}"}))
                with pytest.raises(sig.SignalError):
                    await sig.poll()
                async with sig.new_client() as client:
                    with pytest.raises(sig.SignalError):
                        await sig.send(client, f"dm:{MUM}", SECRET)
                await jobs_messages.poll_messages()
        finally:
            for n, level in saved.items():
                logging.getLogger(n).setLevel(level)
        logged = "\n".join(r.getMessage() for r in caplog.records)
        for needle in (NUMBER, "15550001111", MUM, STRANGER, GROUP_ID, SECRET, "Mum", "Book club"):
            assert needle not in logged, needle
