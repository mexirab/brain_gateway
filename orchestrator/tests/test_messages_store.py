"""messages_store: encryption at rest, dedupe, reply idempotency + echo
matching, unread / mute, paging, retention, and the config gate."""

from __future__ import annotations

import contextlib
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
        assert any("wiped 1 threads and 0 removal records" in r.getMessage() for r in caplog.records)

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
        # 1 and 2 count as unread when stored; the owner's own message after them (3) then reads
        # the thread (a known over-count: that poll's wake finds nothing new on the phone).
        assert first == {
            "new": 3,
            "incoming": 2,
            "unread": 2,
            "matched": 0,
            "confirmed": 0,
            "old": 0,
            "removed": 0,
            "revived": 0,
        }
        again = msg_store.ingest("imessage", [_item(1), _item(2), _item(3, from_me=True)])
        assert again == dict.fromkeys(first, 0)

    def test_unread_counts_what_raises_the_phone_count(self, msg_store):
        """``unread`` (the poll's reason to wake the phone) moves with unread_total: an
        incoming message in an unmuted thread, dated after what was read. Never a muted
        thread, the owner's own message, late history stored read, or an old one."""
        muted = "iMessage;-;+15550001111"
        msg_store.ingest("imessage", [_item(1, ref=muted)])
        store.set_muted(store.thread_id("imessage", muted), True)
        before = store.unread_total()
        out = msg_store.ingest(
            "imessage",
            [_item(2), _item(3, ref=muted), _item(4, ref="iMessage;-;+15552223333", from_me=True)],
        )
        assert (out["incoming"], out["unread"]) == (2, 1)
        assert store.unread_total() == before + 1

        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        store.mark_read(tid)
        older = msg_store.ingest("imessage", [_item(5, at=time.time() - 2000)])  # dated before what was read
        late = msg_store.ingest("imessage", [_item(6, ref="iMessage;-;+15554445555")], history_before=time.time())
        assert (older["incoming"], older["unread"]) == (1, 0)
        assert (late["incoming"], late["unread"]) == (1, 0)
        assert store.unread_total() == 0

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
        # Still in flight: matched, not confirmed.
        assert out == dict.fromkeys(("new", "incoming", "unread", "confirmed", "old", "removed", "revived"), 0) | {
            "matched": 1
        }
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
        """The echo's key is taken between ingest's dedupe SELECT and its INSERT:
        the echo is dropped, not a UNIQUE error. (A set_sent from another
        connection can't land there any more: ingest holds the write lock from
        its start. The INSERT OR IGNORE stays as the backstop.)"""
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "a different text")

        def set_sent_meanwhile(conn, *args):
            key = store.msg_key("imessage", "guid-77")
            conn.execute("UPDATE msg_messages SET msg_key = ?, status = 'sent' WHERE id = ?", (key, row["id"]))
            return False

        monkeypatch.setattr(store, "_match_reply", set_sent_meanwhile)
        echo = _item(77, from_me=True, text="x", at=time.time()) | {"msg_id": "guid-77"}
        assert msg_store.ingest("imessage", [echo])["new"] == 0
        assert [m["status"] for m in store.thread_messages(tid)["items"] if m["from_me"]] == ["sent"]


