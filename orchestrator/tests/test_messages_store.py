"""messages_store: encryption at rest, dedupe, reply idempotency + echo
matching, unread / mute, paging, retention, and the config gate."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from unittest.mock import patch

import pytest

from orchestrator import messages_store as store
from orchestrator.config import Settings, settings

SECRET_WORDS = "meet me at the blue door at nine"


@pytest.fixture
def msg_store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "messages_db_path", str(tmp_path / "messages" / "messages.db"))
    monkeypatch.setattr(settings, "messages_keep_days", 14)
    store.reset_for_tests()
    store.init()
    yield store
    store.reset_for_tests()


def _item(n: int, *, ref="iMessage;-;+15551230000", name="+15551230000", from_me=False, text=None, at=None, **kw):
    return {
        "thread_ref": ref,
        "thread_name": name,
        "is_group": kw.get("is_group", False),
        "msg_id": f"guid-{n}",
        "from_me": from_me,
        "sender": kw.get("sender"),
        "text": text if text is not None else f"message {n}",
        "at": at if at is not None else time.time() - 1000 + n,
    }


class TestAtRest:
    def test_files_private_and_no_plaintext(self, msg_store):
        msg_store.ingest("imessage", [_item(1, name="Mom", text=SECRET_WORDS, sender="+15559998888")])
        path = settings.messages_db_path
        assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        key = os.path.join(os.path.dirname(path), "messages.key")
        assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
        conn = sqlite3.connect(path)
        dump = "\n".join(conn.iterdump())
        conn.close()
        for needle in (SECRET_WORDS, "Mom", "+15551230000", "guid-1", "+15559998888"):
            assert needle not in dump

    def test_key_reused_across_restarts(self, msg_store):
        msg_store.ingest("imessage", [_item(1, text=SECRET_WORDS)])
        store.reset_for_tests()
        store.init()
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        assert store.thread_messages(tid)["items"][0]["text"] == SECRET_WORDS

    def test_wrong_key_reads_as_unreadable(self, msg_store):
        msg_store.ingest("imessage", [_item(1)])
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        key = os.path.join(os.path.dirname(settings.messages_db_path), "messages.key")
        from cryptography.fernet import Fernet

        with open(key, "wb") as f:
            f.write(Fernet.generate_key())
        store.reset_for_tests()
        store.init()
        assert store.thread_messages(tid)["items"][0]["text"] == store.UNREADABLE

    def test_ids_are_keyed_not_plain_hashes(self, msg_store):
        """A plain sha256 of 'iMessage;-;+1…' could be reversed by trying every number."""
        import hashlib

        ref = "iMessage;-;+15551230000"
        tid = store.thread_id("imessage", ref)
        assert len(tid) == 20 and "555" not in tid
        for plain in ("imessage\x00" + ref, "thread\x00imessage\x00" + ref, ref):
            assert hashlib.sha256(plain.encode()).hexdigest()[:20] != tid
        assert store.thread_id("imessage", "x") != store.thread_id("signal", "x")
        assert store.thread_id("imessage", "x") != store.msg_key("imessage", "x")[:20]

    def test_new_key_wipes_old_rows(self, msg_store, caplog):
        msg_store.ingest("imessage", [_item(1)])
        store.set_cursor("imessage", "9")
        old_tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        os.remove(os.path.join(os.path.dirname(settings.messages_db_path), "messages.key"))
        store.reset_for_tests()
        store.init()
        assert store.list_threads()["items"] == [] and store.get_cursor("imessage") is None
        assert store.thread_id("imessage", "iMessage;-;+15551230000") != old_tid
        assert any("wiped 1 threads" in r.getMessage() for r in caplog.records)

    def test_damaged_key_is_replaced(self, msg_store):
        msg_store.ingest("imessage", [_item(1)])
        key = os.path.join(os.path.dirname(settings.messages_db_path), "messages.key")
        with open(key, "wb") as f:
            f.write(b"")  # a crash mid-write (before the atomic rename existed)
        store.reset_for_tests()
        store.init()
        assert store.is_ready() and store.list_threads()["items"] == []
        assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
        assert not [n for n in os.listdir(os.path.dirname(key)) if ".tmp-" in n]


class TestIngest:
    def test_dedupe_and_counts(self, msg_store):
        first = msg_store.ingest("imessage", [_item(1), _item(2), _item(3, from_me=True)])
        assert first == {"new": 3, "incoming": 2, "matched": 0, "confirmed": 0, "old": 0}
        again = msg_store.ingest("imessage", [_item(1), _item(2), _item(3, from_me=True)])
        assert again == {"new": 0, "incoming": 0, "matched": 0, "confirmed": 0, "old": 0}

    def test_body_capped_and_names_updated(self, msg_store):
        msg_store.ingest("imessage", [_item(1, text="x" * 9000)])
        msg_store.ingest("imessage", [_item(2, name="Mom")])
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        thread = store.get_thread(tid)
        assert thread["name"] == "Mom" and thread["ref"] == "iMessage;-;+15551230000"
        assert len(store.thread_messages(tid)["items"][0]["text"]) == store.MAX_BODY_CHARS

    def test_unread_and_from_me_reads_thread(self, msg_store):
        now = time.time()
        msg_store.ingest("imessage", [_item(1, at=now - 30), _item(2, at=now - 20)])
        assert store.unread_total() == 2
        msg_store.ingest("imessage", [_item(3, from_me=True, at=now - 10)])
        assert store.unread_total() == 0  # answering from the Mac / iPhone counts as read
        msg_store.ingest("imessage", [_item(4, at=now - 5)])
        assert store.unread_total() == 1
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        assert store.mark_read(tid) is True
        assert store.unread_total() == 0

    def test_muted_not_counted_but_never_hidden(self, msg_store):
        msg_store.ingest("imessage", [_item(1), _item(2, ref="iMessage;+;chat99", name="Book club", is_group=True)])
        group = store.thread_id("imessage", "iMessage;+;chat99")
        assert store.set_muted(group, True)
        assert store.unread_total() == 1
        items = store.list_threads()["items"]
        assert [(t["id"], t["muted"]) for t in items] == [
            (group, True),
            (store.thread_id("imessage", _item(1)["thread_ref"]), False),
        ]
        assert items[0]["unread"] == 1  # its own count still shows, it just isn't in the total

    def test_mark_all_read(self, msg_store):
        msg_store.ingest("imessage", [_item(1), _item(2)])
        assert store.mark_all_read("imessage") == 1
        assert store.unread_total() == 0

    def test_cursor_roundtrip(self, msg_store):
        assert store.get_cursor("imessage") is None
        store.set_cursor("imessage", "42")
        store.set_cursor("imessage", "43")
        assert store.get_cursor("imessage") == "43"


class TestPaging:
    def test_threads_newest_first_with_cursor(self, msg_store):
        now = time.time()
        items = [_item(n, ref=f"iMessage;-;+1555000{n:04d}", name=f"P{n}", at=now - 100 + n) for n in range(5)]
        msg_store.ingest("imessage", items)
        first = store.list_threads(limit=2)
        assert [t["name"] for t in first["items"]] == ["P4", "P3"]
        second = store.list_threads(limit=2, before=first["next_before"])
        assert [t["name"] for t in second["items"]] == ["P2", "P1"]
        last = store.list_threads(limit=2, before=second["next_before"])
        assert [t["name"] for t in last["items"]] == ["P0"] and last["next_before"] is None

    def test_messages_oldest_first_with_cursor(self, msg_store):
        now = time.time()
        msg_store.ingest("imessage", [_item(n, at=now - 100 + n) for n in range(5)])
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        page = store.thread_messages(tid, limit=3)
        assert [m["text"] for m in page["items"]] == ["message 2", "message 3", "message 4"]
        older = store.thread_messages(tid, limit=3, before=page["next_before"])
        assert [m["text"] for m in older["items"]] == ["message 0", "message 1"]
        assert older["next_before"] is None

    def test_ties_at_a_page_edge_are_not_skipped(self, msg_store):
        """Threads (and messages) with the same time across a page boundary."""
        same = time.time() - 50
        refs = [f"iMessage;-;+1555000{n:04d}" for n in range(5)]
        msg_store.ingest("imessage", [_item(n, ref=ref, at=same) for n, ref in enumerate(refs)])
        seen, before = [], None
        while True:
            page = store.list_threads(limit=2, before=before)
            seen += [t["id"] for t in page["items"]]
            if not (before := page["next_before"]):
                break
        assert sorted(seen) == sorted(store.thread_id("imessage", r) for r in refs) and len(seen) == 5
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        msg_store.ingest("imessage", [_item(10 + n, at=same) for n in range(5)])
        texts, before = [], None
        while True:
            page = store.thread_messages(tid, limit=2, before=before)
            texts += [m["text"] for m in page["items"]]
            if not (before := page["next_before"]):
                break
        assert sorted(texts) == sorted(f"message {10 + n}" for n in range(5))

    @pytest.mark.parametrize(
        "cursor", ["", "abc", "1.5", "1.5:xyz", "-1:" + "a" * 20, "1e9:" + "a" * 20, "1:" + "A" * 20]
    )
    def test_bad_cursor(self, cursor):
        assert store.parse_cursor(cursor) is None

    def test_cursor_round_trips(self):
        at = time.time()
        assert store.parse_cursor(store.make_cursor(at, "a" * 20)) == (at, "a" * 20)

    def test_preview_capped(self, msg_store):
        msg_store.ingest("imessage", [_item(1, text="y" * 500)])
        assert len(store.list_threads()["items"][0]["last_preview"]) == store.PREVIEW_CHARS


class TestReplies:
    def _thread(self, msg_store):
        msg_store.ingest("imessage", [_item(1)])
        return store.thread_id("imessage", "iMessage;-;+15551230000")

    def test_idempotent_on_client_msg_id(self, msg_store):
        tid = self._thread(msg_store)
        row, created = store.add_outgoing(tid, "client-0001", "on my way")
        again, created_again = store.add_outgoing(tid, "client-0001", "on my way")
        assert created and not created_again and row["id"] == again["id"]
        assert store.get_outgoing(tid, "client-0001")["status"] == "sending"

    def test_missing_thread(self, msg_store):
        assert store.add_outgoing("0" * 20, "client-0001", "hi") == (None, False)

    def test_set_sent_then_echo_is_not_a_second_copy(self, msg_store):
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        store.set_sent(row["id"], "imessage", "guid-sent")
        out = msg_store.ingest("imessage", [_item(0, from_me=True, text="on my way") | {"msg_id": "guid-sent"}])
        assert out["new"] == 0
        texts = [m["text"] for m in store.thread_messages(tid)["items"]]
        assert texts.count("on my way") == 1

    def test_echo_before_send_returns(self, msg_store):
        """The poll sees the reply before BlueBubbles answered (timeout)."""
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        out = msg_store.ingest("imessage", [_item(9, from_me=True, text="on my way", at=time.time())])
        assert out == {"new": 0, "incoming": 0, "matched": 1, "confirmed": 0, "old": 0}  # still in flight
        assert store.get_outgoing(tid, "client-0001")["status"] == "sent"
        store.set_sent(row["id"], "imessage", "guid-9")  # same key: nothing changes
        assert [m["status"] for m in store.thread_messages(tid)["items"] if m["from_me"]] == ["sent"]

    def test_poll_copy_folded_when_send_answers_late(self, msg_store):
        """The echo was stored as its own row (Messages changed the text, e.g.
        a capital): the send's guid folds it into the reply row."""
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        msg_store.ingest("imessage", [_item(9, from_me=True, text="On my way", at=time.time() + 1)])
        store.set_sent(row["id"], "imessage", "guid-9")
        mine = [m for m in store.thread_messages(tid)["items"] if m["from_me"]]
        assert len(mine) == 1 and mine[0]["id"] == row["id"] and mine[0]["status"] == "sent"

    def test_failed_then_retry(self, msg_store):
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        store.set_failed(row["id"])
        assert store.get_outgoing(tid, "client-0001")["status"] == "failed"
        assert store.retry_outgoing(tid, "client-0001") == "on my way"  # the stored text is what's resent
        assert store.get_outgoing(tid, "client-0001")["status"] == "sending"
        assert store.retry_outgoing(tid, "client-0001") is None  # in flight: not twice

    def test_stuck_sending_reads_as_failed(self, msg_store, monkeypatch):
        tid = self._thread(msg_store)
        store.add_outgoing(tid, "client-0001", "on my way")
        later = time.time() + store.SENDING_EXPIRES_SECONDS + 5
        monkeypatch.setattr(store.time, "time", lambda: later)
        assert store.get_outgoing(tid, "client-0001")["status"] == "failed"
        assert store.retry_outgoing(tid, "client-0001") == "on my way"

    def test_reply_does_not_read_a_message_still_in_flight(self, msg_store):
        """Read the thread, they write X, you reply from the Light before the
        poll stored X: X must still count as unread when it arrives."""
        tid = self._thread(msg_store)
        store.mark_read(tid)
        their_time = time.time() - 5
        store.add_outgoing(tid, "client-0001", "sure")
        msg_store.ingest(
            "imessage",
            [_item(2, text="one more thing", at=their_time), _item(3, from_me=True, text="sure", at=time.time())],
        )
        assert store.unread_total() == 1

    def test_open_after_reply_does_not_read_a_message_in_flight(self, msg_store):
        """Reply, the phone re-opens the thread (POST /read), then the poll brings
        the other side's message that was already on its way."""
        tid = self._thread(msg_store)
        their_time = time.time() - 5
        store.add_outgoing(tid, "client-0001", "sure")
        store.mark_read(tid)
        msg_store.ingest("imessage", [_item(2, text="one more thing", at=their_time)])
        assert store.unread_total() == 1

    def test_same_words_sent_earlier_from_the_iphone_stay_their_own_row(self, msg_store):
        tid = self._thread(msg_store)
        light_time = time.time()
        store.add_outgoing(tid, "client-0001", "ok")
        out = msg_store.ingest("imessage", [_item(5, from_me=True, text="ok", at=light_time - 600 + 1)])
        assert out["matched"] == 0 and out["new"] == 1

    def test_echo_counts_as_confirmed_only_for_a_send_that_gave_up(self, msg_store):
        tid = self._thread(msg_store)
        row1, _ = store.add_outgoing(tid, "client-0001", "failed one")
        store.set_failed(row1["id"])
        store.add_outgoing(tid, "client-0002", "in flight")
        row3, _ = store.add_outgoing(tid, "client-0003", "known sent")
        store.set_sent(row3["id"], "imessage", None)
        now = time.time()
        out = msg_store.ingest(
            "imessage",
            [
                _item(n, from_me=True, text=t, at=now)
                for n, t in ((6, "failed one"), (7, "in flight"), (8, "known sent"))
            ],
        )
        assert out["matched"] == 3 and out["confirmed"] == 1

    def test_unreadable_reply_is_not_retried_or_stuck(self, msg_store):
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "x")
        store.set_failed(row["id"])
        with store._db() as conn:
            conn.execute("UPDATE msg_messages SET body_enc = 'garbage' WHERE id = ?", (row["id"],))
        assert store.retry_outgoing(tid, "client-0001") is None
        assert store.get_outgoing(tid, "client-0001")["status"] == "failed"

    @pytest.mark.parametrize("path", ["/app/data/brain_state.db", "relative/messages/m.db"])
    def test_init_refuses_any_other_layout(self, monkeypatch, path):
        monkeypatch.setattr(settings, "messages_db_path", path)
        store.reset_for_tests()
        with pytest.raises(ValueError):
            store.init()
        assert not store.is_ready()

    def test_echo_of_a_reply_sent_without_guid(self, msg_store):
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        store.set_sent(row["id"], "imessage", None)
        out = msg_store.ingest("imessage", [_item(9, from_me=True, text="on my way", at=time.time())])
        assert out["matched"] == 1 and [m["text"] for m in store.thread_messages(tid)["items"]].count("on my way") == 1

    def test_key_taken_meanwhile_is_not_an_error(self, msg_store, monkeypatch):
        """The send's set_sent commits (another thread) between ingest's dedupe
        SELECT and its INSERT: the echo is dropped, not a UNIQUE error."""
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "a different text")

        def set_sent_meanwhile(*args):
            store.set_sent(row["id"], "imessage", "guid-77")
            return False

        monkeypatch.setattr(store, "_match_reply", set_sent_meanwhile)
        echo = _item(77, from_me=True, text="x", at=time.time()) | {"msg_id": "guid-77"}
        assert msg_store.ingest("imessage", [echo])["new"] == 0
        assert [m["status"] for m in store.thread_messages(tid)["items"] if m["from_me"]] == ["sent"]


