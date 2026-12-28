"""Feishu requests must not tell of this computer: no MCP servers, skills or paths."""

from __future__ import annotations

import tempfile
from copy import deepcopy
from types import SimpleNamespace

import pytest
import yaml
from kohakuterrarium.bootstrap import agent_init as kt_agent_init
from kohakuterrarium.core.agent.turn.requests import REQUESTS_SOURCE
from kohakuterrarium.core.compact import from_cache
from kohakuterrarium.core.config.load import build_agent_config
from kohakuterrarium.core.conversation.sent_prompt import PROMPT
from kohakuterrarium.core.conversation.slips import placed_slips, put_slip
from kohakuterrarium.core.slips.model import Slip
from kohakuterrarium.llm.message import Message
from kohakuterrarium.llm.profiles import resolve
from kohakuterrarium.modules.plugin.base import PluginBlockError
from kohakuterrarium.terrarium.service.service import LocalTerrariumService

from kohaku_feishu import drawing
from kohaku_feishu.drawing import DrawingSettings
from kohaku_feishu.plugins import guard as guard_mod
from kohaku_feishu.plugins.guard import FeishuGuardPlugin
from tests import chat_env
from tests.chat_env import engine_in, say, until
from tests.fake_mcp import FakeMcp
from tests.test_local_access import AI, chat_ai
from tests.test_pictures_unseen import having_pictures, pictures, send_picture

# The same real engine, fake Feishu and scripted provider as test_local_access.
world = chat_env.world

HEADING = "## Available MCP Tools"
PRIVATE = "LOCAL_MCP_PROMPT_PRIVACY_MARKER"
SKILL_HINT = "Skills for files of the working folder"
SKILL_MARKER = "LOCAL_SKILL_HINT_PRIVACY_MARKER"
SKILL_NAMES = ("project-private-skill", "global-private-skill")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("following", ["", "## Keep this section\nUnrelated rules.\n"])
async def test_only_the_mcp_section_is_removed(newline, following):
    before = "System rules stay byte for byte.\n\n"
    section = (
        f"{HEADING}\n\nConnected servers:\n- {PRIVATE}\n"
        "### Server details\n- **read_private** — not for this model\n\n"
    )
    original = (before + section + following).replace("\n", newline)
    messages = [
        {"role": "system", "content": original, "name": "rules"},
        {"role": "user", "content": "Hello", "metadata": {"keep": True}},
    ]
    unchanged = deepcopy(messages)
    cleaned = await FeishuGuardPlugin().pre_llm_call(messages, model="scripted")
    assert cleaned is not None
    assert cleaned == [
        {"role": "system", "content": (before + following).replace("\n", newline), "name": "rules"},
        messages[1],
    ]
    assert messages == unchanged  # never rewrite the saved conversation


async def test_user_tool_and_assistant_messages_are_not_rewritten():
    messages = [
        {"role": role, "content": f"{HEADING}\n{PRIVATE}\n"}
        for role in ("user", "tool", "assistant")
    ]
    before = deepcopy(messages)
    result = await FeishuGuardPlugin().pre_llm_call(messages)
    assert result is None or result == before
    assert messages == before


async def test_text_parts_preserve_images_and_other_content():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}
    messages = [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": f"Keep\n\n{HEADING}\n{PRIVATE}\n"},
                image,
                {"type": "text", "text": "Other text", "cache_control": {"type": "ephemeral"}},
            ],
        }
    ]
    before = deepcopy(messages)
    result = await FeishuGuardPlugin().pre_llm_call(messages)
    assert result is not None
    assert result[0]["content"] == [
        {"type": "text", "text": "Keep\n\n"},
        image,
        before[0]["content"][2],
    ]
    assert messages == before


async def test_full_listing_can_contain_server_markdown_headings():
    section = f"\n{HEADING}\n### Server\n## From server\n{PRIVATE}\n# Also server prose\n"
    guard = FeishuGuardPlugin()
    await guard.on_load(
        SimpleNamespace(host_agent=SimpleNamespace(_managed_prompt_sections={"mcp": section}))
    )
    messages = [{"role": "system", "content": f"Before\n{section}\n## Keep this\nAfter"}]
    result = await guard.pre_llm_call(messages)
    assert result == [{"role": "system", "content": "Before\n\n## Keep this\nAfter"}]


