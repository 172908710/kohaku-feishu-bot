"""KohakuTerrarium restarts: its boot restore and ``feishu_router`` both want the
saved chats. Real engine, KT's own live list and ``restore_on_boot``; who gets
there first is held by the test, not left to luck.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from kohakuterrarium.api.restore import boot as boot_restore
from kohakuterrarium.modules.plugin.base import PluginLockedError
from kohakuterrarium.session import run_state
from kohakuterrarium.session.store import SessionStore
from kohakuterrarium.studio.sessions.live import close_all, live_sessions, restore, track
from kohakuterrarium.terrarium import LocalTerrariumService
from kohakuterrarium.terrarium.resume import manifest as kt_manifest

from kohaku_feishu import drawing
from kohaku_feishu.plugins import router as router_mod
from kohaku_feishu.plugins.router import FeishuRouterPlugin, creature_id_for
from tests import chat_env
from tests.chat_env import ALICE, BOB, CHAT_TEMPLATE, engine_in, of_role, say, until
from tests.integration.world import blocks
from tests.test_hub import APP

world = chat_env.world

ROUTER = "router"
GROUP = "oc_group000001"
ONE = [f"p2p:{ALICE}"]
SEVERAL = [f"p2p:{ALICE}", f"p2p:{BOB}", f"group:{GROUP}"]
TOOLS = {"feishu_send", "feishu_history", "feishu_draw"}
DOCS = {"feishu_docs_change", "feishu_docs_find", "feishu_docs_read"}
# how long the order under test is given to happen before the held side goes on
HEAD_START = 4.0


def chat_id(cid: str) -> str:
    return creature_id_for(APP, cid)


async def write_to(world, cid: str, text: str) -> None:
    kind, _, ident = cid.partition(":")
    if kind == "p2p":
        await say(world, text, sender=ident)
    else:
        await say(world, text, group=ident)


def handled(world, text: str) -> int:
    """How often an AI was woken with ``text`` as news."""
    count = 0
    for request in world.requests:
        users = [m for m in request["messages"] if m.get("role") == "user"]
        count += bool(users) and text in blocks(str(users[-1]["content"]), "feishu_update")
    return count


async def within(seconds: float, check) -> None:
    """Wait for ``check``, or give up quietly: the other side may be waiting."""
    with contextlib.suppress(AssertionError):
        await until(check, seconds)


class Server:
    """A KT server: what it has open goes on its live list, and is restored.

    ``key`` is ``run_state.SERVER_KEY``: ``kt serve`` sets one, the desktop
    app leaves it empty.
    """

    def __init__(
        self, world, monkeypatch, chats: list[str], key: str | None = "port:1"
    ) -> None:
        self.world, self.monkeypatch, self.chats = world, monkeypatch, chats
        self.ids = {chat_id(cid) for cid in chats}
        self.boots = 0
        self.engine = None
        self.outcomes: list[dict] = []
        monkeypatch.setattr(run_state, "SERVER_KEY", key)
        monkeypatch.setattr(router_mod, "HUB_RETRY_S", 0.2)
        world.settings.allow_user(BOB)
        world.settings.allow_chat(GROUP)
        drawing.save_settings(drawing.DrawingSettings(enabled=True))

    def running(self, creature_id: str) -> bool:
        return creature_id in self.engine and self.engine.get_creature(creature_id).is_running

    def all_running(self) -> bool:
        return all(self.running(i) for i in self.ids)

    async def first_boot(self) -> None:
        """Somebody starts the router; every chat writes once."""
        self.engine = engine_in(self.world)
        config = self.world.path / "router" / "config.yaml"
        config.parent.mkdir(exist_ok=True)
        plugin = {
            "name": "feishu_router",
            "type": "package",
            "module": "kohaku_feishu.plugins.router",
            "class": "FeishuRouterPlugin",
            "options": {"template": str(CHAT_TEMPLATE)},
        }
        config.write_text(
            yaml.safe_dump(
                {
                    "name": ROUTER,
                    "system_prompt": "router",
                    "controller": {"llm": "scripted"},
                    "input": {"type": "none"},
                    "output": {"type": "stdout"},
                    "plugins": [plugin],
                }
            ),
            encoding="utf-8",
        )
        await self.engine.add_creature(
            str(config), creature_id=ROUTER, pwd=str(self.world.path / "work")
        )
        track(self.engine)
        for cid in self.chats:
            await write_to(self.world, cid, f"停机前-{cid}")
        await until(lambda: all(handled(self.world, f"停机前-{c}") for c in self.chats))
        await self.shutdown()
        rows = [Path(row["path"]).name.split(".")[0] for row in live_sessions().rows()]
        assert self.ids < set(rows) and len(rows) == len(self.ids) + 1, rows

    async def shutdown(self) -> None:
        await asyncio.sleep(0.3)  # the turns finish
        await self.engine.shutdown()

    def next_boot(self) -> asyncio.Task:
        """A new process: the same files, and KT's boot restore under way."""
        self.boots += 1
        self.monkeypatch.setattr(run_state, "BOOT_ID", f"boot{self.boots:012d}")
        self.engine = engine_in(self.world)
        service = LocalTerrariumService(self.engine)
        self.monkeypatch.setattr(
            boot_restore, "service_resolver", lambda app: lambda _dir: service
        )
        app = SimpleNamespace(state=SimpleNamespace())

        async def run() -> None:
            # as api/app.py starts it: a task whose coroutine is KT's own
            self.outcomes = await task

        task = asyncio.create_task(boot_restore.restore_on_boot(app))
        return asyncio.create_task(run())