class TestOutsideText:
    def test_invisible_characters_stripped_but_joiners_kept(self, msg_store):
        msg_store.ingest("imessage", [_item(1, name="M\u200bom\ufeff", text="a\u2028b \U0001f468\u200d\U0001f469")])
        thread = store.list_threads()["items"][0]
        assert thread["name"] == "Mom"
        assert store.thread_messages(thread["id"])["items"][0]["text"] == "a\nb \U0001f468\u200d\U0001f469"

    def test_unsafe_characters_stripped(self, msg_store):
        msg_store.ingest(
            "imessage",
            [_item(1, name="Mo\u202em\x00", text="hi\u2066 there\x07\nline two", sender="x")],
        )
        thread = store.list_threads()["items"][0]
        assert thread["name"] == "Mom"
        assert store.thread_messages(thread["id"])["items"][0]["text"] == "hi there\nline two"

    @pytest.mark.parametrize("at", [float("inf"), float("nan"), -5, 0, 1e15, "soon", None])
    def test_absurd_times_become_now(self, msg_store, at):
        msg_store.ingest("imessage", [_item(1, at=at) | {"at": at}])
        page = store.list_threads()
        assert abs(page["items"][0]["last_at"] - time.time()) < 60

    def test_known_name_not_replaced_by_a_number(self, msg_store):
        msg_store.ingest("imessage", [_item(1, name="Mom")])
        msg_store.ingest("imessage", [_item(2, name="+15551230000")])
        assert store.list_threads()["items"][0]["name"] == "Mom"
        msg_store.ingest("imessage", [_item(3, name="Mother")])
        assert store.list_threads()["items"][0]["name"] == "Mother"