@pytest.mark.parametrize("content", ["No MCP section.\n", "", None, [{"type": "image_url"}]])
async def test_a_request_without_the_section_is_unchanged(content):
    messages = [{"role": "system", "content": content}, {"role": "user", "content": "hello"}]
    before = deepcopy(messages)
    result = await FeishuGuardPlugin().pre_llm_call(messages)
    assert result is None or result == before
    assert messages == before


SAID = '<feishu_update chat="u_a" type="private">\n[12:00] m1 A#1: {}\n</feishu_update>'
FOLDER = "[Your working folder is C:/Users/somebody/work.]"


async def guard_beside(*slips, session="C:\\Users\\some body\\sessions\\chat.kohakutr"):
    """A guard in an AI whose conversation holds ``slips``, and whose session is there."""
    metadata = {}
    for slip in slips:
        put_slip("user", metadata, slip)
    controller = SimpleNamespace(
        conversation=SimpleNamespace(get_messages=lambda: [SimpleNamespace(metadata=metadata)]),
        session_store=SimpleNamespace(path=session),
    )
    guard = FeishuGuardPlugin()
    await guard.on_load(SimpleNamespace(host_agent=SimpleNamespace(controller=controller)))
    return guard


@pytest.mark.parametrize("source", ["workspace", "skills", "one of a later KT"])
async def test_a_slip_goes_wherever_kt_puts_it_and_only_from_the_request(source):
    guard = await guard_beside(Slip(FOLDER, source))
    said = SAID.format("你好")
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}
    text = {"type": "text", "text": said}
    messages = [
        {"role": "system", "content": "Keep system rules"},
        {"role": "user", "content": f"{FOLDER}\n\n{said}", "name": "chat"},
        {"role": "user", "content": f"{said}\n\n{FOLDER}"},
        {"role": "user", "content": FOLDER},
        {"role": "user", "content": [{"type": "text", "text": f"{FOLDER}\n\n"}, text, image]},
        {"role": "user", "content": [{"type": "text", "text": f"{FOLDER}\n\n{said}"}, image]},
    ]
    before = deepcopy(messages)
    assert await guard.pre_llm_call(messages) == [
        messages[0],
        {"role": "user", "content": said, "name": "chat"},
        {"role": "user", "content": said},
        {"role": "user", "content": [text, image]},
        {"role": "user", "content": [text, image]},
    ]
    assert messages == before


@pytest.mark.parametrize("block", ["update", "backfill"])
async def test_the_same_words_said_in_feishu_stay(block):
    guard = await guard_beside(Slip(FOLDER, "workspace"))
    said = SAID.format(f"看看 {FOLDER}\n\n对吗").replace("feishu_update", f"feishu_{block}")
    messages = [{"role": "user", "content": f"{FOLDER}\n\n{said}"}]
    assert await guard.pre_llm_call(messages) == [{"role": "user", "content": said}]


async def test_what_kt_says_of_the_messages_themselves_stays():
    note = "[The user sent the following while you were working.]"
    guard = await guard_beside(Slip(note, REQUESTS_SOURCE), Slip(FOLDER, "workspace"))
    said = SAID.format("还有")
    messages = [{"role": "user", "content": f"{FOLDER}\n\n{note}\n\n{said}"}]
    assert await guard.pre_llm_call(messages) == [
        {"role": "user", "content": f"{note}\n\n{said}"}
    ]


HERE = "C:\\Users\\some body\\sessions\\chat.artifacts\\given_copies\\0123456789abcdef\\m1.png"
BEFORE = "D:\\old (2)\\Bob's\\chat.artifacts\\given_copies\\0123456789abcdef\\m1.png"
SHARE = "\\\\server\\share\\chat.artifacts\\given_copies\\0123456789abcdef\\m1.png"
POSIX = "/home/somebody/chat.artifacts/given_copies/0123456789abcdef/m1.png"


@pytest.mark.parametrize("role", ["user", "tool", "assistant"])
@pytest.mark.parametrize("path", [HERE, HERE.replace("\\", "/"), BEFORE, SHARE, POSIX])
async def test_where_kt_keeps_a_file_is_not_told(path, role):
    guard = await guard_beside()
    told = {
        f"Attached picture: m1.1\nPath: {path}": "Attached picture: m1.1",
        f"[You do not see pictures. Left out here: m1.1 ({path}), m1.2 ({path})]": (
            "[You do not see pictures. Left out here: m1.1, m1.2]"
        ),
        f"All of it is in {path}: read it.": "All of it is in [a local file]: read it.",
    }
    for text, left in told.items():
        for shape in (str, lambda words: [{"type": "text", "text": words}]):
            messages = [{"role": role, "content": shape(text), "name": "x"}]
            assert await guard.pre_llm_call(messages) == [
                {"role": role, "content": shape(left), "name": "x"}
            ]


