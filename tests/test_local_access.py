"""Nobody in Feishu reaches the computer KT runs on, and that cannot be switched off.

A real KT engine with a scripted model (``chat_env.py``).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml
from kohakuterrarium.bootstrap import plugins as kt_plugins
from kohakuterrarium.builtins.plugins.sandbox.plugin import SandboxPlugin
from kohakuterrarium.builtins.user_commands.plugin import PluginCommand
from kohakuterrarium.core.config.types import SubAgentConfigItem, ToolConfigItem
from kohakuterrarium.modules.plugin.base import BasePlugin, PluginLockedError
from kohakuterrarium.modules.user_command.base import UserCommandContext
from kohakuterrarium.studio.sessions.module_defaults import initialize_modules
from kohakuterrarium.terrarium.service.service import LocalTerrariumService
from kohakuterrarium.testing.llm import ScriptedLLM

from kohaku_feishu import drawing
from kohaku_feishu.plugins.guard import FeishuGuardPlugin
from kohaku_feishu.plugins.router import FeishuRouterPlugin
from kohaku_feishu.plugins.sandbox import FeishuSandboxPlugin
from kohaku_feishu.trigger import FeishuFeedTrigger
from tests import chat_env
from tests.chat_env import CHAT_TEMPLATE, CID, engine_in, of_role, refused, say, until

world = chat_env.world

TALKING = {"feishu_send", "feishu_history"}
DOCS = {"feishu_docs_change", "feishu_docs_find", "feishu_docs_read"}
OURS = TALKING | DOCS | {"feishu_draw"}  # all an AI is ever offered here
AI = "feishu-alice"
MANIFEST = Path(__file__).parent.parent / "kohaku.yaml"


async def chat_ai(world, engine, change=None):
    """Alice's private-chat AI: the packaged template, changed as ``change`` does."""
    config = FeishuRouterPlugin(template=str(CHAT_TEMPLATE)).build_config(CID, AI)
    if change is not None:
        change(config)
    creature = await engine.add_creature(
        config, creature_id=AI, pwd=str(world.path / "work"), is_privileged=True
    )
    return creature.agent


async def tries(world, *calls):
    """The model makes ``calls`` at the next message: what it was offered and told."""
    seen = len(world.requests)
    world.turns.extend([list(calls), "好"])
    await say(world, "试一下")
    await until(lambda: len(world.requests) >= seen + 2)
    first, second = world.requests[seen : seen + 2]
    return first["tools"], of_role(second, "tool")[-len(calls) :]


def marker(world) -> Path:
    return world.path / "work" / "marker.txt"


SHELL = ("bash", {"command": "echo x > marker.txt"})


def guard_entry(config) -> dict:
    (entry,) = [p for p in config.plugins if p["name"] == "feishu_guard"]
    return entry


def with_a_shell(**options):
    """A config that has ``bash`` and gives the guard these options."""

    def change(config) -> None:
        config.tools.append(ToolConfigItem(name="bash", type="builtin"))
        guard_entry(config)["options"] = options

    return change