class TestRemove:
    """The owner's "Remove from Light": Jupiter's copy goes, copies of it stay out, a newer
    message brings the conversation back with only that message."""

    REF = "iMessage;-;+15551230000"

    def _thread(self, msg_store, n: int = 3) -> str:
        self.base = time.time() - 1000
        msg_store.ingest("imessage", [_item(i, text=f"{SECRET_WORDS} {i}", at=self.base + i) for i in range(1, n + 1)])
        return store.thread_id("imessage", self.REF)

    def _raw(self) -> bytes:
        out = b""
        for path in (settings.messages_db_path, settings.messages_db_path + "-wal"):
            if os.path.exists(path):
                with open(path, "rb") as f:
                    out += f.read()
        return out

    def test_deletes_the_thread_and_leaves_no_ciphertext(self, msg_store):
        tid = self._thread(msg_store)
        other = store.thread_id("imessage", "iMessage;-;+15550000002")
        msg_store.ingest("imessage", [_item(9, ref="iMessage;-;+15550000002", name="Dana")])
        with store._db() as conn:
            tokens = [r[0] for r in conn.execute("SELECT body_enc FROM msg_messages WHERE thread_id = ?", (tid,))]
            name = conn.execute("SELECT name_enc FROM msg_threads WHERE id = ?", (tid,)).fetchone()[0]
        assert len(tokens) == 3 and all(t.encode() in self._raw() for t in tokens)

        assert store.remove_thread(tid) == ("removed", 3)
        assert store.get_thread(tid) is None and store.thread_messages(tid)["items"] == []
        assert [t["id"] for t in store.list_threads()["items"]] == [other]
        assert store.counts()["imessage"] == {"threads": 1, "messages": 1}
        raw = self._raw()  # secure_delete + the WAL checkpoint: not even the ciphertext stays
        assert not any(t.encode() in raw for t in tokens) and name.encode() not in raw
        with store._db() as conn:
            row = dict(conn.execute("SELECT * FROM msg_removed").fetchone())
        assert set(row) == {"thread_id", "seen_until", "removed_at", "muted"} and row["thread_id"] == tid

    def test_unknown_thread(self, msg_store):
        assert store.remove_thread("0" * 20) == ("not_found", 0)
        tid = self._thread(msg_store)
        assert store.remove_thread(tid) == ("removed", 3)
        assert store.remove_thread(tid) == ("not_found", 0)  # a retry after a lost answer

    def test_copies_of_what_was_removed_stay_out(self, msg_store):
        """A re-backfill (a replaced Mac) or history arriving late: the same messages, or older
        ones the store never had, don't bring the conversation back."""
        tid = self._thread(msg_store)
        store.remove_thread(tid)
        again = [_item(i, at=self.base + i) for i in range(1, 4)]  # what a re-backfill hands back
        again.append(_item(0, at=self.base - 4000) | {"msg_id": "late-history"})
        out = msg_store.ingest("imessage", again)
        assert out["removed"] == 4 and out["new"] == 0 and store.get_thread(tid) is None

    def test_a_newer_message_brings_it_back_with_only_that_one(self, msg_store):
        tid = self._thread(msg_store)
        store.remove_thread(tid)
        out = msg_store.ingest("imessage", [_item(10, text="are you there?", at=time.time())])
        assert out["new"] == 1 and out["removed"] == 0
        assert [m["text"] for m in store.thread_messages(tid)["items"]] == ["are you there?"]
        assert store.get_thread(tid)["unread"] == 1 and store.unread_total() == 1

    def test_an_unseen_message_older_than_the_removal_still_comes_in(self, msg_store):
        """Sent before the owner removed the conversation but polled after: the phone never
        showed it, so it isn't part of what was removed."""
        tid = self._thread(msg_store)
        store.remove_thread(tid)
        out = msg_store.ingest("imessage", [_item(11, text="unseen", at=time.time() - 30)])
        assert out["new"] == 1 and [m["text"] for m in store.thread_messages(tid)["items"]] == ["unseen"]

    def test_the_echo_of_a_reply_sent_just_before_stays_out(self, msg_store):
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        store.set_sent(row["id"], "imessage", "guid-sent")
        assert store.remove_thread(tid) == ("removed", 4)
        # The Mac's clock a little ahead: still the echo.
        echo = _item(0, from_me=True, text="on my way", at=time.time() + 30) | {"msg_id": "guid-sent"}
        assert msg_store.ingest("imessage", [echo])["removed"] == 1 and store.get_thread(tid) is None
        # The owner writing again later from the iPhone: the conversation is back, read.
        later = _item(0, from_me=True, text="later", at=time.time() + store.ECHO_SKEW_SECONDS + 60)
        assert msg_store.ingest("imessage", [later | {"msg_id": "guid-later"}])["new"] == 1
        assert store.get_thread(tid)["unread"] == 0

    def test_waits_for_a_reply_still_on_its_way(self, msg_store):
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        assert store.remove_thread(tid) == ("sending", 0)
        assert len(store.thread_messages(tid)["items"]) == 4  # nothing deleted
        # Past the send's own deadline (outcome unclear for up to 15 min): it no longer holds it up.
        with store._db() as conn:
            conn.execute(
                "UPDATE msg_messages SET at = at - ? WHERE id = ?", (store.SEND_DEADLINE_SECONDS + 1, row["id"])
            )
        assert store.remove_thread(tid) == ("removed", 4)
        store.set_sent(row["id"], "imessage", "guid-late")  # the send finishing afterwards: no error
        store.set_failed(row["id"])
        assert store.get_thread(tid) is None

    def test_a_failed_or_sent_reply_does_not_hold_it_up(self, msg_store):
        tid = self._thread(msg_store)
        failed, _ = store.add_outgoing(tid, "client-0001", "a")
        store.set_failed(failed["id"])
        sent, _ = store.add_outgoing(tid, "client-0002", "b")
        store.set_sent(sent["id"], "imessage", None)
        assert store.remove_thread(tid) == ("removed", 5)

    def test_a_reply_to_a_removed_thread_finds_it_gone(self, msg_store):
        tid = self._thread(msg_store)
        store.remove_thread(tid)
        assert store.add_outgoing(tid, "client-0001", "hi") == (None, False)
        assert store.get_outgoing(tid, "client-0001") is None

    def test_removed_again_keeps_the_newest_cut_offs(self, msg_store):
        tid = self._thread(msg_store)
        store.remove_thread(tid)
        at = time.time()
        msg_store.ingest("imessage", [_item(20, text="new", at=at)])
        assert store.remove_thread(tid) == ("removed", 1)
        out = msg_store.ingest("imessage", [_item(20, text="new", at=at), _item(1, at=self.base + 1)])
        assert out["removed"] == 2 and store.get_thread(tid) is None
        with store._db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM msg_removed").fetchone()[0] == 1

    def test_prune_forgets_old_removals(self, msg_store):
        tid = self._thread(msg_store)
        store.add_outgoing(tid, "client-0001", "hi")
        store.set_sent(store.get_outgoing(tid, "client-0001")["id"], "imessage", None)
        store.remove_thread(tid)
        # Older than MESSAGES_KEEP_DAYS + 1 day: whatever it would drop is "old" anyway.
        old = time.time() - 15 * 86400 - 60
        with store._db() as conn:
            conn.execute("INSERT INTO msg_removed VALUES (?, ?, ?, 0)", ("a" * 20, 0, old))
            conn.execute("INSERT INTO msg_removed_replies VALUES (?, ?, ?)", ("a" * 20, "client-old1", old))
        store.prune()
        with store._db() as conn:
            assert [r[0] for r in conn.execute("SELECT thread_id FROM msg_removed")] == [tid]
            assert [tuple(r) for r in conn.execute("SELECT thread_id, client_msg_id FROM msg_removed_replies")] == [
                (tid, "client-0001")
            ]

    def test_the_echo_of_a_reply_made_after_it_came_back_is_matched(self, msg_store):
        """Removed, back within 2 min, the owner answers and the send ends unclear: its echo
        (dated inside the removal's window) still confirms the reply row, so "send again"
        never sends a second copy."""
        tid = self._thread(msg_store)
        store.remove_thread(tid)
        msg_store.ingest("imessage", [_item(30, text="you there?", at=time.time())])
        row, _ = store.add_outgoing(tid, "client-0009", "yes")
        echo = _item(31, from_me=True, text="yes", at=time.time()) | {"msg_id": "guid-yes"}
        out = msg_store.ingest("imessage", [echo])
        assert out["matched"] == 1 and out["removed"] == 0
        assert store.get_outgoing(tid, "client-0009") == {"id": row["id"], "status": "sent"}
        assert [m["text"] for m in store.thread_messages(tid)["items"]] == ["you there?", "yes"]

    def test_with_no_message_from_them_any_message_of_theirs_brings_it_back(self, msg_store):
        tid = store.thread_id("imessage", self.REF)
        msg_store.ingest("imessage", [_item(1, from_me=True, text="mine")])
        assert store.remove_thread(tid) == ("removed", 1)
        out = msg_store.ingest("imessage", [_item(2, at=time.time() - 500)])  # older than the removal
        assert out["new"] == 1 and out["revived"] == 1 and store.get_thread(tid)["unread"] == 1

    def test_a_muted_thread_comes_back_muted(self, msg_store):
        tid = self._thread(msg_store)
        store.set_muted(tid, True)
        store.remove_thread(tid)
        out = msg_store.ingest("imessage", [_item(40, text="hello again", at=time.time())])
        assert out["revived"] == 1
        assert store.get_thread(tid)["muted"] is True and store.unread_total() == 0

    def test_a_removed_reply_is_never_stored_again(self, msg_store):
        """A late replay of a reply removed with its conversation, after it came back: refused
        (Jupiter may already have sent it). A new reply goes through."""
        tid = self._thread(msg_store)
        row, _ = store.add_outgoing(tid, "client-0001", "on my way")
        store.set_sent(row["id"], "imessage", "guid-sent")
        store.remove_thread(tid)
        msg_store.ingest("imessage", [_item(50, text="new", at=time.time())])
        assert store.add_outgoing(tid, "client-0001", "on my way") == (None, False)
        assert store.add_outgoing(tid, "client-0002", "a new one")[1] is True
        with store._db() as conn:
            assert [tuple(r) for r in conn.execute("SELECT thread_id, client_msg_id FROM msg_removed_replies")] == [
                (tid, "client-0001")
            ]

    def test_a_busy_wal_is_left_for_the_prune(self, msg_store, monkeypatch, caplog):
        class Busy:
            def execute(self, sql):
                assert sql == "PRAGMA wal_checkpoint(TRUNCATE)"
                return self

            def fetchone(self):
                return (1, 12, 4)  # busy: 4 of 12 pages copied back

        @contextlib.contextmanager
        def busy_db():
            yield Busy()

        monkeypatch.setattr(store, "_db", busy_db)
        assert store._truncate_wal("a removal") is False
        assert any("WAL not truncated after a removal (4 of 12 pages" in r.getMessage() for r in caplog.records)

    def test_a_new_key_wipes_removals_too(self, msg_store, caplog):
        tid = self._thread(msg_store)
        store.add_outgoing(tid, "client-0001", "hi")
        store.set_failed(store.get_outgoing(tid, "client-0001")["id"])
        store.remove_thread(tid)  # every thread removed: the wipe still runs
        with store._db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM msg_removed_replies").fetchone()[0] == 1
        os.remove(os.path.join(os.path.dirname(settings.messages_db_path), "messages.key"))
        store.reset_for_tests()
        store.init()
        with store._db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM msg_removed").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM msg_removed_replies").fetchone()[0] == 0
        assert any("wiped 0 threads and 1 removal records" in r.getMessage() for r in caplog.records)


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


