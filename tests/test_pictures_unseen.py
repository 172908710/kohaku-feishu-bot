"""A picture a colleague sends, and a model that cannot see: it is taken out of
the conversation again and they are told, so that the chat is not stuck.
"""

from __future__ import annotations

import asyncio
import base64
import json

from tests import chat_env
from tests.chat_env import CID, say, until
from tests.test_stop import Running, everything, told

world = chat_env.world

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
BLIND = "Error code: 400 - unknown variant `image_url`, expected `text`"
SORRY = "没能交给 AI 看"


class Refused400(Exception):
    status_code = 400


def pictures(messages: list[dict]) -> list[str]:
    return [
        part["image_url"]["url"]
        for message in messages
        if isinstance(message.get("content"), list)
        for part in message["content"]
        if part.get("type") == "image_url"
    ]


def blind(world) -> None:
    world.failure = lambda rows: Refused400(BLIND) if pictures(rows) else None


def having_pictures(world) -> None:
    async def download(message_id, file_key, **kwargs):
        return PNG

    world.api.download_resource = download


async def send_picture(world, **kwargs) -> str:
    return await say(world, kind="image", content={"image_key": "img_one"}, **kwargs)


def sorry(world) -> list[str]:
    return [text for text in told(world) if SORRY in text]


class TestAModelThatSees:
    async def test_it_gets_the_picture(self, world):
        having_pictures(world)
        async with Running(world) as ai:
            await send_picture(world)
            await until(lambda: world.requests)
            await until(lambda: not ai.agent.is_processing)
        assert len(pictures(world.requests[0]["messages"])) == 1
        assert sorry(world) == []


    async def test_it_keeps_it_when_only_a_summary_failed(self, world):
        having_pictures(world)
        async with Running(world) as ai:
            world.turns.append(1.0)  # it still thinks about the picture
            await send_picture(world)
            await until(lambda: world.requests)
            ai.agent.output_router.notify_activity(
                "processing_error",
                "[CompactError] Summarization failed, the context is unchanged",
                metadata={"error_type": "CompactError"},
            )
            await until(lambda: not ai.agent.is_processing)
            await say(world, "看到了吗")
            await until(lambda: len(world.requests) > 1)
        assert len(pictures(world.requests[-1]["messages"])) == 1
        assert sorry(world) == []


class TestWhatItWasSentCannotBeSentOn:
    async def test_not_now_and_not_after_a_restart(self, world):
        having_pictures(world)
        send = [("feishu_send", {"images": "latest"})]

        async def refused(ai) -> str:
            seen = len(world.requests)
            world.turns.extend([send, "好"])
            await say(world, "发回来")
            await until(lambda: len(world.requests) >= seen + 2 and not ai.agent.is_processing)
            return str(world.requests[-1]["messages"][-1]["content"])

        async with Running(world) as ai:
            await send_picture(world)
            await until(lambda: world.requests and not ai.agent.is_processing)
            assert "NOT SENT" in await refused(ai)
        (saved,) = (world.path / "sessions").glob("*.kohakutr")
        ai = Running(world)
        try:
            await ai.engine.adopt_session(str(saved), pwd=str(world.path / "work"))
            ai.agent = ai.engine.get_creature("feishu-alice").agent
            assert "NOT SENT" in await refused(ai)
        finally:
            await ai.engine.shutdown()
        assert [m for m in world.api.sent if m["msg_type"] == "image"] == []


