"""ChatStore tests: retention, dedup ledger, handles, aliases, clear_all."""

from __future__ import annotations

import sqlite3

import pytest

from kohaku_feishu import store as store_mod
from kohaku_feishu.store import ChatStore, ClearNotCompleteError

MARKER = "top-secret-message-body"


def _msg(
    cid,
    message_id,
    text="hi",
    author="ou_Alice000000001",
    kind=None,
    self=False,
    **extra,
):
    kind = kind or cid.partition(":")[0]
    return {
        "conv": cid,
        "kind": kind,
        "message_id": message_id,
        "author": author,
        "name": "",
        "content": text,
        "ts": 1000.0,
        "images": [],
        "files": [],
        "self": self,
        **extra,
    }


class TestAppendAndDedup:
    def test_append_dedup_and_persistence(self, tmp_path):
        path = tmp_path / "s.kvault"
        store = ChatStore(path)
        assert store.append(_msg("p2p:ou_user1", "om_1")) == 1
        assert store.append(_msg("p2p:ou_user1", "om_2")) == 2
        assert store.append(_msg("p2p:ou_user1", "om_1")) is None  # duplicate
        assert store.append(_msg("group:oc_g1", "om_3", kind="group")) == 1
        assert [m["message_id"] for m in store.range("p2p:ou_user1", 0)] == ["om_1", "om_2"]
        assert store.find("om_2") == ("p2p:ou_user1", 2)
        assert sorted(store.conversations()) == ["group:oc_g1", "p2p:ou_user1"]
        store.set_cursor("sub", "p2p:ou_user1", 2)
        store.close()
        again = ChatStore(path)
        assert again.head("p2p:ou_user1") == 2
        assert again.cursor("sub", "p2p:ou_user1") == 2
        assert again.append(_msg("p2p:ou_user1", "om_4")) == 3
        assert again.seen("om_1")  # survived restart
        again.close()

    def test_dedup_survives_retention_trim(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault", retention=3)
        for i in range(1, 6):
            store.append(_msg("group:oc_g1", f"om_{i}", kind="group"))
        # om_1..om_2 trimmed from the log…
        assert store.find("om_1") is None
        assert [m["message_id"] for m in store.range("group:oc_g1", 0)] == ["om_3", "om_4", "om_5"]
        # …but the ledger still recognizes them as duplicates.
        assert store.seen("om_1")
        assert store.append(_msg("group:oc_g1", "om_1", kind="group")) is None
        store.close()

    def test_dedup_ledger_is_capped(self, tmp_path, monkeypatch):
        # Direct sweep behavior: over-budget entries beyond the newest N
        # are deleted, oldest first. The amortization timing is covered by
        # test_ledger_cleanup_is_batched_not_every_write.
        store = ChatStore(tmp_path / "s.kvault", dedup_ledger=5)
        monkeypatch.setattr("kohaku_feishu.store._SWEEP_MARGIN", 0)
        for i in range(1, 9):
            store.append(_msg("group:oc_g1", f"om_{i:03d}", kind="group"))
        keys = store.seen_keys()
        assert len(keys) <= 5  # capped to the budget
        assert "seen:om_001" not in keys  # oldest evicted
        assert f"seen:om_{8:03d}" in keys  # newest kept
        store.close()

    def test_bot_own_messages_are_stored(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        assert store.append(_msg("p2p:ou_user1", "om_in", author="ou_user1")) == 1
        own = _msg("p2p:ou_user1", "om_out", text="reply", author="ou_me", self=True)
        assert store.append(own) == 2
        stored = store.get("p2p:ou_user1", 2)
        assert stored["self"] is True
        assert "alias" not in stored  # no alias for the bot itself
        store.close()


    def test_seen_keys_helper_exists(self, tmp_path):
        # Internal surface used by the sweep tests.
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("group:oc_g1", "om_1", kind="group"))
        assert "seen:om_1" in store.seen_keys()
        store.close()


class TestRetention:
    def test_prune_keeps_last_n(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault", retention=3)
        for i in range(1, 6):
            store.append(_msg("group:oc_g1", f"id{i}", kind="group"))
        assert store.low("group:oc_g1") == 3
        assert [m["seq"] for m in store.range("group:oc_g1", 0)] == [3, 4, 5]
        assert store.find("id1") is None and store.find("id5") == ("group:oc_g1", 5)
        assert [m["seq"] for m in store.recent("group:oc_g1", 2)] == [5, 4]
        assert [m["seq"] for m in store.recent("group:oc_g1", 10, before=5)] == [4, 3]
        store.close()

    def test_default_retention_is_2000(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        assert store.retention == 2000
        store.close()


class TestHandles:
    def test_handles_unique_and_resolvable(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("group:oc_ABCDEF111", "m1", kind="group"))
        store.append(_msg("group:oc_ABCDEF222", "m2", kind="group"))
        h1 = store.handle("group:oc_ABCDEF111")
        h2 = store.handle("group:oc_ABCDEF222")
        assert h1 == "g_abcdef" and h2 != h1 and h2.startswith("g_abcdef")
        assert store.resolve_handle(h2) == "group:oc_ABCDEF222"
        assert store.resolve_handle("group:oc_ABCDEF111") == "group:oc_ABCDEF111"
        assert store.resolve_handle("nope") is None
        store.close()

    def test_handle_collision_with_full_id_terminates(self, tmp_path):
        # Controller finding 5: when one conversation's id is a prefix of
        # another and both exhaust the lengthening path, the counter
        # fallback must terminate instead of looping forever.
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("group:oc_abcdef", "m1", kind="group"))
        # Simulate a handle already owned by a different conversation.
        store._vault.put("handle:g_abcdef", "group:oc_other999")
        store._vault.put("conv:group:oc_abcdef", dict(
            store.conv_meta("group:oc_abcdef") or {}, handle="g_abcdefX"
        ))
        # Force a fresh handle allocation for a colliding id.
        handle = store._new_handle("group", "abcdef", "group:oc_abcdef2")
        assert handle  # returns, no hang
        store.close()

    def test_handles_survive_restart(self, tmp_path):
        path = tmp_path / "s.kvault"
        store = ChatStore(path)
        store.append(_msg("p2p:ou_123456789", "m1"))
        h = store.handle("p2p:ou_123456789")
        store.close()
        again = ChatStore(path)
        assert again.handle("p2p:ou_123456789") == h
        again.close()


class TestAliases:
    def test_short_code_alias(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        alias = store.alias("group:oc_g1", "ou_a3f9c2d4e5")
        assert alias == "#a3f9"
        # Stable within the conversation and across restarts.
        assert store.alias("group:oc_g1", "ou_a3f9c2d4e5") == "#a3f9"
        store.close()
        again = ChatStore(tmp_path / "s.kvault")
        assert again.alias("group:oc_g1", "ou_a3f9c2d4e5") == "#a3f9"
        again.close()

    def test_alias_is_always_a_short_code_not_a_name(self, tmp_path):
        # Controller finding 4: alias() must return the stable short code
        # even when a name is known; names are kept separately.
        store = ChatStore(tmp_path / "s.kvault")
        a = store.alias("group:oc_g1", "ou_zhangsan01")
        assert a.startswith("#")
        store.set_name("group:oc_g1", "ou_zhangsan01", "张三")
        assert store.alias("group:oc_g1", "ou_zhangsan01") == a
        store.close()

    def test_display_combines_name_and_code(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.set_name("group:oc_g1", "ou_zhangsan01", "张三")
        assert store.display("group:oc_g1", "ou_zhangsan01") == "张三#a3f9".replace(
            "a3f9", store.alias("group:oc_g1", "ou_zhangsan01")[1:]
        )
        # No name: just the code.
        assert store.display("group:oc_g1", "ou_other0009") == store.alias(
            "group:oc_g1", "ou_other0009"
        )
        store.close()

    def test_same_name_people_are_told_apart(self, tmp_path):
        # Controller finding 4: two people both called 张三 must not merge.
        store = ChatStore(tmp_path / "s.kvault")
        store.set_name("group:oc_g1", "ou_zhangsan01", "张三")
        store.set_name("group:oc_g1", "ou_zhangsan99", "张三")
        d1 = store.display("group:oc_g1", "ou_zhangsan01")
        d2 = store.display("group:oc_g1", "ou_zhangsan99")
        assert d1 != d2
        assert d1.startswith("张三#") and d2.startswith("张三#")
        store.close()

    def test_set_name_overrides_previous(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.set_name("group:oc_g1", "ou_zhangsan01", "张三")
        store.set_name("group:oc_g1", "ou_zhangsan01", "老张")
        assert store.display("group:oc_g1", "ou_zhangsan01").startswith("老张#")
        store.close()

    def test_collision_lengthens_the_code(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        a = store.alias("group:oc_g1", "ou_a3f9c2d4e5")
        # Same 4-char prefix, differs later.
        b = store.alias("group:oc_g1", "ou_a3f9c2d4ff")
        assert a == "#a3f9" and b != a and b.startswith("#a3f9")
        # And it stays distinct.
        assert store.alias("group:oc_g1", "ou_a3f9c2d4e5") == a
        assert store.alias("group:oc_g1", "ou_a3f9c2d4ff") == b
        store.close()

    def test_mention_name_wins_when_available(self, tmp_path):
        # The alias stays a code; the name is fetched via display().
        store = ChatStore(tmp_path / "s.kvault")
        assert store.alias("group:oc_g1", "ou_qq12345678").startswith("#")
        store.set_name("group:oc_g1", "ou_qq12345678", "王五")
        assert store.display("group:oc_g1", "ou_qq12345678").startswith("王五#")
        store.close()
        again = ChatStore(tmp_path / "s.kvault")
        assert again.display("group:oc_g1", "ou_qq12345678").startswith("王五#")
        again.close()

    def test_alias_per_conversation(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        a = store.alias("group:oc_g1", "ou_a3f9c2d4e5")
        b = store.alias("group:oc_g2", "ou_a3f9c2d4e5")
        assert a == b == "#a3f9"  # same code in different chats is fine
        store.close()


class TestGroupNames:
    def test_set_and_get_group_name(self, tmp_path):
        path = tmp_path / "s.kvault"
        store = ChatStore(path)
        store.append(_msg("group:oc_g1", "m1", kind="group"))
        assert store.conv_name("group:oc_g1") == ""
        store.set_conv_name("group:oc_g1", "测试群")
        assert store.conv_name("group:oc_g1") == "测试群"
        store.close()
        again = ChatStore(path)
        assert again.conv_name("group:oc_g1") == "测试群"
        again.close()


class TestCursors:
    def test_cursor_moves_forward_only(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        assert store.cursor("sub", "group:oc_g1") is None
        store.set_cursor("sub", "group:oc_g1", 5)
        store.set_cursor("sub", "group:oc_g1", 3)  # backwards is ignored
        assert store.cursor("sub", "group:oc_g1") == 5
        assert store.subscribed("sub") == ["group:oc_g1"]
        store.set_cursor("other", "group:oc_g1", 1)
        assert store.subscribed("other") == ["group:oc_g1"]
        store.close()


class TestDedupLedger:
    def test_ledger_keeps_quiet_conversations(self, tmp_path):
        # Controller case: the ledger must order by a global sequence, not
        # per-conversation seq, or a busy chat evicts a quiet chat's fresh
        # message. (Controller finding 1.)
        store = ChatStore(tmp_path / "s.kvault", dedup_ledger=5)
        for i in range(8):
            store.append(_msg("group:busy", f"om_b{i}", kind="group"))
        assert store.append(_msg("group:quiet", "om_q", kind="group")) is not None
        assert store.seen("om_q") is True
        store.close()

    def test_ledger_cleanup_is_batched_not_every_write(self, tmp_path, monkeypatch):
        # The sweep must not run on every append: it fires only when the
        # ledger exceeds its budget by a margin. (Controller finding 1.)
        monkeypatch.setattr("kohaku_feishu.store._SWEEP_MARGIN", 1)
        store = ChatStore(tmp_path / "s.kvault", dedup_ledger=5)
        sweeps = []
        real_cap = ChatStore._cap_ledger

        def counting_cap(self) -> None:
            keys = list(self._vault.keys(prefix="seen:"))
            if len(keys) > self.dedup_ledger + 1:
                sweeps.append(len(keys))
            real_cap(self)

        monkeypatch.setattr(ChatStore, "_cap_ledger", counting_cap)
        for i in range(4):
            store.append(_msg("group:oc_g1", f"om_{i:03d}", kind="group"))
        assert sweeps == []  # under budget: no sweep at all
        for i in range(4, 12):
            store.append(_msg("group:oc_g1", f"om_{i:03d}", kind="group"))
        assert sweeps  # over budget: swept at least once
        assert len(store.seen_keys()) <= store.dedup_ledger + 1
        store.close()

    def test_find_after_clear_does_not_point_at_new_message(self, tmp_path):
        # Controller case: after clear_all, seq restarts and an old id's
        # ledger entry must not resolve onto the new message. With the new
        # design, seq never restarts, so find() on an old id is simply None
        # (the log row was deleted). (Controller finding 2.)
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("group:oc_g1", "old1", kind="group", text="old"))
        store.clear_all()
        seq = store.append(_msg("group:oc_g1", "new1", kind="group", text="NEW"))
        assert seq is not None
        assert store.find("old1") is None
        stored = store.get("group:oc_g1", seq)
        assert stored["message_id"] == "new1"
        store.close()

    def test_clear_all_keeps_seq_continuing_so_stale_cursor_cannot_hide(self, tmp_path):
        # Controller case: a subscriber holding an uncommitted cursor (5)
        # must not blind itself to new messages at seq 1 after a wipe. The
        # store keeps head and continues numbering. (Controller finding 3.)
        store = ChatStore(tmp_path / "s.kvault")
        for i in range(5):
            store.append(_msg("group:oc_g1", f"om_{i}", kind="group"))
        head_before = store.head("group:oc_g1")
        handle_before = store.handle("group:oc_g1")
        store.set_cursor("sub", "group:oc_g1", 5)
        store.clear_all()
        # Stale cursor write after the wipe:
        store.set_cursor("sub", "group:oc_g1", 5)
        new_seq = store.append(_msg("group:oc_g1", "om_new", kind="group"))
        assert new_seq == head_before + 1
        assert store.range("group:oc_g1", 5) != []  # visible past the stale cursor
        # kind and handle survive the wipe (they are routing, not content).
        assert store.handle("group:oc_g1") == handle_before
        assert (store.conv_meta("group:oc_g1") or {}).get("kind") == "group"
        store.close()

    def test_clear_all_survives_crash_between_prefix_deletes(self, tmp_path):
        # clear_all must delete by prefix (not clear-then-rewrite) so an
        # interrupted wipe cannot destroy the dedup ledger. (Ctrl finding 3.)
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("group:oc_g1", "om_1", kind="group"))
        store.set_state("bot", "ou_bot")
        # Simulate a crash: delete log rows only, leave the rest.
        for key in list(store._vault.keys(prefix="log:")):
            store._vault.delete(key)
        store.close()
        again = ChatStore(tmp_path / "s.kvault")
        assert again.seen("om_1") is True
        assert again.get_state("bot") == "ou_bot"
        again.clear_all()
        again.close()

    def test_clear_all_wipes_names_messages_cursors_keeps_ledger(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("group:oc_g1", "om_1", kind="group", text=MARKER))
        store.set_conv_name("group:oc_g1", f"name-{MARKER}")
        store.set_name("group:oc_g1", "ou_a", f"person-{MARKER}")
        store.set_cursor("sub", "group:oc_g1", 1)
        store.set_state("bot", "ou_bot123")
        store.clear_all()
        store.close()
        path = tmp_path / "s.kvault"
        for file in (path, path.with_name(path.name + "-wal")):
            if file.exists():
                assert MARKER.encode() not in file.read_bytes()
        again = ChatStore(path)
        assert again.seen("om_1")
        # Messages, cursors, names: gone. Routing rows (conv/handle) survive
        # with head kept and low = head+1 (controller finding 3).
        assert again.range("group:oc_g1", 0) == []
        assert again.conv_name("group:oc_g1") == ""
        assert again.cursor("sub", "group:oc_g1") is None
        meta = again.conv_meta("group:oc_g1")
        assert meta is not None and int(meta["low"]) == int(meta["head"]) + 1
        assert again.display("group:oc_g1", "ou_a").startswith("#")  # name gone
        assert again.get_state("bot") == "ou_bot123"
        again.close()

    def test_clear_all_keeps_dedup_and_erases_text(self, tmp_path):
        path = tmp_path / "s.kvault"
        store = ChatStore(path)
        for i in range(3):
            store.append(
                _msg("group:oc_g1", f"om_{i}", text=f"{MARKER}-{i}", kind="group")
            )
        store.set_cursor("sub", "group:oc_g1", 3)
        store.set_conv_name("group:oc_g1", f"group-{MARKER}")
        # Bot-wide state is identity, not chat content; use a value without
        # the marker so the byte scan only checks chat content removal.
        store.set_state("bot_open_id", "ou_bot123456")

        # The store stays open: a user clicking "clear" has KT running, and
        # close() would delete the WAL and hide a leftover.
        store.clear_all()
        for file in (
            path,
            path.with_name(path.name + "-wal"),
            path.with_name(path.name + "-shm"),
        ):
            if file.exists():
                assert MARKER.encode() not in file.read_bytes(), (
                    f"leftover in {file.name}"
                )
        wal = path.with_name(path.name + "-wal")
        assert not wal.exists() or wal.stat().st_size == 0
        store.close()

        again = ChatStore(path)
        # Messages, cursors, names: gone; routing rows survive (finding 3).
        assert again.range("group:oc_g1", 0) == []
        assert again.conv_name("group:oc_g1") == ""
        assert again.cursor("sub", "group:oc_g1") is None
        # head is preserved so numbering continues (finding 3).
        assert again.head("group:oc_g1") == 3
        assert again.low("group:oc_g1") == 4
        # Dedup ids survive: a re-pushed old message must not come back.
        assert again.seen("om_0") and again.seen("om_1") and again.seen("om_2")
        assert again.append(_msg("group:oc_g1", "om_0", kind="group")) is None
        # Bot-wide state survives too (identity, not chat content).
        assert again.get_state("bot_open_id") == "ou_bot123456"
        again.close()

    def test_clear_all_hundreds_of_rows_leave_no_bytes_open_store(self, tmp_path):
        # Controller's reproduced case: 300 messages, a 32 MB WAL, the
        # marker appearing tens of thousands of times — checked with the
        # store still open, across kvault / -wal / -shm.
        path = tmp_path / "s.kvault"
        store = ChatStore(path)
        for i in range(300):
            store.append(
                _msg(
                    "group:oc_g1",
                    f"om_{i:04d}",
                    text=f"{MARKER}-{i}",
                    kind="group",
                    author=f"ou_u{i % 7}",
                )
            )
        store.set_conv_name("group:oc_g1", f"group-{MARKER}")
        for i in range(7):
            store.set_name("group:oc_g1", f"ou_u{i}", f"person-{MARKER}-{i}")
        wal = path.with_name(path.name + "-wal")
        assert wal.exists() and wal.stat().st_size > 100_000  # really big
        store.clear_all()
        for file in (
            path,
            path.with_name(path.name + "-wal"),
            path.with_name(path.name + "-shm"),
        ):
            if file.exists():
                assert MARKER.encode() not in file.read_bytes(), (
                    f"leftover in {file.name}"
                )
        # Still fully usable after the in-place truncate.
        seq = store.append(_msg("group:oc_g1", "om_new", kind="group"))
        assert seq is not None and store.seen("om_new")
        store.close()

    def test_clear_all_with_open_reader_transaction(self, tmp_path, monkeypatch):
        # A reader holding a read transaction blocks TRUNCATE: the store
        # must not report success while bytes remain, and a retry after the
        # reader leaves must complete.
        monkeypatch.setattr(store_mod, "_WAL_TRUNCATE_RETRIES", 3)
        monkeypatch.setattr(store_mod, "_WAL_TRUNCATE_SLEEP", 0.01)
        path = tmp_path / "s.kvault"
        store = ChatStore(path)
        store.append(_msg("group:oc_g1", "om_1", text=MARKER, kind="group"))
        reader = sqlite3.connect(path, isolation_level=None)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
            with pytest.raises(ClearNotCompleteError):
                store.clear_all()
        finally:
            reader.execute("ROLLBACK")
            reader.close()
        store.clear_all()  # reader gone: completes now
        wal = path.with_name(path.name + "-wal")
        assert not wal.exists() or wal.stat().st_size == 0
        assert MARKER.encode() not in wal.read_bytes() if wal.exists() else True
        store.close()

    def test_clear_all_twice_is_stable(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("p2p:ou_u1", "om_1", text=MARKER))
        store.clear_all()
        store.clear_all()
        store.close()
        path = tmp_path / "s.kvault"
        if path.exists():
            assert MARKER.encode() not in path.read_bytes()

    def test_range_after_clear_starts_fresh(self, tmp_path):
        # After a wipe the numbering continues (controller finding 3), but
        # the new message is visible from seq 0 and reads correctly.
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("group:oc_g1", "om_1", kind="group"))
        store.clear_all()
        seq = store.append(_msg("group:oc_g1", "om_new", kind="group"))
        assert seq is not None and seq >= 1
        assert store.head("group:oc_g1") == seq
        assert len(store.range("group:oc_g1", 0)) == 1
        store.close()


class TestLastSelfSeq:
    def test_no_self_records_returns_zero(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("p2p:ou_user1", "om_1"))
        store.append(_msg("p2p:ou_user1", "om_2"))
        assert store.last_self_seq("p2p:ou_user1") == 0
        assert store.last_self_seq("p2p:ou_unknown") == 0
        store.close()

    def test_returns_last_self_seq_with_several(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("p2p:ou_user1", "om_1"))
        store.append(
            _msg("p2p:ou_user1", "om_2", text="re1", author="", self=True)
        )
        store.append(_msg("p2p:ou_user1", "om_3"))
        store.append(
            _msg("p2p:ou_user1", "om_4", text="re2", author="", self=True)
        )
        store.append(_msg("p2p:ou_user1", "om_5"))
        assert store.last_self_seq("p2p:ou_user1") == 4
        store.close()


class TestState:
    def test_state_roundtrip(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        store.set_state("bot_open_id", "ou_bot123")
        assert store.get_state("bot_open_id") == "ou_bot123"
        assert store.get_state("missing", "fallback") == "fallback"
        store.close()


class TestThreadedAccess:
    def test_concurrent_appends_do_not_lose_messages(self, tmp_path):
        import threading

        store = ChatStore(tmp_path / "s.kvault")
        n_threads, n_msgs = 4, 25
        ids = []

        def worker(idx: int) -> None:
            for i in range(n_msgs):
                seq = store.append(
                    _msg("group:oc_g1", f"om_{idx}_{i}", text="x", kind="group")
                )
                if seq is not None:
                    ids.append(seq)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads)
        assert len(ids) == n_threads * n_msgs
        assert store.head("group:oc_g1") == n_threads * n_msgs
        store.close()


class TestPlainFileFormat:
    def test_vault_is_plain_sqlite_with_content_visible(self, tmp_path):
        # Documents what the admin note says: local storage is not encrypted.
        store = ChatStore(tmp_path / "s.kvault")
        store.append(_msg("p2p:ou_u1", "om_1", text=MARKER))
        store.close()
        assert MARKER.encode() in (tmp_path / "s.kvault").read_bytes()