# ===========================================================================
# Disappearing-message columns (Signal) on an older store; iMessage untouched
# ===========================================================================


def _old_schema() -> str:
    old = store.SCHEMA_SQL.replace(
        "created_at REAL NOT NULL,\n    expire_seconds INTEGER NOT NULL DEFAULT 0\n", "created_at REAL NOT NULL\n"
    ).replace("    expire_seconds INTEGER NOT NULL DEFAULT 0,\n    expires_at REAL,\n", "")
    assert "expire" not in old, "SCHEMA_SQL changed shape: update this test's pre-timer schema"
    return old


class TestTimerMigration:
    def test_old_store_gains_the_columns_and_keeps_its_rows(self, tmp_path, monkeypatch):
        path = tmp_path / "messages" / "messages.db"
        monkeypatch.setattr(settings, "messages_db_path", str(path))
        store.reset_for_tests()
        store.init()  # makes the key
        with store._db() as conn:
            conn.execute("DROP TABLE msg_messages")
            conn.execute("DROP TABLE msg_threads")
            conn.executescript(_old_schema())
            # A row as the previous version wrote it.
            tid = store.thread_id("imessage", "iMessage;-;+15551230000")
            now = time.time()
            conn.execute(
                "INSERT INTO msg_threads (id, source, ref_enc, name_enc, last_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (tid, "imessage", store._enc("iMessage;-;+15551230000"), store._enc("Mom"), now, now),
            )
            conn.execute(
                "INSERT INTO msg_messages (id, thread_id, source, msg_key, from_me, body_enc, at, status)"
                " VALUES ('m1', ?, 'imessage', 'k1', 0, ?, ?, 'received')",
                (tid, store._enc(SECRET_WORDS), now),
            )
        store.reset_for_tests()
        store.init()
        with store._db() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(msg_messages)")}
            tcols = {r["name"] for r in conn.execute("PRAGMA table_info(msg_threads)")}
            index = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'msg_messages_by_expiry'").fetchone()
        assert {"expire_seconds", "expires_at"} <= cols and "expire_seconds" in tcols and index
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        assert store.thread_messages(tid)["items"][0]["text"] == SECRET_WORDS
        assert store.prune_expired() == {}
        store.reset_for_tests()

    def test_imessage_items_carry_no_timer(self, msg_store):
        msg_store.ingest("imessage", [_item(1), _item(2, from_me=True)])
        tid = store.thread_id("imessage", "iMessage;-;+15551230000")
        assert store.mark_read(tid)
        with store._db() as conn:
            rows = conn.execute("SELECT expire_seconds, expires_at FROM msg_messages").fetchall()
            thread = conn.execute("SELECT expire_seconds FROM msg_threads").fetchone()
        assert all(r["expire_seconds"] == 0 and r["expires_at"] is None for r in rows) and thread[0] == 0

    @pytest.mark.parametrize("value", [-5, True, "60", 10**9, 3.5])
    def test_garbage_timer_is_no_timer(self, msg_store, value):
        msg_store.ingest("signal", [{**_item(1, ref="dm:x"), "expire_seconds": value}])
        with store._db() as conn:
            assert conn.execute("SELECT expire_seconds FROM msg_messages").fetchone()[0] == 0

    def test_mark_all_read_starts_timers(self, msg_store):
        msg_store.ingest("signal", [{**_item(1, ref="dm:x"), "expire_seconds": 60}])
        store.mark_all_read("signal")
        with store._db() as conn:
            assert conn.execute("SELECT expires_at FROM msg_messages").fetchone()[0] == pytest.approx(
                time.time() + 60, abs=5
            )


