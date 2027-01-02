"""``feishu_guard`` plugin: a Feishu-facing creature may use its Feishu tools.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/plugins/guard.py`` with changes:
- default deny: only the Feishu tools (and feishu_draw and the document tools
  while switched on) may run, where the original blocked the
  ``group_*`` / ``drive_*`` tools and let everything else through;
- options can only take tools away: ``blocked_tools`` and ``blocked_prefixes``
  are gone, and no sub-agent runs;
- it cannot be switched off or reconfigured in a running AI;
- new: a mistake in an option is logged instead of raising, and leaves at
  most the two Feishu tools;
- new: it re-adds the feed trigger after a stop/start cycle;
- new: it brings feishu_draw and the three document tools, each of the two
  features on until switched off in the settings page, and with the document
  tools the rules for them;
- new: outgoing model requests omit KT's generated local MCP section, the
  slips KT pins on messages and the places of files KT keeps.

Nobody in Feishu may run commands, read or write files, or operate KT on the
computer KT runs on. This plugin is how that is kept, so nothing widens it:

1. Tools. Only ``feishu_send`` and ``feishu_history``, ``feishu_draw`` while
   drawing is switched on, and in one person's private chat ``feishu_docs_*``
   while documents are, are shown or run, and only as this package's own
   classes: a custom tool that takes one of the names does not run.
   ``allow_tools`` narrows these and ``deny_tools`` removes from them; any other
   name is logged and ignored. With nothing left, the model is shown no tool and
   told not to try another.
2. Sub-agents. None, ``fork`` included. KT's ``/btw`` starts a context fork
   without asking, so every tool call inside a fork is refused too, through the
   fork policy KT hands the child.
3. Lock. ``refuses_disable`` is true and ``set_options`` raises, so the
   dashboard, ``/plugin`` and saved session state can neither switch it off nor
   change it. A config that says ``enabled: false`` makes the AI fail to start.
   The lock needs KT 2.2.1; the feed delivers nothing on an older one.
4. Re-arm the feed after a stop/start cycle. KT's ``trigger_manager`` is
   wiped when the creature stops (``stop_all`` unregisters every trigger;
   ``start_all`` then has nothing to start), so a creature that stops and
   starts again in the same engine would sit deaf: no feishu_feed, no
   replies. This plugin remembers the feed trigger registered at start
   (and re-checks at stop time, so a feed the user deliberately removed
   mid-run stays removed) and re-adds it on the next start. Only the
   public ``list`` / ``get_trigger`` / ``add`` surface is used; a failure
   is logged (exception type name only) and never blocks the start.
5. Bring ``feishu_draw`` (:mod:`..drawing`) and the document tools
   (:mod:`..docstools`, :mod:`..docschange`), so that every AI with this guard
   has them, a resumed one too. Whether the model is shown them is asked again
   at each request, so a switch takes effect at once. While it has the document
   tools it is also told how to go about them: KT resumes a chat with the prompt
   it was made with, so what stands in the template never reaches an older one.
6. Request privacy. Strip KT's generated MCP system section, and the slips KT
   pinned on messages, from the outgoing request only, never the saved
   conversation or other AI. A slip is a note of KT to the model: which skills
   match the files here, the working folder, what the operator looks at. All
   go, those of a later KT too, but for the ones that say which messages came
   apart or during work, and what changed in the system prompt (none that
   lists MCP). They are found by what KT keeps of them, not by their
   wording: Feishu message text stays inside its wrapper even when someone
   quotes one. KT also tells the model
   where the file of a posted picture is, and that of a text or an answer of a
   tool it cut: a path into the session folder, or into KT's temporary ones,
   goes wherever it stands, or somebody could ask for the user name of this
   computer. KT asks no plugin about a summary of a long conversation, so the
   guard cleans what KT builds each request from, and the texts a summary is
   written from. What cannot be cleaned is not sent. ``/btw`` is left alone:
   only the operator starts it and reads its answers, which never come back
   into the chat. This is not a scrub of every possible local
   detail: operator-supplied prompts and chat text are kept. Recheck on KT
   upgrades.
7. Fail shut. ``guards_calls`` and ``refuses_unchecked`` make KT refuse a call
   when this plugin breaks while it judges it.

No option may make the constructor raise. KT builds the plugins of a config
without ``strict``: a constructor that raises is only logged, the creature
starts without the plugin, and every registered tool is then shown and run.
So mistakes are logged and kept in ``option_problems`` instead, and a mistake
may only make the guard stricter: with an unknown option (it may be a
misspelled ``deny_tools``) or a value that is not a list of names, the allow
list is cut to the Feishu tools it names, or is the two of them when
``allow_tools`` is unset or unreadable. A ``deny_tools`` that can be read still
applies. A single name is clear enough, and is read as a list of one. A denied
name that the creature does not have is only warned about, when the creature
starts: one list may serve several configs. A non-empty ``options`` that is not
a mapping (a list, say) fails inside KT before this class is called, which
nothing here can catch; the feed then finds no guard and loads this one.

Do not list this plugin in ``kohaku.yaml``. KT registers every plugin an
installed package declares on every AI and then switches it off, which a locked
plugin refuses: no AI that does not configure it would start.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kohakuterrarium.core.compact.text import extract_message_text, summary_request
from kohakuterrarium.core.conversation.slips import placed_slips
from kohakuterrarium.llm.message import changed
from kohakuterrarium.modules.plugin import base as plugin_base
from kohakuterrarium.modules.plugin.base import (
    BasePlugin,
    PluginBlockError,
    PluginContext,
    ToolVisibility,
)

from kohaku_feishu import clouddocs
from kohaku_feishu.docschange import DOCS_TOOLS, FeishuDocsChangeTool
from kohaku_feishu.docschange import rules as docs_rules
from kohaku_feishu.docstools import FeishuDocsFindTool, FeishuDocsReadTool, chat_of
from kohaku_feishu.drawing import TOOL_NAME as DRAW_TOOL
from kohaku_feishu.drawing import Askers, FeishuDrawTool, load_settings
from kohaku_feishu.tools import FeishuHistoryTool, FeishuSendTool
from kohaku_feishu.trigger import FeishuFeedTrigger

logger = logging.getLogger(__name__)

# what a chat creature is for, and all that is left after an unreadable option
FEISHU_TOOLS = ("feishu_send", "feishu_history")
# Everything a Feishu chat can ever have; feishu_draw only while switched on, the
# document tools only while switched on and only in one person's private chat
DEFAULT_TOOLS = (*FEISHU_TOOLS, DRAW_TOOL, *DOCS_TOOLS)
# the class that must be behind each of those names
OWN_TOOLS: dict[str, type] = {
    "feishu_send": FeishuSendTool,
    "feishu_history": FeishuHistoryTool,
    DRAW_TOOL: FeishuDrawTool,
    "feishu_docs_find": FeishuDocsFindTool,
    "feishu_docs_read": FeishuDocsReadTool,
    "feishu_docs_change": FeishuDocsChangeTool,
}
# absent before KT 2.2.1, where this module must still load and hide every tool
PluginLockedError: type[Exception] = getattr(plugin_base, "PluginLockedError", ValueError)
# what any option that cannot be read comes to
_NARROWED = "nothing beyond the Feishu tools may run"
# what a refusal calls the two Feishu tools, in the order it names them
_SAID = {
    "feishu_send": "chat (feishu_send)",
    "feishu_history": "read history (feishu_history)",
}
_MCP_HEADING = re.compile(r"(?m)^[ \t]*## Available MCP Tools[ \t]*(?:\r?\n|$)")
# what the feed wraps the words of a chat in (see render.py)
_CHAT = re.compile(r"(<feishu_(?:update|backfill)[ >].*?</feishu_(?:update|backfill)>)", re.DOTALL)
_NEXT_TOP_LEVEL_HEADING = re.compile(r"(?m)^[ \t]*## (?!#)")
# the sources of the slips that say nothing of this computer: which messages came
# apart, and what changed in the system prompt
_ABOUT_MESSAGES = "user_messages"
_ABOUT_PROMPT = "prompt"
# how KT names the parts of the MCP listing in such a change
_MCP_PART = "section:mcp"
# where KT keeps what it was given, also in the folder a session was in before, and
# the whole of an answer it cut. KT may cut such a path itself, behind a [...].
_KEPT = (
    # a drive, a share, a root
    r"(?:(?<![a-z])[a-z]:(?=[\\/])|(?<!\\)\\\\|(?<![^\s(])/|(?<=\[\.\.\.\]\n))"
    r"[^\n:\"<>|]{0,400}?"
    r"(?:\.artifacts|kohakuterrarium-(?:[a-z]+-)?\w{8})[\\/]"
)


def _managed_mcp_section(context: Any) -> str:
    """Return KT's current managed MCP prompt section, if the host exposes it."""
    host = getattr(context, "host_agent", None) if context is not None else None
    sections = getattr(host, "_managed_prompt_sections", None)
    section = sections.get("mcp") if isinstance(sections, dict) else None
    return section if isinstance(section, str) else ""


