"""imessage_source against a fake BlueBubbles (respx): polling with the ROWID
cursor, first-run backfill, what is skipped, contact names, sending, error
codes, and that the password never reaches a log line. Also jobs_messages'
health tracking."""

from __future__ import annotations

import json
import logging
import time

import httpx
import pytest
import respx

from orchestrator import imessage_source as im
from orchestrator import jobs_messages
from orchestrator import messages_store as store
from orchestrator.config import settings
from orchestrator.tests._helpers import metric_value

BB = "http://10.0.0.50:1234"
PASSWORD = "bluebubbles-password-0123456789"  # nosec B105 — test-only constant
DM = "iMessage;-;+15551230000"
GROUP = "iMessage;+;chat123"


@pytest.fixture
def bb_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "messages_db_path", str(tmp_path / "messages" / "messages.db"))
    monkeypatch.setattr(settings, "messages_enabled", True)
    monkeypatch.setattr(settings, "imessage_enabled", True)
    monkeypatch.setattr(settings, "bluebubbles_url", BB)
    monkeypatch.setattr(settings, "bluebubbles_password", PASSWORD)
    monkeypatch.setattr(settings, "imessage_backfill_hours", 48)
    store.reset_for_tests()
    im.reset_for_tests()
    jobs_messages.reset_for_tests()
    store.init()
    yield
    store.reset_for_tests()
    im.reset_for_tests()
    jobs_messages.reset_for_tests()


def _msg(rowid: int, *, chat=DM, style=45, text="hello", from_me=False, address="+15551230000", **extra):
    return {
        "originalROWID": rowid,
        "guid": f"guid-{rowid}",
        "text": text,
        "isFromMe": from_me,
        "dateCreated": int((time.time() - 600 + rowid) * 1000),
        "handle": None if from_me else {"address": address},
        "chats": [{"guid": chat, "style": style, "displayName": extra.pop("display", "")}],
        "attachments": extra.pop("attachments", []),
        "itemType": extra.pop("itemType", 0),
        "associatedMessageGuid": extra.pop("assoc", None),
        **extra,
    }


def _ok(data, **extra):
    return httpx.Response(200, json={"status": 200, "message": "Success", "data": data, **extra})


class FakeBB:
    """Serves message/query from a list, honouring the ROWID cursor and paging."""

    def __init__(self, messages, contacts=None):
        self.messages = messages
        self.contacts = contacts or []
        self.queries = []
        self.contact_queries = []
        self.sent = []

    def query(self, request):
        assert request.url.params["guid"] == PASSWORD
        body = json.loads(request.content)
        self.queries.append(body)
        rows = sorted(self.messages, key=lambda m: m["dateCreated"], reverse=body.get("sort") == "DESC")
        for w in body.get("where", []):
            assert w["statement"] == "message.ROWID > :startRowId"
            rows = [m for m in rows if m["originalROWID"] > w["args"]["startRowId"]]
        if "after" in body:
            rows = [m for m in rows if m["dateCreated"] > body["after"]]
        offset, limit = body.get("offset", 0), body.get("limit", 100)
        return _ok(rows[offset : offset + limit])

    def contact(self, request):
        body = json.loads(request.content)
        self.contact_queries.append(body["addresses"])
        return _ok(self.contacts)

    def send(self, request):
        body = json.loads(request.content)
        self.sent.append(body)
        return _ok({"guid": "sent-guid-1", "text": body["message"], "error": 0})

    def mount(self, router):
        router.post(f"{BB}/api/v1/message/query").mock(side_effect=self.query)
        router.post(f"{BB}/api/v1/contact/query").mock(side_effect=self.contact)
        router.post(f"{BB}/api/v1/message/text").mock(side_effect=self.send)
        router.get(f"{BB}/api/v1/ping").mock(return_value=_ok("pong"))


async def _poll():
    async with im.new_client() as client:
        return await im.poll(client)