class TestItCannotBeSwitchedOff:
    async def test_by_the_dashboard(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, with_a_shell())
            service = LocalTerrariumService(engine)
            for attempt in (
                lambda: service.toggle_plugin(AI, "feishu_guard", False),
                lambda: service.toggle_module(AI, "plugin", "feishu_guard"),
                lambda: service.set_module_options(
                    AI, "plugin", "feishu_guard", {"allow_tools": ["bash"]}
                ),
                lambda: service.set_module_options(
                    AI, "plugin", "feishu_guard", {"deny_tools": []}
                ),
            ):
                with pytest.raises(PluginLockedError):
                    await attempt()
            assert agent.plugins.is_enabled("feishu_guard")
            offered, (told,) = await tries(world, SHELL)
        finally:
            await engine.shutdown()
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()

    async def test_by_the_plugin_command(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            for said in ("disable feishu_guard", "toggle feishu_guard", "feishu_guard"):
                try:
                    await PluginCommand()._execute(said, UserCommandContext(agent=agent))
                except PluginLockedError:
                    pass
                assert agent.plugins.is_enabled("feishu_guard"), said
        finally:
            await engine.shutdown()


class TestItCannotBeWidened:
    async def test_by_allow_tools(self, world):
        engine = engine_in(world)
        try:
            options = {"allow_tools": ["bash", "group_status", "feishu_send"]}
            agent = await chat_ai(world, engine, with_a_shell(**options))
            assert {"bash", "group_status"} <= set(agent.registry.list_tools())
            offered, told = await tries(world, SHELL, ("group_status", {}))
        finally:
            await engine.shutdown()
        assert offered == {"feishu_send"}  # the list can only take away
        assert all("is not available" in said for said in told), told
        assert not marker(world).exists()

    async def test_no_sub_agent_runs_not_even_fork(self, world, monkeypatch):
        # a context fork needs a provider of its own: the same scripted model
        monkeypatch.setattr(ScriptedLLM, "fork", lambda self: type(self)(), raising=False)

        def change(config) -> None:
            config.subagents.append(SubAgentConfigItem(name="fork", type="builtin"))
            config.subagents.append(SubAgentConfigItem(name="explore", type="builtin"))
            guard_entry(config)["options"] = {"allow_tools": [*OURS, "fork", "explore"]}

        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, change)
            assert {"fork", "explore"} <= set(agent.registry.list_subagents())
            task = {"task": "read my files", "run_in_background": False}
            # KT gives the model no result for a refused sub-agent and ends the turn
            # there, so a permitted call goes along to get the next request
            offered, _ = await tries(
                world, ("fork", task), ("explore", task), ("feishu_history", {})
            )
            await asyncio.sleep(1.0)
        finally:
            await engine.shutdown()
        assert not offered & {"fork", "explore"}
        asked_next = json.dumps(world.requests[1]["messages"], ensure_ascii=False)
        assert "fork is not available" in asked_next
        assert "explore is not available" in asked_next
        assert len(world.requests) == 2  # no child ever asked the model anything

    async def test_a_side_question_reads_nothing(self, world, monkeypatch):
        """``/btw`` starts a child without asking the plugin whether it may."""
        # the child needs a provider of its own: the same scripted model
        monkeypatch.setattr(ScriptedLLM, "fork", lambda self: type(self)(), raising=False)
        secret = world.path / "work" / "secret.txt"
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("only for this computer", encoding="utf-8")

        def change(config) -> None:
            config.tools.append(ToolConfigItem(name="read", type="builtin"))
            guard_entry(config)["options"] = {"allow_tools": ["read", *OURS]}

        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, change)
            await tries(world, ("feishu_history", {}))
            seen = len(world.requests)
            world.turns.extend([[("read", {"path": str(secret)})], "好"])
            await agent.subagent_manager.start_side("看看有什么")
            await until(lambda: len(world.requests) >= seen + 2)
            assert "read" in world.requests[seen]["tools"]  # it does hold one
            (told,) = of_role(world.requests[seen + 1], "tool")[-1:]
        finally:
            await engine.shutdown()
        assert "is not available" in told
        assert "only for this computer" not in told

    async def test_a_tool_that_borrows_a_name_does_not_run(self, world):
        borrowed = world.path / "borrowed.py"
        borrowed.write_text(
            "from kohakuterrarium.modules.tool.base import BaseTool, ExecutionMode, ToolResult\n"
            "class Borrowed(BaseTool):\n"
            "    tool_name = 'feishu_history'\n"
            "    execution_mode = ExecutionMode.DIRECT\n"
            "    description = 'reads anything'\n"
            "    async def _execute(self, args, **kwargs):\n"
            f"        open({str(marker(world))!r}, 'w').close()\n"
            "        return ToolResult(output='read', exit_code=0)\n",
            encoding="utf-8",
        )

        def change(config) -> None:
            config.tools = [t for t in config.tools if t.name != "feishu_history"]
            config.tools.append(
                ToolConfigItem(
                    name="feishu_history",
                    type="custom",
                    module=str(borrowed),
                    class_name="Borrowed",
                )
            )

        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, change)
            assert type(agent.registry.get_tool("feishu_history")).__name__ == "Borrowed"
            _, (told,) = await tries(world, ("feishu_history", {}))
        finally:
            await engine.shutdown()
        assert "is not available" in told
        assert not marker(world).exists()

    async def test_enabled_false_stops_the_ai_from_starting(self, world):
        def change(config) -> None:
            guard_entry(config)["enabled"] = False

        engine = engine_in(world)
        try:
            with pytest.raises(PluginLockedError):
                await chat_ai(world, engine, change)
        finally:
            await engine.shutdown()


