"""One AI per chat: creation, refusal and the chats that get none."""

from __future__ import annotations

import asyncio
import time

import pytest

import kohaku_feishu.hub as hub_registry
from tests.integration.world import APP_ID, CHAT_U1, CHAT_U2, U1, U2

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

SETTLE_S = 3.0


# T6
async def test_failed_creation_is_retried_without_a_new_message(world):
    world.script("msg-one")
    engine = world.engine()
    await world.add(engine, world.router_config)
    real_add, tries = engine.add_creature, []

    async def fails_once(*args, **kwargs):
        tries.append(kwargs.get("creature_id"))
        if len(tries) == 1:
            raise RuntimeError("creature could not be built")
        return await real_add(*args, **kwargs)

    engine.add_creature = fails_once
    await world.say("msg-one")
    await world.replied("msg-one", timeout=15)
    await asyncio.sleep(SETTLE_S)

    assert tries == [CHAT_U1, CHAT_U1]
    assert world.sent() == ["re:msg-one"]


# T7
async def test_chat_removed_from_the_list_gets_no_answer_and_no_send(world):
    world.script("msg-one", "msg-two", also={"send now": "unwanted"})
    engine = world.engine()
    await world.add(engine, world.router_config)
    await world.say("msg-one")
    await world.replied("msg-one")

    hub = hub_registry.running_hubs()[APP_ID]
    hub.settings.disallow_user(U1)
    await world.say("msg-two")
    await asyncio.sleep(SETTLE_S)
    assert world.sent() == ["re:msg-one"]
    assert not world.shown_to("msg-two")

    # the AI tries to send all the same: the tool refuses
    agent = engine.get_creature(CHAT_U1).agent
    llm = world.llms[agent.config.name][0]
    before = len(llm.call_log)
    await agent.inject_input("send now")
    await world.until(lambda: len(llm.call_log) >= before + 2, "tool answered")
    await asyncio.sleep(SETTLE_S)

    answer = str(llm.call_log[before + 1][-1])
    assert "NOT SENT" in answer and "off the allow list" in answer
    assert world.sent() == ["re:msg-one"]


# T9
async def test_old_history_alone_wakes_nobody(world):
    world.script("msg-old")
    two_hours_ago = time.time() - 7200
    store = world.open_store()
    store.append(
        {
            "conv": f"p2p:{U1}",
            "kind": "p2p",
            "message_id": "om_old",
            "author": U1,
            "text": "msg-old",
            "recv": two_hours_ago,
            "ts": two_hours_ago,
            "direct": True,
        }
    )
    store.close()

    engine = world.engine()
    await world.add(engine, world.router_config)
    await world.until(lambda: CHAT_U1 in engine, "chat AI created")
    await asyncio.sleep(SETTLE_S)

    assert world.calls() == []
    assert world.sent() == []


# T10
async def test_second_message_during_creation_makes_no_second_ai(world):
    world.script("msg-one", "msg-two")
    engine = world.engine()
    router = await world.add(engine, world.router_config)
    real_add, added, release = engine.add_creature, [], asyncio.Event()

    async def slow(*args, **kwargs):
        added.append(kwargs.get("creature_id"))
        await release.wait()
        return await real_add(*args, **kwargs)

    engine.add_creature = slow
    await world.say("msg-one", sender=U2)
    await world.until(lambda: added, "creation started")
    await world.say("msg-two", sender=U2)
    hub = hub_registry.running_hubs()[APP_ID]
    await world.until(
        lambda: hub.store.head(f"p2p:{U2}") == 2, "second message stored"
    )
    await asyncio.sleep(0.5)  # the router has reacted to it
    release.set()
    await world.until(lambda: world.sent(), "a reply")
    await asyncio.sleep(SETTLE_S)

    assert added == [CHAT_U2]
    assert {c.creature_id for c in engine.list_creatures()} == {router, CHAT_U2}
    assert world.shown_to("msg-one") and world.shown_to("msg-two")
    assert world.sent() in (["re:msg-two"], ["re:msg-one", "re:msg-two"])