class TestRetention:
    def test_prune(self, msg_store, monkeypatch):
        old = time.time() - 20 * 86400
        monkeypatch.setattr(settings, "messages_keep_days", 120)  # ingest keeps them...
        msg_store.ingest("imessage", [_item(1, at=old), _item(2)])
        msg_store.ingest("imessage", [_item(3, ref="iMessage;-;+15550000001", at=time.time() - 100 * 86400)])
        monkeypatch.setattr(settings, "messages_keep_days", 14)  # ...the prune drops them
        idle = store.thread_id("imessage", "iMessage;-;+15550000001")
        with store._db() as conn:
            conn.execute("UPDATE msg_threads SET created_at = ? WHERE id = ?", (time.time() - 100 * 86400, idle))
        removed = store.prune()
        assert removed == {"messages": 2, "threads": 1}
        assert store.get_thread(idle) is None
        assert store.counts()["imessage"] == {"threads": 1, "messages": 1}

    def test_names_pending_lookup(self, msg_store):
        msg_store.ingest(
            "imessage",
            [
                _item(1),
                _item(2, ref="iMessage;-;+15550000002", name="Dana"),
                _item(3, ref="iMessage;+;chat1", name=None, is_group=True),
            ],
        )
        refs = [ref for _, ref in store.refs_without_names("imessage")]
        assert refs == ["iMessage;-;+15551230000"]

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("+1 (555) 123-0000", True), ("a@b.example", True), ("Dana", False), ("", False), ("---", False)],
    )
    def test_looks_like_address(self, value, expected):
        assert store.looks_like_address(value) is expected