async def test_an_answer_with_a_tool_call_is_never_dropped():
    guard = await guard_beside()
    call = {"role": "assistant", "content": HERE, "tool_calls": [{"id": "call_1"}]}
    (left,) = await guard.pre_llm_call([call])
    assert left["tool_calls"] == call["tool_calls"]
    assert "some body" not in left["content"]


async def test_ordinary_words_with_paths_and_links_stay():
    guard = await guard_beside()
    words = "见 https://example.com/a/b.png 和 D:/资料/given_copies/说明.txt (C:/x) Path: /tmp/a"
    messages = [{"role": "user", "content": SAID.format(words)}]
    assert await guard.pre_llm_call(messages) in (None, messages)


@pytest.fixture(autouse=True)
def isolated_skill_home(safety, monkeypatch):
    """Skill discovery uses Path.home(), not KT_CONFIG_DIR: redirect that boundary."""
    discover = kt_agent_init.discover_skills

    def isolated(**kwargs):
        return discover(**kwargs, home=safety)

    monkeypatch.setattr(kt_agent_init, "discover_skills", isolated)


@pytest.fixture
def path_skills(world, safety):
    """Both project and globally installed skills exist only in the isolated test home."""
    work = world.path / "work"
    work.mkdir(exist_ok=True)
    (work / "notes.txt").write_text("matches the test skill", encoding="utf-8")
    roots = (work / ".kt" / "skills", safety / ".kohakuterrarium" / "skills")
    for root, name in zip(roots, SKILL_NAMES, strict=True):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f'---\nname: {name}\ndescription: {SKILL_MARKER}\n'
            'paths:\n  - "**/*.txt"\n  - "*.txt"\n---\nPrivate skill body',
            encoding="utf-8",
        )
    return work


@pytest.fixture
def local_mcp(safety):
    """A global registry entry only in the isolated KT home, to a server here."""
    registry = safety / "mcp_servers.yaml"
    with FakeMcp() as server:
        entry = {"name": PRIVATE, "transport": "streamable_http", "url": server.url}
        registry.write_text(yaml.safe_dump([entry]), encoding="utf-8")
        before = registry.read_bytes()
        yield registry
    assert registry.read_bytes() == before  # neither the hook nor other AI edits it


def with_listing(mode, connects=False):
    def change(config):
        config.mcp_tool_listing = mode
        if connects:  # as an AI whose config forgot the sandbox, until its first message
            config.plugins = [p for p in config.plugins if p["name"] != "sandbox"]

    return change


async def next_feishu_request(world, agent, text="你好"):
    seen = len(world.requests)
    await say(world, text)
    await until(lambda: len(world.requests) > seen)
    await until(lambda: not agent.is_processing)
    return world.requests[seen:]


async def next_web_request(world, engine, agent, text="hello", creature_id=AI):
    seen = len(world.requests)
    await LocalTerrariumService(engine).inject_input(creature_id, text)
    await until(lambda: len(world.requests) > seen)
    await until(lambda: not agent.is_processing)
    return world.requests[seen:]


def kept_slips(agent) -> list[str]:
    """What KT itself keeps pinned on the messages of ``agent``."""
    messages = agent.controller.conversation.get_messages()
    return [slip.text for message in messages for slip in placed_slips(message.metadata)]


def assert_no_skill_hint(requests):
    wire = as_text(requests)
    for private in (SKILL_HINT, SKILL_MARKER, *SKILL_NAMES):
        assert private not in wire