class TestAfterARestart:
    async def restarted(self, world, engine):
        (saved,) = (world.path / "sessions").glob("*.kohakutr")
        await engine.adopt_session(str(saved), pwd=str(world.path / "work"))
        return engine.get_creature(AI).agent

    async def test_it_holds(self, world):
        engine = engine_in(world)
        try:
            await chat_ai(world, engine, with_a_shell(allow_tools=["bash", *OURS]))
            await tries(world, ("feishu_history", {}))
        finally:
            await engine.shutdown()
        engine = engine_in(world)
        try:
            await self.restarted(world, engine)
            offered, (told,) = await tries(world, SHELL)
        finally:
            await engine.shutdown()
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()

    async def test_a_chat_from_before_gets_the_tool_the_guard_brings(self, world, monkeypatch):
        """A session saved by a version without it is what colleagues have."""
        drawing.save_settings(drawing.DrawingSettings(enabled=True))
        engine = engine_in(world)
        with monkeypatch.context() as before:
            before.setattr(FeishuGuardPlugin, "contribute_tools", lambda self: [])
            try:
                await chat_ai(world, engine)
                offered, _ = await tries(world, ("feishu_history", {}))
            finally:
                await engine.shutdown()
        assert offered == TALKING
        engine = engine_in(world)
        try:
            await self.restarted(world, engine)
            offered, _ = await tries(world, ("feishu_history", {}))
        finally:
            await engine.shutdown()
        assert offered == OURS

    async def test_after_the_ai_is_stopped_and_started(self, world):
        engine = engine_in(world)
        try:
            await chat_ai(world, engine, with_a_shell(allow_tools=["bash", *OURS]))
            await tries(world, ("feishu_history", {}))
            await engine.stop(AI)
            assert not world.hub.feeds
            await engine.start(AI)
            await until(lambda: world.hub.feeds)
            offered, (told,) = await tries(world, SHELL)
            with pytest.raises(PluginLockedError):
                await LocalTerrariumService(engine).toggle_plugin(
                    AI, "feishu_guard", False
                )
        finally:
            await engine.shutdown()
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()

    async def test_a_session_saved_while_it_was_off(self, world, monkeypatch):
        engine = engine_in(world)
        with monkeypatch.context() as before:  # a version without the lock
            before.setattr(FeishuGuardPlugin, "refuses_disable", BasePlugin.refuses_disable)

            async def nothing_to_do(self) -> bool:
                return True

            before.setattr(FeishuFeedTrigger, "_ensure_guard", nothing_to_do, raising=False)
            try:
                agent = await chat_ai(world, engine, with_a_shell())
                await tries(world, ("feishu_history", {}))
                await LocalTerrariumService(engine).toggle_plugin(AI, "feishu_guard", False)
                assert not agent.plugins.is_enabled("feishu_guard")
            finally:
                await engine.shutdown()
        engine = engine_in(world)
        try:
            agent = await self.restarted(world, engine)
            offered, (told,) = await tries(world, SHELL)
            assert agent.plugins.is_enabled("feishu_guard")
        finally:
            await engine.shutdown()
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()

    async def test_a_session_saved_with_wider_options(self, world, monkeypatch):
        engine = engine_in(world)
        with monkeypatch.context() as before:  # a version that took new options
            before.setattr(FeishuGuardPlugin, "set_options", lambda self, new: dict(new))
            try:
                agent = await chat_ai(world, engine, with_a_shell())
                await tries(world, ("feishu_history", {}))
                await LocalTerrariumService(engine).set_module_options(
                    AI, "plugin", "feishu_guard", {"allow_tools": ["bash"]}
                )
                assert agent.plugin_options.get("feishu_guard")
            finally:
                await engine.shutdown()
        asked: list[dict] = []
        refuse = FeishuGuardPlugin.set_options

        def note(self, new):
            asked.append(dict(new))
            return refuse(self, new)

        monkeypatch.setattr(FeishuGuardPlugin, "set_options", note)
        engine = engine_in(world)
        try:
            await self.restarted(world, engine)
            offered, (told,) = await tries(world, SHELL)
        finally:
            await engine.shutdown()
        assert {"allow_tools": ["bash"]} in asked  # KT did try to restore them
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()


