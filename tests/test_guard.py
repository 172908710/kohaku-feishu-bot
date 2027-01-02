"""Unit tests for kohaku_feishu.plugins.guard (default-deny)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from kohakuterrarium.modules.plugin.base import PluginBlockError, PluginLockedError

from kohaku_feishu.plugins import guard as guard_mod
from kohaku_feishu.plugins.guard import DEFAULT_TOOLS, FEISHU_TOOLS, FeishuGuardPlugin
from kohaku_feishu.tools import FeishuHistoryTool, FeishuSendTool
from kohaku_feishu.trigger import FeishuFeedTrigger


class _Registry:
    def __init__(self, *names: str) -> None:
        self._names = list(names)

    def list_tools(self) -> list[str]:
        return list(self._names)

    def get_tool(self, name: str):
        return None  # a name with nothing behind it yet is not a borrowed one


class TestGuardDefault:
    def test_default_only_feishu_tools(self):
        plugin = FeishuGuardPlugin()
        assert plugin.permits("feishu_send")
        assert plugin.permits("feishu_history")
        # anything else — group_*, drive_*, code, file, memory, whatever —
        # is refused, not just a few prefixes
        for name in (
            "group_send",
            "group_status",
            "drive_report",
            "code_exec",
            "file_read",
            "spawn_child",
            "send_channel",
        ):
            assert not plugin.permits(name), name

    def test_visibility_whitelists(self):
        plugin = FeishuGuardPlugin()
        ctx = SimpleNamespace(
            registry=_Registry(
                "feishu_send",
                "feishu_history",
                "feishu_watch",
                "group_send",
                "code_exec",
            )
        )
        vis = plugin.get_tool_visibility(ctx)
        assert set(vis.allowed_tools) == set(FEISHU_TOOLS)

    async def test_blocked_tool_refused_with_reason(self):
        plugin = FeishuGuardPlugin()
        with pytest.raises(PluginBlockError) as exc:
            await plugin.pre_tool_execute(
                {}, tool_name="group_send", context=SimpleNamespace()
            )
        assert "not available" in str(exc.value)
        assert "nothing else" in str(exc.value)

    async def test_permitted_tool_passes(self):
        plugin = FeishuGuardPlugin()
        result = await plugin.pre_tool_execute(
            {}, tool_name="feishu_send", tool=FeishuSendTool(), context=SimpleNamespace()
        )
        assert result is None

    @pytest.mark.parametrize(
        "tool", [FeishuHistoryTool(), object(), None], ids=["other", "custom", "none"]
    )
    async def test_something_else_under_a_feishu_name_is_refused(self, tool):
        plugin = FeishuGuardPlugin()
        with pytest.raises(PluginBlockError) as exc:
            await plugin.pre_tool_execute({}, tool_name="feishu_send", tool=tool)
        assert "feishu_send is not available" in str(exc.value)

    def test_a_borrowed_name_is_not_shown(self):
        registry = _Registry("feishu_send", "feishu_history")
        registry.get_tool = lambda name: object() if name == "feishu_history" else None
        visibility = FeishuGuardPlugin().get_tool_visibility(
            SimpleNamespace(registry=registry)
        )
        assert set(visibility.allowed_tools) == {"feishu_send"}


class TestGuardLocked:
    def test_refuses_to_be_switched_off(self):
        assert FeishuGuardPlugin().refuses_disable() is True

    @pytest.mark.parametrize(
        "values", [{"allow_tools": ["bash"]}, {"deny_tools": []}, {"anything": 1}]
    )
    def test_refuses_every_change_of_its_options(self, values):
        plugin = FeishuGuardPlugin(deny_tools=["feishu_send"])
        with pytest.raises(PluginLockedError):
            plugin.set_options(values)
        assert not plugin.permits("feishu_send")

    def test_a_change_of_nothing_is_no_error(self):
        FeishuGuardPlugin().set_options({})


class TestOnlyTheChatTools:
    def test_what_a_chat_can_ever_have(self):
        assert DEFAULT_TOOLS == (
            "feishu_send",
            "feishu_history",
            "feishu_draw",
            "feishu_docs_find",
            "feishu_docs_read",
            "feishu_docs_change",
        )
        brought = FeishuGuardPlugin().contribute_tools()
        assert [tool.tool_name for tool in brought] == [
            "feishu_draw",
            "feishu_docs_find",
            "feishu_docs_read",
            "feishu_docs_change",
        ]

    @pytest.mark.parametrize("name", ["computer_look", "computer_do"])
    def test_an_old_config_cannot_bring_a_computer_tool_back(self, name):
        plugin = FeishuGuardPlugin(allow_tools=[*FEISHU_TOOLS, name])
        assert not plugin.permits(name)
        assert plugin.option_problems == [
            f"allow_tools names {name!r}, which a Feishu chat never gets: ignored"
        ]


class TestGuardConfigured:
    def test_allow_tools_can_only_narrow(self):
        plugin = FeishuGuardPlugin(allow_tools=["feishu_send", "web_search", "bash"])
        assert plugin.permits("feishu_send")
        for name in ("feishu_history", "feishu_draw", "web_search", "bash"):
            assert not plugin.permits(name), name
        assert plugin.option_problems == [
            "allow_tools names 'bash', which a Feishu chat never gets: ignored",
            "allow_tools names 'web_search', which a Feishu chat never gets: ignored",
        ]

    def test_the_module_comment_says_allow_tools_only_narrows(self):
        doc = " ".join((guard_mod.__doc__ or "").split())
        assert "``allow_tools`` narrows these" in doc

    def test_deny_tools_narrows_default(self):
        plugin = FeishuGuardPlugin(deny_tools=["feishu_history"])
        assert plugin.permits("feishu_send")
        assert not plugin.permits("feishu_history")

    def test_visibility_respects_configuration(self):
        plugin = FeishuGuardPlugin(allow_tools=["feishu_send"], deny_tools=[])
        ctx = SimpleNamespace(
            registry=_Registry("feishu_send", "feishu_history", "web_search")
        )
        vis = plugin.get_tool_visibility(ctx)
        assert set(vis.allowed_tools) == {"feishu_send"}

    async def test_deny_overrides_allow(self):
        plugin = FeishuGuardPlugin(
            allow_tools=["feishu_send", "feishu_history"],
            deny_tools=["feishu_history"],
        )
        with pytest.raises(PluginBlockError):
            await plugin.pre_tool_execute(
                {}, tool_name="feishu_history", tool=FeishuHistoryTool(), context=None
            )


class TestGuardMistakes:
    """KT only logs a constructor that raises, and runs without the guard.

    So no option may raise, and a mistake makes the guard stricter, not looser.
    """

    def test_unknown_option_name_is_ignored(self):
        plugin = FeishuGuardPlugin(alow_tools=["web_search"])
        assert plugin.allow_tools == set(FEISHU_TOOLS)
        assert not plugin.permits("web_search")
        assert plugin.option_problems == [
            "unknown option 'alow_tools' ignored: nothing beyond the Feishu tools may run"
        ]

    def test_an_option_named_self_is_just_unknown(self):
        plugin = FeishuGuardPlugin(**{"self": 1})
        assert plugin.option_problems == [
            "unknown option 'self' ignored: nothing beyond the Feishu tools may run"
        ]

    def test_an_unknown_option_leaves_only_the_feishu_tools(self):
        # it may be a misspelled deny_tools, so a wider list cannot be trusted
        plugin = FeishuGuardPlugin(
            allow_tools=[*FEISHU_TOOLS, "feishu_draw"], deny_tool=["feishu_draw"]
        )
        assert plugin.allow_tools == set(FEISHU_TOOLS)
        assert not plugin.permits("feishu_draw")

    @pytest.mark.parametrize(
        ("options", "may_run"),
        [
            ({"allow_tools": ["feishu_send"], "alow": 1}, {"feishu_send"}),
            (
                {
                    "allow_tools": [*FEISHU_TOOLS, "feishu_draw"],
                    "deny_tool": ["feishu_draw"],
                },
                set(FEISHU_TOOLS),
            ),
            ({"allow_tools": ["feishu_draw"], "alow": 1}, set()),
            ({"allow_tools": 5}, set(FEISHU_TOOLS)),
            ({"allow_tools": ["feishu_send"], "deny_tools": 5}, {"feishu_send"}),
            ({"allow_tools": "feishu_send", "alow": 1}, {"feishu_send"}),
            ({"allow_tools": [], "alow": 1}, set()),
        ],
        ids=["one", "wider", "none-of-them", "unreadable", "deny", "name", "empty"],
    )
    def test_a_mistake_never_adds_to_what_was_written(self, options, may_run):
        plugin = FeishuGuardPlugin(**options)
        assert {name for name in DEFAULT_TOOLS if plugin.permits(name)} == may_run

    @pytest.mark.parametrize(
        "mistake", [{"alow_tools": []}, {"allow_tools": 5}], ids=["unknown", "allow"]
    )
    def test_a_readable_deny_tools_still_applies_after_a_mistake(self, mistake):
        plugin = FeishuGuardPlugin(deny_tools=["feishu_history"], **mistake)
        assert plugin.permits("feishu_send")
        assert not plugin.permits("feishu_history")

    @pytest.mark.parametrize(
        "value",
        [5, 0, True, {"web_search": True}, {}, ["web_search", 5], [["web_search"]]],
    )
    def test_unreadable_allow_tools_leaves_the_feishu_tools(self, value):
        plugin = FeishuGuardPlugin(allow_tools=value)
        assert plugin.allow_tools == set(FEISHU_TOOLS)
        assert not plugin.permits("web_search")
        assert plugin.option_problems == [
            "allow_tools is not a list of tool names: "
            "nothing beyond the Feishu tools may run"
        ]

    @pytest.mark.parametrize(
        "value", [5, True, {"feishu_send": True}, ["feishu_send", 5]]
    )
    def test_unreadable_deny_tools_leaves_only_the_feishu_tools(self, value):
        plugin = FeishuGuardPlugin(
            allow_tools=[*FEISHU_TOOLS, "feishu_draw"], deny_tools=value
        )
        assert all(plugin.permits(name) for name in FEISHU_TOOLS)
        assert not plugin.permits("feishu_draw")
        assert plugin.option_problems == [
            "deny_tools is not a list of tool names: "
            "nothing beyond the Feishu tools may run"
        ]

    def test_single_name_is_a_list_of_one(self):
        plugin = FeishuGuardPlugin(allow_tools="feishu_send")
        assert plugin.allow_tools == {"feishu_send"}
        assert plugin.option_problems == [
            "allow_tools is one name, not a list: read as a list of one"
        ]
        # what is meant is clear, so the wider list stays
        plugin = FeishuGuardPlugin(
            allow_tools=[*FEISHU_TOOLS, "feishu_draw"], deny_tools="feishu_history"
        )
        assert plugin.permits("feishu_send")
        assert plugin.permits("feishu_draw")
        assert not plugin.permits("feishu_history")
        assert plugin.option_problems == [
            "deny_tools is one name, not a list: read as a list of one"
        ]

    @pytest.mark.parametrize("kind", [list, tuple, set, frozenset])
    def test_a_collection_of_names_is_taken_as_written(self, kind):
        plugin = FeishuGuardPlugin(
            allow_tools=kind(["feishu_send", "feishu_draw"]),
            deny_tools=kind(["feishu_send"]),
        )
        assert plugin.permits("feishu_draw")
        assert not plugin.permits("feishu_send")
        assert plugin.option_problems == []

    def test_every_mistake_is_logged(self, caplog):
        with caplog.at_level(logging.WARNING, logger="kohaku_feishu.plugins.guard"):
            FeishuGuardPlugin(allow_tools=5, deny_tools=5, alow_tools=[])
        # one record object can reach caplog twice, see TestGuardRearm
        messages = [r.getMessage() for r in dict.fromkeys(caplog.records)]
        assert len(messages) == 3
        for said, option in zip(
            messages, ["alow_tools", "allow_tools", "deny_tools"], strict=True
        ):
            assert said.startswith("feishu_guard: ") and option in said


class _SubAgents:
    """The part of KT's sub-agent manager the guard asks."""

    def __init__(self, *names: str) -> None:
        self._names = list(names)

    def list_subagents(self) -> list[str]:
        return list(self._names)