class TestPoll:
    async def test_first_run_backfills_read_then_cursor(self, bb_on):
        fake = FakeBB([_msg(10), _msg(11, text="second")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            first = await _poll()
            assert first["new"] == 2 and first["incoming"] == 0  # backfill is history
            assert "after" in fake.queries[0] and store.get_cursor("imessage") == "11"
            assert store.unread_total() == 0
            fake.messages.append(_msg(12, text="new one"))
            second = await _poll()
        assert second["new"] == 1 and second["incoming"] == 1
        assert fake.queries[-1]["where"][0]["args"] == {"startRowId": 11}
        assert store.get_cursor("imessage") == "12" and store.unread_total() == 1

    async def test_first_run_empty_window_starts_at_newest(self, bb_on, monkeypatch):
        monkeypatch.setattr(settings, "imessage_backfill_hours", 0)
        old = _msg(50)
        old["dateCreated"] = int((time.time() - 3 * 86400) * 1000)
        fake = FakeBB([old])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            result = await _poll()
        assert result["new"] == 0 and store.get_cursor("imessage") == "50"

    async def test_pages_until_short(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(n) for n in range(1, 251)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            result = await _poll()
        assert result["fetched"] == 250 and [q["offset"] for q in fake.queries] == [0, 100, 200]
        assert store.get_cursor("imessage") == "250"

    async def test_skips_tapbacks_events_and_empty(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB(
            [
                _msg(1, assoc="guid-0"),
                _msg(2, itemType=2),
                _msg(3, text=""),
                _msg(4, text="￼", attachments=[{"guid": "a"}]),
                _msg(5, text="look ￼", attachments=[{"guid": "b"}]),
            ]
        )
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        tid = store.thread_id("imessage", DM)
        assert [m["text"] for m in store.thread_messages(tid)["items"]] == ["[attachment]", "look [attachment]"]

    async def test_group_sender_and_contact_names(self, bb_on):
        store.set_cursor("imessage", "0")
        contacts = [
            {"displayName": "Mom", "phoneNumbers": [{"address": "(555) 123-0000"}]},
            {"firstName": "Dana", "lastName": "R", "emails": [{"address": "Dana@Example.com"}]},
        ]
        fake = FakeBB(
            [_msg(1), _msg(2, chat=GROUP, style=43, display="Book club", address="dana@example.com")], contacts
        )
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        threads = {t["name"]: t for t in store.list_threads()["items"]}
        assert set(threads) == {"Mom", "Book club"} and threads["Book club"]["is_group"] is True
        group = store.thread_messages(threads["Book club"]["id"])["items"]
        assert group[0]["sender"] == "Dana R"
        assert store.thread_messages(threads["Mom"]["id"])["items"][0]["sender"] is None

    async def test_unknown_numbers_not_looked_up_every_poll(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1, address="+15550001111", chat="iMessage;-;+15550001111")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
            await _poll()
            await _poll()
        assert len(fake.contact_queries) == 1

    async def test_contact_added_later_renames_thread(self, bb_on, monkeypatch):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
            assert store.list_threads()["items"][0]["name"] == "+15551230000"
            fake.contacts = [{"displayName": "Mom", "phoneNumbers": ["+1 555 123 0000"]}]
            im._names.clear()  # the 24 h cache expired
            await _poll()
        assert store.list_threads()["items"][0]["name"] == "Mom"

    @pytest.mark.parametrize(
        ("response", "code"),
        [
            pytest.param(httpx.Response(401, json={"error": "x"}), "bad_password", id="401"),
            pytest.param(httpx.Response(429), "throttled", id="429"),
            pytest.param(httpx.Response(302, headers={"location": "http://evil.example/"}), "http_3xx", id="redirect"),
            pytest.param(httpx.Response(500), "http_5xx", id="500"),
            pytest.param(httpx.Response(200, text="not json"), "bad_response", id="not-json"),
            pytest.param(httpx.Response(200, json={"data": "nope"}), "bad_response", id="data-not-list"),
            pytest.param(httpx.ConnectError("down"), "unreachable", id="connect"),
            pytest.param(httpx.ReadTimeout("slow"), "timeout", id="timeout"),
        ],
    )
    async def test_error_codes(self, bb_on, response, code):
        store.set_cursor("imessage", "0")
        with respx.mock() as router:
            route = router.post(f"{BB}/api/v1/message/query")
            if isinstance(response, Exception):
                route.mock(side_effect=response)
            else:
                route.mock(return_value=response)
            with pytest.raises(im.BlueBubblesError) as err:
                await _poll()
        assert err.value.code == code
        assert store.get_cursor("imessage") == "0"  # nothing lost: retried next poll


class TestSend:
    async def test_send_uses_apple_script_and_returns_guid(self, bb_on):
        fake = FakeBB([])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            async with im.new_client() as client:
                guid = await im.send(client, DM, "on my way", "jess-temp-1")
        assert guid == "sent-guid-1"
        assert fake.sent == [
            {"chatGuid": DM, "message": "on my way", "tempGuid": "jess-temp-1", "method": "apple-script"}
        ]

    async def test_send_error_in_body(self, bb_on):
        with respx.mock() as router:
            router.post(f"{BB}/api/v1/message/text").mock(return_value=_ok({"guid": "g", "error": 22}))
            async with im.new_client() as client:
                with pytest.raises(im.BlueBubblesError) as err:
                    await im.send(client, DM, "x", "t")
        assert err.value.code == "send_failed"

    @pytest.mark.parametrize(
        ("raw", "clean"),
        [("  hi\x00 there\x07 ", "hi there"), ("line one\nline two\t!", "line one\nline two\t!")],
    )
    def test_clean_outgoing(self, raw, clean):
        assert im.clean_outgoing(raw) == clean


@pytest.fixture
def prod_log_levels():
    """The library log levels configure_logging sets in production (httpx and
    httpcore log every request URL, the BlueBubbles password included, at INFO)."""
    from orchestrator.log_config import quiet_url_logging_libs

    names = ("httpx", "httpcore")
    saved = {n: logging.getLogger(n).level for n in names}
    quiet_url_logging_libs()
    yield
    for n, level in saved.items():
        logging.getLogger(n).setLevel(level)


class TestHealth:
    async def test_down_logged_once_then_recovered(self, bb_on, caplog, prod_log_levels):
        store.set_cursor("imessage", "0")
        caplog.set_level(logging.DEBUG)
        with respx.mock() as router:
            router.post(f"{BB}/api/v1/message/query").mock(side_effect=httpx.ConnectError("down"))
            await jobs_messages.poll_messages()
            await jobs_messages.poll_messages()
        assert jobs_messages.sources_status()["imessage"]["up"] is False
        assert jobs_messages.sources_status()["imessage"]["error"] == "unreachable"
        assert metric_value(jobs_messages.MESSAGES_SOURCE_UP, source="imessage") == 0
        assert sum("not reachable (unreachable)" in r.getMessage() for r in caplog.records) == 1
        fake = FakeBB([_msg(1)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await jobs_messages.poll_messages()
        assert jobs_messages.sources_status()["imessage"]["up"] is True
        assert metric_value(jobs_messages.MESSAGES_SOURCE_UP, source="imessage") == 1
        assert any("reachable again" in r.getMessage() for r in caplog.records)
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert PASSWORD not in logged and "hello" not in logged and "+1555" not in logged

    async def test_poll_budget(self, bb_on, monkeypatch):
        import asyncio

        async def hang():
            await asyncio.sleep(5)

        monkeypatch.setattr(jobs_messages, "_poll_budget", lambda: 0.01)
        monkeypatch.setitem(jobs_messages._POLLERS, "imessage", hang)
        await jobs_messages.poll_messages()
        assert jobs_messages.sources_status()["imessage"]["error"] == "poll_timeout"

    def test_available_needs_store_and_source(self, bb_on, monkeypatch):
        assert jobs_messages.available() is True
        monkeypatch.setattr(settings, "imessage_enabled", False)
        assert jobs_messages.available() is False and jobs_messages.enabled_sources() == []

    async def test_prune_job_and_gauges(self, bb_on):
        store.ingest(
            "imessage",
            [
                {
                    "thread_ref": DM,
                    "thread_name": "x",
                    "is_group": False,
                    "msg_id": "m1",
                    "from_me": False,
                    "sender": None,
                    "text": "t",
                    "at": time.time(),
                }
            ],
        )
        assert await jobs_messages.prune_messages() == {"messages": 0, "threads": 0}
        assert metric_value(jobs_messages.MESSAGES_STORED, source="imessage", kind="messages") == 1