# ===========================================================================
# Config gate
# ===========================================================================

BB_PASSWORD = "bluebubbles-password-0123456789"  # nosec B105 — test-only constant


def _settings(env: dict) -> Settings:
    base = {"API_TOKEN": "test-api-token-0123456789-abcdefghij", "PIHOLE_PASSWORD": "x"}
    with patch.dict(os.environ, {**base, **env}, clear=False):
        return Settings()


class TestConfig:
    def test_good(self):
        s = _settings(
            {
                "IMESSAGE_ENABLED": "true",
                "BLUEBUBBLES_URL": "http://10.0.0.50:1234",
                "BLUEBUBBLES_PASSWORD": BB_PASSWORD,
            }
        )
        assert s.imessage_enabled is True

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("http://macmini.local:1234", id="hostname"),
            pytest.param("http://8.8.8.8:1234", id="public-ip"),
            pytest.param("ftp://10.0.0.50:1234", id="scheme"),
            pytest.param("http://user:pw@10.0.0.50:1234", id="userinfo"),
            pytest.param("http://127.0.0.1:1234", id="loopback"),
            pytest.param("http://169.254.1.1:1234", id="link-local"),
            pytest.param("http://10.0.0.50:1234/api?x=1", id="path-query"),
            pytest.param("", id="empty"),
            pytest.param("http://[::1]:1234", id="ipv6-loopback"),
        ],
    )
    def test_bad_url_disables(self, url):
        s = _settings({"IMESSAGE_ENABLED": "true", "BLUEBUBBLES_URL": url, "BLUEBUBBLES_PASSWORD": BB_PASSWORD})
        assert s.imessage_enabled is False

    @pytest.mark.parametrize(
        "url", ["http://100.101.102.103:1234", "https://192.168.1.20:1234", "http://[fd00::5]:1234"]
    )
    def test_private_ranges_allowed(self, url):
        s = _settings({"IMESSAGE_ENABLED": "true", "BLUEBUBBLES_URL": url, "BLUEBUBBLES_PASSWORD": BB_PASSWORD})
        assert s.imessage_enabled is True

    @pytest.mark.parametrize(
        "password",
        [
            pytest.param("short", id="short"),
            pytest.param("test-api-token-0123456789-abcdefghij", id="equals-api-token"),
        ],
    )
    def test_bad_password_disables(self, password):
        env = {"IMESSAGE_ENABLED": "true", "BLUEBUBBLES_URL": "http://10.0.0.50:1234", "BLUEBUBBLES_PASSWORD": password}
        assert _settings(env).imessage_enabled is False

    def test_clamps_and_relative_path(self):
        s = _settings({"MESSAGES_ENABLED": "true", "MESSAGES_KEEP_DAYS": "365", "MESSAGES_DB_PATH": "rel/m.db"})
        assert s.messages_keep_days == 30
        assert s.messages_enabled is False and s.messages_config_problems == 1

    @pytest.mark.parametrize(
        ("path", "ok"),
        [
            ("/app/data/messages/messages.db", True),
            ("/srv/x/messages/store.db", True),
            ("/app/data/messages.db", False),  # would chmod data/app and land in backups
            ("/app/data/messages/sub/messages.db", False),
        ],
    )
    def test_store_must_sit_in_a_messages_dir(self, path, ok):
        assert _settings({"MESSAGES_ENABLED": "true", "MESSAGES_DB_PATH": path}).messages_enabled is ok

    def test_imessage_refusal_not_a_problem_while_messages_are_off(self):
        env = {"IMESSAGE_ENABLED": "true", "BLUEBUBBLES_URL": "http://8.8.8.8:1", "BLUEBUBBLES_PASSWORD": BB_PASSWORD}
        s = _settings(env)
        assert s.imessage_enabled is False and s.messages_config_problems == 0

    @pytest.mark.parametrize("password", ["has+plus/and=equals0123", "with space 0123456789", "pct%41encoded0123456"])
    def test_password_needs_no_url_encoding(self, password):
        env = {
            "MESSAGES_ENABLED": "true",
            "IMESSAGE_ENABLED": "true",
            "BLUEBUBBLES_URL": "http://10.0.0.50:1234",
            "BLUEBUBBLES_PASSWORD": password,
        }
        s = _settings(env)
        assert s.imessage_enabled is False and s.messages_config_problems == 1

    @pytest.mark.parametrize("url", ["http://192.0.2.10:1234", "http://198.18.0.5:1234", "http://240.0.0.1:1234"])
    def test_reserved_ranges_refused(self, url):
        s = _settings({"IMESSAGE_ENABLED": "true", "BLUEBUBBLES_URL": url, "BLUEBUBBLES_PASSWORD": BB_PASSWORD})
        assert s.imessage_enabled is False