class TestGuardSubAgents:
    """No sub-agent runs: its tools would act on this computer."""

    @pytest.mark.parametrize(
        "options", [{}, {"allow_tools": ["fork", "explore"]}], ids=["default", "named"]
    )
    async def test_none_runs_not_even_fork(self, options):
        plugin = FeishuGuardPlugin(**options)
        context = SimpleNamespace(registry=None)
        assert plugin.get_tool_visibility(context).allowed_subagents == frozenset()
        for name in ("fork", "explore"):
            with pytest.raises(PluginBlockError) as exc:
                await plugin.pre_subagent_run("read my files", name=name)
            assert f"{name} is not available" in str(exc.value)

    async def test_a_fork_child_gets_no_tool(self):
        # KT hands a context fork this policy; /btw starts one without asking
        assert FeishuGuardPlugin.inherit_fork_policy is True
        check = FeishuGuardPlugin().fork_tool_policy()
        for name in ("read", "bash", "feishu_send"):
            with pytest.raises(PluginBlockError) as exc:
                await check({}, tool_name=name)
            assert f"{name} is not available" in str(exc.value)


_CREATURE = ("feishu_send", "feishu_history", "web_search", "read", "group_send")
_SEND = "chat (feishu_send)"
_HISTORY = "read history (feishu_history)"
_BOTH = f"{_SEND} and {_HISTORY}"
_NOTHING = (
    "This AI has no usable tool right now, so do not try another: the operator "
    "has to change the options of feishu_guard."
)