class TestAModelThatCannotSee:
    async def test_they_are_told_and_the_chat_goes_on(self, world):
        having_pictures(world)
        blind(world)
        async with Running(world) as ai:
            await send_picture(world)
            await until(lambda: sorry(world))
            await until(lambda: not ai.agent.is_processing)
            following = await ai.next_turn("那就算了")
            await until(lambda: not ai.agent.is_processing)
        assert pictures(following["messages"]) == []
        assert "那就算了" in everything(following)
        assert len(sorry(world)) == 1
        (mine,) = [m for m in world.hub.store.range(CID, 0) if SORRY in str(m.get("text"))]
        assert mine.get("program") is True

    async def test_a_timeout_is_not_told_as_a_refusal(self, world):
        """A picture never seen is taken out whatever failed, so the words must
        hold for a service that only timed out.
        """
        having_pictures(world)
        once = [TimeoutError("Request timed out.")]
        world.failure = lambda rows: once.pop() if once else None
        async with Running(world) as ai:
            ai.agent.outage.own = False  # as when KT has waited for it in vain
            await send_picture(world)
            await until(lambda: sorry(world))
            await until(lambda: not ai.agent.is_processing)
        (words,) = sorry(world)
        assert "拒绝" not in words, words
        assert "请求模型时出错" in words, words
        assert "看不了图" in words and "暂时有问题" in words and "再发一次" in words, words

    async def test_a_service_that_comes_back_is_shown_the_picture(self, world):
        """KT waits for it by itself, and asks again at once when somebody writes."""
        having_pictures(world)
        once = [TimeoutError("Request timed out.")]
        world.failure = lambda rows: once.pop() if once else None
        async with Running(world) as ai:
            await send_picture(world)
            await until(lambda: ai.agent.outage.told())
            await say(world, "看到了吗")
            await until(lambda: len(world.requests) >= 2, 10)
            await until(lambda: not ai.agent.is_processing)
        assert pictures(world.requests[-1]["messages"])
        assert sorry(world) == []

    async def test_still_so_after_a_restart(self, world):
        having_pictures(world)
        blind(world)
        async with Running(world) as ai:
            await send_picture(world)
            await until(lambda: sorry(world))
            await until(lambda: not ai.agent.is_processing)
        (saved,) = (world.path / "sessions").glob("*.kohakutr")
        ai = Running(world)
        try:
            await ai.engine.adopt_session(str(saved), pwd=str(world.path / "work"))
            ai.agent = ai.engine.get_creature("feishu-alice").agent
            following = await ai.next_turn("还在吗")
        finally:
            await ai.engine.shutdown()
        assert pictures(following["messages"]) == []

    async def test_a_model_changed_after_it_had_seen_one_and_a_restart(self, world):
        having_pictures(world)
        async with Running(world) as ai:
            await send_picture(world)
            await until(lambda: world.requests)
            await until(lambda: not ai.agent.is_processing)
        blind(world)
        (saved,) = (world.path / "sessions").glob("*.kohakutr")
        ai = Running(world)
        try:
            await ai.engine.adopt_session(str(saved), pwd=str(world.path / "work"))
            ai.agent = ai.engine.get_creature("feishu-alice").agent
            await say(world, "还记得吗")
            await until(lambda: sorry(world))
            await until(lambda: not ai.agent.is_processing)
            following = await ai.next_turn("现在呢")
        finally:
            await ai.engine.shutdown()
        assert pictures(following["messages"]) == []

    async def test_another_kind_of_failure_keeps_a_picture_it_had_seen(self, world):
        having_pictures(world)
        async with Running(world) as ai:
            await send_picture(world)
            await until(lambda: world.requests)
            await until(lambda: not ai.agent.is_processing)
            ai.agent.outage.own = False
            once = [RuntimeError("Error code: 429 - rate limit reached")]
            world.failure = lambda rows: once.pop() if once else None
            seen = len(world.requests)
            await say(world, "忙吗")
            await until(lambda: len(world.requests) > seen and not ai.agent.is_processing)
            await asyncio.sleep(1)
            following = await ai.next_turn("现在呢")
        assert pictures(following["messages"])
        assert sorry(world) == []

    async def test_in_a_group_the_group_is_told(self, world):
        having_pictures(world)
        blind(world)
        world.settings.allow_chat("oc_group")
        engine = chat_env.engine_in(world)
        try:
            from kohaku_feishu.plugins.router import FeishuRouterPlugin

            config = FeishuRouterPlugin(template=str(chat_env.CHAT_TEMPLATE)).build_config(
                "group:oc_group", "feishu-group"
            )
            await engine.add_creature(
                config, creature_id="feishu-group", pwd=str(world.path / "work")
            )
            await send_picture(world, group="oc_group")
            await say(world, "@_user_1 看看这张", group="oc_group")
            await until(lambda: sorry(world))
        finally:
            await engine.shutdown()
        sent = [m for m in world.api.sent if SORRY in json.dumps(m, ensure_ascii=False)]
        assert [m["receive_id"] for m in sent] == ["oc_group"]