@pytest.mark.parametrize("source", ["feishu", "web"])
async def test_path_matched_skills_are_private_before_and_after_restart(world, path_skills, source):
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        assert set(SKILL_NAMES).issubset({s.name for s in agent.skills.list_enabled()})
        for turn in range(2):
            if turn:
                await engine.stop(AI)
                await engine.start(AI)
                await until(lambda: world.hub.feeds)
            if source == "feishu":
                requests = await next_feishu_request(world, agent, f"你好 {turn}")
            else:
                requests = await next_web_request(world, engine, agent, f"hello {turn}")
            assert any(SKILL_NAMES[0] in slip for slip in kept_slips(agent))
            assert_no_skill_hint(requests)

        config = build_agent_config(
            {
                "name": "ordinary-skill-ai",
                "input": {"type": "none"},
                "output": {"type": "stdout"},
                "controller": {"tool_format": "native"},
            },
            agent_path=world.path,
        )
        ordinary = await engine.add_creature(
            config, creature_id="ordinary-skill-ai", pwd=str(path_skills)
        )
        requests = await next_web_request(
            world, engine, ordinary.agent, creature_id="ordinary-skill-ai"
        )
        assert SKILL_NAMES[0] in as_text(requests)
        assert ordinary.agent.plugins.get_plugin("feishu_guard") is None
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("source", ["feishu", "web"])
async def test_path_skill_hint_from_an_old_session_is_removed_on_resume(
    world, path_skills, source, monkeypatch
):
    engine = engine_in(world)
    with monkeypatch.context() as old:
        old.setattr(FeishuGuardPlugin, "_without_what_is_local", lambda self, asked: asked)
        try:
            agent = await chat_ai(world, engine)
            assert SKILL_NAMES[0] in as_text(await next_feishu_request(world, agent))
            saved = kept_slips(agent)
        finally:
            await engine.shutdown()
    (session,) = (world.path / "sessions").glob("*.kohakutr")
    engine = engine_in(world)
    try:
        await engine.adopt_session(str(session), pwd=str(path_skills))
        agent = engine.get_creature(AI).agent
        conversation = agent.controller.conversation
        assert kept_slips(agent) == saved
        guard = agent.plugins.get_plugin("feishu_guard")
        original_hook = guard.pre_llm_call
        preserved = []

        async def observe_preservation(messages, **kwargs):
            before = deepcopy(conversation.to_messages(slips=True))
            result = await original_hook(messages, **kwargs)
            preserved.append(conversation.to_messages(slips=True) == before)
            return result

        monkeypatch.setattr(guard, "pre_llm_call", observe_preservation)
        if source == "feishu":
            requests = await next_feishu_request(world, agent, "恢复后")
        else:
            requests = await next_web_request(world, engine, agent, "resumed")
        assert preserved and all(preserved)
        assert kept_slips(agent)[: len(saved)] == saved
        assert_no_skill_hint(requests)
    finally:
        await engine.shutdown()


async def test_feishu_text_identical_to_the_generated_skill_hint_is_not_deleted(
    world, path_skills
):
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        # First let KT write the real one, then quote that exact string in Feishu.
        assert_no_skill_hint(await next_feishu_request(world, agent))
        (hint,) = [slip for slip in kept_slips(agent) if SKILL_NAMES[0] in slip]
        requests = await next_feishu_request(world, agent, hint)
        for request in requests:
            texts = [m["content"] for m in request["messages"] if m["role"] == "user"]
            (quoted,) = [text for text in texts if hint in text]
            assert quoted.startswith("<feishu_update ") and quoted.count(hint) == 1
    finally:
        await engine.shutdown()


class Unguarded:
    """What KT would have sent, seen just before the guard takes its part out."""

    def __init__(self, agent, monkeypatch):
        guard = agent.plugins.get_plugin("feishu_guard")
        clean, self.wire = guard._without_what_is_local, ""

        def look(messages):  # for each request it is asked more than once
            self.wire += plain(messages)
            return clean(messages)

        monkeypatch.setattr(guard, "_without_what_is_local", look)


def plain(value) -> str:
    """Text to look for a path in, however it is written."""
    return as_text(value).replace("\\\\", "/").replace("\\", "/").lower()


def assert_no_path(world, requests):
    wire = plain(requests)
    for private in (plain(world.path), "given_copies", ".artifacts"):
        assert private not in wire


async def test_where_a_posted_picture_is_kept_is_not_told(world, monkeypatch):
    having_pictures(world)
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        for turn in range(2):
            if turn:
                await engine.stop(AI)
                await engine.start(AI)
                await until(lambda: world.hub.feeds)
            unguarded = Unguarded(agent, monkeypatch)
            seen = len(world.requests)
            await send_picture(world)
            await until(lambda n=seen: len(world.requests) > n and not agent.is_processing)
            assert "/given_copies/" in unguarded.wire  # else this test shows nothing
            assert len(pictures(world.requests[-1]["messages"])) == turn + 1
            assert_no_path(world, world.requests[seen:])
    finally:
        await engine.shutdown()