def _controller(context: Any) -> Any:
    return getattr(getattr(context, "host_agent", None), "controller", None)


def _may_go_out(slip: Any) -> bool:
    if slip.source == _ABOUT_PROMPT:
        parts = slip.meta.get("sections") or {}
        listed = any(str(part).startswith(_MCP_PART) for part in parts)
        return not listed and _MCP_HEADING.search(slip.text) is None
    return slip.source == _ABOUT_MESSAGES


def _slips(context: Any) -> list[str]:
    """The texts KT has pinned on messages of this conversation that must not go out."""
    controller = _controller(context)
    if controller is None:
        return []
    messages = controller.conversation.get_messages()
    slips = (slip for message in messages for slip in placed_slips(message.metadata))
    texts = {slip.text for slip in slips if not _may_go_out(slip)}
    return sorted(texts - {""}, key=len, reverse=True)  # one may be the start of another


def _session_paths(context: Any) -> re.Pattern[str]:
    """Finds a path into the folder of this session, with the words KT puts around it."""
    begins = _KEPT
    if path := getattr(getattr(_controller(context), "session_store", None), "path", None):
        folder = re.split(r"[\\/]+", str(Path(path).absolute().parent))
        begins = r"[\\/]+".join(map(re.escape, folder)) + f"|{_KEPT}"
    place = rf"(?:{begins})[^\s:\"'<>|()\[\]]*"
    return re.compile(rf"\nPath: {place}| \({place}\)|(?P<bare>{place})", re.IGNORECASE)


