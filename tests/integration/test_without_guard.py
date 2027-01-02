"""An AI without ``feishu_guard`` gets it before it is told anything from Feishu.

A real engine, the fake Feishu servers and a scripted model. The creature is the
packaged feishu-chat narrowed to one chat and started the way the dashboard
starts one (privileged, not strict), as it is and as a user could have changed
it further; then the router with a template that lacks the guard.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path

import kohakuterrarium.bootstrap.agent_init as agent_init_mod
import kohakuterrarium.bootstrap.llm as bootstrap_llm_mod
import pytest
import yaml
from kohakuterrarium.llm.base import NativeToolCall
from kohakuterrarium.modules.plugin.base import PluginLockedError
from kohakuterrarium.terrarium.creature.modules import agent_toggle_plugin
from kohakuterrarium.testing.llm import ScriptedLLM

import kohaku_feishu.hub as hub_registry
from kohaku_feishu.plugins.guard import FeishuGuardPlugin
from tests.integration.test_journey import _wait_connected
from tests.integration.world import APP_ID, CHAT_U1, U1, one_chat, user_texts

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

PACKAGED = Path(__file__).resolve().parents[2] / "templates" / "feishu-chat"
CHAT = f"p2p:{U1}"


class _Model(ScriptedLLM):
    """Answers its first request with one ``feishu_send``, then stays quiet.

    It keeps the names of the tools every request offered.
    """

    def __init__(self) -> None:
        super().__init__(["(done)"])
        self.last_tool_calls: list[NativeToolCall] = []
        self.offered: list[list[str]] = []

    async def chat(self, messages, *, stream=True, **kwargs):
        send = NativeToolCall(
            id="call_1",
            name="feishu_send",
            arguments=json.dumps({"message": "answered"}),
        )
        self.last_tool_calls = [] if self.call_log else [send]
        self.offered.append(sorted(tool.name for tool in kwargs.get("tools") or []))
        async for chunk in super().chat(messages, stream=stream, **kwargs):
            yield chunk

    def was_shown(self, words: str) -> bool:
        return any(
            words in text for call in self.call_log for text in user_texts(call)
        )


def _packaged(root: Path, change: Callable[[dict], object] | None = None) -> Path:
    """The packaged feishu-chat, changed the way a user writing their own could."""
    folder = root / "feishu-chat"
    shutil.copytree(PACKAGED, folder)
    path = folder / "config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    one_chat(config)
    if change is not None:
        change(config)
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return folder


def _leave_out_the_guard(config: dict) -> None:
    config["plugins"] = [p for p in config["plugins"] if p["name"] != "feishu_guard"]


def _options_as_a_list(config: dict) -> None:
    (guard,) = [p for p in config["plugins"] if p["name"] == "feishu_guard"]
    guard["options"] = ["feishu_send", "feishu_history"]


async def _start(world, monkeypatch, folder: Path):
    """Start ``folder`` as the dashboard does."""
    model = _Model()
    for module in (bootstrap_llm_mod, agent_init_mod):
        monkeypatch.setattr(module, "create_llm_provider", lambda *a, **k: model)
    creature = await world.engine().add_creature(
        str(folder), is_privileged=True, fallback_llm="scripted", strict=False
    )
    await _wait_connected(world.ws)
    return creature, model


def _hub():
    return hub_registry.running_hubs()[APP_ID]


def _recorded() -> list[str]:
    return [message["text"] for message in _hub().store.range(CHAT, 0)]


async def test_the_packaged_creature_is_told_and_answers(world, monkeypatch, tmp_path):
    _, model = await _start(world, monkeypatch, _packaged(tmp_path))
    await world.say("hello")
    await world.until(lambda: "answered" in world.sent(), "the answer")

    assert model.was_shown("hello")
    assert _hub().status["unguarded"] == []


@pytest.mark.parametrize(
    "change", [_leave_out_the_guard, _options_as_a_list], ids=["left-out", "as-a-list"]
)
async def test_a_missing_guard_is_put_on_before_the_model_is_asked(
    world, monkeypatch, tmp_path, change
):
    creature, model = await _start(world, monkeypatch, _packaged(tmp_path, change))
    assert not creature.agent.plugins.is_enabled("feishu_guard")  # it did start so
    await world.say("hello")
    await world.until(lambda: "answered" in world.sent(), "the answer")

    assert model.offered[0] == [
        *("feishu_docs_change", "feishu_docs_find", "feishu_docs_read"),
        *("feishu_draw", "feishu_history", "feishu_send"),
    ]
    assert type(creature.agent.plugins.get_plugin("feishu_guard")) is FeishuGuardPlugin
    assert _hub().status["unguarded"] == []


async def test_it_cannot_be_switched_off_while_it_runs(world, monkeypatch, tmp_path):
    creature, model = await _start(world, monkeypatch, _packaged(tmp_path))
    await world.say("first words")
    await world.until(lambda: "answered" in world.sent(), "the answer")

    # what KT's plugin switch does
    with pytest.raises(PluginLockedError):
        await agent_toggle_plugin(creature.agent, "feishu_guard", False)
    await world.say("said afterwards")
    await world.until(lambda: model.was_shown("said afterwards"), "delivered")
    assert _hub().status["unguarded"] == []


async def test_a_router_template_without_the_guard(world):
    path = world.chat_config
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    del config["plugins"]
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    world.script("msg-one")
    engine = world.engine()
    await world.add(engine, world.router_config)
    await world.say("msg-one")
    await world.replied("msg-one")

    plugins = engine.get_creature(CHAT_U1).agent.plugins
    assert type(plugins.get_plugin("feishu_guard")) is FeishuGuardPlugin
    assert plugins.is_enabled("feishu_guard")
    assert _hub().status["unguarded"] == []