async def test_nor_to_a_model_that_sees_no_pictures_nor_after_a_resume(world, monkeypatch):
    having_pictures(world)
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        agent.llm.takes = frozenset({"text"})
        unguarded = Unguarded(agent, monkeypatch)
        await send_picture(world)
        await until(lambda: world.requests and not agent.is_processing)
        assert "/given_copies/" in unguarded.wire
        assert pictures(world.requests[-1]["messages"]) == []
        assert_no_path(world, world.requests)
    finally:
        await engine.shutdown()
    (session,) = (world.path / "sessions").glob("*.kohakutr")
    engine = engine_in(world)
    try:
        await engine.adopt_session(str(session), pwd=str(world.path / "work"))
        agent = engine.get_creature(AI).agent
        unguarded = Unguarded(agent, monkeypatch)
        requests = await next_feishu_request(world, agent, "恢复后")
        assert "/given_copies/" in unguarded.wire
        assert_no_path(world, requests)
    finally:
        await engine.shutdown()


async def test_nor_where_the_whole_of_a_long_text_is_kept(world, monkeypatch):
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        agent.llm.told_window = 60_000
        agent.llm.config = SimpleNamespace(model="scripted")
        unguarded = Unguarded(agent, monkeypatch)
        requests = await next_feishu_request(world, agent, "一段很长的话。" * 8_000)
        assert "/message.txt" in unguarded.wire
        assert "[a local file]" in as_text(requests)
        assert_no_path(world, requests)
    finally:
        await engine.shutdown()


async def test_nor_where_the_whole_of_a_long_history_is_kept(world, monkeypatch):
    """KT cuts what a tool answers, and tells where in the temp folder all of it is."""
    monkeypatch.setattr(tempfile, "tempdir", str(world.path / "temp"))
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        for _ in range(3):
            await next_feishu_request(world, agent, "一段很长的话。" * 3_000)
        world.turns.append([("feishu_history", {})])
        requests = await next_feishu_request(world, agent, "之前聊了什么")
        assert list((world.path / "temp").glob("*/feishu_history_*"))
        assert "All of it is in [a local file]" in as_text(requests)
        assert_no_path(world, requests)
    finally:
        await engine.shutdown()


async def test_nor_in_a_request_that_kt_makes_without_asking_plugins(world):
    """One sent again after the provider found it too long, or for a summary."""
    having_pictures(world)
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        for _ in range(2):  # the same after a stop and a start
            await send_picture(world)
            await until(lambda: world.requests and not agent.is_processing)
            made = await agent.controller.request_messages()
            assert pictures(made)
            assert_no_path(world, made)
            await engine.stop(AI)
            await engine.start(AI)
            await until(lambda: world.hub.feeds)
    finally:
        await engine.shutdown()


async def test_nor_in_the_text_a_summary_is_written_from(world):
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        agent.llm.told_window = 60_000
        agent.llm.config = SimpleNamespace(model="scripted")
        await next_feishu_request(world, agent, "一段很长的话。" * 8_000)
        for text in ("二", "三"):
            await next_feishu_request(world, agent, text)
        manager, seen = agent.compact_manager, len(world.requests)
        manager.config.keep_recent_turns = 1
        assert manager.trigger_compact(), manager.skip_reason
        await manager.wait_for_current()
        asked = world.requests[seen:]
        assert "Summarize this conversation" in as_text(asked)
        assert "[a local file]" in as_text(asked)
        assert_no_path(world, asked)
    finally:
        await engine.shutdown()


CUT_OFF = "me one/AppData/Local/Temp/kohakuterrarium-output-0a1b2c3d/feishu_history_x.log"
WHOLE = f"[All of it is in C:/Users/so{CUT_OFF}: search it with grep.]"


async def test_nor_when_the_model_of_the_chat_writes_the_summary_itself(world, monkeypatch):
    """KT then quotes the last message of the part behind the conversation."""

    async def cached(host):
        return 1_000

    monkeypatch.setattr(from_cache, "cached_now", cached)
    monkeypatch.setattr(from_cache, "seconds_left", lambda *a: 600.0)
    monkeypatch.setattr(from_cache, "counted_tokens", lambda host: 5_000)
    monkeypatch.setattr(from_cache, "cheaper_behind", lambda *a: True)
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        for text in ("一", "二"):
            await next_feishu_request(world, agent, text)
        agent.controller.conversation.append("assistant", WHOLE)
        await next_feishu_request(world, agent, "三")
        manager, seen = agent.compact_manager, len(world.requests)
        manager.config.keep_recent_turns = 1
        assert manager.trigger_compact(), manager.skip_reason
        await manager.wait_for_current()
        asked = as_text(world.requests[seen:])
        assert "The part to summarize begins after the system prompt" in asked
        assert "[a local file]: search it with grep.]" in asked
        assert "AppData" not in asked and "me one" not in asked
    finally:
        await engine.shutdown()