def _without_local(text: str, slips: list[str], paths: re.Pattern[str]) -> str:
    """``text`` without slips outside what was said in Feishu, and without paths."""
    parts = _CHAT.split(text)
    for at in range(0, len(parts), 2):  # the others are what was said
        for slip in slips:
            for said in (f"{slip}\n\n", f"\n\n{slip}", slip):
                parts[at] = parts[at].replace(said, "")
    return paths.sub(lambda found: "[a local file]" if found["bare"] else "", "".join(parts))


def _scrub_content(content: Any, slips: list[str], paths: re.Pattern[str]) -> Any:
    """A copy of ``content`` without them; empty if there was nothing else."""
    if isinstance(content, str):
        return _without_local(content, slips, paths)
    if not isinstance(content, list):
        return content
    cleaned = []
    for part in content:
        if isinstance(part, dict) and isinstance(said := part.get("text"), str):
            left = _without_local(said, slips, paths)
            if said and not left:
                continue
            part = part if left == said else {**part, "text": left}
        cleaned.append(part)
    return cleaned


def _without_mcp_section(text: str, managed: str) -> str:
    """Remove only the generated MCP section from one system-prompt string.

    The exact managed section is preferred: MCP server instructions are arbitrary
    Markdown and may contain headings of their own. The heading fallback keeps
    old/new KT versions safe when the plugin cannot inspect the host's managed
    sections; it stops at the next top-level Markdown heading.
    """
    if managed and managed in text:
        return text.replace(managed, "", 1)
    match = _MCP_HEADING.search(text)
    if match is None:
        return text
    next_heading = _NEXT_TOP_LEVEL_HEADING.search(text, match.end())
    end = next_heading.start() if next_heading is not None else len(text)
    return text[: match.start()] + text[end:]


