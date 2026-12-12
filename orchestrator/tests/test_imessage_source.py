"""imessage_source against a fake BlueBubbles (respx) that behaves like the real
server where it matters: answers sorted by dateCreated (never by ROWID),
attachments only when ``with`` asks for them, U+FFFC stripped from the text.
Covers the ROWID windows (rows out of date order, gaps, a backlog cut by the
deadline), the first-run backfill, what is skipped, contact names, sending,
error codes, and that the password never reaches a log line. Also
jobs_messages' health tracking, metrics and prune."""

from __future__ import annotations

import asyncio
import json
import logging
import re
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
NOW = time.time()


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
        "dateCreated": int((NOW - 600 + rowid) * 1000) if "date" not in extra else extra.pop("date"),
        "handle": None if from_me else {"address": address},
        "chats": []
        if extra.pop("no_chat", False)
        else [{"guid": chat, "style": style, "displayName": extra.pop("display", "")}],
        "attachments": extra.pop("attachments", []),
        "itemType": extra.pop("itemType", 0),
        "associatedMessageGuid": extra.pop("assoc", None),
        **extra,
    }


def _ok(data, **extra):
    return httpx.Response(200, json={"status": 200, "message": "Success", "data": data, **extra})


_WINDOW = re.compile(r"^message\.ROWID > :startRowId( AND message\.ROWID <= :endRowId)?$")


class FakeBB:
    """BlueBubbles' message/query as its server source behaves."""

    def __init__(self, messages, contacts=None):
        self.messages = messages
        self.contacts = contacts or []
        self.queries = []
        self.contact_queries = []
        self.sent = []

    def _serialize(self, m, with_):
        out = {k: v for k, v in m.items() if k not in ("chats", "attachments")}
        out["text"] = (m["text"] or "").replace("￼", "")  # universalText(true) sanitizes
        out["attachments"] = list(m["attachments"]) if any(w.startswith("attachment") for w in with_) else []
        if "chat" in with_:
            out["chats"] = m["chats"]
        return out

    def query(self, request):
        assert request.url.params["guid"] == PASSWORD
        body = json.loads(request.content)
        self.queries.append(body)
        with_ = body.get("with", [])
        rows = sorted(self.messages, key=lambda m: m["dateCreated"], reverse=body.get("sort", "DESC") == "DESC")
        if "chat" in with_:
            rows = [m for m in rows if m["chats"]]  # inner join
        for w in body.get("where", []):
            assert _WINDOW.match(w["statement"]), w["statement"]
            lo, hi = w["args"]["startRowId"], w["args"].get("endRowId")
            rows = [m for m in rows if m["originalROWID"] > lo and (hi is None or m["originalROWID"] <= hi)]
        if "after" in body:
            rows = [m for m in rows if m["dateCreated"] > body["after"]]
        offset, limit = body.get("offset", 0), body.get("limit", 100)
        assert limit <= 1000  # BlueBubbles' validator
        return _ok([self._serialize(m, with_) for m in rows[offset : offset + limit]])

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


async def _poll(deadline=None):
    async with im.new_client() as client:
        return await im.poll(client, deadline)


def _texts(ref=DM):
    return [m["text"] for m in store.thread_messages(store.thread_id("imessage", ref), limit=50)["items"]]