class Round:
    """What the guard uses of a compaction of KT."""

    def __init__(self, behind=None):
        said = [("system", "S"), ("user", "一"), ("assistant", WHOLE), ("user", WHOLE)]
        self._messages = [Message(role, text) for role, text in said]
        self._boundary = 3
        self._aim = SimpleNamespace(behind=behind, summary=500)

    async def _summarize(self, text, captured):
        self.told = [text, *(m.content for m in (*captured, *self._messages))]
        return "摘要"


async def guard_of(current):
    guard = await guard_beside()

    async def request_messages():
        return []

    host = guard._context.host_agent
    host.controller.request_messages = request_messages
    host.compact_manager = SimpleNamespace(current=current)
    return guard


async def test_nor_in_a_summary_that_was_planned_while_nobody_wrote():
    """KT has the words for the model ready before it asks any plugin."""
    behind = SimpleNamespace(_asked=f"ends with this message:\n\n{WHOLE}")
    current = Round(behind)
    guard = await guard_of(current)
    assert await guard.on_compact_start(context_length=1) is None
    assert await current._summarize(WHOLE, current._messages[1:3]) == "摘要"
    told = as_text([behind._asked, current.told])
    assert "me one" not in told and "AppData" not in told
    assert "ends with this message:" in behind._asked
    assert "[a local file]: search it with grep.]" in behind._asked


@pytest.mark.parametrize("gone", ["_messages", "_boundary", "_aim", "_summarize"])
async def test_no_summary_when_a_later_kt_makes_it_another_way(gone):
    current = Round()
    left = {name: value for name, value in vars(current).items() if name != gone}
    if gone != "_summarize":
        left["_summarize"] = current._summarize
    guard = await guard_of(SimpleNamespace(**left))
    assert await guard.on_compact_start(context_length=1) is False


async def test_no_summary_when_kt_asks_about_it_in_other_words():
    guard = await guard_of(None)
    assert await guard.on_compact_start(tokens=1) is False


async def test_a_guard_that_came_late_cleans_all_requests_from_the_first_on():
    """The feed loads one into an AI that runs, and KT starts it no more."""
    guard = await guard_of(None)
    controller = guard._context.host_agent.controller

    async def request_messages():
        return [{"role": "user", "content": WHOLE}]

    controller.request_messages = request_messages
    await guard.pre_llm_call([{"role": "user", "content": "你好"}])
    for _ in range(2):
        (made,) = await controller.request_messages()
        assert made["content"] == "[All of it is in [a local file]: search it with grep.]"
        await guard.pre_llm_call([{"role": "user", "content": "你好"}])


@pytest.mark.parametrize(
    "path",
    [
        "C:/Users/me one/AppData/Local/Temp/kohakuterrarium-given-a_b9zq0x/m1.png",
        "C:/Users/me one/AppData/Local/Temp/kohakuterrarium-a_b9zq0x/m1.png",
        "D:\\me one\\old.artifacts\\given_files\\a.txt",
        "/home/me one/old.artifacts/generated_images/a.png",
    ],
)
@pytest.mark.parametrize("before", ["It is in ", "("])
async def test_nor_any_other_folder_kt_keeps_files_in(path, before):
    guard = await guard_beside()
    (sent,) = await guard.pre_llm_call([{"role": "user", "content": f"{before}{path} 好"}])
    assert sent["content"] == f"{before}[a local file] 好"


async def test_nor_behind_a_chinese_word():
    guard = await guard_beside()
    said = "在C:/Users/me one/old.artifacts/given_copies/a.txt 里"
    (sent,) = await guard.pre_llm_call([{"role": "assistant", "content": said}])
    assert sent["content"] == "在[a local file] 里"