class TestNameRank:
    @pytest.mark.parametrize(
        ("name", "rank"),
        [(None, 0), ("", 0), (store.UNREADABLE, 0), ("~Mum", 1), ("+15551230000", 2), ("a@b.c", 2), ("Mum", 3)],
    )
    def test_rank(self, name, rank):
        assert store.name_rank(name) == rank

    def test_a_profile_name_never_replaces_a_number(self, msg_store):
        msg_store.ingest("signal", [_item(1, ref="dm:x", name="+15551230000")])
        msg_store.ingest("signal", [_item(2, ref="dm:x", name="~Mum")])
        assert store.get_thread(store.thread_id("signal", "dm:x"))["name"] == "+15551230000"
        msg_store.ingest("signal", [_item(3, ref="dm:x", name="Mum")])
        assert store.get_thread(store.thread_id("signal", "dm:x"))["name"] == "Mum"

    def test_group_names_follow_their_members(self, msg_store):
        msg_store.ingest("signal", [_item(1, ref="group:g", name="Book club", is_group=True)])
        msg_store.ingest("signal", [_item(2, ref="group:g", name="~fun", is_group=True)])
        assert store.get_thread(store.thread_id("signal", "group:g"))["name"] == "~fun"


SIGNAL_NUMBER = "+15550001111"


