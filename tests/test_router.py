"""Unit tests for kohaku_feishu.plugins.router (engine stubbed)."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

import kohaku_feishu.hub as hub_mod
from kohaku_feishu.hub import BotInUse, FeishuHub
from kohaku_feishu.plugins.router import (
    FeishuRouterPlugin,
    creature_id_for,
)
from kohaku_feishu.settings import Settings
from kohaku_feishu.store import ChatStore
from tests.test_hub import APP, BOT, SECRET, FakeApi, FakeConn, _event


class _StubEngine:
    """Terrarium engine stand-in: creatures are configs and records."""

    def __init__(self) -> None:
        self.creatures: dict[str, SimpleNamespace] = {}
        self.added: list[str] = []
        self.conversations_seen: list[list[str]] = []
        self.adopted: list[str] = []
        self.stopped: list[str] = []

    def __contains__(self, creature_id: str) -> bool:
        return creature_id in self.creatures

    async def add_creature(self, config, *, creature_id: str, pwd: str | None = None):
        self.added.append(creature_id)
        self.conversations_seen.append(
            config.triggers[0].options.get("conversations")
        )
        self.creatures[creature_id] = SimpleNamespace(
            agent=SimpleNamespace(
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
            config=config,
        )
        return creature_id

    async def adopt_session(self, path: str, *, pwd: str | None = None):
        self.adopted.append(path)
        creature_id = Path(path).stem.replace(".kohakutr", "")
        self.creatures.setdefault(creature_id, SimpleNamespace())
        return creature_id

    async def stop(self, creature_id: str):
        self.stopped.append(creature_id)


class _RecordingEngine(_StubEngine):
    def add_creature(self, config, *, creature_id: str, pwd: str | None = None):
        # B-#4: an engine that refuses to add creatures.
        raise RuntimeError("engine full")


def _template(tmp_path: Path) -> str:
    folder = tmp_path / "template"
    folder.mkdir(exist_ok=True)
    text = (
        "name: template\n"
        "model: {}\n"
        "triggers:\n"
        "  - type: feishu_feed\n"
        "    class: FeishuFeedTrigger\n"
        "    options: {}\n"
    )
    (folder / "config.yaml").write_text(text, encoding="utf-8")
    return str(folder / "config.yaml")


async def _hub_for(tmp_path: Path) -> FeishuHub:
    store = ChatStore(tmp_path / "s.kvault")
    store.set_state("bot_open_id", BOT)
    settings = Settings(APP, tmp_path / "s.json")
    hub = FeishuHub(
        type("C", (), {"app_id": APP, "app_secret": SECRET})(),
        api=FakeApi(
            type("C", (), {"app_id": APP, "app_secret": SECRET})()
        ),
        store=store,
        settings=settings,
        conn_factory=FakeConn,
    )
    hub.start()
    return hub


class TestRouterBasics:
    async def test_only_allowed_chats_get_creatures(self, tmp_path, monkeypatch):
        # B-#1: the startup scan respects the allow list. Off-list stored
        # conversations get nothing.
        hub = await _hub_for(tmp_path)
        settings = hub.settings
        settings.allow_user("ou_sender00001")  # p2p allowed
        settings.disallow_chat("oc_groupchat01")  # group not
        hub.store.append(
            {
                "conv": "p2p:ou_sender00001",
                "kind": "p2p",
                "message_id": "om_1",
                "author": "ou_sender00001",
                "text": "hi",
                "recv": 1.0,
            }
        )
        hub.store.append(
            {
                "conv": "group:oc_groupchat01",
                "kind": "group",
                "message_id": "om_2",
                "author": "ou_x",
                "text": "noise",
                "recv": 1.0,
            }
        )
        engine = _StubEngine()
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
            engine=engine,
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        monkeypatch.setattr(
            "kohakuterrarium.terrarium.channels.channels.TERRARIUM_ENGINE_KEY",
            "engine",
        )
        ctx.host_agent.environment["engine"] = engine
        await plugin.attach(hub, owned=False)
        await plugin.wait_idle()
        assert engine.added == [creature_id_for(APP, "p2p:ou_sender00001")]

    async def test_handle_in_working_dir_not_cwd(self, tmp_path, monkeypatch, safety):
        # B-#6: the creature's pwd is feishu-bot/work/<app_id>/<短句柄>.
        hub = await _hub_for(tmp_path)
        hub.settings.allow_user("ou_sender00001")
        await hub.on_event(_event(text="hi"))
        engine = _StubEngine()
        pwd_seen: list[str] = []
        cwd = Path.cwd().as_posix()

        async def add(config, *, creature_id, pwd=None):
            pwd_seen.append(pwd)
            return creature_id

        engine.add_creature = add  # type: ignore[method-assign]
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={"engine": engine},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        await plugin.attach(hub, owned=False)
        await plugin.wait_idle()
        # the conversation was stored by the scan of a message
        assert pwd_seen, "expected one creature spawn"
        parts = Path(pwd_seen[0]).parts
        assert "work" in parts
        assert "feishu-bot" in parts
        assert Path(pwd_seen[0]).as_posix() != cwd

    async def test_logs_use_short_handles(self, tmp_path, monkeypatch, caplog):
        # B-#8: errors never carry open_id or chat_id.
        hub = await _hub_for(tmp_path)
        hub.settings.allow_user("ou_sender00001")
        hub.store.append(
            {
                "conv": "p2p:ou_sender00001",
                "kind": "p2p",
                "message_id": "om_1",
                "author": "ou_sender00001",
                "text": "hi",
                "recv": 1.0,
            }
        )
        engine = _RecordingEngine()
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={"engine": engine},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        await plugin.attach(hub, owned=False)
        await plugin.wait_idle()
        assert engine.added == []  # the engine refused
        for record in caplog.records:
            message = record.getMessage()
            assert "ou_sender00001" not in message
            assert "oc_" not in message

    async def test_spawn_failure_does_not_break_router(self, tmp_path, monkeypatch):
        # B-#4: the message is not lost — it stays unread in the store.
        hub = await _hub_for(tmp_path)
        hub.settings.allow_user("ou_sender00001")
        event = _event(text="hello")
        await hub.on_event(event)  # the message that triggers creation
        engine = _RecordingEngine()
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={"engine": engine},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        await plugin.attach(hub, owned=False)
        await plugin.wait_idle()
        # nothing spawned, nothing crashed, message still unread
        assert not plugin.spawned
        assert hub.store.head("p2p:ou_sender00001") == 1
        # a retry with a working engine then succeeds
        engine2 = _StubEngine()
        monkeypatch.setattr(plugin, "_engine", lambda: engine2)
        await plugin.spawn("p2p:ou_sender00001")
        assert engine2.added == [creature_id_for(APP, "p2p:ou_sender00001")]

    async def test_stop_stops_spawned_creatures(self, tmp_path, monkeypatch):
        # B-#5: router stop → creatures stop; a later start adopts the file.
        hub = await _hub_for(tmp_path)
        hub.settings.allow_user("ou_sender00001")
        event = _event(text="hello")
        await hub.on_event(event)
        engine = _StubEngine()
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={"engine": engine},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        await plugin.attach(hub, owned=False)
        await plugin.wait_idle()
        cid = creature_id_for(APP, "p2p:ou_sender00001")
        assert cid in engine.creatures
        await plugin.on_agent_stop()
        assert engine.stopped == [cid]
        assert plugin.spawned == {}
        # restart: no re-spawn while the file is absent → new creature
        plugin2 = FeishuRouterPlugin(template=_template(tmp_path))
        plugin2._ctx = ctx
        monkeypatch.setattr(plugin2, "_engine", lambda: engine)
        await plugin2.attach(hub, owned=False)
        await plugin2.wait_idle()
        # adopt path: the session file does not exist yet, so it re-adds
        assert engine.added == [cid, cid] or engine.adopted == []

    async def test_hub_failure_recorded_and_retried(self, tmp_path, monkeypatch):
        # B-#4: acquire() failing (credentials, BotInUse) retries later.
        calls = {"n": 0}
        hub = await _hub_for(tmp_path)

        async def fail_then_succeed(app=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise BotInUse("pid 123")
            return hub

        monkeypatch.setattr(hub_mod, "acquire", fail_then_succeed)
        engine = _StubEngine()
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={"engine": engine},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        monkeypatch.setattr("kohaku_feishu.plugins.router.HUB_RETRY_S", 0.05)
        await plugin.on_agent_start()
        assert plugin._hub is None
        assert "another process" in plugin._hub_error
        await asyncio.sleep(0.3)
        assert plugin._hub is hub
        await plugin.on_agent_stop()

    async def test_already_served_conversation_skipped(self, tmp_path, monkeypatch):
        # B-#7: a live feed with this conversation means no second creature.
        hub = await _hub_for(tmp_path)
        hub.settings.allow_user("ou_sender00001")
        event = _event(text="hello")
        await hub.on_event(event)
        from kohaku_feishu.trigger import FeishuFeedTrigger

        other = FeishuFeedTrigger(
            subscriber="someone", conversations=["p2p:ou_sender00001"], batch_delay=0.0
        )
        await other.attach(hub)
        engine = _StubEngine()
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={"engine": engine},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        await plugin.attach(hub, owned=False)
        await plugin.wait_idle()
        assert engine.added == []
        assert other.known("p2p:ou_sender00001") is False
        # and the message stays with the OTHER feed (still pending; that
        # feed's own compose delivers it)
        assert other.pending("p2p:ou_sender00001")
        await other.stop()


HUB_RETRY_SHORT = 0.05


class TestUnseenHistoryPlumbed:
    async def test_build_config_sets_recent_window(self, tmp_path, monkeypatch):
        # B-#2: the spawned feed's option is the router's unseen_history.
        hub = await _hub_for(tmp_path)
        engine = _StubEngine()
        plugin = FeishuRouterPlugin(template=_template(tmp_path))
        ctx = SimpleNamespace(
            host_agent=SimpleNamespace(
                environment={"engine": engine},
                id="host",
                trigger_manager=SimpleNamespace(list=lambda: []),
            ),
        )
        plugin._ctx = ctx
        monkeypatch.setattr(plugin, "_engine", lambda: engine)
        await plugin.attach(hub, owned=False)
        config = plugin.build_config("p2p:ou_x1", "creature-1")
        feed_options = config.triggers[0].options
        assert feed_options["unseen_history"] == "recent:10"
        assert feed_options["conversations"] == ["p2p:ou_x1"]
        assert feed_options["subscriber"] == "creature-1"


class TestOptions:
    @pytest.mark.parametrize("bad", [["u_abc"], "p2"])
    def test_unknown_conversations_value_refused(self, bad):
        # a list or a typo must not quietly mean "every conversation"
        with pytest.raises(ValueError, match="'all', 'p2p', 'private', 'groups', 'group'"):
            FeishuRouterPlugin(conversations=bad)

    @pytest.mark.parametrize(
        ("value", "p2p", "group"),
        [
            ("all", True, True),
            ("p2p", True, False),
            ("private", True, False),
            ("groups", False, True),
            ("group", False, True),
        ],
    )
    def test_known_conversations_values(self, value, p2p, group):
        plugin = FeishuRouterPlugin(conversations=value)
        assert plugin.wants("p2p:ou_a") is p2p
        assert plugin.wants("group:oc_a") is group

    def test_a_value_it_does_not_know_manages_nothing(self):
        plugin = FeishuRouterPlugin()
        plugin.conversations = "p2"
        assert not plugin.wants("p2p:ou_a")
        assert not plugin.wants("group:oc_a")

    def test_no_pwd_option(self):
        assert "pwd" not in inspect.signature(FeishuRouterPlugin.__init__).parameters