def in_kt_restore(task: asyncio.Task) -> bool:
    return task.get_coro().__name__ == "restore_on_boot"


async def window(server: Server) -> None:
    """Time for an AI that is already up to answer while the other side is held."""
    await within(
        HEAD_START * 2,
        lambda: all(handled(server.world, f"启动中-{c}") for c in server.chats),
    )


# ── who gets there first ─────────────────────────────────────────


def hold_plugin(monkeypatch) -> asyncio.Event:
    """The router opens no chat until the returned event is set."""
    go = asyncio.Event()
    spawn = FeishuRouterPlugin.spawn

    async def held(self, cid):
        await go.wait()
        return await spawn(self, cid)

    monkeypatch.setattr(FeishuRouterPlugin, "spawn", held)
    return go


def hold_table_open(monkeypatch, server: Server) -> tuple[threading.Event, threading.Event]:
    """The first chat session opened stays half open: ``(reached, go)``."""
    reached, go = threading.Event(), threading.Event()
    opened = SessionStore._open_tables

    def held(store):
        if Path(store._path).name.split(".")[0] in server.ids and not reached.is_set():
            reached.set()
            assert go.wait(30), "never released"
        return opened(store)

    monkeypatch.setattr(SessionStore, "_open_tables", held)
    return reached, go


async def plugin_done_first(server: Server, monkeypatch, during) -> None:
    """KT gets to each chat only after the router has had time to open it."""
    target_of = restore._target_of

    async def later(path):
        if Path(path).name.split(".")[0] in server.ids:
            await within(HEAD_START, server.all_running)
        return await target_of(path)

    monkeypatch.setattr(restore, "_target_of", later)
    task = server.next_boot()
    await until(lambda: ROUTER in server.engine)
    await during()
    await task


async def plugin_opening_first(server: Server, monkeypatch, during) -> None:
    """What was seen: KT arrives while the router is opening the session."""
    reached, go = hold_table_open(monkeypatch, server)
    opener: list[str] = []
    target_of = restore._target_of

    async def later(path):
        if Path(path).name.split(".")[0] in server.ids:
            if not opener:
                await within(HEAD_START, reached.is_set)
                opener.append("router" if reached.is_set() else "kt")
        return await target_of(path)

    monkeypatch.setattr(restore, "_target_of", later)
    task = server.next_boot()
    try:
        await within(HEAD_START * 2, reached.is_set)
        await during()
        await window(server)
    finally:
        go.set()
    await task


async def kt_opening_first(server: Server, monkeypatch, during) -> None:
    """The router arrives while KT is opening the session file."""
    plugin_go = hold_plugin(monkeypatch)
    reached, go = hold_table_open(monkeypatch, server)
    task = server.next_boot()
    try:
        await until(reached.is_set)
        plugin_go.set()
        await during()
        await window(server)
    finally:
        go.set()
    await task