class TestSignalConfig:
    def test_good(self):
        s = _settings({"MESSAGES_ENABLED": "true", "SIGNAL_ENABLED": "true", "SIGNAL_NUMBER": SIGNAL_NUMBER})
        assert s.signal_enabled is True and s.signal_api_url == "http://10.213.252.2:8080"
        assert s.messages_config_problems == 0

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("http://signal-api:8080", id="a-name-dns-answers"),
            pytest.param("http://signal-api.example.com:8080", id="dotted-hostname"),
            pytest.param("https://10.213.252.2:8080", id="https"),
            pytest.param("http://8.8.8.8:8080", id="public-ip"),
            pytest.param("http://10.0.0.5:8080", id="lan-ip-outside-signal-net"),
            pytest.param("http://user@10.213.252.2:8080", id="userinfo"),
            pytest.param("http://10.213.252.2:8080/v1", id="path"),
            pytest.param("http://10.213.252.2:8080?x=1", id="query"),
            pytest.param("", id="empty"),
        ],
    )
    def test_bad_url_refused(self, url):
        env = {
            "MESSAGES_ENABLED": "true",
            "SIGNAL_ENABLED": "true",
            "SIGNAL_NUMBER": SIGNAL_NUMBER,
            "SIGNAL_API_URL": url,
        }
        s = _settings(env)
        assert s.signal_enabled is False and s.messages_config_problems == 1

    @pytest.mark.parametrize("url", ["http://10.213.252.2:8080/", "http://10.213.252.3:8080"])
    def test_good_urls(self, url):
        env = {
            "MESSAGES_ENABLED": "true",
            "SIGNAL_ENABLED": "true",
            "SIGNAL_NUMBER": SIGNAL_NUMBER,
            "SIGNAL_API_URL": url,
        }
        assert _settings(env).signal_enabled is True

    def test_a_moved_subnet_moves_the_rule(self):
        env = {
            "MESSAGES_ENABLED": "true",
            "SIGNAL_ENABLED": "true",
            "SIGNAL_NUMBER": SIGNAL_NUMBER,
            "SIGNAL_NET_SUBNET": "192.168.77.0/29",
            "SIGNAL_API_URL": "http://192.168.77.2:8080",
        }
        assert _settings(env).signal_enabled is True
        assert _settings({**env, "SIGNAL_API_URL": "http://10.213.252.2:8080"}).signal_enabled is False

    @pytest.mark.parametrize("number", ["15550001111", "+0123456789", "+1 555 000 1111", "", "+1555"])
    def test_bad_number_refused_and_never_logged(self, number, caplog):
        caplog.set_level("ERROR")
        s = _settings({"MESSAGES_ENABLED": "true", "SIGNAL_ENABLED": "true", "SIGNAL_NUMBER": number})
        assert s.signal_enabled is False
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "SIGNAL_NUMBER must be" in logged and (not number or number not in logged)

    def test_refusal_not_a_problem_while_messages_are_off(self):
        s = _settings({"SIGNAL_ENABLED": "true", "SIGNAL_NUMBER": "nope"})
        assert s.signal_enabled is False and s.messages_config_problems == 0