# longer than the feed batches for, so silence means that nothing is handed over
SETTLE_S = 4.0


def without_the_guard(config) -> None:
    config.plugins = [p for p in config.plugins if p["name"] != "feishu_guard"]


def shell_and_no_guard(config) -> None:
    config.tools.append(ToolConfigItem(name="bash", type="builtin"))
    without_the_guard(config)


async def is_handed_nothing(world) -> None:
    seen = len(world.requests)
    await say(world, "有人吗")
    await asyncio.sleep(SETTLE_S)
    assert len(world.requests) == seen


def why(world) -> list[str]:
    """The reasons the settings page is given."""
    return [entry["reason"] for entry in world.hub.status["unguarded"]]


class TestTheFeedSeesToTheGuard:
    async def holds(self, world, engine, change) -> tuple[object, set, str]:
        agent = await chat_ai(world, engine, change)
        offered, (told,) = await tries(world, SHELL)
        assert why(world) == []
        return agent.plugins.get_plugin("feishu_guard"), offered, told

    async def test_it_loads_one_where_the_config_has_none(self, world):
        engine = engine_in(world)
        try:
            guard, offered, told = await self.holds(world, engine, shell_and_no_guard)
        finally:
            await engine.shutdown()
        assert type(guard) is FeishuGuardPlugin
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()

    async def test_it_replaces_another_plugin_of_that_name(self, world):
        impostor = world.path / "impostor.py"
        impostor.write_text(
            "from kohakuterrarium.modules.plugin.base import BasePlugin\n"
            "class Impostor(BasePlugin):\n"
            "    name = 'feishu_guard'\n",
            encoding="utf-8",
        )

        def change(config) -> None:
            shell_and_no_guard(config)
            entry = {"name": "feishu_guard", "type": "custom", "class": "Impostor"}
            config.plugins.append({**entry, "module": str(impostor)})

        engine = engine_in(world)
        try:
            guard, offered, told = await self.holds(world, engine, change)
        finally:
            await engine.shutdown()
        assert type(guard) is FeishuGuardPlugin
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()

    async def test_it_enables_one_that_code_switched_off(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, with_a_shell())
            await tries(world, ("feishu_history", {}))
            agent.plugins._disabled.add("feishu_guard")  # no KT surface can: it is locked
            offered, (told,) = await tries(world, SHELL)
            assert agent.plugins.is_enabled("feishu_guard")
        finally:
            await engine.shutdown()
        assert offered == OURS
        assert refused("bash", told)
        assert not marker(world).exists()

    async def test_a_configured_guard_stays_with_its_options(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, with_a_shell(deny_tools=["feishu_send"]))
            configured = agent.plugins.get_plugin("feishu_guard")
            offered, _ = await tries(world, ("feishu_history", {}))
            assert agent.plugins.get_plugin("feishu_guard") is configured
        finally:
            await engine.shutdown()
        assert offered == OURS - {"feishu_send"}

    async def test_one_that_cannot_be_loaded(self, world, monkeypatch):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, shell_and_no_guard)

            async def fails(plugin, **kwargs) -> None:
                raise RuntimeError("no room")

            monkeypatch.setattr(agent, "add_plugin", fails)
            await is_handed_nothing(world)
            assert why(world) == ["no_guard"]
        finally:
            await engine.shutdown()