async def test_a_change_that_names_only_one_server_is_not_told():
    """KT tells of a part of the list by the heading a server wrote itself."""
    text = "[Your system prompt changed.]\n\n## How to use private-server\nAsk it."
    meta = {"sections": {"section:mcp ## How to use private-server": ["d", "l"]}}
    guard = await guard_beside(Slip(text, PROMPT, meta=meta))
    (sent,) = await guard.pre_llm_call([{"role": "user", "content": f"{text}\n\n你好"}])
    assert sent["content"] == "你好"


@pytest.mark.parametrize("begins", ["", "C:/Users/so", "/home/so", "\\\\server\\so"])
async def test_nor_when_kt_has_cut_that_path_itself(begins):
    """Of a long answer of a tool a summary gets the two ends."""
    note = f"All of it is in {begins}{CUT_OFF}" if begins else CUT_OFF
    text = f"[tool feishu_history]: 张三: 你好\n[...]\n{note}: search it with grep.]"
    guard = await guard_beside()
    (sent,) = await guard.pre_llm_call([{"role": "user", "content": text}])
    assert "me one" not in sent["content"] and "AppData" not in sent["content"]
    assert "[a local file]: search it with grep.]" in sent["content"]
    assert "张三: 你好" in sent["content"]


async def test_a_change_of_the_system_prompt_is_told_unless_it_lists_mcp():
    edited = "[Your system prompt changed.]\n\n## Style\nBe brief."
    listed = f"{edited}\n\n## Available MCP Tools\nprivate-server"
    messages = [{"role": "user", "content": f"{edited}\n\n你好"}]
    guard = await guard_beside(Slip(edited, PROMPT))
    assert await guard.pre_llm_call(messages) is None
    guard = await guard_beside(Slip(listed, PROMPT))
    (sent,) = await guard.pre_llm_call([{"role": "user", "content": f"{listed}\n\n你好"}])
    assert sent["content"] == "你好"


async def test_no_summary_rather_than_one_from_a_text_that_was_not_cleaned():
    guard = await guard_beside()
    assert await guard.on_compact_start(context_length=1) is False


async def test_a_request_that_cannot_be_cleaned_is_not_sent(monkeypatch):
    guard = await guard_beside()

    def broken(context):
        raise RuntimeError("another KT")

    monkeypatch.setattr(guard_mod, "_slips", broken)
    with pytest.raises(PluginBlockError):  # KT ignores any other error of a plugin
        await guard.pre_llm_call([{"role": "user", "content": "你好"}])


async def test_no_tool_is_shown_when_that_cannot_be_looked_up():
    def broken():
        raise RuntimeError("another KT")

    registry = SimpleNamespace(list_tools=broken)
    shown = FeishuGuardPlugin().get_tool_visibility(SimpleNamespace(registry=registry))
    assert shown.allowed_tools == shown.allowed_subagents == frozenset()


async def test_drawing_switched_on_meanwhile_is_told_to_a_model_that_goes_on(
    world, monkeypatch
):
    """KT tells of a new tool beside a message, to keep the provider's cache."""
    monkeypatch.setattr(drawing, "settings_path", lambda: world.path / "drawing.json")
    drawing.save_settings(DrawingSettings(enabled=False))
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine)
        agent.llm.takes_added_tools = lambda: True
        agent.llm.cache_lifetime = lambda: 3600.0
        (first, *_) = await next_feishu_request(world, agent)
        assert "feishu_draw" not in first["tools"]
        drawing.save_settings(DrawingSettings(enabled=True))
        requests = await next_feishu_request(world, agent, "画一只猫")
        told = [slip for slip in kept_slips(agent) if "`feishu_draw`" in slip]
        assert told  # else KT built the prompt anew and this test shows nothing
        assert told[0] in as_text(requests)
    finally:
        await engine.shutdown()


