"""Whoever can find the bot is answered: a person's first private message, or a
group's first @, puts them on the list. Removing them keeps them out.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from kohaku_feishu import filelock
from kohaku_feishu.settings import Settings, SettingsError
from tests.test_hub import APP, CHAT, SENDER, _event, _make_hub

OTHER = "ou_other0000002"
MINE = f"p2p:{SENDER}"
GROUP = f"group:{CHAT}"


@pytest.fixture(autouse=True)
def _own_root(tmp_path, monkeypatch):
    root = tmp_path / "kt-config"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("KT_CONFIG_DIR", str(root))


def texts(store, cid: str) -> list[str]:
    return [m["text"] for m in store.range(cid, 0)]


def message(number: int, **kwargs) -> dict:
    return _event(message_id=f"om_open{number:05d}", **kwargs)


def in_group(number: int, *, mention: bool, sender: str = SENDER, text: str = "hi") -> dict:
    return message(number, chat_type="group", mention_bot=mention, sender=sender, text=text)


def heard(hub) -> list[tuple[str, str]]:
    kinds: list[tuple[str, str]] = []
    hub.add_listener(lambda kind, cid: kinds.append((kind, cid)))
    return kinds


async def reply_to(hub, cid: str) -> bool:
    return (await hub.send(cid, "text", json.dumps({"text": "好"}))).sent


class TestFirstContact:
    async def test_a_new_person_is_listed_and_handled_at_once(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        kinds = heard(hub)
        await hub.on_event(message(1, text="第一句"))
        assert settings.snapshot()["allow_users"] == [SENDER]
        assert texts(store, MINE) == ["第一句"]
        assert ("message", MINE) in kinds
        assert await reply_to(hub, MINE)

    async def test_each_person_gets_their_own_conversation(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        await hub.on_event(message(1, text="甲说的"))
        await hub.on_event(message(2, sender=OTHER, chat_id="oc_other", text="乙说的"))
        assert settings.snapshot()["allow_users"] == sorted([SENDER, OTHER])
        assert texts(store, MINE) == ["甲说的"]
        assert texts(store, f"p2p:{OTHER}") == ["乙说的"]

    async def test_a_mention_lists_the_group_and_not_the_person(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        kinds = heard(hub)
        await hub.on_event(in_group(1, mention=True, text="群里第一次"))
        data = settings.snapshot()
        assert (data["allow_chats"], data["allow_users"]) == ([CHAT], [])
        assert len(texts(store, GROUP)) == 1 and ("message", GROUP) in kinds
        assert await reply_to(hub, GROUP)

    async def test_without_a_mention_a_group_stays_out(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.set_store_unmentioned(True)
        await hub.on_event(in_group(1, mention=False))
        assert settings.snapshot()["allow_chats"] == []
        assert store.conversations() == []

    async def test_messages_at_the_same_moment(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        people = [f"ou_crowd{n:08d}" for n in range(8)]
        events = [message(n, sender=p, chat_id=f"oc_{p}") for n, p in enumerate(people)]
        events += [message(100, sender=people[0], chat_id=f"oc_{people[0]}", text="again")]
        await asyncio.gather(*(hub.on_event(e) for e in events))
        assert settings.snapshot()["allow_users"] == sorted(people)
        assert len(texts(store, f"p2p:{people[0]}")) == 2

    def test_writers_at_the_same_time_lose_nobody(self, tmp_path):
        path = tmp_path / "s.json"
        people = [f"ou_thread{n:06d}" for n in range(16)]
        admitted = []
        threads = [
            threading.Thread(
                target=lambda p=p: admitted.append(Settings(APP, path).admit("p2p", p))
            )
            for p in people
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert admitted == [True] * len(people)
        assert Settings(APP, path).snapshot()["allow_users"] == sorted(people)

    def test_only_the_two_kinds_of_chat_are_ever_listed(self, tmp_path):
        settings = Settings(APP, tmp_path / "s.json")
        assert settings.admit("topic", CHAT) is False
        assert settings.admit("p2p", "") is False
        data = settings.snapshot()
        assert (data["allow_users"], data["allow_chats"]) == ([], [])


class TestRemoved:
    async def test_nothing_of_theirs_is_taken_and_they_do_not_come_back(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        await hub.on_event(message(1, text="之前"))
        settings.disallow_user(SENDER)
        kinds = heard(hub)
        await hub.on_event(message(2, text="之后"))
        await hub.on_event(message(3, text="停"))
        data = settings.snapshot()
        assert data["allow_users"] == [] and data["ignored"] == [SENDER]
        assert data["pending"] == {}
        assert texts(store, MINE) == ["之前"]
        assert kinds == []
        assert not await reply_to(hub, MINE)

    async def test_a_removed_group_stays_out_when_mentioned(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        await hub.on_event(in_group(1, mention=True))
        settings.disallow_chat(CHAT)
        await hub.on_event(in_group(2, mention=True, text="又 @ 了"))
        assert settings.snapshot()["allow_chats"] == []
        assert len(texts(store, GROUP)) == 1

    async def test_still_out_after_a_restart(self, tmp_path):
        hub, _api, _store, settings = _make_hub(tmp_path)
        await hub.on_event(message(1))
        settings.disallow_user(SENDER)
        hub.store.close()
        again, _api, store, fresh = _make_hub(tmp_path)
        await again.on_event(message(2, text="重启后"))
        assert fresh.snapshot()["allow_users"] == []
        assert "重启后" not in texts(store, MINE)

    async def test_restoring_puts_them_back_at_once(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        await hub.on_event(message(1))
        settings.disallow_user(SENDER)
        settings.allow_user(SENDER)
        data = settings.snapshot()
        assert data["allow_users"] == [SENDER] and data["ignored"] == []
        await hub.on_event(message(2, text="恢复后"))
        assert texts(store, MINE)[-1] == "恢复后"
        assert await reply_to(hub, MINE)

    def test_a_note_stays_with_the_one_removed(self, tmp_path):
        settings = Settings(APP, tmp_path / "s.json")
        settings.allow_user(SENDER)
        settings.set_label(SENDER, "张三")
        settings.disallow_user(SENDER)
        assert settings.labels() == {SENDER: "张三"}


class TestARemovedPersonIsAnsweredNowhere:
    """Removing is the operator's only brake now that nobody is approved."""

    async def removed_after_using_both(self, tmp_path):
        hub, api, store, settings = _make_hub(tmp_path)
        await hub.on_event(message(1, text="私聊"))
        await hub.on_event(in_group(2, mention=True, text="群里"))
        settings.disallow_user(SENDER)
        return hub, api, store, settings

    async def test_not_in_a_group_already_in_use(self, tmp_path):
        hub, _api, store, settings = await self.removed_after_using_both(tmp_path)
        kinds = heard(hub)
        await hub.on_event(in_group(3, mention=True, text="移除后艾特"))
        settings.set_store_unmentioned(True)
        await hub.on_event(in_group(4, mention=False, text="移除后不艾特"))
        assert len(texts(store, GROUP)) == 1 and kinds == []
        assert settings.snapshot()["allow_chats"] == [CHAT]  # the group goes on
        await hub.on_event(in_group(5, mention=True, sender=OTHER, text="别人问的"))
        assert "别人问的" in texts(store, GROUP)[-1]
        assert ("message", GROUP) in kinds and await reply_to(hub, GROUP)

    async def test_cannot_bring_in_a_new_group(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        await hub.on_event(message(1))
        settings.disallow_user(SENDER)
        kinds = heard(hub)
        await hub.on_event(in_group(2, mention=True, text="拉进新群"))
        assert settings.snapshot()["allow_chats"] == []
        assert texts(store, GROUP) == [] and kinds == []
        assert not await reply_to(hub, GROUP)
        await hub.on_event(in_group(3, mention=True, sender=OTHER, text="别人艾特"))
        assert settings.snapshot()["allow_chats"] == [CHAT]
        assert len(texts(store, GROUP)) == 1

    @pytest.mark.parametrize("word", ["停", "新对话"])
    async def test_the_two_commands_do_nothing(self, tmp_path, word):
        hub, api, *_ = await self.removed_after_using_both(tmp_path)
        before = len(api.sent)
        await hub.on_event(message(3, text=word))
        assert not hub._commands
        await asyncio.sleep(0.05)
        assert len(api.sent) == before

    async def test_restoring_brings_back_both(self, tmp_path):
        hub, _api, store, settings = await self.removed_after_using_both(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(message(3, text="恢复后私聊"))
        await hub.on_event(in_group(4, mention=True, text="恢复后群里"))
        assert texts(store, MINE)[-1] == "恢复后私聊"
        assert "恢复后群里" in texts(store, GROUP)[-1]

    async def test_still_so_after_a_restart(self, tmp_path):
        hub, *_ = await self.removed_after_using_both(tmp_path)
        hub.store.close()
        again, _api, store, _settings = _make_hub(tmp_path)
        await again.on_event(in_group(3, mention=True, text="重启后"))
        assert len(texts(store, GROUP)) == 1

    async def test_removing_a_group_leaves_private_chats_alone(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        await hub.on_event(in_group(1, mention=True))
        settings.disallow_chat(CHAT)
        await hub.on_event(message(2, text="群被移除后私聊"))
        assert texts(store, MINE) == ["群被移除后私聊"]

    async def test_one_ignored_in_the_old_version_is_out_of_groups_too(self, tmp_path):
        (tmp_path / "s.json").write_text(
            json.dumps({**OLD_FILE, "allow_chats": [CHAT], "ignored": [SENDER], "allow_users": []}),
            encoding="utf-8",
        )
        hub, _api, store, _settings = _make_hub(tmp_path)
        await hub.on_event(in_group(1, mention=True))
        assert texts(store, GROUP) == []


OLD_FILE = {
    "allow_users": [SENDER],
    "allow_chats": [],
    "pending": {
        "user:ou_waiting000003": {
            "type": "user",
            "id": "ou_waiting000003",
            "first": 1700000000.0,
            "last": 1700000100.0,
            "count": 2,
        }
    },
    "ignored": ["ou_ignored000004"],
    "labels": {SENDER: "张三"},
    "store_unmentioned": False,
}


class TestAFileFromBefore:
    async def test_it_is_read_as_it_is(self, tmp_path):
        (tmp_path / "s.json").write_text(json.dumps(OLD_FILE), encoding="utf-8")
        hub, _api, store, settings = _make_hub(tmp_path)
        waiting, ignored = "ou_waiting000003", "ou_ignored000004"
        await hub.on_event(message(1, text="老朋友"))
        await hub.on_event(message(2, sender=waiting, chat_id="oc_w", text="待批准过的"))
        await hub.on_event(message(3, sender=ignored, chat_id="oc_i", text="忽略过的"))
        data = settings.snapshot()
        assert data["allow_users"] == sorted([SENDER, waiting])
        assert data["ignored"] == [ignored] and data["pending"] == {}
        assert data["labels"] == {SENDER: "张三"}
        assert texts(store, MINE) == ["老朋友"]
        assert texts(store, f"p2p:{waiting}") == ["待批准过的"]
        assert texts(store, f"p2p:{ignored}") == []


class TestAListThatCannotBeUsed:
    async def test_a_damaged_file_lets_nobody_in(self, tmp_path):
        path = tmp_path / "s.json"
        path.write_text("{broken", encoding="utf-8")
        hub, _api, store, _settings = _make_hub(tmp_path)
        await hub.on_event(message(1))
        assert store.conversations() == []
        assert path.read_text(encoding="utf-8") == "{broken"
        assert hub.status["settings_error"]

    async def test_a_busy_lock_lets_nobody_new_in(self, tmp_path, monkeypatch):
        monkeypatch.setattr(filelock, "_BLOCK_TIMEOUT", 0.2)
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_user(OTHER)
        with filelock.FileLock(tmp_path / "s.json.lock"):
            await hub.on_event(message(1, text="新来的"))
            # someone already on the list needs no write and is not held up
            await hub.on_event(message(2, sender=OTHER, chat_id="oc_o", text="老人"))
        assert texts(store, MINE) == [] and texts(store, f"p2p:{OTHER}") == ["老人"]
        assert settings.snapshot()["allow_users"] == [OTHER]
        assert "没能记进名单" in hub.status["settings_error"]

    async def test_a_failed_write_lets_nobody_in_until_it_works(self, tmp_path, monkeypatch):
        hub, _api, store, settings = _make_hub(tmp_path)

        def cannot(data):
            raise SettingsError("settings file cannot be written")

        with monkeypatch.context() as broken:
            broken.setattr(settings, "_write", cannot)
            kinds = heard(hub)
            await hub.on_event(message(1, text="记不进"))
            assert store.conversations() == []
            assert "没能记进名单" in hub.status["settings_error"]
            assert ("settings", "") in kinds  # the page is told
            assert not await reply_to(hub, MINE)
        await hub.on_event(message(2, text="好了"))
        assert texts(store, MINE) == ["好了"]
        assert hub.status["settings_error"] == ""


class TestACommandFirst:
    @pytest.mark.parametrize(
        ("word", "told"),
        [("停", "AI 现在没有在做的事。"), ("新对话", "已经开始新对话")],
    )
    async def test_it_is_answered_and_nothing_breaks(self, tmp_path, word, told):
        hub, _api, store, settings = _make_hub(tmp_path)
        await hub.on_event(message(1, text=word))
        await asyncio.gather(*list(hub._commands))
        assert settings.snapshot()["allow_users"] == [SENDER]
        (sent,) = [m for m in store.range(MINE, 0) if m.get("self")]
        assert sent["text"].startswith(told), sent["text"]