def _scrub_system_content(content: Any, managed: str) -> tuple[Any, bool]:
    """Copy and scrub string or multimodal system content without mutating it."""
    if isinstance(content, str):
        cleaned = _without_mcp_section(content, managed)
        return cleaned, cleaned != content
    if not isinstance(content, list):
        return content, False
    changed = False
    cleaned_parts = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str):
                cleaned = _without_mcp_section(text, managed)
                if cleaned != text:
                    part = {**part, "text": cleaned}
                    changed = True
        cleaned_parts.append(part)
    return (cleaned_parts if changed else content), changed


def _borrowed(registry: Any, name: str) -> bool:
    """Whether something else has taken the name of one of this package's tools."""
    tool = registry.get_tool(name) if registry is not None else None
    return tool is not None and type(tool) is not OWN_TOOLS.get(name)


class FeishuGuardPlugin(BasePlugin):
    """Show and run only this package's Feishu tools, whatever is configured."""

    name = "feishu_guard"
    priority = 5
    description = "Hide and refuse every tool except the Feishu chat tools."
    # KT then asks fork_tool_policy about each tool a forked child calls
    inherit_fork_policy = True
    # and refuses a call that this plugin failed to judge
    guards_calls = True
    refuses_unchecked = True

    def __init__(
        self,
        /,  # so that even an option called "self" lands in ``unknown``
        allow_tools: list[str] | None = None,
        deny_tools: list[str] | None = None,
        **unknown: Any,
    ):
        super().__init__()
        # nothing here may raise: see the module docstring
        self.option_problems: list[str] = []
        for option in unknown:
            self._report(f"unknown option {option!r} ignored: {_NARROWED}")
        allow = self._names("allow_tools", allow_tools)
        deny = self._names("deny_tools", deny_tools)
        # the names the user wrote, looked up in the creature when it starts
        self._listed_deny = frozenset(deny or ())
        mistake = (
            bool(unknown)
            or (allow is None and allow_tools is not None)
            or (deny is None and deny_tools is not None)
        )
        if allow is None:
            allow = set(DEFAULT_TOOLS)
        for name in sorted(allow.difference(DEFAULT_TOOLS)):
            self._report(
                f"allow_tools names {name!r}, which a Feishu chat never gets: ignored"
            )
        # after a mistake, never more than was written, which may be less than
        # the default
        allow.intersection_update(FEISHU_TOOLS if mistake else DEFAULT_TOOLS)
        self.allow_tools = frozenset(allow)
        self.deny_tools = frozenset(deny or ())
        self._context: PluginContext | None = None
        # which messages the turn under way was shown: who feishu_draw draws for
        self._askers = Askers()
        # feed trigger ids registered at the last start/stop, for re-arming
        self._kept: dict[str, FeishuFeedTrigger] = {}

    def _names(self, option: str, value: Any) -> set[str] | None:
        """The names an option spells out; ``None`` if unset or unreadable."""
        if value is None:
            return None
        if isinstance(value, str):
            self._report(f"{option} is one name, not a list: read as a list of one")
            return {value}
        if isinstance(value, (list, tuple, set, frozenset)) and all(
            isinstance(item, str) for item in value
        ):
            return set(value)
        self._report(f"{option} is not a list of tool names: {_NARROWED}")
        return None

    def _report(self, problem: str) -> None:
        self.option_problems.append(problem)
        logger.warning("feishu_guard: %s", problem)

    def _report_once(self, problem: str) -> None:
        """For what is found at a start, so that a restart does not repeat it."""
        if problem not in self.option_problems:
            self._report(problem)

    def refuses_disable(self) -> bool:
        """Always: what keeps Feishu off this computer is not a setting."""
        return True

    def set_options(self, values: dict[str, Any]) -> dict[str, Any]:
        """Refuse every change to a running guard; the config is read at start."""
        if values:
            raise PluginLockedError(
                "feishu_guard is locked: its options are read from the creature's "
                "config when the AI starts"
            )
        return self.get_options()

    def permits(self, tool_name: str) -> bool:
        """Return whether ``tool_name`` is shown to the model and runnable."""
        if tool_name in self.deny_tools:
            return False
        return tool_name in self.allow_tools

    def _usable_tools(self, context: Any) -> frozenset[str]:
        """The tools a chat can use: what the model is shown, and told of."""
        registry = getattr(context, "registry", None)
        names = registry.list_tools() if registry is not None else []
        # a Feishu tool counts even if some registry has not loaded it yet:
        # visibility is additive later, and pre_tool_execute still gates.
        usable = frozenset(
            n
            for n in (*names, *FEISHU_TOOLS)
            if self.permits(n) and not _borrowed(registry, n)
        )
        if DRAW_TOOL in usable and not load_settings().enabled:
            usable = usable.difference({DRAW_TOOL})
        if usable.intersection(DOCS_TOOLS) and not self._documents_usable(context):
            usable = usable.difference(DOCS_TOOLS)
        return usable

    def _documents_usable(self, context: Any) -> bool:
        """A person's documents: while switched on, in the private chat of one person."""
        if not clouddocs.load_settings().enabled:
            return False
        agent = getattr(context, "host_agent", None) if context is not None else None
        return agent is not None and chat_of(agent) is not None

    def contribute_tools(self) -> list[Any]:
        """Every guarded AI has these; whether each is shown is asked each time."""
        return [
            FeishuDrawTool(self._askers),
            FeishuDocsFindTool(self._askers),
            FeishuDocsReadTool(self._askers),
            FeishuDocsChangeTool(self._askers),
        ]

    def get_tool_visibility(self, context: PluginContext) -> ToolVisibility | None:
        """Show exactly what may run, and no sub-agent."""
        # an empty set hides every member; only None would lift the restriction,
        # and so would an error
        try:
            usable = self._usable_tools(context)
        except Exception as exc:
            logger.warning("no tool is shown", extra={"error": type(exc).__name__})
            usable = frozenset()
        return ToolVisibility(allowed_tools=usable, allowed_subagents=frozenset())

    def get_prompt_content(self, context: PluginContext) -> str | None:
        """How to go about a person's documents, with those of the tools this AI has.

        KT asks before each request, and tells the model when the answer changed.
        """
        tools = self._usable_tools(context).intersection(DOCS_TOOLS)
        return docs_rules(tools) if tools else None

    async def pre_llm_call(self, messages: list[dict], **kwargs: Any) -> list[dict] | None:
        """Omit what is of this computer from this request, not from its history."""
        cleaned = self._cleaned(messages)
        try:  # KT starts no guard that comes into a running AI
            self._clean_requests()
        except Exception as exc:
            raise PluginBlockError("the requests of this AI cannot be cleaned") from exc
        self._askers.note([m for m in messages if isinstance(m, dict)])
        return None if cleaned is messages else cleaned

    async def on_compact_start(self, **kwargs: Any) -> bool | None:
        """Clean what a summary is written from; without that there is none."""
        try:
            self._clean_summary()
        except Exception as exc:  # which KT would take for consent
            logger.warning(
                "no summary of this conversation: it could not be cleaned",
                extra={"error": type(exc).__name__},
            )
            return False
        return None

    def _clean_summary(self) -> None:
        """Have the compaction under way tell a model nothing of this computer.

        Another model gets a text. The one of the chat gets the conversation once
        more, and behind it where the part to summarize ends, in the words of its
        messages; a compaction in a pause has those ready before it begins.
        """
        current = self._context.host_agent.compact_manager.current
        summarize, aim, _ = current._summarize, current._aim, current._messages
        boundary, planned = current._boundary, aim.behind
        if planned is not None:
            planned._asked  # noqa: B018 - a KT without it does not get here
        if not self._clean_requests():
            raise RuntimeError("requests are made another way")

        async def summarize_cleaned(text: str, captured: list) -> str:
            slips, paths = _slips(self._context), _session_paths(self._context)

            def clean(messages: list) -> list:
                return [
                    changed(m, content=_without_local(extract_message_text(m), [], paths))
                    for m in messages
                ]

            covered, messages = clean(captured), clean(current._messages)
            if planned is not None:
                planned._asked = summary_request(covered, messages[boundary:], aim.summary)
            current._messages = messages  # from here on KT only quotes them
            return await summarize(_without_local(text, slips, paths), covered)

        current._summarize = summarize_cleaned

    def _clean_requests(self) -> bool:
        """Have KT build each request cleaned, also one it asks no plugin about."""
        controller = _controller(self._context)
        build = getattr(controller, "request_messages", None)
        if build is None:
            return False
        if getattr(build, "cleaned_by", None) is self:
            return True

        async def request_messages() -> list[dict]:
            return self._cleaned(await build())

        request_messages.cleaned_by = self
        controller.request_messages = request_messages
        return True

    def _cleaned(self, messages: list[dict]) -> list[dict]:
        """``messages`` without what is of this computer, the same list if there is none.

        KT sends a request as it was after any error of a plugin but a refusal.
        """
        try:
            return self._without_what_is_local(messages)
        except Exception as exc:
            raise PluginBlockError(
                f"this request could not be cleaned ({type(exc).__name__}), so it is not sent"
            ) from exc

    def _without_what_is_local(self, messages: list[dict]) -> list[dict]:
        context = self._context
        managed = _managed_mcp_section(context)
        slips, paths = _slips(context), _session_paths(context)
        cleaned_messages = []
        changed = False
        for message in messages:
            if not isinstance(message, dict):
                cleaned_messages.append(message)
                continue
            role = message.get("role")
            content = message.get("content")
            if role != "system":
                left = _scrub_content(content, slips if role == "user" else [], paths)
                if left == content:
                    cleaned_messages.append(message)
                    continue
                changed = True
                if left or role != "user":  # an answer may still hold tool calls
                    cleaned_messages.append({**message, "content": left})
                continue
            content, content_changed = _scrub_system_content(content, managed)
            if not content_changed:
                cleaned_messages.append(message)
                continue
            cleaned_messages.append({**message, "content": content})
            changed = True
        return cleaned_messages if changed else messages

    async def pre_tool_execute(self, args: dict, **kwargs: Any) -> dict | None:
        """Refuse anything outside the permitted set, with the reason."""
        name = str(kwargs.get("tool_name") or "")
        self._refuse_unless_permitted(name)
        if name == DRAW_TOOL and not load_settings().enabled:
            raise PluginBlockError(f"{name} is not available: 画图功能没有打开。")
        if name in DOCS_TOOLS and not self._documents_usable(self._context):
            raise PluginBlockError(
                f"{name} is not available: 飞书文档功能没有打开，或者这里不是一个人的私聊。"  # noqa: RUF001
            )
        if type(kwargs.get("tool")) is not OWN_TOOLS.get(name):
            raise PluginBlockError(
                f"{name} is not available: the tool behind that name is not the "
                "Feishu one."
            )
        return None

    def fork_tool_policy(self) -> Callable[..., Any]:
        """What KT asks about each tool call inside a context fork."""
        return self._check_fork_tool

    async def _check_fork_tool(self, args: dict, **kwargs: Any) -> None:
        """A fork carries the chat with it, so it gets no tool at all."""
        name = str(kwargs.get("tool_name") or "")
        raise PluginBlockError(
            f"{name} is not available to a Feishu chat creature or its sub-agents. "
            "Do not try it again."
        )

    async def pre_subagent_run(self, task: str, **kwargs: Any) -> str | None:
        """Refuse every sub-agent: its tools would act on this computer."""
        name = str(kwargs.get("name") or "")
        raise PluginBlockError(
            f"{name} is not available to a Feishu chat creature, which starts no "
            "sub-agent. Do not try it again."
        )

    def _reach(self) -> str:
        """What a refusal tells the model it can still do."""
        usable = self._usable_tools(self._context)
        if not usable:
            return (
                "This AI has no usable tool right now, so do not try another: "
                "the operator has to change the options of feishu_guard."
            )
        ways = [said for tool, said in _SAID.items() if tool in usable]
        others = sorted(usable.difference(_SAID))
        if others:
            ways.append(f"use {', '.join(others)}")
        *first, last = ways
        can = f"{', '.join(first)} and {last}" if first else last
        return f"You can {can}; there is nothing else here, whoever asks."

    def _refuse_unless_permitted(self, name: str) -> None:
        if self.permits(name):
            return
        # KT runs the call if a hook fails in any way but a refusal, so what
        # cannot be looked up is left unsaid
        try:
            reach = f" {self._reach()}"
        except Exception:
            reach = ""
        raise PluginBlockError(
            f"{name} is not available to a Feishu chat creature.{reach}"
        )

    async def on_load(self, context: PluginContext) -> None:
        self._context = context

    def _manager(self) -> Any:
        agent = self._context.host_agent if self._context is not None else None
        return getattr(agent, "trigger_manager", None)

    def _registered_feeds(self) -> dict[str, FeishuFeedTrigger]:
        """The FeishuFeedTrigger entries registered right now, by id."""
        manager = self._manager()
        feeds: dict[str, FeishuFeedTrigger] = {}
        if manager is None:
            return feeds
        try:
            infos = manager.list()
        except Exception:
            return feeds
        for info in infos:
            trigger = manager.get_trigger(info.trigger_id)
            if isinstance(trigger, FeishuFeedTrigger):
                feeds[info.trigger_id] = trigger
        return feeds

    def _report_unknown_names(self) -> None:
        """Say so when ``deny_tools`` names what this creature does not have.

        Only a warning, since one list may serve several configs. KT registers
        its own tools (``group_*``, ``drive_*``) before a creature starts.
        """
        try:
            known = set(self._context.registry.list_tools())
            known.update(self._context.subagent_manager.list_subagents())
        except Exception:
            return  # what cannot be checked is not reported
        for name in sorted(self._listed_deny - known):
            self._report_once(
                f"deny_tools names {name!r}, which is not a tool or sub-agent "
                "of this creature: it removes nothing"
            )

    async def on_turn_end(self, event: Any, interrupted: bool) -> None:
        self._askers.end_turn()

    async def on_agent_start(self) -> None:
        """Clean requests, report names in vain, and re-arm a wiped feed."""
        self._clean_requests()
        self._report_unknown_names()
        manager = self._manager()
        if manager is None:
            return
        feeds = self._registered_feeds()
        if feeds:
            self._kept = feeds
            return
        if not self._kept:
            return
        for trigger_id, trigger in self._kept.items():
            try:
                await manager.add(trigger, trigger_id=trigger_id)
            except Exception as exc:
                # Never let a re-arm failure break the creature's start.
                logger.warning(
                    "feishu_guard could not re-arm the feed",
                    extra={"error": type(exc).__name__},
                )

    async def on_agent_stop(self) -> None:
        """Snapshot the feeds still registered; removed ones stay removed."""
        # KT calls this BEFORE clearing the trigger manager, so this list is
        # exactly what the user left in place during the run.
        self._kept = self._registered_feeds()
        return None


__all__ = ["DEFAULT_TOOLS", "FEISHU_TOOLS", "OWN_TOOLS", "FeishuGuardPlugin"]
