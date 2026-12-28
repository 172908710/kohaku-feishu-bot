"""Stopping and starting the AI: it keeps answering, and answers once."""

from __future__ import annotations

import asyncio
import time

import pytest

import kohaku_feishu.hub as hub_registry
from tests.integration.world import (
    APP_ID,
    CHAT_U1,
    U1,
    World,
    blocks,
    trigger_names,
    user_texts,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

# long enough for a second, unwanted delivery or reply to show up
SETTLE_S = 1.5


async def _start_ai(world: World, engine, mode: str) -> tuple[str, str]:
    """Add the AI of ``mode``: (the creature to stop/start, the one that chats)."""
    if mode == "own":
        creature_id = await world.add(engine, world.own_config())
        return creature_id, creature_id
    router = await world.add(engine, world.router_config)
    return router, CHAT_U1


def _stored(hub: hub_registry.FeishuHub, text: str) -> bool:
    return any(m.get("text") == text for m in hub.store.range(f"p2p:{U1}", 0))


def _assert_remembers(world: World, new: str, old: str) -> None:
    """The turn about ``new`` still had the AI's own turn about ``old``."""
    calls = [
        call
        for _name, call in world.calls()
        if any(f": {new}" in text for text in user_texts(call))
    ]
    assert calls, f"{new} never reached an AI"
    call = calls[0]
    assert any(
        m.get("role") == "assistant" and f"re:{old}" in str(m) for m in call
    ), "the earlier reply is not in the conversation the AI was given"
    # and the old message is there once: its own turn, not delivered again
    assert sum(t.count(f": {old}") for t in user_texts(call)) == 1


async def _assert_waits_for_the_next_message(world: World) -> str:
    """msg-late wakes nobody and reaches the AI together with msg-next.

    Returns the delivery that carried both.
    """
    await asyncio.sleep(5)
    assert not world.shown_to("msg-late")
    assert world.sent() == ["re:msg-early"]
    await world.say("msg-next")
    await world.replied("msg-next")
    await asyncio.sleep(SETTLE_S)
    delivery = next(
        text
        for _name, call in world.calls()
        for text in user_texts(call)
        if ": msg-next" in text
    )
    assert ": msg-late" in delivery
    assert world.sent() == ["re:msg-early", "re:msg-next"]
    return delivery


# T1 (an AI of one's own for one chat), T2 (one AI per chat)
@pytest.mark.parametrize("mode", ["own", "router"])
async def test_stop_and_start_twice_keeps_answering(world, mode):
    world.script("msg-one", "msg-two", "msg-three")
    engine = world.engine()
    switch, chat = await _start_ai(world, engine, mode)
    await world.say("msg-one")
    await world.replied("msg-one")

    for word in ("msg-two", "msg-three"):
        connections = world.ws.connections
        await engine.stop(switch)
        await engine.start(switch)
        await world.until(
            lambda n=connections: world.ws.connections > n, "reconnected"
        )
        await world.say(word)
        await world.replied(word)
        await asyncio.sleep(SETTLE_S)
        assert "FeishuFeedTrigger" in trigger_names(engine, chat)
        assert world.sent().count(f"re:{word}") == 1

    assert world.sent() == ["re:msg-one", "re:msg-two", "re:msg-three"]


# T3
@pytest.mark.parametrize("mode", ["own", "router"])
async def test_message_while_stopped_is_answered_once_after_start(world, mode):
    world.script("msg-one", "msg-two")
    engine = world.engine()
    switch, _chat = await _start_ai(world, engine, mode)
    await world.say("msg-one")
    await world.replied("msg-one")

    # something else (later: the settings page) keeps the bot online
    extra = await hub_registry.acquire(APP_ID)
    try:
        await engine.stop(switch)
        await world.say("msg-two")
        await world.until(lambda: _stored(extra, "msg-two"), "message stored")
        await asyncio.sleep(SETTLE_S)
        assert world.sent() == ["re:msg-one"]
        assert not world.shown_to("msg-two")

        await engine.start(switch)
        await world.replied("msg-two")
        await asyncio.sleep(SETTLE_S)
        assert world.sent() == ["re:msg-one", "re:msg-two"]
    finally:
        await hub_registry.release(extra)


# T11: the bot received it while the AI was stopped. At start the AI answers
# what arrived in the last 10 minutes; older messages wake nobody and reach it
# with the next one. The rule is the same for both ways.
_BY_AGE = pytest.mark.parametrize(
    ("mode", "minutes_ago", "answered"),
    [
        ("own", 5, True),
        ("own", 20, False),
        ("router", 5, True),
        ("router", 20, False),
    ],
)


@_BY_AGE
async def test_message_received_while_stopped_by_age(
    world, monkeypatch, mode, minutes_ago, answered
):
    # one consistent timeline: the AI ran half an hour ago, the message came
    # ``minutes_ago``, the start is now
    real_time, offset = time.time, [-1800.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + offset[0])
    world.script("msg-early", "msg-late", "msg-next")
    engine = world.engine()
    switch, chat = await _start_ai(world, engine, mode)
    await world.say("msg-early")
    await world.replied("msg-early")

    extra = await hub_registry.acquire(APP_ID)
    try:
        await engine.stop(switch)
        offset[0] = -60.0 * minutes_ago
        await world.say("msg-late", ts=time.time())
        await world.until(lambda: _stored(extra, "msg-late"), "message stored")
        offset[0] = 0.0
        await engine.start(switch)

        if answered:
            await world.replied("msg-late")
            await asyncio.sleep(SETTLE_S)
            assert world.sent() == ["re:msg-early", "re:msg-late"]
            return

        await world.until(
            lambda: engine.get_creature(chat).is_running, "chat AI running"
        )
        delivery = await _assert_waits_for_the_next_message(world)
        # a chat this AI already knows: unseen messages are given as new
        assert ": msg-late" in blocks(delivery, "feishu_update")
    finally:
        await hub_registry.release(extra)


# The same rule when KohakuTerrarium itself is restarted, not only the AI.
@_BY_AGE
async def test_message_received_before_a_kt_restart(
    world, monkeypatch, mode, minutes_ago, answered
):
    real_time, offset = time.time, [-1800.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + offset[0])
    world.script("msg-early", "msg-late", "msg-next")
    config = world.own_config() if mode == "own" else world.router_config
    first = world.engine()
    switch, _chat = await _start_ai(world, first, mode)
    await world.say("msg-early")
    await world.replied("msg-early")

    extra = await hub_registry.acquire(APP_ID)
    try:
        await first.stop(switch)
        offset[0] = -60.0 * minutes_ago
        await world.say("msg-late", ts=time.time())
        await world.until(lambda: _stored(extra, "msg-late"), "message stored")
    finally:
        await hub_registry.release(extra)
    await world.shutdown(first)
    offset[0] = 0.0

    second = world.engine()
    connections = world.ws.connections
    await world.add(second, config)
    await world.until(lambda: world.ws.connections > connections, "reconnected")
    if answered:
        await world.replied("msg-late")
        await asyncio.sleep(SETTLE_S)
        assert world.sent() == ["re:msg-early", "re:msg-late"]
        return

    await _assert_waits_for_the_next_message(world)


# T8a
async def test_router_restart_resumes_the_same_chat_ai(world):
    world.script("msg-one", "msg-two")
    engine = world.engine()
    router = await world.add(engine, world.router_config)
    await world.say("msg-one")
    await world.replied("msg-one")

    await engine.stop(router)
    assert not engine.get_creature(CHAT_U1).is_running
    connections = world.ws.connections
    await engine.start(router)
    await world.until(lambda: world.ws.connections > connections, "reconnected")
    await world.say("msg-two")
    await world.replied("msg-two")
    await asyncio.sleep(SETTLE_S)

    assert world.sent() == ["re:msg-one", "re:msg-two"]
    assert {c.creature_id for c in engine.list_creatures()} == {router, CHAT_U1}
    _assert_remembers(world, new="msg-two", old="msg-one")


# T8b: what a user restarting KohakuTerrarium gets
async def test_engine_restart_adopts_the_chat_ai(world):
    world.script("msg-one", "msg-two")
    first = world.engine()
    await world.add(first, world.router_config)
    await world.say("msg-one")
    await world.replied("msg-one")
    await world.shutdown(first)

    second = world.engine()
    connections = world.ws.connections
    router = await world.add(second, world.router_config)
    await world.until(lambda: world.ws.connections > connections, "reconnected")
    await world.until(lambda: CHAT_U1 in second, "chat AI adopted")
    await asyncio.sleep(SETTLE_S)
    assert world.sent() == ["re:msg-one"]  # no second reply to the old one
    await world.say("msg-two")
    await world.replied("msg-two")
    await asyncio.sleep(SETTLE_S)

    assert world.sent() == ["re:msg-one", "re:msg-two"]
    assert {c.creature_id for c in second.list_creatures()} == {router, CHAT_U1}
    assert "FeishuFeedTrigger" in trigger_names(second, CHAT_U1)
    _assert_remembers(world, new="msg-two", old="msg-one")
