"""Someone the bot has never heard from writes to it, and is answered: real
engine, feishu-router, scripted model, fake Feishu.
"""

from __future__ import annotations

import asyncio

import pytest

import kohaku_feishu.hub as hub_registry
from tests.integration import test_journey as journey
from tests.integration.world import APP_ID

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

# neither is on the list the world starts with
U3, U4 = "ou_user10003", "ou_user10004"
GROUP = "oc_newgroup0001"
SETTLE_S = 3.0


async def started(world, *words: str):
    world.script(*words)
    engine = world.engine()
    await world.add(engine, world.router_config)
    return engine


def listed() -> dict:
    return hub_registry.running_hubs()[APP_ID].settings.snapshot()


async def test_two_new_people_each_get_their_own_ai(world):
    await started(world, "msg-three", "msg-four")
    await world.say("msg-three", sender=U3)
    await world.replied("msg-three")
    await world.say("msg-four", sender=U4)
    await world.replied("msg-four")
    first, second = world.shown_to("msg-three"), world.shown_to("msg-four")
    assert first and second and not first & second
    assert {U3, U4} <= set(listed()["allow_users"])


async def test_a_name_looked_up_for_the_page_never_reaches_the_model(world):
    state = world.http.state
    state.contact_scopes = {"base", "user_name"}
    state.user_names = {U3: "NAME-ONLY-FOR-PAGE"}
    await started(world, "msg-one", "msg-two")
    await world.say("msg-one", sender=U3)
    await world.replied("msg-one")
    store = hub_registry.running_hubs()[APP_ID].store
    await world.until(lambda: store.page_name(U3)[0], "name looked up")
    await world.say("msg-two", sender=U3)
    await world.replied("msg-two")
    assert "NAME-ONLY-FOR-PAGE" not in str(world.calls())


async def test_the_first_mention_in_a_group_is_answered(world):
    await started(world, "msg-group", "msg-chatter")
    for number, (text, mentions) in enumerate([("msg-chatter", False), ("msg-group", True)]):
        event = journey._event(
            text,
            chat_type="group",
            chat_id=GROUP,
            sender=U3,
            message_id=f"om_open_{number}",
            mentions_bot=mentions,
        )
        await world.ws.send_event(event)
        if not mentions:
            await asyncio.sleep(SETTLE_S)
            assert world.sent() == [] and listed()["allow_chats"] == []
    await world.replied("msg-group")
    assert listed()["allow_chats"] == [GROUP]
    assert U3 not in listed()["allow_users"]
    assert not world.shown_to("msg-chatter")


async def test_removed_then_restored(world):
    await started(world, "msg-one", "msg-two", "msg-three")
    await world.say("msg-one", sender=U3)
    await world.replied("msg-one")
    hub = hub_registry.running_hubs()[APP_ID]
    hub.settings.disallow_user(U3)
    await world.say("msg-two", sender=U3)
    await asyncio.sleep(SETTLE_S)
    assert world.sent() == ["re:msg-one"] and not world.shown_to("msg-two")
    hub.settings.allow_user(U3)
    await world.say("msg-three", sender=U3)
    await world.replied("msg-three")
    assert not world.shown_to("msg-two")  # what came while removed was not kept


async def test_a_removed_person_gets_nothing_through_a_new_group(world):
    await started(world, "msg-one", "msg-group", "msg-other")
    await world.say("msg-one", sender=U3)
    await world.replied("msg-one")
    hub_registry.running_hubs()[APP_ID].settings.disallow_user(U3)
    for number, (sender, text) in enumerate([(U3, "msg-group"), (U4, "msg-other")]):
        event = journey._event(
            text,
            chat_type="group",
            chat_id=GROUP,
            sender=sender,
            message_id=f"om_gone_{number}",
            mentions_bot=True,
        )
        await world.ws.send_event(event)
        if sender == U3:
            await asyncio.sleep(SETTLE_S)
            assert world.sent() == ["re:msg-one"] and listed()["allow_chats"] == []
    await world.replied("msg-other")
    assert listed()["allow_chats"] == [GROUP]
    assert not world.shown_to("msg-group")


@pytest.mark.parametrize(
    ("word", "told"), [("停", "AI 现在没有在做的事。"), ("新对话", "已经开始新对话")]
)
async def test_a_command_as_the_very_first_message(world, word, told):
    await started(world, "msg-next")
    await world.say(word, sender=U3)
    await world.until(lambda: any(t.startswith(told) for t in world.sent()), "answered")
    await asyncio.sleep(SETTLE_S)
    assert len(world.sent()) == 1 and world.calls() == []  # the model was not asked
    await world.say("msg-next", sender=U3)
    await world.replied("msg-next")