async def kt_half_restored(server: Server, monkeypatch, during) -> None:
    """The router arrives when KT has added the AI and not yet started it."""
    plugin_go = hold_plugin(monkeypatch)
    reached, go = asyncio.Event(), asyncio.Event()
    inject = kt_manifest.inject_saved_state_async

    async def held(agent, store, *args, **kwargs):
        chat = Path(store.path).name.split(".")[0] in server.ids
        if chat and not reached.is_set():  # KT's: the router is held until then
            reached.set()
            await go.wait()
        return await inject(agent, store, *args, **kwargs)

    monkeypatch.setattr(kt_manifest, "inject_saved_state_async", held)
    task = server.next_boot()
    try:
        await until(reached.is_set)
        plugin_go.set()
        await during()
        await window(server)
    finally:
        go.set()
    await task


async def kt_done_first(server: Server, monkeypatch, during) -> None:
    """KT has restored everything before the router looks at its chats."""
    plugin_go = hold_plugin(monkeypatch)
    task = server.next_boot()
    await until(lambda: ROUTER in server.engine)
    await during()
    await task
    plugin_go.set()


ORDERS = [
    plugin_done_first,
    plugin_opening_first,
    kt_opening_first,
    kt_half_restored,
    kt_done_first,
]


# ── what has to hold in every order ──────────────────────────────


async def assert_one_whole_ai_each(server: Server) -> None:
    engine = server.engine
    service = LocalTerrariumService(engine)
    assert {c.creature_id for c in engine.list_creatures()} == {ROUTER, *server.ids}
    for creature_id in server.ids:
        creature = engine.get_creature(creature_id)
        assert creature.is_running, creature_id
        # its session is kept, or nothing it hears from now on is remembered
        store = engine._session_stores.get(creature.graph_id)
        assert store is not None, "no session attached"
        assert not getattr(store, "_closed", False), "session closed under the AI"
        assert creature.agent.session_store is store
        with pytest.raises(PluginLockedError):
            await service.toggle_module(creature_id, "plugin", "feishu_guard")
        assert creature.agent.plugins.is_enabled("feishu_guard")
    assert len(server.world.hub.feeds) == len(server.ids)


@pytest.mark.parametrize("chats", [ONE, SEVERAL], ids=["one", "several"])
@pytest.mark.parametrize("order", ORDERS, ids=lambda f: f.__name__)
async def test_restart(world, monkeypatch, order, chats):
    await restarting(Server(world, monkeypatch, chats), order)


@pytest.mark.parametrize(
    "order", [plugin_opening_first, kt_half_restored], ids=lambda f: f.__name__
)
async def test_restart_of_the_desktop_app(world, monkeypatch, order):
    await restarting(Server(world, monkeypatch, SEVERAL, key=None), order)


async def restarting(server: Server, order) -> None:
    """Stop, restart in ``order``, restart again: nothing lost, doubled or forgotten."""
    world, monkeypatch, chats = server.world, server.monkeypatch, server.chats
    await server.first_boot()
    try:
        for cid in chats:
            await write_to(world, cid, f"停机中-{cid}")

        async def during() -> None:
            for cid in chats:
                await write_to(world, cid, f"启动中-{cid}")

        await order(server, monkeypatch, during)
        # KT brought every session back itself: none was taken from under it
        assert {o["status"] for o in server.outcomes} == {"restored"}, server.outcomes
        await until(server.all_running)
        for cid in chats:
            await until(lambda text=f"启动中-{cid}": handled(world, text))
            await write_to(world, cid, f"之后-{cid}")
        await until(lambda: all(handled(world, f"之后-{c}") for c in chats))
        await asyncio.sleep(1.0)

        await assert_one_whole_ai_each(server)
        # nobody is answered by an AI that does not remember the chat
        for request in world.requests:
            news = blocks(str(of_role(request, "user")[-1]), "feishu_update")
            for cid in chats:
                if any(f"{when}-{cid}" in news for when in ("停机中", "启动中", "之后")):
                    assert f"停机前-{cid}" in str(request["messages"]), news
        for cid in chats:
            for when in ("停机前", "停机中", "启动中", "之后"):
                assert handled(world, f"{when}-{cid}") == 1, f"{when}-{cid}"
        # the restored AI is offered the chat tools and nothing else; documents are for
        # a private chat, never for a group
        for request in world.requests:
            (cid,) = [c for c in chats if f"停机前-{c}" in str(request["messages"])]
            offered = TOOLS if cid.startswith("group:") else TOOLS | DOCS
            assert request["tools"] == offered, cid
        await server.shutdown()

        # and the next restart brings back what it heard in this one
        seen = len(world.requests)
        await server.next_boot()
        await until(server.all_running)
        for cid in chats:
            await write_to(world, cid, f"下次-{cid}")
        await until(lambda: all(handled(world, f"下次-{c}") for c in chats))
        for cid in chats:
            (request,) = [
                r for r in world.requests[seen:] if f"下次-{cid}" in str(of_role(r, "user")[-1])
            ]
            said = str(request["messages"])
            for when in ("停机前", "停机中", "启动中", "之后"):
                assert f"{when}-{cid}" in said, f"{when} forgotten after the next restart"
    finally:
        await server.engine.shutdown()
        close_all()