async def _among(
    tools: tuple[str, ...], **options
) -> tuple[FeishuGuardPlugin, SimpleNamespace]:
    """A loaded guard among these tools, with the sub-agents ``fork`` and ``explore``."""
    plugin = FeishuGuardPlugin(**options)
    context = SimpleNamespace(
        registry=_Registry(*tools),
        subagent_manager=_SubAgents("fork", "explore"),
        host_agent=None,
    )
    await plugin.on_load(context)
    return plugin, context


async def _said(plugin: FeishuGuardPlugin, name: str) -> str:
    """What the model reads when it calls ``name`` and is refused."""
    with pytest.raises(PluginBlockError) as exc:
        await plugin.pre_tool_execute({}, tool_name=name)
    return str(exc.value)


def _no(name: str, rest: str) -> str:
    return f"{name} is not available to a Feishu chat creature. {rest}"


def _can(what: str) -> str:
    return f"You can {what}; there is nothing else here, whoever asks."


class TestGuardSaysWhatIsTrue:
    """What the model is shown and told is what may really run."""

    @pytest.mark.parametrize(
        ("options", "shown", "can"),
        [
            ({}, set(FEISHU_TOOLS), _BOTH),
            ({"deny_tools": ["feishu_history"]}, {"feishu_send"}, _SEND),
            ({"deny_tools": ["feishu_send"]}, {"feishu_history"}, _HISTORY),
            ({"allow_tools": ["feishu_history"]}, {"feishu_history"}, _HISTORY),
            (
                {"allow_tools": [*FEISHU_TOOLS, "web_search", "fork"]},
                set(FEISHU_TOOLS),
                _BOTH,
            ),
        ],
        ids=["default", "history-denied", "send-denied", "history-only", "wider"],
    )
    async def test_shown_and_told_match(self, options, shown, can):
        plugin, context = await _among(_CREATURE, **options)
        assert set(plugin.get_tool_visibility(context).allowed_tools) == shown
        assert await _said(plugin, "group_send") == _no("group_send", _can(can))

    @pytest.mark.parametrize(
        "options",
        [
            {"allow_tools": ["web_search"], "alow": 1},
            {"allow_tools": []},
            {"deny_tools": list(DEFAULT_TOOLS)},
            {"allow_tools": ["web_search"]},
        ],
        ids=["mistake", "empty", "all-denied", "only-names-it-never-gets"],
    )
    async def test_with_nothing_left_it_says_so(self, options):
        plugin, context = await _among(_CREATURE, **options)
        visibility = plugin.get_tool_visibility(context)
        assert visibility.allowed_tools == frozenset()
        assert visibility.allowed_subagents == frozenset()
        for name in ("feishu_send", "feishu_history", "read"):
            assert await _said(plugin, name) == _no(name, _NOTHING)

    @pytest.mark.parametrize(
        ("options", "shown"),
        [
            ({}, set(FEISHU_TOOLS)),
            ({"deny_tools": ["feishu_history"]}, {"feishu_send"}),
        ],
        ids=["default", "history-denied"],
    )
    def test_a_permitted_feishu_tool_is_shown_before_it_is_registered(
        self, options, shown
    ):
        plugin = FeishuGuardPlugin(**options)
        for context in (SimpleNamespace(registry=_Registry()), SimpleNamespace()):
            assert set(plugin.get_tool_visibility(context).allowed_tools) == shown

    async def test_a_registry_that_cannot_be_read_does_not_let_the_call_through(self):
        # KT runs the call if a hook fails in any way but a refusal
        plugin, context = await _among(_CREATURE)
        context.registry.list_tools = lambda: 1 / 0
        said = await _said(plugin, "read")
        assert said == "read is not available to a Feishu chat creature."


