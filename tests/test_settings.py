"""Settings tests: the two lists, fail-closed reads, toggles."""

from __future__ import annotations

import json
import threading
import time

import pytest

from kohaku_feishu.settings import Settings, SettingsError, SettingsUnavailable

APP = "cli_settingsapp1"


def _p2p(sender="ou_user0001"):
    return {"chat_type": "p2p", "sender_id": sender, "chat_id": "oc_single123"}


def _group(chat="oc_groupchat01"):
    return {"chat_type": "group", "sender_id": "ou_somebody002", "chat_id": chat}


class TestDefaultDeny:
    def test_empty_settings_denies_everyone(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        assert s.is_allowed(_p2p()) is False
        assert s.is_allowed(_group()) is False
        assert s.last_error is None  # not an error, just empty

    def test_p2p_checks_sender_group_checks_chat(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.allow_user("ou_user0001")
        s.allow_chat("oc_groupchat01")
        assert s.is_allowed(_p2p("ou_user0001")) is True
        assert s.is_allowed(_p2p("ou_user0002")) is False
        # Anyone in an allowed group is allowed.
        assert s.is_allowed(_group()) is True
        assert s.is_allowed(_group("oc_othergroup9")) is False
        # A p2p record never matches the group list and vice versa.
        assert s.is_allowed(
            {"chat_type": "p2p", "sender_id": "oc_groupchat01", "chat_id": "x"}
        ) is False

    def test_unknown_chat_type_denied(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        assert s.is_allowed({"chat_type": "weird", "sender_id": "a", "chat_id": "b"}) is False


class TestFailClosed:
    def test_missing_file_is_not_allowed_without_error(self, tmp_path):
        s = Settings(APP, tmp_path / "nope.json")
        assert s.is_allowed(_p2p()) is False
        assert s.last_error is None

    def test_invalid_utf8_denies_and_reports(self, tmp_path):
        # Controller finding 6: not-UTF-8 bytes must read as "not allowed",
        # not raise UnicodeDecodeError.
        path = tmp_path / f"{APP}.json"
        path.write_bytes(b'{"allow_users": ["\xff\xfe"]}')
        s = Settings(APP, path)
        assert s.is_allowed(_p2p()) is False
        assert s.last_error is not None
        assert "UTF-8" in s.last_error.reason

    def test_string_boolean_is_rejected(self, tmp_path):
        # Controller finding 7: "false" (string) must not coerce to True.
        path = tmp_path / f"{APP}.json"
        path.write_text(
            json.dumps({
                "allow_users": [], "allow_chats": [], "pending": {},
                "ignored": [], "labels": {},
                "store_unmentioned": "false",
            }),
            encoding="utf-8",
        )
        s = Settings(APP, path)
        assert s.store_unmentioned() is False  # fail-closed, with a reason
        assert s.last_error is not None

    def test_non_bool_store_unmentioned_reports_error(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        path.write_text(
            json.dumps({
                "allow_users": [], "allow_chats": [], "pending": {},
                "ignored": [], "labels": {}, "store_unmentioned": 1,
            }),
            encoding="utf-8",
        )
        s = Settings(APP, path)
        assert s.store_unmentioned() is False
        assert s.last_error is not None

    def test_non_string_list_items_rejected(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        path.write_text(
            json.dumps({
                "allow_users": [123, "ou_ok00000001"], "allow_chats": [],
                "pending": {}, "ignored": [], "labels": {},
                "store_unmentioned": False,
            }),
            encoding="utf-8",
        )
        s = Settings(APP, path)
        assert s.is_allowed(_p2p("ou_ok00000001")) is False
        assert s.last_error is not None

    def test_corrupt_json_denies_and_reports(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        path.write_text("{corrupt", encoding="utf-8")
        s = Settings(APP, path)
        assert s.is_allowed(_p2p()) is False
        assert isinstance(s.last_error, SettingsUnavailable)
        assert s.last_error.reason  # displayable

    def test_wrong_field_types_denies_and_reports(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        path.write_text(
            json.dumps({"allow_users": "not-a-list", "allow_chats": [],
                        "pending": {}, "ignored": [], "store_unmentioned": False}),
            encoding="utf-8",
        )
        s = Settings(APP, path)
        assert s.is_allowed(_p2p()) is False
        assert s.last_error is not None

    def test_missing_keys_denies(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        path.write_text(json.dumps({"allow_users": []}), encoding="utf-8")
        s = Settings(APP, path)
        assert s.is_allowed(_group()) is False
        assert s.last_error is not None

    def test_corrupt_file_is_never_overwritten(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        bad = "{corrupt"
        path.write_text(bad, encoding="utf-8")
        s = Settings(APP, path)
        with pytest.raises(SettingsUnavailable):
            s.allow_user("ou_user0001")
        assert path.read_text(encoding="utf-8") == bad  # untouched
        with pytest.raises(SettingsUnavailable):
            s.set_store_unmentioned(True)
        assert path.read_text(encoding="utf-8") == bad

    def test_store_unmentioned_reads_false_when_corrupt(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        path.write_text("{corrupt", encoding="utf-8")
        s = Settings(APP, path)
        assert s.store_unmentioned() is False  # not the default: fail-closed
        assert s.last_error is not None


def old_queue(tmp_path, **pending) -> Settings:
    """A file as 0.2.0 left it, with these ids waiting for approval."""
    path = tmp_path / f"{APP}.json"
    path.write_text(
        json.dumps({
            "allow_users": [], "allow_chats": [], "ignored": [], "labels": {},
            "store_unmentioned": False,
            "pending": {
                f"{kind}:{ident}": {
                    "type": kind, "id": ident, "first": last, "last": last, "count": 1,
                }
                for ident, last in pending.items()
                for kind in ["chat" if ident.startswith("oc_") else "user"]
            },
        }),
        encoding="utf-8",
    )
    return Settings(APP, path)


class TestAdmit:
    def test_it_lists_once_and_answers_yes(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        assert s.admit("p2p", "ou_user0001") is True
        stamp = s.path.stat().st_mtime_ns
        assert s.admit("p2p", "ou_user0001") is True
        assert s.path.stat().st_mtime_ns == stamp  # nothing to write
        assert s.admit("group", "oc_groupchat01") is True
        assert s.is_allowed(_p2p()) and s.is_allowed(_group())

    def test_a_removed_one_is_refused_until_restored(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        for kind, ident in [("p2p", "ou_user0001"), ("group", "oc_groupchat01")]:
            s.admit(kind, ident)
        s.disallow_user("ou_user0001")
        s.disallow_chat("oc_groupchat01")
        assert s.ignored_ids() == ["oc_groupchat01", "ou_user0001"]
        assert s.admit("p2p", "ou_user0001") is False
        assert s.admit("group", "oc_groupchat01") is False
        assert not s.is_allowed(_p2p()) and not s.is_allowed(_group())
        s.allow_user("ou_user0001")
        s.allow_chat("oc_groupchat01")
        assert s.ignored_ids() == []
        assert s.is_allowed(_p2p()) and s.is_allowed(_group())

    def test_removing_what_is_not_listed_marks_nobody(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.disallow_user("ou_user0001")
        assert s.ignored_ids() == []

    def test_a_corrupt_file_admits_nobody(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        path.write_text("{corrupt", encoding="utf-8")
        with pytest.raises(SettingsUnavailable):
            Settings(APP, path).admit("p2p", "ou_user0001")
        assert path.read_text(encoding="utf-8") == "{corrupt"


class TestAQueueFromBefore:
    def test_admitting_takes_the_entry_out(self, tmp_path):
        s = old_queue(tmp_path, ou_user0001=1.0, oc_groupchat01=2.0)
        assert s.is_allowed(_p2p()) is False  # queued is not listed
        assert s.admit("p2p", "ou_user0001") is True
        assert [r["id"] for r in s.pending()] == ["oc_groupchat01"]
        assert s.admit("group", "oc_groupchat01") is True
        assert s.pending() == []

    def test_it_is_listed_most_recent_first(self, tmp_path):
        s = old_queue(tmp_path, ou_aaaaaa0001=10.0, ou_bbbbbb0002=50.0, ou_cccccc0003=20.0)
        assert [r["id"] for r in s.pending()] == [
            "ou_bbbbbb0002",
            "ou_cccccc0003",
            "ou_aaaaaa0001",
        ]


class TestConcurrentReadWrite:
    def test_reader_never_misjudges_during_concurrent_writes(self, tmp_path):
        # Controller finding 8: on Windows a reader can collide with the
        # writer's atomic replace; the reader must retry and never report
        # an allowed user as "not allowed".

        path = tmp_path / f"{APP}.json"
        s = Settings(APP, path)
        s.allow_user("ou_target0001")
        misjudged: list[bool] = []
        errors: list[Exception] = []
        stop = threading.Event()

        def writer() -> None:
            i = 0
            while not stop.is_set():
                s.allow_user(f"ou_filler{i:06d}")
                i += 1

        def reader() -> None:
            while not stop.is_set():
                try:
                    if not s.is_allowed(_p2p("ou_target0001")):
                        misjudged.append(True)
                except Exception as exc:
                    errors.append(exc)

        threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
        for t in threads:
            t.start()
        time.sleep(0.8)
        stop.set()
        for t in threads:
            t.join(timeout=30)
        assert not any(t.is_alive() for t in threads)
        assert errors == []
        assert misjudged == []


class TestLabels:
    def test_set_and_read_labels(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.allow_user("ou_user0001")
        s.set_label("ou_user0001", "张三")
        s.allow_chat("oc_groupchat01")
        s.set_label("oc_groupchat01", "测试群")
        assert s.labels() == {"ou_user0001": "张三", "oc_groupchat01": "测试群"}

    def test_label_overwrites_and_empty_removes(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.allow_user("ou_user0001")
        s.set_label("ou_user0001", "张三")
        s.set_label("ou_user0001", "老张")
        assert s.labels() == {"ou_user0001": "老张"}
        s.set_label("ou_user0001", "")
        assert s.labels() == {}

    def test_label_length_limit(self, tmp_path):
        from kohaku_feishu.settings import MAX_LABEL_CHARS

        s = Settings(APP, tmp_path / f"{APP}.json")
        with pytest.raises(SettingsError, match="40"):
            s.set_label("ou_user0001", "长" * (MAX_LABEL_CHARS + 1))

    def test_a_removed_one_keeps_its_label(self, tmp_path):
        """So the operator can still tell whom to restore."""
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.allow_user("ou_user0001")
        s.set_label("ou_user0001", "张三")
        s.disallow_user("ou_user0001")
        assert s.labels() == {"ou_user0001": "张三"}
        s.allow_chat("oc_groupchat01")
        s.set_label("oc_groupchat01", "测试群")
        s.disallow_chat("oc_groupchat01")
        assert s.labels()["oc_groupchat01"] == "测试群"

    def test_label_survives_external_read(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.allow_user("ou_user0001")
        s.set_label("ou_user0001", "张三")
        again = Settings(APP, s.path)
        assert again.labels()["ou_user0001"] == "张三"


class TestToggle:
    def test_store_unmentioned_is_on_until_switched_off(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        assert s.store_unmentioned() is True
        s.set_store_unmentioned(False)
        assert s.store_unmentioned() is False
        s.allow_user("ou_user0001")  # what an earlier version left off stays off
        assert Settings(APP, s.path).store_unmentioned() is False
        s.set_store_unmentioned(True)
        assert s.store_unmentioned() is True

    def test_idempotent_writes_do_not_rewrite_file(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.set_store_unmentioned(False)
        stamp = s.path.stat().st_mtime_ns
        s.set_store_unmentioned(False)  # no change → no write
        s.allow_user("ou_user0001")
        s.allow_user("ou_user0001")  # no change → no write
        assert s.path.stat().st_mtime_ns != stamp  # only real changes touch disk


class TestExternalVisibility:
    def test_external_edit_is_visible(self, tmp_path):
        s = Settings(APP, tmp_path / f"{APP}.json")
        s.allow_user("ou_user0001")
        # An external process edits the file.
        data = json.loads(s.path.read_text(encoding="utf-8"))
        data["allow_users"].append("ou_external01")
        s.path.write_text(json.dumps(data), encoding="utf-8")
        assert s.is_allowed(_p2p("ou_external01")) is True

    def test_two_settings_objects_share_state(self, tmp_path):
        path = tmp_path / f"{APP}.json"
        a, b = Settings(APP, path), Settings(APP, path)
        a.allow_chat("oc_groupchat01")
        assert b.is_allowed(_group()) is True
        b.admit("p2p", "ou_user0001")
        assert a.is_allowed(_p2p()) is True

    def test_threaded_mutations_do_not_lose_writes(self, tmp_path):

        path = tmp_path / f"{APP}.json"
        s = Settings(APP, path)
        users = [f"ou_user{i:04d}" for i in range(12)]

        def worker(uid: str) -> None:
            for _ in range(5):
                s.allow_user(uid)

        threads = [threading.Thread(target=worker, args=(u,)) for u in users]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads)
        stored = set(s.snapshot()["allow_users"])
        assert stored == set(users)