WA_PASSWORD = "whatsapp-api-password-0123456789"  # nosec B105 — test-only constant
WA_SECRET = "whatsapp-webhook-secret-0123456789-abcdef"  # nosec B105 — test-only constant


def _wa(**overrides) -> dict:
    env = {
        "MESSAGES_ENABLED": "true",
        "WHATSAPP_ENABLED": "true",
        "WHATSAPP_API_PASSWORD": WA_PASSWORD,
        "WHATSAPP_WEBHOOK_SECRET": WA_SECRET,
    }
    env.update(overrides)
    return env


class TestWhatsAppConfig:
    def test_good(self):
        s = _settings(_wa())
        assert s.whatsapp_enabled is True and s.whatsapp_api_url == "http://10.213.253.2:3000"
        assert s.whatsapp_hook_address == "10.213.253.3" and s.messages_config_problems == 0

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param({"WHATSAPP_API_URL": "http://whatsapp-api:3000"}, id="a-name"),
            pytest.param({"WHATSAPP_API_URL": "https://10.213.253.2:3000"}, id="https"),
            pytest.param({"WHATSAPP_API_URL": "http://10.0.0.5:3000"}, id="outside-the-subnet"),
            pytest.param({"WHATSAPP_API_URL": "http://jess:x@10.213.253.2:3000"}, id="userinfo"),
            pytest.param({"WHATSAPP_API_URL": "http://10.213.253.2:3000/api"}, id="path"),
            pytest.param({"WHATSAPP_HOOK_ADDRESS": "10.213.253.2"}, id="hook-is-the-api"),
            pytest.param({"WHATSAPP_HOOK_ADDRESS": "10.0.0.248"}, id="hook-outside"),
            pytest.param({"WHATSAPP_HOOK_ADDRESS": "jupiter"}, id="hook-a-name"),
            pytest.param({"WHATSAPP_API_PASSWORD": "short"}, id="short-password"),
            pytest.param({"WHATSAPP_API_PASSWORD": "has,a,comma-0123456789abcdef"}, id="comma-password"),
            pytest.param({"WHATSAPP_WEBHOOK_SECRET": "x" * 20}, id="short-secret"),
            pytest.param(
                {"WHATSAPP_WEBHOOK_SECRET": "same-" + "a" * 40, "WHATSAPP_API_PASSWORD": "same-" + "a" * 40}, id="same"
            ),
            pytest.param({"WHATSAPP_API_PASSWORD": "test-api-token-0123456789-abcdefghij"}, id="reuses-api-token"),
            pytest.param({"WHATSAPP_DEVICE_ID": "Bad Id"}, id="device-id"),
        ],
    )
    def test_refused(self, overrides):
        s = _settings(_wa(**overrides))
        assert s.whatsapp_enabled is False and s.messages_config_problems == 1

    def test_secrets_never_logged(self, caplog):
        caplog.set_level("ERROR")
        _settings(_wa(WHATSAPP_API_PASSWORD="tiny-secret"))
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "WHATSAPP_API_PASSWORD must be" in logged and "tiny-secret" not in logged

    def test_a_moved_subnet_moves_the_rule(self):
        env = _wa(
            WHATSAPP_NET_SUBNET="192.168.78.0/29",
            WHATSAPP_API_URL="http://192.168.78.2:3000",
            WHATSAPP_HOOK_ADDRESS="192.168.78.3",
        )
        assert _settings(env).whatsapp_enabled is True
        assert _settings({**env, "WHATSAPP_HOOK_ADDRESS": "10.213.253.3"}).whatsapp_enabled is False

    def test_refusal_not_a_problem_while_messages_are_off(self):
        s = _settings({"WHATSAPP_ENABLED": "true", "WHATSAPP_API_PASSWORD": "nope"})
        assert s.whatsapp_enabled is False and s.messages_config_problems == 0