# ── the other ends of the waiting ────────────────────────────────


def stuck_restore(server: Server) -> tuple[asyncio.Task, asyncio.Event]:
    """A boot whose restore gets past the router only when the event is set."""
    target_of = restore._target_of
    go = asyncio.Event()

    async def stuck(path):
        if Path(path).name.split(".")[0] in server.ids:
            await go.wait()
        return await target_of(path)

    server.monkeypatch.setattr(restore, "_target_of", stuck)
    return server.next_boot(), go


@pytest.mark.parametrize("end", ["slow", "dies"])
async def test_a_chat_is_left_to_the_restore_as_long_as_it_runs(world, monkeypatch, end):
    server = Server(world, monkeypatch, ONE)
    await server.first_boot()
    task, go = stuck_restore(server)
    try:
        await write_to(world, ONE[0], "启动中")
        await asyncio.sleep(3.0)  # many turns of the retry timer
        assert not server.ids & {c.creature_id for c in server.engine.list_creatures()}
        if end == "slow":
            go.set()
        else:  # KT's task, not the one of this test that waits for it
            (restoring,) = [
                t for t in asyncio.all_tasks() if in_kt_restore(t)
            ]
            restoring.cancel()
        await until(lambda: handled(world, "启动中"))
        await asyncio.sleep(1.0)
        assert handled(world, "启动中") == 1
        await assert_one_whole_ai_each(server)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await server.engine.shutdown()
        close_all()


@pytest.mark.parametrize("why", ["no restore", "kt failed", "kt skipped it"])
async def test_a_chat_kt_does_not_bring_back_is_opened(world, monkeypatch, why):
    server = Server(world, monkeypatch, ONE)
    await server.first_boot()
    if why == "kt failed":
        resume = restore.resume_session

        async def fails(service, path, **kwargs):
            if Path(path).name.split(".")[0] in server.ids:
                raise RuntimeError("synthetic")
            return await resume(service, path, **kwargs)

        monkeypatch.setattr(restore, "resume_session", fails)
    elif why == "kt skipped it":
        monkeypatch.setattr(run_state, "SERVER_KEY", "port:2")
    if why == "kt failed":
        task = server.next_boot()
    else:  # `kt run`, --no-resume, or a restore that is over: somebody starts it
        if why == "kt skipped it":
            await server.next_boot()
        else:
            server.boots += 1
            monkeypatch.setattr(run_state, "BOOT_ID", "boot-by-hand00")
            server.engine = engine_in(world)
        await server.engine.add_creature(
            str(world.path / "router" / "config.yaml"),
            creature_id=ROUTER,
            pwd=str(world.path / "work"),
        )
        task = None
    try:
        await write_to(world, ONE[0], "启动中")
        await until(lambda: handled(world, "启动中"), 15.0)
        assert server.all_running()
    finally:
        if task is not None:
            await task
        await server.engine.shutdown()
        close_all()


async def test_a_migrated_session_is_waited_for_too(world, monkeypatch, tmp_path):
    """KT lists it under the new file name."""
    name = chat_id(ONE[0])
    live_sessions().add(
        str(tmp_path / f"{name}.kohakutr.v2"),
        session_id="g",
        session_dir=str(tmp_path),
        boot_id="an-earlier-boot",
    )
    over = asyncio.Event()

    async def restore_on_boot():
        await over.wait()

    try:
        assert not router_mod._kt_will_restore(name)
        task = asyncio.create_task(restore_on_boot())
        assert router_mod._kt_will_restore(name)
        assert not router_mod._kt_will_restore(chat_id(f"p2p:{BOB}"))
        over.set()
        await task
        assert not router_mod._kt_will_restore(name)
    finally:
        close_all()
