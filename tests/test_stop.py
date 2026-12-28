"""「停」 in a real KT engine: the AI's turn ends, and the next turn knows that it
was stopped.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from kohaku_feishu import drawing
from tests import chat_env
from tests.chat_env import ALICE, CID, engine_in, of_role, private_chat, say, until

world = chat_env.world

NOTE = "对方发了「停」"
STOPPED = "已停下。"
IDLE = "AI 现在没有在做的事。"


def told(world) -> list[str]:
    """The plain texts the program or the AI sent them."""
    return [
        json.loads(m["content"]).get("text", "") for m in world.api.sent if m["msg_type"] == "text"
    ]


def everything(request: dict) -> str:
    return json.dumps(request["messages"], ensure_ascii=False)


async def stopped(world) -> str:
    """Say 停 and give back what they are told."""
    before = len(told(world))
    await say(world, "停")
    await until(lambda: len(told(world)) > before)
    return told(world)[-1]


class Running:
    """A private chat with its AI, shut down at the end."""

    def __init__(self, world):
        self.world = world
        self.engine = engine_in(world)

    async def __aenter__(self):
        await private_chat(self.world, self.engine)
        self.agent = self.engine.get_creature("feishu-alice").agent
        return self

    async def __aexit__(self, *exc):
        await self.engine.shutdown()

    async def next_turn(self, text: str = "现在呢") -> dict:
        seen = len(self.world.requests)
        await say(self.world, text)
        await until(lambda: len(self.world.requests) > seen)
        return self.world.requests[-1]


DRAWING = "画图请求已经发出，可能已经用掉额度。"  # noqa: RUF001
NOT_AGAIN = "不要自己重画"


class SlowPainter:
    """A drawing service that takes its time over a request."""

    def __init__(self):
        self.prompts: list[str] = []
        self.begun = asyncio.Event()

    async def generate(self, prompt: str):
        self.prompts.append(prompt)
        self.begun.set()
        await asyncio.sleep(60)


def painter_in(monkeypatch) -> SlowPainter:
    painter = SlowPainter()
    monkeypatch.setattr(drawing, "_client_for", lambda context: painter)
    drawing.save_settings(drawing.DrawingSettings(enabled=True))
    return painter


def every_call_is_answered(request: dict) -> bool:
    """A provider refuses a conversation with a tool call left open."""
    rows = request["messages"]
    asked = {c["id"] for m in rows for c in m.get("tool_calls") or []}
    return asked == {m.get("tool_call_id") for m in rows if m.get("role") == "tool"}


class TestStopWhileDrawing:
    async def test_with_drawing_on_but_nothing_being_drawn(self, world, monkeypatch):
        painter = painter_in(monkeypatch)
        async with Running(world) as ai:
            world.turns.append(30.0)
            await say(world, "想一想")
            await until(lambda: len(world.requests) == 1)
            assert await stopped(world) == STOPPED
            following = await ai.next_turn()
        assert painter.prompts == [] and NOT_AGAIN not in everything(following)

    async def test_before_the_request_went_out(self, world, monkeypatch):
        painter = painter_in(monkeypatch)
        getting = []

        async def slow_fetch(asked, slots):
            getting.append(True)
            await asyncio.sleep(60)

        monkeypatch.setattr(drawing, "_chosen", lambda *args: [])
        monkeypatch.setattr(drawing, "_fetch", slow_fetch)
        async with Running(world) as ai:
            world.turns.append([("feishu_draw", {"prompt": "a cat", "based_on": "sent"})])
            await say(world, "照这张画")
            await until(lambda: getting)
            assert await stopped(world) == STOPPED  # nothing was sent, nothing is paid
            await asyncio.sleep(2)
            assert len(world.requests) == 1 and not ai.agent.is_processing
            following = await ai.next_turn()
        assert painter.prompts == []
        assert "还没有发给画图服务" in everything(following)
        assert NOT_AGAIN in everything(following) and every_call_is_answered(following)

    async def test_no_picture_is_sent_and_the_request_is_told(self, world, monkeypatch):
        painter = painter_in(monkeypatch)
        async with Running(world) as ai:
            world.turns.append([("feishu_draw", {"prompt": "a cat"})])
            await say(world, "画只猫")
            await until(lambda: painter.prompts)
            assert await stopped(world) == STOPPED + DRAWING
            await asyncio.sleep(2)
            assert len(world.requests) == 1 and not ai.agent.is_processing
            following = await ai.next_turn()
        assert painter.prompts == ["a cat"]  # never asked again
        assert [m for m in world.api.sent if m["msg_type"] == "image"] == []
        assert DRAWING in everything(following) and NOT_AGAIN in everything(following)
        assert every_call_is_answered(following)

    async def test_a_new_conversation_says_it_too(self, world, monkeypatch):
        painter = painter_in(monkeypatch)
        async with Running(world) as ai:
            world.turns.append([("feishu_draw", {"prompt": "a cat"})])
            await say(world, "画只猫")
            await until(lambda: painter.prompts)
            before = len(told(world))
            await say(world, "新对话")
            await until(lambda: len(told(world)) > before)
            assert told(world)[-1].startswith(STOPPED + DRAWING + "已经开始新对话")
            await asyncio.sleep(2)
            assert len(world.requests) == 1
            following = await ai.next_turn()
        assert "画只猫" not in everything(following)
        assert [m for m in world.api.sent if m["msg_type"] == "image"] == []

    async def test_after_other_words_moved_the_drawing_aside(self, world, monkeypatch):
        painter = painter_in(monkeypatch)
        async with Running(world) as ai:
            world.turns.extend([[("feishu_draw", {"prompt": "a cat"})], "还在画"])
            await say(world, "画只猫")
            await until(lambda: painter.prompts)
            await say(world, "好了吗")
            await until(lambda: len(world.requests) == 2 and not ai.agent.is_processing)
            assert await stopped(world) == STOPPED + DRAWING
            await asyncio.sleep(2)
            assert len(world.requests) == 2  # its end wakes nobody
            following = await ai.next_turn()
        assert every_call_is_answered(following)


class TestWordsDuringALongTool:
    @pytest.mark.parametrize("steps", [0, 1, 2, 3, 5, 8, 50])
    async def test_they_are_read_while_it_runs(self, world, monkeypatch, steps):
        """Whatever step of the event loop they land on as the wait for it begins."""
        painter = painter_in(monkeypatch)
        async with Running(world) as ai:
            real_inject = ai.agent.inject_event

            async def inject(event):
                if "好了吗" in str(event.content):
                    await painter.begun.wait()
                    for _ in range(steps):
                        await asyncio.sleep(0)
                await real_inject(event)

            monkeypatch.setattr(ai.agent, "inject_event", inject)
            world.turns.extend([[("feishu_draw", {"prompt": "a cat"})], "还在画"])
            await say(world, "画只猫")
            await until(lambda: world.requests)
            await say(world, "好了吗")
            await until(lambda: len(world.requests) == 2, 10)
            assert painter.prompts == ["a cat"]
            assert "好了吗" in everything(world.requests[-1])


class TestStop:
    async def test_while_the_ai_thinks(self, world):
        async with Running(world) as ai:
            world.turns.append(30.0)
            await say(world, "想一想")
            await until(lambda: len(world.requests) == 1)
            assert await stopped(world) == STOPPED
            assert not ai.agent.is_processing
            following = await ai.next_turn()
        assert "想完了" not in told(world)
        assert NOTE in everything(following) and "现在呢" in everything(following)
        # the word itself is the program's
        assert not any("]: 停" in text for text in of_role(following, "user"))

    async def test_what_was_waiting_behind_the_turn_is_still_handled(self, world):
        async with Running(world) as ai:
            world.turns.append(30.0)
            await say(world, "想一想")
            await until(lambda: len(world.requests) == 1)
            await say(world, "顺便一句")
            await stopped(world)
            await until(lambda: "顺便一句" in everything(world.requests[-1]))
            await until(lambda: not ai.agent.is_processing)
        assert "想完了" not in told(world)

    async def test_with_nothing_going_on(self, world):
        async with Running(world):
            assert await stopped(world) == IDLE
            await asyncio.sleep(2)
        assert world.requests == []

    async def test_said_twice(self, world):
        async with Running(world):
            world.turns.append(30.0)
            await say(world, "想一想")
            await until(lambda: len(world.requests) == 1)
            assert await stopped(world) == STOPPED
            assert await stopped(world) == IDLE

    async def test_the_record_of_it_is_the_programs(self, world):
        async with Running(world):
            await stopped(world)
        (mine,) = [m for m in world.hub.store.range(CID, 0) if m.get("self")]
        assert mine.get("program") is True
        (theirs,) = [m for m in world.hub.store.range(CID, 0) if not m.get("self")]
        assert theirs["consumed"] is True and theirs["author"] == ALICE

    async def test_in_a_group_it_is_an_ordinary_message(self, world):
        world.settings.allow_chat("oc_group")
        await say(world, "@_user_1 停", group="oc_group")
        await asyncio.sleep(0.5)
        assert told(world) == []
        record = world.hub.store.range("group:oc_group", 0)[-1]
        assert not record.get("consumed")

    async def test_other_words_are_not_it(self, world):
        async with Running(world):
            for text in ("停？", "别停", "先停一下"):  # noqa: RUF001
                seen = len(world.requests)
                await say(world, text)
                await until(lambda seen=seen: len(world.requests) > seen)
                assert text in everything(world.requests[-1])
        assert STOPPED not in told(world) and IDLE not in told(world)