class TestWhatsAppHelpers:
    def test_read_until_reads_up_to_then_and_never_back(self, msg_store):
        now = time.time()
        msg_store.ingest("whatsapp", [_item(1, ref="dm:a", at=now - 30), _item(2, ref="dm:a", at=now - 10)])
        assert store.mark_thread_read_until("whatsapp", "dm:a", now - 20) == 1
        assert store.unread_total() == 1
        assert store.mark_thread_read_until("whatsapp", "dm:a", now - 25) == 0  # never back
        assert store.mark_thread_read_until("whatsapp", "dm:missing", now) == 0

    def test_read_until_starts_timers(self, msg_store):
        now = time.time()
        msg_store.ingest("whatsapp", [{**_item(1, ref="dm:a", at=now - 30), "expire_seconds": 60}])
        store.mark_thread_read_until("whatsapp", "dm:a", now)
        with store._db() as conn:
            assert conn.execute("SELECT expires_at FROM msg_messages").fetchone()["expires_at"] is not None

    def test_thread_timer(self, msg_store):
        msg_store.ingest("whatsapp", [{**_item(1, ref="dm:a"), "expire_seconds": 86400}])
        assert store.thread_timer("whatsapp", "dm:a") == 86400
        assert store.thread_timer("whatsapp", "dm:none") == 0