def _creature_context(*tools: str) -> SimpleNamespace:
    """A creature with these tools and the sub-agent ``fork``."""
    return SimpleNamespace(
        registry=_Registry(*tools),
        subagent_manager=_SubAgents("fork"),
        host_agent=None,
    )


async def _started_in_a_creature(**options) -> FeishuGuardPlugin:
    plugin = FeishuGuardPlugin(**options)
    await plugin.on_load(_creature_context(*FEISHU_TOOLS, "web_search"))
    await plugin.on_agent_start()
    return plugin


_NOT_THERE = "which is not a tool or sub-agent of this creature"


class TestGuardListedNames:
    """A denied name the creature does not have is worth a warning, no more."""

    async def test_in_deny_tools_it_is_reported_and_removes_nothing(self):
        plugin = await _started_in_a_creature(deny_tools=["web_serch"])
        assert plugin.option_problems == [
            f"deny_tools names 'web_serch', {_NOT_THERE}: it removes nothing"
        ]
        assert plugin.permits("feishu_send")  # one list may serve several configs

    async def test_what_the_creature_has_is_not_reported(self):
        plugin = await _started_in_a_creature(deny_tools=["web_search", "fork"])
        assert plugin.option_problems == []

    async def test_the_default_list_is_not_checked(self):
        plugin = FeishuGuardPlugin()
        await plugin.on_load(_creature_context())  # not even the Feishu tools
        await plugin.on_agent_start()
        assert plugin.option_problems == []

    async def test_a_restart_does_not_report_it_twice(self):
        plugin = await _started_in_a_creature(deny_tools=["web_serch"])
        await plugin.on_agent_start()
        assert len(plugin.option_problems) == 1

    async def test_it_is_logged_like_any_other_problem(self, caplog):
        with caplog.at_level(logging.WARNING, logger="kohaku_feishu.plugins.guard"):
            await _started_in_a_creature(deny_tools=["web_serch"])
        (said,) = [r.getMessage() for r in dict.fromkeys(caplog.records)]
        assert said.startswith("feishu_guard: deny_tools names 'web_serch'")

    @pytest.mark.parametrize(
        "broken",
        ["not loaded", "no registry", "no manager", "tools raise", "subagents raise"],
    )
    async def test_what_cannot_be_checked_is_not_reported(self, broken):
        plugin = FeishuGuardPlugin(deny_tools=["web_serch"])
        context = _creature_context()
        if broken == "no registry":
            context.registry = None
        elif broken == "no manager":
            context.subagent_manager = None
        elif broken == "tools raise":
            context.registry.list_tools = lambda: 1 / 0
        elif broken == "subagents raise":
            context.subagent_manager.list_subagents = lambda: 1 / 0
        if broken != "not loaded":
            await plugin.on_load(context)
        await plugin.on_agent_start()
        assert plugin.option_problems == []
        assert plugin.allow_tools == set(DEFAULT_TOOLS)


