"""「新对话」: the AI of that private chat forgets, as after KT's ``/clear``."""

from __future__ import annotations

import asyncio

from tests import chat_env
from tests.chat_env import ALICE, of_role, say, until
from tests.test_stop import STOPPED, Running, everything, told

world = chat_env.world

FRESH = (
    "已经开始新对话，之前聊的 AI 不记得了。"  # noqa: RUF001
    "要用到以前的内容，把那条消息引用或转发给我就行。"  # noqa: RUF001
)
UNREADABLE = "更早的内容在本人开始新对话之前，看不到"  # noqa: RUF001


async def anew(world) -> str:
    before = len(told(world))
    await say(world, "新对话")
    await until(lambda: len(told(world)) > before)
    return told(world)[-1]


async def chatted(ai, world, text: str = "记住暗号是西瓜") -> None:
    await ai.next_turn(text)
    await until(lambda: not ai.agent.is_processing)


async def history(ai, **args) -> str:
    """What the AI gets when it reads the chat's history with these arguments."""
    world = ai.world
    world.turns.extend([[("feishu_history", args)], "看完了"])
    seen = len(world.requests)
    await say(world, "翻一下记录")
    await until(lambda: len(world.requests) == seen + 2 and not ai.agent.is_processing)
    return of_role(world.requests[-1], "tool")[-1]


async def resumed(world) -> Running:
    """The session saved before, opened again."""
    (saved,) = (world.path / "sessions").glob("*.kohakutr")
    ai = Running(world)
    await ai.engine.adopt_session(str(saved), pwd=str(world.path / "work"))
    ai.agent = ai.engine.get_creature("feishu-alice").agent
    return ai


class TestHistoryAfterIt:
    async def test_before_any_it_reaches_everything(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
            got = await history(ai, limit=50)
        assert "西瓜" in got and UNREADABLE not in got, got

    async def test_it_reaches_back_only_to_the_new_conversation(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
            await anew(world)
            got = await history(ai, limit=50)
        assert "西瓜" not in got, got
        assert "翻一下记录" in got and UNREADABLE in got, got

    async def test_asking_for_earlier_gets_no_further(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
            await anew(world)
            got = await history(ai, before="m2")
        assert "西瓜" not in got and UNREADABLE in got, got

    async def test_the_same_after_a_restart(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
            await anew(world)
        ai = await resumed(world)
        try:
            got = await history(ai, limit=50)
        finally:
            await ai.engine.shutdown()
        assert "西瓜" not in got and UNREADABLE in got, got

    async def test_the_second_one_moves_the_line_again(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
            await anew(world)
            await chatted(ai, world, "又一个暗号是香蕉")
            await anew(world)
            got = await history(ai, limit=50)
        assert "西瓜" not in got and "香蕉" not in got and UNREADABLE in got, got

    async def test_an_old_message_they_quote_is_given_whole(self, world):
        long = "暗号开头，" + "中间是很长的一段话。" * 20 + "最后一句是西瓜"  # noqa: RUF001
        async with Running(world) as ai:
            seen = len(world.requests)
            old = await say(world, long)
            await until(lambda: len(world.requests) > seen and not ai.agent.is_processing)
            await anew(world)
            seen = len(world.requests)
            await say(world, "这条说的是什么", quote=old)
            await until(lambda: len(world.requests) > seen)
            following = world.requests[-1]
        assert "最后一句是西瓜" in everything(following)


class TestNewChat:
    async def test_it_forgets_what_was_said(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
            assert await anew(world) == FRESH
            await asyncio.sleep(2)
            assert len(world.requests) == 1  # the word wakes nobody
            following = await ai.next_turn("暗号是什么")
        assert "西瓜" not in everything(following)
        assert "暗号是什么" in everything(following)
        assert "新对话" not in str([m for m in following["messages"] if m["role"] == "user"])

    async def test_still_forgotten_after_a_restart(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
            await anew(world)
        ai = await resumed(world)
        try:
            following = await ai.next_turn("之后")
        finally:
            await ai.engine.shutdown()
        assert "西瓜" not in everything(following) and "之后" in everything(following)

    async def test_said_while_no_ai_is_running(self, world):
        async with Running(world) as ai:
            await chatted(ai, world)
        assert await anew(world) == FRESH
        ai = await resumed(world)
        try:
            following = await ai.next_turn("之后")
        finally:
            await ai.engine.shutdown()
        assert "西瓜" not in everything(following) and "之后" in everything(following)

    async def test_what_arrived_before_an_ai_existed_stays_behind(self, world):
        await say(world, "旧消息西瓜")
        assert await anew(world) == FRESH
        async with Running(world) as ai:
            following = await ai.next_turn("新的一句")
        assert "西瓜" not in everything(following)

    async def test_while_the_ai_thinks(self, world):
        async with Running(world) as ai:
            world.turns.append(30.0)
            await say(world, "想想西瓜")
            await until(lambda: len(world.requests) == 1)
            assert await anew(world) == STOPPED + FRESH
            assert not ai.agent.is_processing
            following = await ai.next_turn("之后")
        assert "想完了" not in told(world)
        assert "西瓜" not in everything(following)

    async def test_in_a_group_it_is_an_ordinary_message(self, world):
        world.settings.allow_chat("oc_group")
        await say(world, "@_user_1 新对话", group="oc_group")
        await asyncio.sleep(0.5)
        assert told(world) == []
        record = world.hub.store.range("group:oc_group", 0)[-1]
        assert not record.get("consumed") and ALICE == record["author"]
