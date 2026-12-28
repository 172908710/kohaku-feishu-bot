"""One bot, one allowed person, a real KT engine and a model that does as told.

The stub agents of the other tests cannot show what KT itself does: which tools
a model is offered, and what a turn looks like while something is going on.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from kohakuterrarium.llm.base import NativeToolCall
from kohakuterrarium.terrarium import Terrarium
from kohakuterrarium.testing.llm import ScriptedLLM
from kohakuterrarium.testing.llm_seam import install_llm_seam

import kohaku_feishu.hub as hub_mod
from kohaku_feishu.plugins.router import FeishuRouterPlugin
from kohaku_feishu.settings import Settings
from kohaku_feishu.store import ChatStore
from tests.test_hub import APP, BOT, SENDER, FakeConn
from tests.test_tools import ToolApi, _fake_creds

ALICE = SENDER
BOB = "ou_bob000000002"
CID = f"p2p:{ALICE}"
CHAT_TEMPLATE = Path(__file__).parent.parent / "templates" / "feishu-chat" / "config.yaml"


class AskingApi(ToolApi):
    """Feishu's side: one clock for both directions, a new id for every send."""

    def __init__(self, creds) -> None:
        super().__init__(creds)
        self.clock_ms = 1_700_000_000_000
        self.count = 0

    async def send(self, receive_id_type, receive_id, msg_type, content, **kwargs):
        await super().send(receive_id_type, receive_id, msg_type, content, **kwargs)
        self.count += 1
        self.clock_ms += 1000
        return {"message_id": f"om_sent{self.count:08d}", "create_time": str(self.clock_ms)}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Alice is allowed. ``turns`` is what the model does next: a text, a number
    of seconds to think before saying 想完了, or ``[(tool, arguments)]``.
    ``failure(messages)`` may give an exception for the model to raise.
    """
    store = ChatStore(tmp_path / "chat.kvault")
    store.set_state("bot_open_id", BOT)
    settings = Settings(APP, tmp_path / "settings.json")
    settings.allow_user(ALICE)
    api = AskingApi(_fake_creds())
    api.clock_ms = int(time.time() * 1000)
    hub = hub_mod.FeishuHub(
        _fake_creds(), api=api, store=store, settings=settings, conn_factory=FakeConn
    )

    async def acquire(app_id=None):
        return hub

    async def release(_hub):
        return None

    monkeypatch.setattr(hub_mod, "acquire", acquire)
    monkeypatch.setattr(hub_mod, "release", release)
    world = SimpleNamespace(
        hub=hub,
        api=api,
        settings=settings,
        turns=[],
        requests=[],  # what the model was asked
        failure=None,
        path=tmp_path,
    )

    class Model(ScriptedLLM):
        async def chat(self, messages, *, stream=True, **kwargs):
            rows = [m if isinstance(m, dict) else m.to_dict() for m in messages]
            tools = {t.name for t in kwargs.get("tools") or []}
            world.requests.append({"tools": tools, "messages": rows})
            if world.failure is not None and (error := world.failure(rows)) is not None:
                raise error
            turn = world.turns.pop(0) if world.turns else "好的"
            self.last_tool_calls = []
            if isinstance(turn, float):
                await asyncio.sleep(turn)
                turn = "想完了"
            if isinstance(turn, str):
                yield turn
                return
            self.last_tool_calls = [
                NativeToolCall(
                    id=f"call{len(world.requests)}_{i}", name=name, arguments=json.dumps(args)
                )
                for i, (name, args) in enumerate(turn)
            ]
            yield ""

    install_llm_seam(monkeypatch, lambda: Model())
    return world


async def say(
    world,
    text: str = "",
    *,
    sender: str = ALICE,
    group: str | None = None,
    kind: str = "text",
    content: dict | None = None,
    quote: str = "",
    sent_ms: int | None = None,
) -> str:
    """A person writes to the bot; ``sent_ms`` is Feishu's time of sending."""
    api = world.api
    api.clock_ms += 1000
    api.count += 1
    message_id = f"om_user{api.count:08d}"
    message = {
        "message_id": message_id,
        "chat_id": group or f"oc_{sender}",
        "chat_type": "group" if group else "p2p",
        "message_type": kind,
        "content": json.dumps(content if content is not None else {"text": text}),
        "create_time": str(api.clock_ms if sent_ms is None else sent_ms),
        "mentions": (
            [{"key": "@_user_1", "id": {"open_id": BOT}, "name": "bot"}] if group else []
        ),
    }
    if quote:
        message["parent_id"] = message["root_id"] = quote
    await world.hub.on_event(
        {
            "header": {"event_type": "im.message.receive_v1", "event_id": message_id},
            "event": {
                "sender": {"sender_id": {"open_id": sender}, "sender_type": "user"},
                "message": message,
            },
        }
    )
    return message_id


async def until(check, seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


def engine_in(world) -> Terrarium:
    (world.path / "work").mkdir(exist_ok=True)
    return Terrarium(pwd=str(world.path / "work"), session_dir=str(world.path / "sessions"))


async def private_chat(world, engine) -> None:
    config = FeishuRouterPlugin(template=str(CHAT_TEMPLATE)).build_config(CID, "feishu-alice")
    await engine.add_creature(config, creature_id="feishu-alice", pwd=str(world.path / "work"))


def refused(name: str, told: str) -> bool:
    """Whether ``told`` says that ``name`` did not run: in the words of KT, which runs
    no tool that it did not offer, or in those of the guard behind it.
    """
    return f"{name} is not available" in re.sub(r"[\\']", "", told)


def of_role(request: dict, role: str) -> list[str]:
    return [str(m.get("content")) for m in request["messages"] if m.get("role") == role]