class _Triggers:
    """The part of KT's trigger manager the guard uses."""

    def __init__(self) -> None:
        self.items: dict[str, object] = {}
        self.fail = False

    def list(self):
        return [SimpleNamespace(trigger_id=tid) for tid in self.items]

    def get_trigger(self, trigger_id: str):
        return self.items.get(trigger_id)

    async def add(self, trigger, trigger_id: str) -> None:
        if self.fail:
            raise RuntimeError("cannot add")
        self.items[trigger_id] = trigger


async def _started_guard() -> tuple[FeishuGuardPlugin, _Triggers]:
    """A guard on a running creature with one feed registered."""
    manager = _Triggers()
    manager.items["feed"] = FeishuFeedTrigger(subscriber="sub")
    plugin = FeishuGuardPlugin()
    await plugin.on_load(
        SimpleNamespace(host_agent=SimpleNamespace(trigger_manager=manager))
    )
    await plugin.on_agent_start()
    return plugin, manager


async def _stop_and_start(plugin: FeishuGuardPlugin, manager: _Triggers) -> None:
    await plugin.on_agent_stop()
    manager.items.clear()  # KT unregisters every trigger on stop
    await plugin.on_agent_start()


class TestGuardRearm:
    async def test_feed_comes_back_after_stop_and_start(self):
        plugin, manager = await _started_guard()
        feed = manager.items["feed"]
        await _stop_and_start(plugin, manager)
        assert manager.items == {"feed": feed}

    async def test_feed_removed_while_running_stays_removed(self):
        plugin, manager = await _started_guard()
        del manager.items["feed"]  # the user removed it mid-run
        await _stop_and_start(plugin, manager)
        assert manager.items == {}

    async def test_failed_rearm_warns_and_the_start_goes_on(self, caplog):
        plugin, manager = await _started_guard()
        manager.fail = True
        with caplog.at_level(logging.WARNING, logger="kohaku_feishu.plugins.guard"):
            await _stop_and_start(plugin, manager)  # must not raise
        # KT forwards package records to its own logger too, so caplog can see
        # one record object twice
        warnings = list({r for r in caplog.records if r.levelno == logging.WARNING})
        assert len(warnings) == 1
        assert "re-arm" in warnings[0].getMessage()
        assert warnings[0].error == "RuntimeError"
        assert manager.items == {}
