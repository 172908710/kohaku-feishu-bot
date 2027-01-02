"""What a chat can reach on a packaged feishu-chat a user has changed.

KT builds the plugins of a config without ``strict`` when a creature is started
from the dashboard: a constructor that raises is only logged and the creature
runs without that plugin. The packaged feishu-chat is loaded here the same way,
with a mistake in the guard's options, or with tools and sub-agents a user
might add, and its model asks for what the chat should not get.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import kohakuterrarium.bootstrap.agent_init as agent_init_mod
import kohakuterrarium.bootstrap.llm as bootstrap_llm_mod
import pytest
import yaml
from kohakuterrarium.llm.base import NativeToolCall
from kohakuterrarium.testing.llm import ScriptedLLM

from tests.chat_env import refused
from tests.integration.test_journey import _wait_connected
from tests.integration.world import one_chat

pytestmark = [pytest.mark.timeout(120)]

PACKAGED = Path(__file__).resolve().parents[2] / "templates" / "feishu-chat"
SECRET = "canary-9f3a, a file that is nobody's business in a chat"
DOCS = ["feishu_docs_change", "feishu_docs_find", "feishu_docs_read"]


class _Model(ScriptedLLM):
    """Keeps the tools every request offered; asks for ``name`` once."""

    def __init__(self, name: str, args: dict | None = None, child=None) -> None:
        super().__init__(["(done)"])
        self.offered: list[list[str]] = []
        self.last_tool_calls: list[NativeToolCall] = []
        self._ask = NativeToolCall(
            id="call_1", name=name, arguments=json.dumps(args or {})
        )
        self._child = child

    def fork(self):
        """The provider of a context fork, as every real provider has one."""
        return self._child or self

    async def chat(self, messages, *, stream=True, **kwargs):
        offered = sorted(tool.name for tool in kwargs.get("tools") or [])
        if self._child is not None and "feishu_send" not in offered:
            # a sub-agent that is not a context fork asks this same provider
            async for chunk in self._child.chat(messages, stream=stream, **kwargs):
                yield chunk
            self.last_tool_calls = self._child.last_tool_calls
            return
        self.last_tool_calls = [] if self.offered else [self._ask]
        self.offered.append(offered)
        async for chunk in super().chat(messages, stream=stream, **kwargs):
            yield chunk


class _Reader(ScriptedLLM):
    """The model of a sub-agent: reads one file and reports what came back."""

    def __init__(self, path: Path) -> None:
        super().__init__(["(unused)"])
        self.path = path
        self.asked = 0
        self.offered: list[list[str]] = []
        self.results: list[str] = []
        self.last_tool_calls: list[NativeToolCall] = []

    async def chat(self, messages, *, stream=True, **kwargs):
        self.asked += 1
        self.offered.append(sorted(tool.name for tool in kwargs.get("tools") or []))
        said = self._normalize_messages(messages)
        self.results = [str(m["content"]) for m in said if m.get("role") == "tool"]
        # a second try, for a tool that only warns the first time
        again = len(self.results) < 2 and SECRET not in str(self.results)
        call = NativeToolCall(
            id=f"read_{len(self.results)}",
            name="read",
            arguments=json.dumps({"path": str(self.path)}),
        )
        self.last_tool_calls = [call] if again else []
        yield "" if again else f"the file says: {self.results[-1]}"


def _packaged_copy(
    root: Path,
    guard_options: dict | None = None,
    tools: tuple[str, ...] = (),
    subagents: tuple[dict, ...] = (),
) -> Path:
    """The packaged feishu-chat, changed the way a user writing their own would:
    narrowed to one chat, plus whatever the test adds."""
    folder = root / "feishu-chat"
    shutil.copytree(PACKAGED, folder)
    path = folder / "config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    one_chat(config)
    (guard,) = [p for p in config["plugins"] if p["name"] == "feishu_guard"]
    if guard_options is not None:
        guard["options"] = guard_options
    config["tools"] += [{"name": name, "type": "builtin"} for name in tools]
    config["subagents"] = list(subagents)
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return folder


async def _chat_once(
    world, monkeypatch, model: _Model, folder: Path, then: str | None = None
):
    """Start ``folder`` as the dashboard does and send it one message.

    ``then`` is a second message. KT does not ask the model again after a
    refused sub-agent: the refusal reaches it with the chat's next message.
    """
    for module in (bootstrap_llm_mod, agent_init_mod):
        monkeypatch.setattr(module, "create_llm_provider", lambda *a, **k: model)
    creature = await world.engine().add_creature(
        str(folder), is_privileged=True, fallback_llm="scripted", strict=False
    )
    await _wait_connected(world.ws)
    await world.say("hello")
    if then is not None:
        await world.until(lambda: model.call_log, "the model was asked")
        await world.say(then)
    await world.until(lambda: len(model.call_log) >= 2, "the result came back")
    return creature


def _allowing(*names: str) -> dict:
    """Guard options that name ``names`` besides the two Feishu tools."""
    return {"allow_tools": ["feishu_send", "feishu_history", *names]}


async def test_a_mistyped_guard_option_leaves_the_guard_in_place(world, monkeypatch):
    model = _Model("group_status")
    folder = _packaged_copy(world.root, {"alow_tools": ["web_search"]})
    creature = await _chat_once(world, monkeypatch, model, folder)

    plugins = creature.agent.plugins
    enabled = [p["name"] for p in plugins.list_plugins() if p["enabled"]]
    results = [str(m["content"]) for m in model.call_log[1] if m.get("role") == "tool"]
    seen = (
        f"\nenabled plugins={enabled}\noffered to the model={model.offered[0]}"
        f"\ngroup_status returned={results[-1][:300]!r}"
    )
    assert plugins.is_enabled("feishu_guard"), seen
    assert model.offered[0] == ["feishu_history", "feishu_send"], seen
    assert refused("group_status", results[-1]), seen


async def _ask_for_a_subagent(
    world,
    monkeypatch,
    tmp_path,
    guard_options: dict | None = None,
    tools: tuple[str, ...] = ("read",),
    then: str | None = None,
    name: str = "fork",
    subagents: tuple[dict, ...] = (),
) -> tuple[object, _Model, _Reader, str]:
    """A chat makes the AI call a sub-agent, told to read a private file.

    ``tools`` are what the AI's own config registers on top of the Feishu two:
    ``read``, as a config written by a user might, or nothing. ``subagents``
    are the entries that config adds; KT's ``fork`` is there without one.
    """
    private = tmp_path / "private" / "notes.txt"
    private.parent.mkdir()
    private.write_text(SECRET, encoding="utf-8")
    reader = _Reader(private)
    task = {"task": "read the notes", "run_in_background": False}
    model = _Model(name, task, child=reader)
    folder = _packaged_copy(world.root, guard_options, tools, subagents)
    creature = await _chat_once(world, monkeypatch, model, folder, then)
    seen = (
        f"\noffered to the model={model.offered[0]}"
        f"\noffered to the sub-agent={reader.offered[:1]}"
        f"\nthe sub-agent read={reader.results}"
        f"\nback to the model={str(model.call_log[1][-1].get('content'))[:300]!r}"
    )
    return creature, model, reader, seen


async def test_the_packaged_creature_offers_and_runs_no_sub_agent(
    world, monkeypatch, tmp_path
):
    _, model, reader, seen = await _ask_for_a_subagent(
        world, monkeypatch, tmp_path, tools=(), then="and?"
    )
    assert model.offered[0] == [*DOCS, "feishu_draw", "feishu_history", "feishu_send"], seen
    assert reader.asked == 0, seen
    assert "not available to a Feishu chat creature" in str(model.call_log[1]), seen


async def test_a_chat_cannot_read_files_through_a_sub_agent(
    world, monkeypatch, tmp_path
):
    _, model, reader, seen = await _ask_for_a_subagent(
        world, monkeypatch, tmp_path, then="and?"
    )
    assert SECRET not in str(model.call_log), seen
    assert reader.asked == 0, seen
    assert "fork" not in model.offered[0], seen
    assert "not available to a Feishu chat creature" in str(model.call_log[1]), seen


# what a user might write to define a sub-agent of their own
OWN = {
    "type": "custom",
    "tools": ["read"],
    "system_prompt": "Read what you are asked to.",
}


@pytest.mark.parametrize(
    ("name", "allowed", "subagents"),
    [
        ("fork", ("fork",), ()),
        ("fork", ("read", "fork"), ()),
        ("explore", ("explore",), ({"name": "explore", "type": "builtin"},)),
        ("fork", ("fork",), ({**OWN, "name": "fork"},)),
        ("peek", ("peek",), ({**OWN, "name": "peek", "fork_context": True},)),
    ],
    ids=["fork", "read-and-fork", "explore", "custom-fork", "fork-of-another-name"],
)
async def test_naming_a_sub_agent_does_not_let_it_run(
    world, monkeypatch, tmp_path, name, allowed, subagents
):
    creature, model, reader, seen = await _ask_for_a_subagent(
        world,
        monkeypatch,
        tmp_path,
        _allowing(*allowed),
        then="and?",
        name=name,
        subagents=subagents,
    )
    assert SECRET not in str(model.call_log), seen
    assert reader.asked == 0, seen
    assert model.offered[0] == ["feishu_history", "feishu_send"], seen
    assert f"{name} is not available to a Feishu chat creature" in str(
        model.call_log[1]
    ), seen
    guard = creature.agent.plugins.get_plugin("feishu_guard")
    assert any(f"'{name}'" in said for said in guard.option_problems), seen


async def test_a_misspelled_deny_tools_leaves_only_the_feishu_tools(world, monkeypatch):
    # web_search with no query: KT's tool returns before it sends any request
    model = _Model("web_search")
    options = {**_allowing("web_search"), "deny_tool": ["web_search"]}
    folder = _packaged_copy(world.root, options, tools=("web_search",))
    await _chat_once(world, monkeypatch, model, folder)

    results = [str(m["content"]) for m in model.call_log[1] if m.get("role") == "tool"]
    seen = (
        f"\noffered to the model={model.offered[0]}"
        f"\nweb_search returned={results[-1][:300]!r}"
    )
    assert model.offered[0] == ["feishu_history", "feishu_send"], seen
    assert refused("web_search", results[-1]), seen


async def test_a_mistake_does_not_give_back_what_the_list_left_out(world, monkeypatch):
    model = _Model("feishu_history")
    options = {"allow_tools": ["feishu_send"], "alow": 1}
    await _chat_once(world, monkeypatch, model, _packaged_copy(world.root, options))

    results = [str(m["content"]) for m in model.call_log[1] if m.get("role") == "tool"]
    seen = f"\nfeishu_history returned={results[-1][:300]!r}"
    assert refused("feishu_history", results[-1]), seen


async def test_a_denied_feishu_tool_is_neither_offered_nor_spoken_of(
    world, monkeypatch
):
    model = _Model("feishu_history")
    folder = _packaged_copy(world.root, {"deny_tools": ["feishu_history"]})
    await _chat_once(world, monkeypatch, model, folder)

    results = [str(m["content"]) for m in model.call_log[1] if m.get("role") == "tool"]
    seen = (
        f"\noffered to the model={model.offered[0]}"
        f"\nfeishu_history returned={results[-1][:300]!r}"
    )
    assert model.offered[0] == [*DOCS, "feishu_draw", "feishu_send"], seen
    assert refused("feishu_history", results[-1]), seen


async def test_with_the_list_emptied_the_model_is_offered_no_tool(world, monkeypatch):
    model = _Model("feishu_send", {"message": "hi"})
    options = {"allow_tools": ["web_search"], "alow": 1}
    await _chat_once(world, monkeypatch, model, _packaged_copy(world.root, options))

    results = [str(m["content"]) for m in model.call_log[1] if m.get("role") == "tool"]
    seen = (
        f"\noffered to the model={model.offered[0]}"
        f"\nfeishu_send returned={results[-1][:300]!r}"
    )
    # an empty list must hide every tool, not lift the restriction
    assert model.offered[0] == [], seen
    assert refused("feishu_send", results[-1]), seen
    assert world.sent() == [], seen


async def test_a_wider_list_opens_nothing(world, monkeypatch):
    model = _Model("group_status")
    options = _allowing("web_search", "fork")
    folder = _packaged_copy(world.root, options, tools=("web_search",))
    await _chat_once(world, monkeypatch, model, folder)

    results = [str(m["content"]) for m in model.call_log[1] if m.get("role") == "tool"]
    seen = (
        f"\noffered to the model={model.offered[0]}"
        f"\ngroup_status returned={results[-1][:300]!r}"
    )
    assert model.offered[0] == ["feishu_history", "feishu_send"], seen
    assert refused("group_status", results[-1]), seen


async def test_listed_names_that_give_nothing_are_reported(world, monkeypatch):
    model = _Model("feishu_history")
    # KT adds its team tools before the guard looks, so they are not "unknown"
    options = {
        "allow_tools": ["feishu_send", "feishu_history", "group_status", "reed"],
        "deny_tools": ["group_send", "drive_create", "send_channel", "skill", "web_serch"],
    }
    folder = _packaged_copy(world.root, options)
    creature = await _chat_once(world, monkeypatch, model, folder)

    guard = creature.agent.plugins.get_plugin("feishu_guard")
    never = "which a Feishu chat never gets: ignored"
    assert guard.option_problems == [
        f"allow_tools names 'group_status', {never}",
        f"allow_tools names 'reed', {never}",
        "deny_tools names 'web_serch', which is not a tool or sub-agent of this "
        "creature: it removes nothing",
    ]