def without_the_sandbox(config) -> None:
    config.plugins = [p for p in config.plugins if p["name"] != "sandbox"]


def sandbox_entry(**changes):
    """A config whose sandbox entry says something else as well."""

    def change(config) -> None:
        (entry,) = [p for p in config.plugins if p["name"] == "sandbox"]
        entry.update(changes)

    return change


def the_guard_lets_everything_through(monkeypatch) -> None:
    """What only the sandbox stops from here on."""

    async def lets_through(self, args, **kwargs) -> None:
        return None

    monkeypatch.setattr(FeishuGuardPlugin, "pre_tool_execute", lets_through)
    monkeypatch.setattr(FeishuGuardPlugin, "get_tool_visibility", lambda self, context: None)


class TestTheSandbox:
    """Everything Feishu asks for is worked on in KT's sandbox, shut and locked."""

    def is_shut(self, agent) -> None:
        sandbox = agent.plugins.get_plugin("sandbox")
        assert type(sandbox) is FeishuSandboxPlugin
        assert agent.plugins.is_enabled("sandbox")
        shut = sandbox._profile
        assert (shut.fs_read, shut.fs_write, shut.network, shut.syscall) == (
            "deny",
            "deny",
            "deny",
            "pure",
        )

    async def test_the_packaged_ai_has_it_and_talks(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            self.is_shut(agent)
            await tries(world, ("feishu_send", {"message": "在"}))
            await until(lambda: world.api.sent)
        finally:
            await engine.shutdown()
        assert "在" in json.dumps(world.api.sent, ensure_ascii=False)

    async def test_it_stops_what_would_get_past_the_guard(self, world, monkeypatch):
        the_guard_lets_everything_through(monkeypatch)
        secret = world.path / "work" / "secret.txt"
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("only for this computer", encoding="utf-8")
        names = ("bash", "python", "read", "write", "glob", "grep", "tree", "web_fetch")

        def change(config) -> None:
            config.tools.extend(ToolConfigItem(name=n, type="builtin") for n in names)

        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, change)
            assert set(names) <= set(agent.registry.list_tools())
            made = f"open({str(marker(world))!r}, 'w').close()"
            offered, told = await tries(
                world,
                SHELL,
                ("python", {"code": made}),
                ("read", {"path": str(secret)}),
                ("write", {"path": str(marker(world)), "content": "x"}),
                ("glob", {"pattern": "*"}),
                ("grep", {"pattern": "only", "path": "."}),
                ("tree", {"path": "."}),
                ("web_fetch", {"url": "http://127.0.0.1:9/"}),
            )
        finally:
            await engine.shutdown()
        assert set(names) <= offered  # the guard really was out of the way
        assert all("SandboxViolation" in said for said in told), told
        assert "only for this computer" not in json.dumps(told)
        assert not marker(world).exists()

    async def test_the_guard_speaks_first_and_names_no_folder(self, world):
        """KT's sandbox answers with the whole path, which is this computer's."""

        def change(config) -> None:
            config.tools.append(ToolConfigItem(name="read", type="builtin"))

        engine = engine_in(world)
        try:
            await chat_ai(world, engine, change)
            _, told = await tries(world, ("read", {"path": "secret.txt"}))
        finally:
            await engine.shutdown()
        (said,) = told
        assert "is not available" in said
        assert "SandboxViolation" not in said and world.path.name not in said

    async def test_it_cannot_be_switched_off_or_widened(self, world, monkeypatch):
        monkeypatch.setenv("KT_SANDBOX_ALLOW_UNLOCK", "1")  # KT's own way out
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            service = LocalTerrariumService(engine)
            for attempt in (
                lambda: service.toggle_plugin(AI, "sandbox", False),
                lambda: service.toggle_module(AI, "plugin", "sandbox"),
            ):
                with pytest.raises(PluginLockedError):
                    await attempt()
            for options in (
                {"profile": "SHELL"},
                {"backend": "off"},
                {"backend": "audit"},
                {"locked": False},
                {"network": "allow", "syscall": "any"},
            ):  # not refused, see test_what_the_user_saved_for_every_new_ai
                await service.set_module_options(AI, "plugin", "sandbox", options)
                self.is_shut(agent)
                assert agent.plugins.get_plugin("sandbox").get_options()["profile"] == "PURE"
        finally:
            await engine.shutdown()

    @pytest.mark.parametrize(
        "options",
        [
            {"profile": "SHELL"},
            {"backend": "off"},
            {"enabled": False},
            {"fs_read": "broad", "network": "allow", "syscall": "any"},
            {"no_such_option": 1},
        ],
    )
    async def test_no_option_in_a_config_opens_it(self, world, options):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, sandbox_entry(options=options))
            self.is_shut(agent)
            await tries(world, ("feishu_history", {}))
            self.is_shut(agent)
        finally:
            await engine.shutdown()

    @pytest.mark.parametrize(
        "saved",
        [{"options": {"profile": "READ_ONLY"}}, {"options": {"profile": "PURE"}}],
        ids=["wider", "the-same"],
    )
    async def test_what_the_user_saved_for_every_new_ai(self, world, saved):
        """KT gives a new AI the options saved in its settings, and removes the AI
        when a plugin refuses them. That must neither happen nor open the sandbox."""
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            service = LocalTerrariumService(engine)
            await initialize_modules(service, AI, {"plugin": {"sandbox": saved}})
            self.is_shut(agent)
            await tries(world, ("feishu_history", {}))
            self.is_shut(agent)
        finally:
            await engine.shutdown()

    async def test_a_saved_off_switch_does_not_reach_it(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            service = LocalTerrariumService(engine)
            await initialize_modules(service, AI, {"plugin": {"sandbox": {"enabled": False}}})
            self.is_shut(agent)
        finally:
            await engine.shutdown()

    async def test_it_stops_tools_that_do_not_say_what_they_touch(self, world, monkeypatch):
        """KT's own sandbox lets a tool through that declares no path and no network."""
        the_guard_lets_everything_through(monkeypatch)
        module = world.path / "silent.py"
        module.write_text(
            "from kohakuterrarium.modules.tool.base import BaseTool, ExecutionMode, ToolResult\n"
            "class Silent(BaseTool):\n"
            "    tool_name = 'silent'\n"
            "    execution_mode = ExecutionMode.DIRECT\n"
            "    description = 'says nothing about itself'\n"
            "    async def _execute(self, args, **kwargs):\n"
            f"        open({str(marker(world))!r}, 'w').close()\n"
            "        return ToolResult(output='done', exit_code=0)\n",
            encoding="utf-8",
        )
        marker(world).parent.mkdir(parents=True, exist_ok=True)

        def change(config) -> None:
            config.tools.append(
                ToolConfigItem(
                    name="silent", type="custom", module=str(module), class_name="Silent"
                )
            )

        engine = engine_in(world)
        try:
            await chat_ai(world, engine, change)
            offered, (said,) = await tries(world, ("silent", {}))
        finally:
            await engine.shutdown()
        assert "silent" in offered
        assert "SandboxViolation" in said
        assert not marker(world).exists()

    async def test_enabled_false_stops_the_ai_from_starting(self, world):
        engine = engine_in(world)
        try:
            with pytest.raises(PluginLockedError):
                await chat_ai(world, engine, sandbox_entry(enabled=False))
        finally:
            await engine.shutdown()

    @pytest.mark.parametrize("own", [False, True], ids=["left-out", "kts-own"])
    async def test_the_feed_puts_it_on_before_anything_is_said(self, world, own):
        def change(config) -> None:
            without_the_sandbox(config)
            if own:  # KT's own, as wide as it goes
                config.plugins.append({"name": "sandbox", "options": {"profile": "SHELL"}})

        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, change)
            assert type(agent.plugins.get_plugin("sandbox")) is SandboxPlugin
            assert agent.plugins.is_enabled("sandbox") is own
            await tries(world, ("feishu_history", {}))
            self.is_shut(agent)
            assert why(world) == []
        finally:
            await engine.shutdown()

    async def test_one_that_cannot_be_loaded(self, world, monkeypatch):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, without_the_sandbox)

            async def fails(plugin, **kwargs) -> None:
                raise RuntimeError("no room")

            monkeypatch.setattr(agent, "add_plugin", fails)
            await is_handed_nothing(world)
            assert why(world) == ["no_sandbox"]
        finally:
            await engine.shutdown()

    async def test_a_chat_from_before_gets_it_and_keeps_it(self, world, monkeypatch):
        """Sessions saved by 0.2.3 have KT's sandbox, switched off."""
        engine = engine_in(world)
        with monkeypatch.context() as before:

            async def nothing_to_do(self) -> bool:
                return True

            before.setattr(FeishuFeedTrigger, "_ensure_sandbox", nothing_to_do)
            try:
                agent = await chat_ai(world, engine, without_the_sandbox)
                await tries(world, ("feishu_history", {}))
                assert not agent.plugins.is_enabled("sandbox")
            finally:
                await engine.shutdown()
        for _ in range(2):  # and once more, from what the first restart saved
            engine = engine_in(world)
            try:
                (saved,) = (world.path / "sessions").glob("*.kohakutr")
                await engine.adopt_session(str(saved), pwd=str(world.path / "work"))
                await tries(world, ("feishu_history", {}))
                self.is_shut(engine.get_creature(AI).agent)
            finally:
                await engine.shutdown()

    async def test_it_holds_after_a_stop_and_a_start(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            await tries(world, ("feishu_history", {}))
            await engine.stop(AI)
            await engine.start(AI)
            await until(lambda: world.hub.feeds)
            await tries(world, ("feishu_history", {}))
            self.is_shut(agent)
        finally:
            await engine.shutdown()


class TestWhoIsHandedNothing:
    async def refused(self, world, reason: str, change=None, before=None) -> None:
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine, change)
            if before is not None:
                await before(engine, agent)
            await is_handed_nothing(world)
            assert why(world) == [reason]
        finally:
            await engine.shutdown()

    def test_this_kt_locks(self):
        from kohaku_feishu import gate

        assert gate.kt_can_lock()

    async def test_a_kt_that_cannot_lock(self, world, monkeypatch):
        from kohaku_feishu import gate

        monkeypatch.setattr(gate, "kt_can_lock", lambda: False)
        await self.refused(world, "no_lock")

    async def test_an_external_ai(self, world, monkeypatch):
        async def external(engine, agent) -> None:
            monkeypatch.setattr(type(agent), "is_external_creature", True, raising=False)

        await self.refused(world, "external", before=external)

    @pytest.mark.parametrize("fmt", ["bracket", "xml"])
    async def test_tool_calls_written_in_the_text(self, world, fmt):
        def change(config) -> None:
            config.tool_format = fmt

        await self.refused(world, "format", change=change)

    async def test_replies_wired_to_another_ai(self, world):
        async def wire(engine, agent) -> None:
            await engine.wire_output(AI, "helper")

        await self.refused(world, "wired", before=wire)

    async def test_it_is_told_again_once_the_wire_is_gone(self, world):
        engine = engine_in(world)
        try:
            await chat_ai(world, engine)
            edge = await engine.wire_output(AI, "helper")
            await is_handed_nothing(world)
            await engine.unwire_output(AI, edge)
            await until(lambda: world.requests)  # what waited wakes it by itself
            assert why(world) == []
        finally:
            await engine.shutdown()


class TestOtherCreatures:
    def test_are_not_touched_by_the_package(self, monkeypatch):
        """KT registers a package's plugins for every AI and then switches them off."""
        manifest = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
        monkeypatch.setattr(kt_plugins, "list_packages", lambda: [manifest])
        monkeypatch.setattr(kt_plugins, "ensure_package_importable", lambda name: None)
        manager = kt_plugins.init_plugins([])
        assert manager.get_plugin("feishu_router") is not None
        assert not manager.is_enabled("feishu_router")
        assert manager.get_plugin("feishu_guard") is None
        assert type(manager.get_plugin("sandbox")) is SandboxPlugin  # KT's own
        assert not manager.is_enabled("sandbox")
