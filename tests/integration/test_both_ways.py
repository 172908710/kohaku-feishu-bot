"""A feishu-chat started beside the router, as the two used to be run.

It names no single conversation, so it is told nothing, and every chat gets its
own AI from the router.
"""

from __future__ import annotations

import asyncio

import pytest

import kohaku_feishu.hub as hub_registry
from kohaku_feishu.trigger import FeishuFeedTrigger
from tests.integration.world import (
    APP_ID,
    CHAT_NAME,
    CHAT_U1,
    World,
    trigger_names,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

SETTLE_S = 3.0
WORDS = ("msg-one", "msg-two", "msg-three")


def _chat_name(world: World, engine) -> str:
    """The creature name of the router's AI for U1."""
    return engine.get_creature(CHAT_U1).agent.config.name


# T4
async def test_router_first_keeps_the_chat(world):
    world.script(*WORDS)
    engine = world.engine()
    await world.add(engine, world.router_config)
    await world.say("msg-one")
    await world.replied("msg-one")
    await engine.add_creature(str(world.chat_config))
    await asyncio.sleep(SETTLE_S)

    await world.say("msg-two")
    await world.replied("msg-two")
    await asyncio.sleep(SETTLE_S)

    assert world.shown_to("msg-two") == {_chat_name(world, engine)}
    assert world.sent() == ["re:msg-one", "re:msg-two"]


# T5
async def test_an_ai_of_no_single_chat_is_told_nothing(world):
    world.script(*WORDS)
    engine = world.engine()
    await world.add(engine, world.chat_config)
    await world.say("msg-one")
    await asyncio.sleep(SETTLE_S)

    assert world.sent() == []
    assert not world.shown_to("msg-one")
    hub = hub_registry.running_hubs()[APP_ID]
    assert hub.status["unguarded"] == [{"name": CHAT_NAME, "reason": "scope"}]

    # the router answers what was waiting, and everything after it
    await engine.add_creature(str(world.router_config))
    await world.replied("msg-one")
    await world.say("msg-two")
    await world.replied("msg-two")
    await asyncio.sleep(SETTLE_S)
    assert world.shown_to("msg-two") == {_chat_name(world, engine)}
    assert world.sent() == ["re:msg-one", "re:msg-two"]


async def test_a_session_saved_before_the_rule_is_told_nothing_when_restored(
    world, monkeypatch
):
    world.script(*WORDS)
    with monkeypatch.context() as before_the_rule:
        before_the_rule.setattr(FeishuFeedTrigger, "_scope_ok", lambda self: True)
        before_the_rule.setattr(FeishuFeedTrigger, "matches", lambda self, cid: True)
        first = world.engine()
        await world.add(first, world.chat_config)
        await world.say("msg-one")
        await world.replied("msg-one")
        await world.shutdown(first)

    (saved,) = (world.root / "sessions").glob("*.kohakutr")
    second = world.engine()
    connections = world.ws.connections
    await second.adopt_session(str(saved))
    await world.until(lambda: world.ws.connections > connections, "reconnected")
    await world.say("msg-two")
    await asyncio.sleep(SETTLE_S)

    (restored,) = second.list_creatures()
    assert "FeishuFeedTrigger" in trigger_names(second, restored.creature_id)
    assert world.sent() == ["re:msg-one"]
    assert not world.shown_to("msg-two")
    hub = hub_registry.running_hubs()[APP_ID]
    assert [item["reason"] for item in hub.status["unguarded"]] == ["scope"]