class TestPoll:
    async def test_first_run_backfills_newest_read_then_windows(self, bb_on):
        fake = FakeBB([_msg(10), _msg(11, text="second")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            first = await _poll()
            assert first["backfill"] == 2 and first["incoming"] == 0  # history, not news
            assert fake.queries[0]["sort"] == "DESC" and "after" in fake.queries[0]
            assert store.get_cursor("imessage") == "11" and store.unread_total() == 0
            fake.messages.append(_msg(12, text="new one"))
            second = await _poll()
        assert second["new"] == 1 and second["incoming"] == 1
        assert store.get_cursor("imessage") == "12" and store.unread_total() == 1

    async def test_backfill_over_cap_keeps_the_newest(self, bb_on, monkeypatch):
        monkeypatch.setattr(im, "BACKFILL_CAP", 3)
        fake = FakeBB([_msg(n, text=f"m{n}") for n in range(1, 8)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
            assert _texts() == ["m5", "m6", "m7"] and store.get_cursor("imessage") == "7"
            await _poll()
        assert store.unread_total() == 0  # the older ones never come back as "new"

    async def test_first_run_empty_window_starts_at_newest(self, bb_on, monkeypatch):
        monkeypatch.setattr(settings, "imessage_backfill_hours", 0)
        fake = FakeBB([_msg(50, date=int((NOW - 3 * 86400) * 1000))])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            result = await _poll()
        assert result["backfill"] == 0 and store.get_cursor("imessage") == "50"

    async def test_rows_out_of_date_order_are_not_lost(self, bb_on):
        """A Mac waking with a backlog stores old send dates with new ROWIDs."""
        store.set_cursor("imessage", "0")
        rows = [_msg(n, text=f"m{n}", date=int((NOW - 10_000 + (250 - n)) * 1000)) for n in range(1, 251)]
        fake = FakeBB(rows)
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            result = await _poll()
        assert result["new"] == 250 and store.get_cursor("imessage") == "250"
        assert len(_texts()) == 50  # page size; the store has all 250
        assert store.counts()["imessage"]["messages"] == 250

    async def test_deadline_keeps_progress(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(n) for n in range(1, 251)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            first = await _poll(deadline=time.monotonic())  # one window, then stop
            assert first["new"] == 100 and store.get_cursor("imessage") == "100"
            await _poll()
        assert store.get_cursor("imessage") == "250" and store.counts()["imessage"]["messages"] == 250

    async def test_failure_mid_backlog_keeps_progress(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(n) for n in range(1, 251)])
        calls = {"n": 0}

        def flaky(request):
            calls["n"] += 1
            return httpx.Response(500) if calls["n"] == 2 else fake.query(request)

        with respx.mock(assert_all_called=False) as router:
            router.post(f"{BB}/api/v1/message/query").mock(side_effect=flaky)
            router.post(f"{BB}/api/v1/contact/query").mock(side_effect=fake.contact)
            with pytest.raises(im.BlueBubblesError):
                await _poll()
        assert store.get_cursor("imessage") == "100"

    async def test_gap_is_stepped_over(self, bb_on):
        """Deleted messages leave ROWID gaps wider than one window."""
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1, text="a"), _msg(5000, text="b")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        assert _texts() == ["a", "b"] and store.get_cursor("imessage") == "5000"

    async def test_caught_up_costs_two_queries_and_no_write(self, bb_on):
        store.set_cursor("imessage", "7")
        before = store.cursor_updated_at("imessage")
        im._last_cursor_check = time.monotonic()  # the 10-minute cursor check isn't due
        fake = FakeBB([_msg(7)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        assert len(fake.queries) == 2 and store.cursor_updated_at("imessage") == before

    @pytest.mark.parametrize("rowid", [5, 0, 500])
    async def test_rows_outside_the_window_are_refused(self, bb_on, rowid):
        """A BlueBubbles that ignored `where` must not pour old history in or move the cursor."""
        store.set_cursor("imessage", "100")
        with respx.mock() as router:
            router.post(f"{BB}/api/v1/message/query").mock(return_value=_ok([_msg(rowid)]))
            with pytest.raises(im.BlueBubblesError) as err:
                await _poll()
        assert err.value.code == "bad_response" and store.get_cursor("imessage") == "100"
        assert store.counts() == {}

    async def test_exists_after_not_past_is_refused(self, bb_on):
        store.set_cursor("imessage", "100")
        answers = iter([_ok([]), _ok([_msg(3)])])  # empty window, then an "after" row that isn't after
        with respx.mock() as router:
            router.post(f"{BB}/api/v1/message/query").mock(side_effect=lambda r: next(answers))
            with pytest.raises(im.BlueBubblesError):
                await _poll()
        assert store.get_cursor("imessage") == "100"

    async def test_rename_sweep_skipped_after_the_deadline(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()  # names the thread's address once (a miss)
            im._names.clear()
            im._last_rename_sweep = -1e9
            await _poll(deadline=time.monotonic() - 1)
        assert len(fake.contact_queries) == 1

    @pytest.mark.parametrize(
        ("a", "b", "same"),
        [
            ("+46 8 555 1234", "(468) 555-1234", False),
            ("+1 (555) 123-0000", "555-123-0000", True),
            ("15551230000", "+15551230000", True),
            ("+4915125550123", "+1 512 555 0123", False),
            ("Dana@Example.com", "dana@example.com", True),
        ],
    )
    def test_number_matching(self, a, b, same):
        assert (im._norm(a) == im._norm(b)) is same

    async def test_rowids_missing_is_loud(self, bb_on):
        store.set_cursor("imessage", "0")
        row = _msg(1)
        del row["originalROWID"]
        with respx.mock() as router:
            router.post(f"{BB}/api/v1/message/query").mock(return_value=_ok([row]))
            with pytest.raises(im.BlueBubblesError) as err:
                await _poll()
        assert err.value.code == "bad_response"

    async def test_attachments_and_skips(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB(
            [
                _msg(1, assoc="guid-0"),
                _msg(2, itemType=2),
                _msg(3, text=""),
                _msg(4, text="￼", attachments=[{"guid": "a"}]),
                _msg(5, text="look ￼", attachments=[{"guid": "b"}]),
                _msg(6, no_chat=True),
            ]
        )
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        assert _texts() == ["[attachment]", "look [attachment]"]
        assert metric_value(im.MESSAGES_SKIPPED_TOTAL, source="imessage", reason="tapback") >= 1
        assert all("attachment" in q.get("with", ["attachment"]) for q in fake.queries if "with" in q)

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
        assert store.thread_messages(threads["Book club"]["id"])["items"][0]["sender"] == "Dana R"
        assert store.thread_messages(threads["Mom"]["id"])["items"][0]["sender"] is None

    async def test_foreign_number_sharing_last_digits_gets_no_name(self, bb_on):
        """+49 1512 5550123 must not show as the US contact +1 512 555 0123."""
        store.set_cursor("imessage", "0")
        contacts = [{"displayName": "Mom", "phoneNumbers": ["+1 512 555 0123"]}]
        fake = FakeBB([_msg(1, chat="iMessage;-;+4915125550123", address="+4915125550123")], contacts)
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        assert store.list_threads()["items"][0]["name"] == "+4915125550123"

    async def test_unknown_numbers_not_looked_up_every_poll(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1, address="+15550001111", chat="iMessage;-;+15550001111")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            for _ in range(3):
                await _poll()
        assert len(fake.contact_queries) == 1

    async def test_contact_added_later_renames_thread(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
            assert store.list_threads()["items"][0]["name"] == "+15551230000"
            fake.contacts = [{"displayName": "Mom", "phoneNumbers": ["+1 555 123 0000"]}]
            im.reset_for_tests()  # the 24 h cache and the 10 min sweep timer expired
            await _poll()
        assert store.list_threads()["items"][0]["name"] == "Mom"

    async def test_failed_lookup_keeps_a_known_name(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1)], [{"displayName": "Mom", "phoneNumbers": ["+15551230000"]}])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        im.reset_for_tests()  # a restart: empty name cache
        fake.messages.append(_msg(2))
        with respx.mock(assert_all_called=False) as router:
            router.post(f"{BB}/api/v1/message/query").mock(side_effect=fake.query)
            router.post(f"{BB}/api/v1/contact/query").mock(return_value=httpx.Response(500))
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
            pytest.param(httpx.ReadError("reset"), "transport_error", id="read-error"),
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

    async def test_ignores_proxy_environment(self, bb_on):
        async with im.new_client() as client:
            assert client._trust_env is False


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
        assert err.value.code == "send_failed" and "send_failed" in im.DEFINITE_SEND_FAILURES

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
        status = jobs_messages.sources_status()["imessage"]
        assert status["up"] is False and status["error"] == "unreachable"
        assert metric_value(jobs_messages.MESSAGES_SOURCE_UP, source="imessage") == 0
        assert sum("not answering (unreachable)" in r.getMessage() for r in caplog.records) == 1
        fake = FakeBB([_msg(1)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await jobs_messages.poll_messages()
        assert jobs_messages.sources_status()["imessage"]["up"] is True
        assert metric_value(jobs_messages.MESSAGES_SOURCE_UP, source="imessage") == 1
        assert any("answering again" in r.getMessage() for r in caplog.records)
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert PASSWORD not in logged and "hello" not in logged and "+1555" not in logged

    async def test_jupiter_side_error_logged_once(self, bb_on, caplog, monkeypatch):
        async def boom(deadline):
            raise RuntimeError("bug")

        monkeypatch.setitem(jobs_messages._POLLERS, "imessage", boom)
        caplog.set_level(logging.DEBUG)
        for _ in range(3):
            await jobs_messages.poll_messages()
        assert sum("poll failed: RuntimeError" in r.getMessage() for r in caplog.records) == 1
        assert jobs_messages.sources_status()["imessage"]["error"] == "error"

    async def test_run_budget(self, bb_on, monkeypatch):
        async def hang(deadline):
            await asyncio.sleep(5)

        monkeypatch.setattr(jobs_messages, "_run_budget", lambda: 1.05)
        monkeypatch.setitem(jobs_messages._POLLERS, "imessage", hang)
        await jobs_messages.poll_messages()
        assert jobs_messages.sources_status()["imessage"]["error"] == "poll_timeout"

    def test_available_needs_store_and_source(self, bb_on, monkeypatch):
        assert jobs_messages.available() is True
        monkeypatch.setattr(settings, "imessage_enabled", False)
        assert jobs_messages.available() is False and jobs_messages.enabled_sources() == []

    def test_preseed_when_polling(self, bb_on, monkeypatch):
        store.set_cursor("imessage", "5")
        monkeypatch.setattr(settings, "messages_config_problems", 2)
        jobs_messages.preseed_metrics(polling=True)
        assert metric_value(jobs_messages.MESSAGES_SOURCE_UP, source="imessage") == 0
        assert metric_value(jobs_messages.MESSAGES_LAST_OK, source="imessage") == pytest.approx(time.time(), abs=60)
        assert metric_value(jobs_messages.MESSAGES_CONFIG_PROBLEMS) == 2
        assert metric_value(jobs_messages.MESSAGES_LAST_PRUNE) == pytest.approx(time.time(), abs=60)
        sample = [s for m in jobs_messages.MESSAGES_SENT_TOTAL.collect() for s in m.samples]
        assert any(s.labels == {"source": "imessage", "result": "send_failed"} for s in sample)
        skipped = {
            s.labels["reason"]
            for m in jobs_messages.MESSAGES_SKIPPED_TOTAL.collect()
            for s in m.samples
            if s.name.endswith("_total") and s.labels["source"] == "imessage"
        }
        assert skipped >= set(jobs_messages.SKIP_REASONS) and "removed" in jobs_messages.SKIP_REASONS

    def test_no_source_series_unless_polling(self, bb_on):
        """Store failed / Light off: MessagesConfigInvalid names it, not a
        MessagesSourceDown that would blame the Mac."""
        jobs_messages.MESSAGES_SOURCE_UP.labels(source="imessage").set(1)
        jobs_messages.preseed_metrics(polling=False)
        assert metric_value(jobs_messages.MESSAGES_SOURCE_UP, source="imessage") == 1

    def test_prune_gauge_stamped_for_a_store_that_wont_open(self, tmp_path, monkeypatch):
        db = tmp_path / "messages" / "messages.db"
        db.parent.mkdir()
        db.write_bytes(b"")
        monkeypatch.setattr(settings, "messages_db_path", str(db))
        store.reset_for_tests()
        jobs_messages.MESSAGES_LAST_PRUNE.set(0)
        jobs_messages.preseed_metrics(polling=False)
        assert metric_value(jobs_messages.MESSAGES_LAST_PRUNE) == pytest.approx(time.time(), abs=60)

    def test_prune_gauge_zero_without_a_store(self, tmp_path, monkeypatch):
        """MessagesPruneStale ignores 0; a fresh process with no store must read 0."""
        monkeypatch.setattr(settings, "messages_db_path", str(tmp_path / "messages" / "messages.db"))
        store.reset_for_tests()
        jobs_messages.MESSAGES_LAST_PRUNE.set(0)
        jobs_messages.preseed_metrics(polling=False)
        assert metric_value(jobs_messages.MESSAGES_LAST_PRUNE) == 0

    async def test_confirmed_replies_counted(self, bb_on):
        before = metric_value(jobs_messages.MESSAGES_SENT_TOTAL, source="imessage", result="confirmed")
        jobs_messages._count("imessage", {"matched": 3, "confirmed": 2})
        after = metric_value(jobs_messages.MESSAGES_SENT_TOTAL, source="imessage", result="confirmed")
        assert after - before == 2

    async def test_prune_job_and_gauges(self, bb_on):
        item = {"thread_ref": DM, "thread_name": "x", "is_group": False, "msg_id": "m1"}
        store.ingest("imessage", [{**item, "from_me": False, "sender": None, "text": "t", "at": time.time()}])
        assert await jobs_messages.prune_messages() == {"messages": 0, "threads": 0}
        assert metric_value(jobs_messages.MESSAGES_STORED, source="imessage", kind="messages") == 1
        assert metric_value(jobs_messages.MESSAGES_LAST_PRUNE) == pytest.approx(time.time(), abs=60)

    def test_scheduler_run_lines_quiet_for_the_poll_only(self, caplog):
        jobs_messages.quiet_scheduler_lines()
        jobs_messages.quiet_scheduler_lines()  # idempotent
        lib = logging.getLogger("apscheduler.executors.default")
        assert lib.filters.count(jobs_messages._quiet_filter) == 1
        caplog.set_level(logging.INFO, logger="apscheduler.executors.default")
        lib.info('Running job "%s (trigger: interval)"', jobs_messages.POLL_JOB_NAME)
        lib.info('Running job "%s (trigger: cron)"', "Weekly backlog review")
        lib.warning('Run time of job "%s" was missed', jobs_messages.POLL_JOB_NAME)
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 2 and "Weekly backlog review" in lines[0] and "missed" in lines[1]


class RacyBB(FakeBB):
    """A burst lands between an empty window read and the exists-after check."""

    def __init__(self, *a, late=None, **k):
        super().__init__(*a, **k)
        self.late = late or []

    def query(self, request):
        body = json.loads(request.content)
        resp = super().query(request)
        window = body.get("where") and "endRowId" in body["where"][0]["args"]
        if window and self.late and not json.loads(resp.content)["data"]:
            self.messages.extend(self.late)
            self.late = []
        return resp


class TestBacklogEdges:
    async def test_burst_between_two_reads_is_not_stepped_over(self, bb_on):
        store.set_cursor("imessage", "10")
        fake = RacyBB([_msg(i) for i in range(1, 11)], late=[_msg(i, text=f"m{i}") for i in range(11, 161)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
            await _poll()
        assert store.counts()["imessage"]["messages"] == 150
        assert store.get_cursor("imessage") == "160"

    async def test_history_older_than_retention_not_stored_newer_stored_read(self, bb_on, monkeypatch):
        monkeypatch.setattr(settings, "messages_keep_days", 14)
        store.set_cursor("imessage", "0")
        fake = FakeBB(
            [
                _msg(1, text="ancient", date=int((NOW - 40 * 86400) * 1000)),
                _msg(2, text="last week", date=int((NOW - 7 * 86400) * 1000), chat="iMessage;-;+15550000002"),
                _msg(3, text="just now", date=int((NOW - 30) * 1000)),
            ]
        )
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            result = await _poll()
        assert result["old"] == 1 and "ancient" not in _texts()
        assert store.unread_total() == 1  # "last week" arrived late: stored as read; "just now" is news

    async def test_copies_of_a_removed_conversation_are_counted_and_kept_out(self, bb_on, caplog):
        caplog.set_level(logging.INFO)
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1, text="first"), _msg(2, text="second")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await jobs_messages.poll_messages()
        tid = store.thread_id("imessage", DM)
        assert store.remove_thread(tid) == ("removed", 2)
        before = metric_value(jobs_messages.MESSAGES_SKIPPED_TOTAL, source="imessage", reason="removed")
        # The Mac hands the same two back under new row ids (a rebuilt database), then a new one.
        store.set_cursor("imessage", "2")
        fake = FakeBB(
            [
                _msg(1, text="first") | {"originalROWID": 3, "guid": "again-1"},
                _msg(2, text="second") | {"originalROWID": 4, "guid": "again-2"},
            ]
        )
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            result = await _poll()
        assert result["removed"] == 2 and result["new"] == 0 and store.get_thread(tid) is None
        jobs_messages._count("imessage", result)
        after = metric_value(jobs_messages.MESSAGES_SKIPPED_TOTAL, source="imessage", reason="removed")
        assert after == before + 2
        fake = FakeBB([_msg(5, text="new", date=int((time.time() - 5) * 1000))])
        store.set_cursor("imessage", "4")
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await jobs_messages.poll_messages()
        assert _texts() == ["new"]
        assert any("1 removed conversations came back" in r.getMessage() for r in caplog.records)
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert tid[:8] not in logged and "first" not in logged

    def _age_cursor(self, cursor: str, seconds: float) -> None:
        store.set_cursor("imessage", cursor)
        with store._db() as conn:
            conn.execute("UPDATE msg_cursors SET updated_at = ?", (time.time() - seconds,))

    async def test_replaced_database_restarts_with_a_backfill(self, bb_on, caplog):
        self._age_cursor("5000", 3 * 3600)  # the old Mac's ROWIDs, moved 3 h ago
        fake = FakeBB(
            [
                _msg(1, text="before the swap", date=int((time.time() - 4 * 3600) * 1000)),
                _msg(2, text="on the new Mac", date=int((time.time() - 60) * 1000)),
            ]
        )
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            result = await _poll()
        assert store.get_cursor("imessage") == "2" and result["backfill"] == 2
        assert any("Messages database was replaced" in r.getMessage() for r in caplog.records)
        assert store.unread_total() == 1  # what arrived since the swap stays unread

    async def test_send_later_row_never_resets(self, bb_on):
        """A scheduled message is dated in the future: it proves nothing."""
        self._age_cursor("7", 3 * 3600)
        fake = FakeBB([_msg(5, date=int((time.time() + 12 * 3600) * 1000)), _msg(7)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        assert store.get_cursor("imessage") == "7"

    async def test_known_row_never_resets(self, bb_on):
        """The newest row is one already stored: same database (a skewed clock)."""
        store.set_cursor("imessage", "0")
        skewed = _msg(5, date=int((time.time() - 60) * 1000))
        fake = FakeBB([skewed, _msg(7, date=int((time.time() - 7200) * 1000))])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
            self._age_cursor("7", 3 * 3600)
            im._last_cursor_check = -1e9
            await _poll()
        assert store.get_cursor("imessage") == "7"

    async def test_same_database_never_reset(self, bb_on):
        store.set_cursor("imessage", "7")
        fake = FakeBB([_msg(5, date=int((NOW - 3600) * 1000)), _msg(7)])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        assert store.get_cursor("imessage") == "7"

    async def test_imessage_and_sms_threads_of_one_number_both_named(self, bb_on):
        store.set_cursor("imessage", "0")
        fake = FakeBB([_msg(1), _msg(2, chat="SMS;-;+15551230000")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
            fake.contacts = [{"displayName": "Mom", "phoneNumbers": ["+15551230000"]}]
            im.reset_for_tests()
            await _poll()
        assert [t["name"] for t in store.list_threads()["items"]] == ["Mom", "Mom"]

    def test_reply_and_echo_clean_alike(self):
        raw = "cafe\u0301 \u202eok\u200b"
        assert im.clean_outgoing(raw) == store.clean_text("café ok")


class TestLateHistoryAndDeadlines:
    async def test_backlog_after_an_outage_stays_unread(self, bb_on, monkeypatch):
        """Mac down 22:00-07:00: the night's messages are news, not history."""
        monkeypatch.setattr(settings, "imessage_backfill_hours", 0)
        store.set_cursor("imessage", "0")
        with store._db() as conn:
            conn.execute("UPDATE msg_cursors SET updated_at = ?", (time.time() - 9 * 3600,))
        night = [_msg(n, date=int((time.time() - h * 3600) * 1000)) for n, h in ((1, 8.5), (2, 4), (3, 0.5))]
        fake = FakeBB(night)
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await _poll()
        assert store.unread_total() == 3

    def test_late_history_never_reads_an_older_unread_message(self, bb_on):
        item = {"thread_ref": DM, "thread_name": "x", "is_group": False, "from_me": False, "sender": None}
        now = time.time()
        store.ingest("imessage", [{**item, "msg_id": "a", "text": "older, unread", "at": now - 60 * 3600}])
        store.ingest("imessage", [{**item, "msg_id": "b", "text": "late", "at": now - 50 * 3600}], now - 48 * 3600)
        assert store.unread_total() == 2

    async def test_gap_recheck_survives_a_slow_mac(self, bb_on):
        """Two slow calls use the soft deadline: the pending re-read still happens."""
        store.set_cursor("imessage", "10")
        fake = FakeBB([_msg(10), _msg(5000, text="past the gap")])
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            for _ in range(6):
                await _poll(deadline=time.monotonic())
        assert "past the gap" in _texts()


class TestPhoneWake:
    """poll_messages wakes the paired Jess apps once per run that stored a message raising
    the phone's unread count, and never for a backfill, a muted thread or the owner's own."""

    @pytest.fixture
    def wakes(self, bb_on, monkeypatch):
        calls = []
        monkeypatch.setattr(
            jobs_messages.light_push,
            "fire_wake",
            lambda reason, device_id=None, jess_only=False: calls.append((reason, device_id, jess_only)),
        )
        return calls

    async def _run(self, fake):
        with respx.mock(assert_all_called=False) as router:
            fake.mount(router)
            await jobs_messages.poll_messages()

    async def test_new_messages_wake_jess_once_backfill_never(self, wakes, caplog):
        fake = FakeBB([_msg(10), _msg(11)])
        await self._run(fake)  # first run: history, not news
        assert wakes == []
        fake.messages += [_msg(12, text="one"), _msg(13, text="two")]
        caplog.set_level(logging.INFO)
        await self._run(fake)
        assert wakes == [("messages", None, True)]  # one wake for the run, Jess apps only
        assert any("2 new (2 incoming, 2 unread)" in r.getMessage() for r in caplog.records)
        await self._run(fake)  # caught up: nothing new
        assert len(wakes) == 1

    async def test_no_wake_under_do_not_disturb(self, wakes, monkeypatch):
        """The app doesn't buzz then anyway, and Light's push gateway sees no night-time wakes."""
        from orchestrator import shared

        fake = FakeBB([_msg(10)])
        await self._run(fake)
        monkeypatch.setattr(shared, "DND_ACTIVE", True)
        fake.messages.append(_msg(11, text="late"))
        await self._run(fake)
        assert wakes == [] and store.unread_total() == 1  # stored; the 15-minute check-in brings it
        monkeypatch.setattr(shared, "DND_ACTIVE", False)
        fake.messages.append(_msg(12, text="morning"))
        await self._run(fake)
        assert wakes == [("messages", None, True)]

    async def test_busy_chat_wakes_at_most_every_two_minutes_then_once_more(self, wakes):
        fake = FakeBB([_msg(10)])
        await self._run(fake)
        fake.messages.append(_msg(11, text="one"))
        await self._run(fake)
        fake.messages.append(_msg(12, text="two"))
        await self._run(fake)  # inside the floor: not now
        await self._run(fake)  # nothing new
        assert len(wakes) == 1
        jobs_messages._last_message_wake -= jobs_messages.MESSAGE_WAKE_MIN_SECONDS
        await self._run(fake)  # past it: one trailing wake for "two", nothing new needed
        await self._run(fake)
        assert len(wakes) == 2

    async def test_pending_wake_still_goes_while_the_mac_is_down(self, wakes):
        """What's stored is in the store: /sync reads it there, not from BlueBubbles."""
        fake = FakeBB([_msg(10)])
        await self._run(fake)
        fake.messages.append(_msg(11, text="one"))
        await self._run(fake)
        fake.messages.append(_msg(12, text="two"))
        await self._run(fake)  # inside the floor: due
        jobs_messages._last_message_wake -= jobs_messages.MESSAGE_WAKE_MIN_SECONDS
        with respx.mock() as router:
            router.post(f"{BB}/api/v1/message/query").mock(side_effect=httpx.ConnectError("down"))
            await jobs_messages.poll_messages()
        assert jobs_messages.sources_status()["imessage"]["up"] is False
        assert len(wakes) == 2 and jobs_messages._message_wake_due is False

    async def test_muting_drops_a_pending_trailing_wake(self, wakes, monkeypatch):
        from orchestrator import shared

        fake = FakeBB([_msg(10)])
        await self._run(fake)
        fake.messages += [_msg(11, text="one"), _msg(12, text="two")]
        await self._run(fake)
        fake.messages.append(_msg(13, text="three"))
        await self._run(fake)  # pending
        monkeypatch.setattr(shared, "DND_ACTIVE", True)
        await self._run(fake)
        monkeypatch.setattr(shared, "DND_ACTIVE", False)
        jobs_messages._last_message_wake -= jobs_messages.MESSAGE_WAKE_MIN_SECONDS
        await self._run(fake)
        assert len(wakes) == 1  # the check-in brings "three"; no buzz for it after the mute

    async def test_a_failing_wake_never_breaks_the_poll(self, bb_on, monkeypatch, caplog):
        def boom(*a, **kw):
            raise RuntimeError("bug")

        monkeypatch.setattr(jobs_messages.light_push, "fire_wake", boom)
        fake = FakeBB([_msg(10)])
        await self._run(fake)
        fake.messages.append(_msg(11))
        await self._run(fake)
        assert any("Light wake failed: RuntimeError" in r.getMessage() for r in caplog.records)
        assert jobs_messages.sources_status()["imessage"]["up"] is True

    async def test_muted_thread_and_own_messages_never_wake(self, wakes):
        fake = FakeBB([_msg(10)])
        await self._run(fake)
        store.set_muted(store.thread_id("imessage", DM), True)
        fake.messages += [_msg(11, text="muted chatter"), _msg(12, chat=GROUP, style=43, from_me=True)]
        await self._run(fake)
        assert store.unread_total() == 0
        assert wakes == []