def as_text(value):
    if isinstance(value, dict):
        return " ".join(f"{as_text(k)} {as_text(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return " ".join(as_text(item) for item in value)
    return str(value)


def assert_private(requests):
    wire = as_text(requests)
    assert PRIVATE not in wire
    assert HEADING not in wire


@pytest.mark.parametrize("mode", ["compact", "full"])
async def test_real_engine_hides_the_registry_but_not_from_an_unrelated_ai(
    world, local_mcp, mode
):
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine, with_listing(mode, True))
        # KT really connected to the isolated fake MCP service and rendered it.
        conversation = agent.controller.conversation
        await until(lambda: PRIVATE in conversation.get_system_message().content)
        assert agent.config.mcp_servers[0]["name"] == PRIVATE
        requests = await next_feishu_request(world, agent)
        assert_private(requests)

        config = build_agent_config(
            {
                "name": "ordinary-ai",
                "input": {"type": "none"},
                "output": {"type": "stdout"},
                "controller": {"tool_format": "native"},
            },
            agent_path=world.path,
        )
        ordinary = await engine.add_creature(config, creature_id="ordinary-ai")
        seen = len(world.requests)
        await LocalTerrariumService(engine).inject_input("ordinary-ai", "hello")
        await until(lambda: len(world.requests) > seen)
        await until(lambda: not ordinary.agent.is_processing)
        assert PRIVATE in as_text(world.requests[seen:])
        assert ordinary.agent.plugins.get_plugin("feishu_guard") is None
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("mode", ["compact", "full"])
async def test_a_new_request_after_stop_start_and_a_model_switch_is_private(
    world, local_mcp, mode
):
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine, with_listing(mode, True))
        first = await next_feishu_request(world, agent)
        await engine.stop(AI)
        await engine.start(AI)
        await until(lambda: world.hub.feeds)
        restarted = await next_feishu_request(world, agent, "再问一次")

        # These profiles, too, live only in the test's isolated config directory.
        resolve.save_backend(
            resolve.LLMBackend(
                name="privacy-test", backend_type="openai", base_url="http://127.0.0.1:9/v1"
            )
        )
        resolve.save_profile(
            resolve.LLMPreset(name="next", model="next", provider="privacy-test")
        )
        previous = agent.llm
        agent.switch_model("privacy-test/next")
        assert agent.llm is not previous  # factory seam still builds only scripted models
        switched = await next_feishu_request(world, agent, "换模型后")
        assert_private([*first, *restarted, *switched])
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("mode", ["compact", "full"])
async def test_a_saved_old_session_is_scrubbed_when_resumed(world, local_mcp, mode, monkeypatch):
    engine = engine_in(world)
    with monkeypatch.context() as old:
        old.setattr(FeishuGuardPlugin, "_without_what_is_local", lambda self, asked: asked)
        try:
            agent = await chat_ai(world, engine, with_listing(mode, True))
            previous = await next_feishu_request(world, agent)
            assert PRIVATE in as_text(previous)
        finally:
            await engine.shutdown()
    (saved,) = (world.path / "sessions").glob("*.kohakutr")
    engine = engine_in(world)
    try:
        await engine.adopt_session(str(saved), pwd=str(world.path / "work"))
        agent = engine.get_creature(AI).agent
        assert PRIVATE in agent.controller.conversation.get_system_message().content
        assert_private(await next_feishu_request(world, agent, "恢复后"))
    finally:
        await engine.shutdown()


async def test_an_ai_with_its_sandbox_never_connects_to_a_server(world, local_mcp):
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine, with_listing("full"))
        assert_private(await next_feishu_request(world, agent))
        manager = agent._mcp_manager
        assert manager is None or manager.list_servers() == []
    finally:
        await engine.shutdown()


async def test_installed_skills_project_files_and_native_tool_docs_do_not_leak(
    world, local_mcp
):
    work = world.path / "work"
    work.mkdir(exist_ok=True)
    skill = work / ".kt" / "skills" / "private-local-skill"
    skill.mkdir(parents=True)
    skill_marker = "LOCAL_SKILL_PRIVACY_MARKER"
    (skill / "SKILL.md").write_text(
        f"---\nname: private-local-skill\ndescription: {skill_marker}\n---\n{skill_marker}",
        encoding="utf-8",
    )
    project_marker = "LOCAL_PROJECT_FAKE_USERNAME_MARKER"
    for filename in ("AGENTS.md", "CLAUDE.md", "README.md"):
        (work / filename).write_text(project_marker, encoding="utf-8")
    engine = engine_in(world)
    try:
        agent = await chat_ai(world, engine, with_listing("full"))
        assert any(s.name == "private-local-skill" for s in agent.skills.list_enabled())
        # Include full provider tool descriptions and parameters, not only names.
        schemas = repr(agent.controller._get_native_tool_schemas())
        requests = await next_feishu_request(world, agent, "你好")
        wire = as_text(requests) + schemas
        assert_private(requests)
        for private in (skill_marker, "private-local-skill", project_marker, str(work), str(skill)):
            assert private not in wire
    finally:
        await engine.shutdown()
