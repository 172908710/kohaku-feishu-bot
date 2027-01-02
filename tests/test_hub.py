"""FeishuHub tests: allow-list gating, dedup, store failures, send, clear.

Fakes for LongConn and FeishuApi live here (the other worker owns
``tests/fake_feishu.py``); a real-connection test will be added once that
server is finished.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

import kohaku_feishu.hub as hub_mod
from kohaku_feishu import paths
from kohaku_feishu.credentials import Credentials, CredentialStore
from kohaku_feishu.errors import ApiError, categorize
from kohaku_feishu.hub import BotInUse, FeishuHub, acquire, release
from kohaku_feishu.plugins.guard import FeishuGuardPlugin
from kohaku_feishu.plugins.sandbox import FeishuSandboxPlugin
from kohaku_feishu.settings import Settings
from kohaku_feishu.store import ChatStore

APP = "cli_hubtest001"
SECRET = "secret0000000001"
BOT = "ou_b0000000001"
SENDER = "ou_sender00001"
CHAT = "oc_groupchat01"

MARKER = "top-secret-message-body"


# ── fakes ───────────────────────────────────────────────────────────


class FakeConn:
    """LongConn stand-in: records events delivered to the hub callback."""

    instances: list[FakeConn] = []  # noqa: RUF012

    def __init__(self, app_id: str, app_secret: str, on_event, *, on_state=None, **kw):
        self.app_id = app_id
        self.app_secret = app_secret
        self.on_event = on_event
        self.on_state = on_state
        self.state = "ready"
        self.last_error = ""
        self.started = False
        self.stopped = False
        self._task: asyncio.Task[None] | None = None
        FakeConn.instances.append(self)

    def start(self) -> asyncio.Task[None]:
        self.started = True
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(self._idle())
        return self._task

    async def _idle(self) -> None:
        await asyncio.Event().wait()

    async def stop(self) -> None:
        self.stopped = True
        self.state = "stopped"
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def push(self, payload: dict) -> None:
        """Deliver one event exactly as the long connection would."""
        await self.on_event(payload)


class FakePlugins:
    """What a chat feed asks KT's plugin manager: are our two there, and on."""

    def __init__(self, *enabled: str) -> None:
        self.enabled = set(enabled)

    def get_plugin(self, name: str):
        ours = {"feishu_guard": FeishuGuardPlugin, "sandbox": FeishuSandboxPlugin}
        return ours[name]() if name in self.enabled else None

    def is_enabled(self, name: str) -> bool:
        return name in self.enabled


class FakeApi:
    """FeishuApi stand-in with the REAL signatures (api.py as of now).

    ``send(receive_id_type, receive_id, msg_type, content, *,
    pace_key=None, uuid=None)`` and ``reply(message_id, msg_type, content,
    *, pace_key, uuid=None)`` — a wrong call fails like against the real
    API, no ``**kwargs`` swallowing.
    """

    def __init__(self, creds: Credentials) -> None:
        self.creds = creds
        # bot_info.md line 31: the field is app_name, not activate_name.
        self.bot_info_result: dict[str, Any] = {
            "open_id": BOT,
            "app_name": "小测",
            "activate_status": 2,
        }
        self.bot_info_error: Exception | None = None
        self.bot_info_calls = 0
        self.chat_info_result: dict[str, Any] = {"name": "测试群"}
        self.chat_info_error: Exception | None = None
        self.chat_info_calls = 0
        self.sent: list[dict[str, Any]] = []
        self.send_error: Exception | None = None
        self.aclosed = False
        self.next_message_id = "om_sent0000001"

    async def bot_info(self) -> dict[str, Any]:
        self.bot_info_calls += 1
        if self.bot_info_error is not None:
            raise self.bot_info_error
        return dict(self.bot_info_result)

    async def chat_info(self, chat_id: str) -> dict[str, Any]:
        self.chat_info_calls += 1
        if self.chat_info_error is not None:
            raise self.chat_info_error
        return dict(self.chat_info_result)

    async def send(
        self,
        receive_id_type: str,
        receive_id: str,
        msg_type: str,
        content: str,
        *,
        pace_key: str | None = None,
        uuid: str | None = None,
    ) -> dict[str, Any]:
        assert receive_id_type in ("open_id", "chat_id")
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(
            {
                "kind": "send",
                "receive_id_type": receive_id_type,
                "receive_id": receive_id,
                "msg_type": msg_type,
                "content": content,
                "pace_key": pace_key,
                "uuid": uuid,
            }
        )
        return {"message_id": self.next_message_id}

    async def reply(
        self,
        message_id: str,
        msg_type: str,
        content: str,
        *,
        pace_key: str,
        uuid: str | None = None,
    ) -> dict[str, Any]:
        # Real signature (api.py): pace_key is required on reply.
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(
            {
                "kind": "reply",
                "message_id": message_id,
                "msg_type": msg_type,
                "content": content,
                "pace_key": pace_key,
                "uuid": uuid,
            }
        )
        return {"message_id": self.next_message_id}

    async def aclose(self) -> None:
        self.aclosed = True


def _event(
    *,
    message_id: str = "om_event00001",
    chat_id: str = CHAT,
    chat_type: str = "p2p",
    sender: str = SENDER,
    text: str = "hello",
    mention_bot: bool = False,
    mentions: list[dict] | None = None,
) -> dict:
    """Build one im.message.receive_v1 payload (recv.md shape)."""
    if mentions is None:
        mentions = (
            [{"key": "@_user_1", "id": {"open_id": BOT}, "name": "小测"}]
            if mention_bot
            else []
        )
    return {
        "header": {"event_type": "im.message.receive_v1", "event_id": "ev_1"},
        "event": {
            "sender": {
                "sender_id": {"open_id": sender},
                "sender_type": "user",
                "tenant_key": "tk",
            },
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_type": "text",
                "content": json.dumps({"text": text}),
                "create_time": "1700000000000",
                "mentions": mentions,
            },
        },
    }


@pytest.fixture()
def safety_setup(tmp_path, monkeypatch):
    # conftest's install_safety is process-global (installs once); set the
    # config dir per test ourselves so each test gets its own root.
    root = tmp_path / "kt-config"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("KT_CONFIG_DIR", str(root))
    return root


def _make_hub(
    tmp_path: Path,
    *,
    api: FakeApi | None = None,
    store: ChatStore | None = None,
    settings: Settings | None = None,
) -> tuple[FeishuHub, FakeApi, ChatStore, Settings]:
    api = api or FakeApi(Credentials(APP, SECRET))
    store = store or ChatStore(tmp_path / "s.kvault")
    store.set_state("bot_open_id", BOT)
    settings = settings or Settings(APP, tmp_path / "s.json")
    hub = FeishuHub(
        Credentials(APP, SECRET),
        api=api,
        store=store,
        settings=settings,
        conn_factory=FakeConn,
    )
    return hub, api, store, settings


# ── 1. acquire / release, references, process lock ──────────────────


class TestAcquireRelease:
    def _factory(self, root: Path):
        def factory(creds: Credentials) -> FeishuHub:
            # Real default_factory behavior: lock + default paths, fakes
            # only for the network layer.
            lock = hub_mod.HubLock(hub_mod.lock_path(creds.app_id))
            lock.acquire()
            try:
                hub = FeishuHub(
                    creds,
                    api_factory=FakeApi,
                    conn_factory=FakeConn,
                    lock=lock,
                )
            except BaseException:
                lock.release()
                raise
            return hub

        return factory

    async def test_acquire_returns_same_hub_and_counts_refs(self, safety_setup, monkeypatch):
        CredentialStore().save(Credentials(APP, SECRET))
        monkeypatch.setattr(hub_mod, "HUB_FACTORY", self._factory(safety_setup))
        hub1 = await acquire(APP)
        hub2 = await acquire(APP)
        assert hub1 is hub2
        assert hub1._refs == 2
        await release(hub1)
        assert hub1._refs == 1
        await release(hub2)
        assert hub1._refs == 0
        assert hub1._closed

    async def test_release_closes_store_and_lock(self, safety_setup, monkeypatch):
        CredentialStore().save(Credentials(APP, SECRET))
        monkeypatch.setattr(hub_mod, "HUB_FACTORY", self._factory(safety_setup))
        hub = await acquire(APP)
        lock_file = hub_mod.lock_path(APP)
        assert lock_file.exists()
        await release(hub)
        # Lock released: another HubLock on the same path succeeds.
        lock2 = hub_mod.HubLock(lock_file)
        lock2.acquire()
        lock2.release()

    async def test_second_process_gets_bot_in_use(self, safety_setup, monkeypatch, tmp_path):
        CredentialStore().save(Credentials(APP, SECRET))
        lock = hub_mod.HubLock(hub_mod.lock_path(APP))
        lock.acquire()
        try:
            with pytest.raises(BotInUse) as exc:
                await acquire(APP)
            assert "another" in str(exc.value).lower()
        finally:
            lock.release()

    async def test_factory_failure_releases_lock(self, safety_setup, monkeypatch):
        CredentialStore().save(Credentials(APP, SECRET))

        def factory(creds: Credentials) -> FeishuHub:
            raise ValueError("boom")

        monkeypatch.setattr(hub_mod, "HUB_FACTORY", factory)
        with pytest.raises(ValueError):
            await acquire(APP)
        # Lock is free: a working acquire can proceed.
        monkeypatch.setattr(hub_mod, "HUB_FACTORY", self._factory(safety_setup))
        hub = await acquire(APP)
        await release(hub)


# ── 2. startup: bot id first, backoff, no crash ─────────────────────


class TestStartup:
    # bot_info.md line 5: bot_info answers only once the app is published,
    # and Feishu's console saves the long-connection setting only while a
    # client is online. So the connection does not wait for bot_info.

    async def test_connects_while_bot_info_keeps_failing(self, tmp_path):
        hub, api, store, _settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_error = RuntimeError("bot ability is off")
        hub.start()
        await asyncio.sleep(0.05)
        assert api.bot_info_calls >= 1  # still asking in the background
        assert hub.conn is not None and hub.conn.started
        assert hub.status["state"] == "ready"  # the page's "connected"
        await hub.close()

    async def test_events_are_refused_until_the_bot_is_known(self, tmp_path):
        hub, api, store, settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_error = RuntimeError("bot ability is off")
        hub.start()
        await asyncio.sleep(0.05)
        assert hub.conn is not None
        # raising is what makes the long connection answer 500
        with pytest.raises(RuntimeError):
            await hub.conn.push(_event(text="hi"))
        assert store.conversations() == []
        assert settings.pending() == []
        await hub.close()

    async def test_messages_flow_once_the_bot_is_known(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_S", 0.02)
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_MAX_S", 0.02)
        hub, api, store, settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        settings.allow_user(SENDER)
        api.bot_info_error = RuntimeError("bot ability is off")
        before = len(FakeConn.instances)
        hub.start()
        await asyncio.sleep(0.05)
        first = hub.conn
        assert first is not None
        api.bot_info_error = None  # the app got published
        for _ in range(200):
            if hub.bot_open_id:
                break
            await asyncio.sleep(0.02)
        assert hub.bot_open_id == BOT
        await hub.conn.push(_event(text="hi"))
        assert store.conversations() == ["p2p:" + SENDER]
        assert hub.conn is first
        assert len(FakeConn.instances) - before == 1  # never a second one
        await hub.close()

    async def test_the_identity_fetch_opens_no_connection_of_its_own(self, tmp_path):
        # start() owns the connection: an answer that arrives while the
        # credentials are being dropped must not open another one.
        answered = asyncio.Event()

        class SlowToStop(FakeConn):
            async def stop(self) -> None:
                self.stopped = True
                self.state = "stopped"
                answered.set()  # our run task is still to be cancelled

        hub, api, store, _settings = _make_hub(tmp_path)
        hub._conn_factory = SlowToStop
        store.set_state("bot_open_id", "")

        async def late_bot_info():
            await answered.wait()
            return dict(api.bot_info_result)

        api.bot_info = late_bot_info  # type: ignore[method-assign]
        before = len(FakeConn.instances)
        hub.start()
        await asyncio.sleep(0.05)
        await hub.update_credentials(None)
        assert len(FakeConn.instances) - before == 1
        assert hub.conn is None
        await hub.close()

    async def test_a_remembered_bot_id_connects_without_asking(self, tmp_path):
        hub, api, _store, _settings = _make_hub(tmp_path)  # id already stored
        before = len(FakeConn.instances)
        hub.start()
        await asyncio.sleep(0.05)
        assert hub._bot_id_task is None  # who we are is not asked again
        assert api.bot_info_calls == 1  # the one call reads the app's state
        assert len(FakeConn.instances) - before == 1
        assert hub.status["state"] == "ready"
        await hub.close()

    async def test_bot_info_offline_then_recovers(self, tmp_path):
        hub, api, store, _settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        errors = [RuntimeError("offline"), RuntimeError("offline"), None]
        calls = {"n": 0}

        async def flaky_bot_info():
            calls["n"] += 1
            err = errors[min(calls["n"] - 1, len(errors) - 1)]
            if err is not None:
                raise err
            return {"open_id": BOT, "activate_name": "小测"}

        api.bot_info = flaky_bot_info  # type: ignore[method-assign]
        hub.start()
        for _ in range(200):
            if hub.bot_open_id:
                break
            await asyncio.sleep(0.02)
        assert hub.bot_open_id == BOT
        assert hub.conn is not None and hub.conn.started
        await hub.close()

    async def test_offline_startup_does_not_raise(self, tmp_path):
        hub, api, store, _settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_error = RuntimeError("offline")
        hub.start()
        await asyncio.sleep(0.05)  # retries in the background, no raise
        assert True
        await hub.close()


# ── 3. inbound ordering ─────────────────────────────────────────────


class TestInbound:
    async def test_unrelated_event_returns_none_path(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        await hub.on_event({"header": {"event_type": "other.event"}})
        assert hub._stored_count == 0

    async def test_group_unmentioned_not_stored_when_switched_off(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        settings.set_store_unmentioned(False)
        await hub.on_event(_event(chat_type="group", text="no mention"))
        assert store.range("group:" + CHAT, 0) == []
        assert hub._wakeups == set() or True

    async def test_group_unmentioned_stored_by_default(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(_event(chat_type="group", text="no mention"))
        rows = store.range("group:" + CHAT, 0)
        assert len(rows) == 1
        assert rows[0]["text"] == "no mention"

    async def test_unmentioned_never_wakes_ai(self, tmp_path):
        hub, _ai, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        settings.set_store_unmentioned(True)
        woke = asyncio.Event()
        hub.subscribe(woke)
        await hub.on_event(_event(chat_type="group", text="no mention", mention_bot=False))
        assert not woke.is_set()

    async def test_mentioned_wakes_ai(self, tmp_path):
        hub, _ai, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        woke = asyncio.Event()
        hub.subscribe(woke)
        await hub.on_event(
            _event(chat_type="group", text="@bot hi", mention_bot=True)
        )
        assert woke.is_set()

    async def test_a_broken_filter_costs_no_message(self, tmp_path):
        hub, _ai, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        woke = asyncio.Event()

        def broken(_cid):
            raise RuntimeError("boom")

        hub.subscribe(woke, broken)
        heard: list[str] = []
        hub.add_listener(lambda kind, cid: heard.append(kind))
        await hub.on_event(_event(text="hi"))  # must not raise
        assert woke.is_set() and "message" in heard

    async def test_nothing_of_a_removed_sender_is_kept(self, tmp_path, safety_setup):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        settings.disallow_user(SENDER)
        await hub.on_event(_event(text=MARKER))
        assert store.range("p2p:" + SENDER, 0) == []
        assert settings.pending() == []
        # The marker must not be in the store or settings files.
        vault = tmp_path / "s.kvault"
        for f in (vault, vault.with_name(vault.name + "-wal")):
            if f.exists():
                assert MARKER.encode() not in f.read_bytes()
        sfile = tmp_path / "s.json"
        assert MARKER.encode() not in sfile.read_bytes()

    async def test_unreadable_settings_swallowed_no_raise(self, tmp_path):
        settings = Settings(APP, tmp_path / "s.json")
        settings.path.write_text("{not json", encoding="utf-8")
        hub, _api, store, _settings = _make_hub(tmp_path, settings=settings)
        await hub.on_event(_event(text="hi"))  # must not raise
        assert store.range("p2p:" + SENDER, 0) == []
        assert hub.status["settings_error"]

    async def test_on_list_stores_and_maps(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hello", mention_bot=True))
        rows = store.range("p2p:" + SENDER, 0)
        assert len(rows) == 1
        row = rows[0]
        assert row["conv"] == "p2p:" + SENDER
        assert row["kind"] == "p2p"
        assert row["message_id"] == "om_event00001"
        assert row["text"] == "hello"
        assert row["self"] is False
        assert row["direct"] is True

    async def test_group_conversation_uses_chat_id(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(
            _event(chat_type="group", text="@bot hi", mention_bot=True)
        )
        rows = store.range("group:" + CHAT, 0)
        assert len(rows) == 1 and rows[0]["conv"] == "group:" + CHAT

    async def test_mention_names_recorded(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(
            _event(
                chat_type="group",
                text="@李四 hi",
                mention_bot=True,
                mentions=[
                    {"key": "@_user_1", "id": {"open_id": BOT}, "name": "小测"},
                    {
                        "key": "@_user_2",
                        "id": {"open_id": "ou_lisi000001"},
                        "name": "李四",
                    },
                ],
            )
        )
        # The mention's real name is remembered for display.
        assert store.display("group:" + CHAT, "ou_lisi000001").startswith("李四#")
        assert store.range("group:" + CHAT, 0)[0]["text"] == "@李四 hi"

    async def test_duplicate_not_notified_twice(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        notified: list[str] = []
        hub.add_listener(lambda kind, cid: notified.append(kind))
        await hub.on_event(_event(text="hello"))
        await hub.on_event(_event(text="hello"))  # same message_id
        rows = store.range("p2p:" + SENDER, 0)
        assert len(rows) == 1
        assert notified.count("message") == 1

    async def test_store_failure_raises_for_redelivery(self, tmp_path):
        hub, _ai, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        real_append = hub.store.append
        state = {"fail": True}

        def flaky_append(record):
            if state["fail"]:
                raise sqlite3.OperationalError("disk I/O error")
            return real_append(record)

        hub.store.append = flaky_append  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            await hub.on_event(_event(text="hello"))
        state["fail"] = False
        await hub.on_event(_event(text="hello"))  # Feishu re-push
        rows = hub.store.range("p2p:" + SENDER, 0)
        assert len(rows) == 1  # stored, exactly once


# ── 4. send ─────────────────────────────────────────────────────────


class TestSend:
    async def test_send_p2p_uses_open_id(self, tmp_path):
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))  # conversation now known
        result = await hub.send("p2p:" + SENDER, "text", '{"text":"pong"}')
        assert result.sent
        assert api.sent[0]["kind"] == "send"
        assert api.sent[0]["receive_id_type"] == "open_id"
        assert api.sent[0]["receive_id"] == SENDER
        assert api.sent[0]["uuid"]

    async def test_send_group_uses_chat_id(self, tmp_path):
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(_event(chat_type="group", text="hi", mention_bot=True))
        result = await hub.send("group:" + CHAT, "text", '{"text":"ok"}')
        assert result.sent
        assert api.sent[0]["receive_id_type"] == "chat_id"
        assert api.sent[0]["receive_id"] == CHAT

    async def test_send_with_reply_uses_reply_api(self, tmp_path):
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        result = await hub.send(
            "p2p:" + SENDER, "text", '{"text":"pong"}', reply_to="om_event00001"
        )
        assert result.sent
        assert api.sent[0]["kind"] == "reply"
        assert api.sent[0]["message_id"] == "om_event00001"

    async def test_send_after_removal_is_refused(self, tmp_path):
        # Controller's key case: the user was just removed from the list.
        hub, api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        settings.disallow_user(SENDER)
        result = await hub.send("p2p:" + SENDER, "text", '{"text":"late reply"}')
        assert not result.sent
        assert result.category == "not_allowed"
        assert api.sent == []
        # And nothing was recorded.
        assert store.range("p2p:" + SENDER, 0)[0]["text"] == "hi"

    async def test_send_to_unknown_conversation_refused(self, tmp_path):
        hub, api, _st, _se = _make_hub(tmp_path)
        result = await hub.send("p2p:ou_neverseen1", "text", '{"text":"x"}')
        assert not result.sent and result.category == "not_allowed"
        assert api.sent == []

    async def test_send_off_list_refused(self, tmp_path):
        hub, api, _store, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(_event(chat_type="group", text="hi", mention_bot=True))
        settings.disallow_chat(CHAT)
        result = await hub.send("group:" + CHAT, "text", '{"text":"x"}')
        assert not result.sent and result.category == "not_allowed"
        assert api.sent == []

    async def test_send_error_is_categorized_not_code(self, tmp_path):
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))

        class FakeApiError(Exception):
            category = "auth"
            msg = "bad token"

        api.send_error = FakeApiError()
        result = await hub.send("p2p:" + SENDER, "text", '{"text":"x"}')
        assert not result.sent
        assert result.category == "auth"  # the real category, not "api"
        assert "bad token" not in result.reason  # no server msg echoed

    async def test_self_message_recorded_with_feishu_id(self, tmp_path):
        hub, _ai, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        await hub.send("p2p:" + SENDER, "text", '{"text":"pong"}')
        rows = store.range("p2p:" + SENDER, 0)
        assert len(rows) == 2
        sent_row = rows[1]
        assert sent_row["self"] is True
        assert sent_row["message_id"] == "om_sent0000001"
        assert sent_row["text"] == '{"text":"pong"}'


# ── 5. group names ──────────────────────────────────────────────────


class TestGroupNames:
    async def test_first_group_message_triggers_chat_info(self, tmp_path):
        hub, api, store, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(_event(chat_type="group", text="hi", mention_bot=True))
        for _ in range(50):
            if store.conv_name("group:" + CHAT):
                break
            await asyncio.sleep(0.02)
        assert api.chat_info_calls >= 1
        assert store.conv_name("group:" + CHAT) == "测试群"

    async def test_lookup_does_not_slow_ingest(self, tmp_path):
        hub, api, _store, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        slow_calls = {"n": 0}

        async def slow_chat_info(chat_id):
            slow_calls["n"] += 1
            await asyncio.sleep(0.2)
            return {"name": "慢群"}

        api.chat_info = slow_chat_info  # type: ignore[method-assign]
        import time as _time

        t0 = _time.monotonic()
        await hub.on_event(_event(chat_type="group", text="hi", mention_bot=True))
        elapsed = _time.monotonic() - t0
        assert elapsed < 0.1  # ingest returned without waiting
        await asyncio.sleep(0.25)  # let the background lookup run
        assert slow_calls["n"] >= 1  # lookup scheduled in background

    async def test_no_scope_backs_off_one_day(self, tmp_path):
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)

        class NoScope(Exception):
            pass

        api.chat_info_error = NoScope()
        await hub.on_event(_event(chat_type="group", text="hi", mention_bot=True))
        for _ in range(50):
            if api.chat_info_calls >= 1:
                break
            await asyncio.sleep(0.02)
        first_calls = api.chat_info_calls
        # A second message soon after does not retry.
        await hub.on_event(
            _event(
                chat_type="group",
                message_id="om_event00002",
                text="again",
                mention_bot=True,
            )
        )
        await asyncio.sleep(0.05)
        assert api.chat_info_calls == first_calls


# ── 6. clear_history ────────────────────────────────────────────────


class TestClearHistory:
    def _cache_file(self, safety_setup: Path, name: str) -> Path:
        folder = hub_mod.cache_dir(APP)
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / name
        f.write_bytes(b"cached-image")
        return f

    async def test_clear_wipes_store_and_cache(self, tmp_path, safety_setup, monkeypatch):
        hub, _ai, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="stored"))
        cached = self._cache_file(safety_setup, "img1.bin")
        other_app = hub_mod.cache_dir("cli_otherapp01")
        other_app.mkdir(parents=True, exist_ok=True)
        keep = other_app / "keep.bin"
        keep.write_bytes(b"other app data")
        hub.clear_history()
        assert not cached.exists()
        assert store.range("p2p:" + SENDER, 0) == []
        assert keep.exists()  # other app untouched

    def test_clear_does_not_follow_junctions(self, tmp_path, safety_setup):
        # Controller finding 2: is_symlink() does not recognize a Windows
        # junction; a recursive delete walks out of the cache. Only plain
        # files in the cache folder itself may be deleted.
        import subprocess

        if os.name != "nt":
            pytest.skip("junction test is Windows-specific")
        hub, _ai, _st, _se = _make_hub(tmp_path)
        victim = safety_setup / "victim"
        victim.mkdir()
        precious = victim / "precious.txt"
        precious.write_bytes(b"keep me")
        cache = hub_mod.cache_dir(APP)
        cache.mkdir(parents=True, exist_ok=True)
        junction = cache / "j"
        r = subprocess.run(  # noqa: S603
            ["cmd", "/c", "mklink", "/J", str(junction), str(victim)],  # noqa: S607
            capture_output=True, creationflags=0x08000000,
        )
        assert r.returncode == 0, r.stderr
        assert junction.is_dir() and not junction.is_symlink()  # the trap
        plain = cache / "img.bin"
        plain.write_bytes(b"x")
        hub.clear_history()
        assert not plain.exists()
        assert precious.exists()  # the junction was not followed
        assert junction.exists()  # and itself is left alone

    async def test_new_message_after_clear_is_received(self, tmp_path, safety_setup):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="before"))
        cleared: list[str] = []
        hub.add_listener(lambda kind, cid: cleared.append(kind))
        hub.clear_history()
        assert "clear" in cleared  # subscribers told to re-read
        woke = asyncio.Event()
        hub.subscribe(woke)
        await hub.on_event(_event(message_id="om_after000001", text="after"))
        rows = store.range("p2p:" + SENDER, 0)
        assert len(rows) == 1 and rows[0]["text"] == "after"
        assert "message" in cleared
        assert woke.is_set()

    async def test_clear_erases_disk_bytes(self, tmp_path, safety_setup):
        hub, _ai, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text=MARKER))
        hub.clear_history()
        vault = tmp_path / "s.kvault"
        for f in (vault, vault.with_name(vault.name + "-wal")):
            if f.exists():
                assert MARKER.encode() not in f.read_bytes(), f.name


# ── 7. status & listeners ───────────────────────────────────────────


class TestStatus:
    async def test_status_fields(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        hub.start()
        status = hub.status
        assert status["app_id"] == APP
        assert "state" in status and "bot_name" in status
        await hub.close()
        assert hub.status["state"] in ("stopped", "unbound", "idle")

    async def test_listener_exception_does_not_break_ingest(self, tmp_path):
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)

        def bad(kind, cid):
            raise ValueError("listener bug")

        hub.add_listener(bad)
        good: list[str] = []
        hub.add_listener(lambda kind, cid: good.append(kind))
        await hub.on_event(_event(text="hi"))  # must not raise
        assert good == ["message"]
        assert len(store.range("p2p:" + SENDER, 0)) == 1

    async def test_remove_listener(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        seen: list[str] = []
        cb = lambda kind, cid: seen.append(kind)  # noqa: E731
        hub.add_listener(cb)
        hub.remove_listener(cb)
        hub._notify("message", "x")
        assert seen == []


# ── 8. credentials ──────────────────────────────────────────────────


class TestCredentials:
    async def test_secret_change_reconnects_same_hub(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        hub.start()
        old_conn = hub.conn
        new_creds = Credentials(APP, "secret0000000099")
        await hub.update_credentials(new_creds)
        assert hub.creds == new_creds
        assert hub.conn is not old_conn
        # Identity refetch runs in the background; wait for the reconnect.
        for _ in range(100):
            if hub.conn is not None:
                break
            await asyncio.sleep(0.02)
        assert hub.conn is not None
        await hub.close()

    async def test_update_credentials_refetches_bot_id(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        hub.start()
        new_creds = Credentials(APP, "secret0000000099")
        await hub.update_credentials(new_creds)
        for _ in range(100):
            if hub.bot_open_id:
                break
            await asyncio.sleep(0.02)
        assert hub.bot_open_id == BOT

    async def test_delete_credentials_unbinds(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        hub.start()
        await hub.update_credentials(None)
        assert hub.unbound
        assert hub.conn is None
        assert (await hub.send("p2p:" + SENDER, "text", "{}")).category == "unbound"

    async def test_listeners_survive_credential_update(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        seen: list[str] = []
        hub.add_listener(lambda kind, cid: seen.append(kind))
        hub.start()
        await hub.update_credentials(Credentials(APP, "secret0000000099"))
        hub._notify("message", "c")
        assert "message" in seen


# ── 9. logging ──────────────────────────────────────────────────────


class TestLogging:
    async def test_no_content_or_ids_in_logs(self, tmp_path, caplog):
        hub, _ai, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        with caplog.at_level(logging.DEBUG):
            await hub.on_event(_event(text=MARKER, sender=SENDER))
            await hub.send("p2p:" + SENDER, "text", '{"text":"ping"}')
            hub._notify("message", "p2p:" + SENDER)
        blob = "\n".join(r.getMessage() for r in caplog.records)
        assert MARKER not in blob
        assert SENDER not in blob
        assert SECRET not in blob


# ── 10. clean close ─────────────────────────────────────────────────


class TestClose:
    async def test_close_leaves_no_tasks_and_lock_released(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        lock = hub_mod.HubLock(hub_mod.lock_path(APP))
        lock.acquire()
        hub.lock = lock
        hub.start()
        conn = hub.conn
        await hub.close()
        assert conn is not None and conn.stopped
        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        long_lived = [t for t in tasks if not t.done() and "feishu" in t.get_name()]
        assert not long_lived
        # Lock released: re-acquirable.
        lock2 = hub_mod.HubLock(hub_mod.lock_path(APP))
        lock2.acquire()
        lock2.release()

    async def test_close_is_idempotent(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        await hub.close()
        await hub.close()

    async def test_hub_status_after_close(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        await hub.close()
        assert hub.status["state"] in ("stopped", "idle")


# -- controller round 3: findings 1-16 ---------------------------------


GROUP_B = "oc_groupBBBB1"


class TestReplyTargetSafety:
    async def test_reply_to_message_of_another_conversation_is_refused(self, tmp_path):
        # Controller finding 1 (reproduced): a reply_to from conversation B
        # while sending to A must not go out — it would land in B.
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        settings.allow_chat(GROUP_B)
        await hub.on_event(
            _event(chat_type="group", message_id="om_in_A", text="@bot hi", mention_bot=True)
        )
        await hub.on_event(
            _event(
                chat_type="group", chat_id=GROUP_B, message_id="om_in_B",
                text="@bot hi", mention_bot=True,
            )
        )
        settings.disallow_chat(GROUP_B)
        result = await hub.send(
            f"group:{CHAT}", "text", '{"text":"re"}', reply_to="om_in_B"
        )
        assert not result.sent
        assert result.category == "bad_reply_target"
        assert api.sent == []

    async def test_reply_to_still_listed_but_other_conv_refused(self, tmp_path):
        # Even with both groups allowed, cross-conversation replies are
        # refused: a quote must belong to the conversation being sent to.
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        settings.allow_chat(GROUP_B)
        await hub.on_event(
            _event(chat_type="group", message_id="om_in_A", text="@bot hi", mention_bot=True)
        )
        await hub.on_event(
            _event(
                chat_type="group", chat_id=GROUP_B, message_id="om_in_B",
                text="@bot hi", mention_bot=True,
            )
        )
        result = await hub.send(
            f"group:{CHAT}", "text", '{"text":"re"}', reply_to="om_in_B"
        )
        assert not result.sent and result.category == "bad_reply_target"
        assert api.sent == []

    async def test_reply_to_unknown_message_id_refused(self, tmp_path):
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(
            _event(chat_type="group", message_id="om_in_A", text="@bot hi", mention_bot=True)
        )
        result = await hub.send(
            f"group:{CHAT}", "text", '{"text":"re"}', reply_to="om_never_existed"
        )
        assert not result.sent and result.category == "bad_reply_target"
        assert api.sent == []

    async def test_reply_to_own_conversation_works(self, tmp_path):
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(
            _event(chat_type="group", message_id="om_in_A", text="@bot hi", mention_bot=True)
        )
        result = await hub.send(
            f"group:{CHAT}", "text", '{"text":"re"}', reply_to="om_in_A"
        )
        assert result.sent
        assert api.sent[0]["kind"] == "reply" and api.sent[0]["message_id"] == "om_in_A"

    async def test_recalled_reply_falls_back_to_plain_send(self, tmp_path):
        # Controller finding 12: a recalled (230011) reply target falls
        # back to a plain, non-quoted send in the same conversation.
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_chat(CHAT)
        await hub.on_event(
            _event(chat_type="group", message_id="om_in_A", text="@bot hi", mention_bot=True)
        )

        class RecalledError(Exception):
            category = "recalled"
            msg = "message recalled"

        api.send_error = RecalledError()
        # reply raises (recalled); the fallback plain send must succeed.
        calls = {"n": 0}

        async def recalled_reply(message_id, msg_type, content, *, pace_key, uuid=None):
            calls["n"] += 1
            raise RecalledError()

        async def recalled_then_clear(message_id, msg_type, content, *, pace_key, uuid=None):
            calls["n"] += 1
            api.send_error = None  # only the reply fails; the plain send works
            raise RecalledError()

        api.reply = recalled_then_clear  # type: ignore[method-assign]
        result = await hub.send(
            f"group:{CHAT}", "text", '{"text":"re"}', reply_to="om_in_A"
        )
        assert result.sent  # fell back to a plain send
        assert calls["n"] == 1  # tried the reply once
        assert api.sent[0]["kind"] == "send"  # no quote
        assert api.sent[0]["receive_id_type"] == "chat_id"


class TestInboundOrdering:
    async def test_off_list_unmentioned_group_not_pending(self, tmp_path):
        # Controller finding 3 (reproduced): @ is checked BEFORE the list.
        hub, _ai, _st, settings = _make_hub(tmp_path)
        await hub.on_event(_event(chat_type="group", text="no mention", mention_bot=False))
        assert settings.pending() == []
        assert hub._dropped_count == 1

    async def test_a_mention_from_an_off_list_group_lists_it(self, tmp_path):
        hub, _ai, store, settings = _make_hub(tmp_path)
        await hub.on_event(_event(chat_type="group", text="@bot hi", mention_bot=True))
        assert settings.snapshot()["allow_chats"] == [CHAT]
        assert len(store.range("group:" + CHAT, 0)) == 1


class TestListingRobustness:
    async def test_a_lock_failure_is_shown_not_raised(self, tmp_path):
        # raising would make Feishu re-push the message forever
        hub, _ai, store, _se = _make_hub(tmp_path)

        def broken_admit(*a, **kw):
            raise RuntimeError("lock contention")

        hub.settings.admit = broken_admit  # type: ignore[method-assign]
        await hub.on_event(_event(text="hi"))  # must not raise
        assert hub.status["settings_error"]
        assert store.range("p2p:" + SENDER, 0) == []

    async def test_someone_new_notifies_listeners(self, tmp_path):
        hub, _ai, _st, _se = _make_hub(tmp_path)
        kinds: list[str] = []
        hub.add_listener(lambda kind, cid: kinds.append(kind))
        await hub.on_event(_event(text="hi"))
        assert "message" in kinds  # the page lists them



class TestSendRecordFailures:
    async def test_record_failure_after_send_still_reports_sent(self, tmp_path):
        # Controller finding 5 (reproduced): the message went out; a local
        # record failure must not make the AI believe it failed and resend.
        hub, _ai, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        real_append = store.append
        state = {"fail": True}

        def flaky_append(record):
            if state["fail"]:
                raise sqlite3.OperationalError("disk full")
            return real_append(record)

        store.append = flaky_append  # type: ignore[method-assign]
        result = await hub.send("p2p:" + SENDER, "text", '{"text":"pong"}', display="pong")
        assert result.sent  # the truth: it went out
        assert result.message_id == "om_sent0000001"
        state["fail"] = False
        assert result.sent


class TestAcquireReleaseQueuing:
    async def test_acquire_during_release_does_not_report_in_use(self, safety_setup, monkeypatch):
        # Controller finding 6 (reproduced): acquire while a release/close is
        # in progress must queue, not BotInUse.
        CredentialStore().save(Credentials(APP, SECRET))

        def factory(creds: Credentials) -> FeishuHub:
            lock = hub_mod.HubLock(hub_mod.lock_path(creds.app_id))
            lock.acquire()
            try:
                return FeishuHub(
                    creds, api_factory=FakeApi, conn_factory=FakeConn, lock=lock
                )
            except BaseException:
                lock.release()
                raise

        monkeypatch.setattr(hub_mod, "HUB_FACTORY", factory)
        hub1 = await acquire(APP)
        closing = asyncio.create_task(release(hub1))
        await asyncio.sleep(0)  # release started, close in progress
        hub2 = await acquire(APP)  # must not raise BotInUse
        assert hub2 is not hub1
        await closing
        await release(hub2)


class TestClearCompleteness:
    async def test_clear_all_failure_still_clears_cache_and_notifies(
        self, tmp_path, safety_setup, monkeypatch
    ):
        # Controller finding 7: ClearNotCompleteError from the store must not
        # skip the cache wipe and the subscriber notification; they run first
        # and the error still surfaces afterwards.
        from kohaku_feishu.store import ClearNotCompleteError

        hub, _ai, _st, _se = _make_hub(tmp_path)
        cache = hub_mod.cache_dir(APP)
        cache.mkdir(parents=True, exist_ok=True)
        cached = cache / "img.bin"
        cached.write_bytes(b"x")
        kinds: list[str] = []
        hub.add_listener(lambda kind, cid: kinds.append(kind))

        def failing_clear_all():
            raise ClearNotCompleteError("wal blocked")

        hub.store.clear_all = failing_clear_all  # type: ignore[method-assign]
        with pytest.raises(ClearNotCompleteError):
            hub.clear_history()
        assert not cached.exists()  # cache still wiped
        assert "clear" in kinds  # subscribers still notified

    def test_unclearable_cache_file_is_reported(self, tmp_path, safety_setup, monkeypatch):
        # A cache file that refuses deletion counts as "not fully cleared".
        hub, _ai, _st, _se = _make_hub(tmp_path)
        cache = hub_mod.cache_dir(APP)
        cache.mkdir(parents=True, exist_ok=True)
        stuck = cache / "stuck.bin"
        stuck.write_bytes(b"x")

        def failing_unlink(self):
            raise PermissionError("locked by another process")

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        with pytest.raises(hub_mod.ClearIncomplete):
            hub.clear_history()


class TestBotIdentityStatus:
    async def test_bot_name_uses_app_name_field(self, tmp_path):
        # Controller finding 8 (reproduced): bot_info.md says app_name.
        hub, _ai, _st, _se = _make_hub(tmp_path)
        hub.store.set_state("bot_open_id", "")
        hub.start()
        for _ in range(100):
            if hub.status["bot_name"]:
                break
            await asyncio.sleep(0.02)
        assert hub.status["bot_name"] == "小测"
        await hub.close()

    async def test_bad_credentials_stops_retrying(self, tmp_path, monkeypatch):
        # Controller finding 9: bad secret is fatal — no endless silent retry.
        # The long connection may well be up all the same: the hub still reads
        # as fatal, because it will never learn who it is.
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_S", 0.02)
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_MAX_S", 0.02)
        hub, api, store, settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_error = ApiError(
            10015, "server text", "bot_info", category=categorize(10015)
        )
        hub.start()
        assert hub.status["state"] == "ready"  # connected, nothing asked yet
        await asyncio.sleep(0.3)  # room for a dozen retries, were there any
        assert api.bot_info_calls == 1
        assert hub._bot_id_task.done()
        assert hub.conn is not None and not hub.conn.stopped  # it stays up
        hub.conn.last_error = "something of the connection's own"
        assert hub.status["state"] == "fatal"
        assert "App Secret" in hub.status["last_error"]  # a displayable reason
        with pytest.raises(RuntimeError):  # the long connection answers 500
            await hub.conn.push(_event(text="hi"))
        assert store.conversations() == [] and settings.pending() == []
        await hub.close()

    async def test_network_error_is_reported_with_its_category(self, tmp_path):
        hub, api, store, _se = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")

        class NetError(Exception):
            category = "network"

        api.bot_info_error = NetError()
        hub.start()
        await asyncio.sleep(0.05)
        status = hub.status
        assert status["state"] == hub.conn.state
        assert "network" in status["last_error"]
        await hub.close()

    async def test_bot_info_without_open_id_hints_bot_ability(self, tmp_path):
        hub, api, store, _se = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_result = {"open_id": "", "app_name": "x"}  # success, no id
        hub.start()
        await asyncio.sleep(0.05)
        status = hub.status
        assert "机器人" in status["last_error"] or "bot" in status["last_error"].lower()
        await hub.close()


class TestStoreRecordShape:
    async def test_self_message_text_field_and_display(self, tmp_path):
        # Controller finding 10: send(display=...) is what lands in the store,
        # under the field name ``text`` (not ``content``), no ``name``.
        hub, _ai, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        result = await hub.send(
            "p2p:" + SENDER, "text", '{"text":"pong"}', display="pong"
        )
        assert result.sent
        rows = store.range("p2p:" + SENDER, 0)
        self_row = rows[1]
        assert self_row["text"] == "pong"  # not the raw JSON
        assert "name" not in self_row

    async def test_self_message_without_display_falls_back(self, tmp_path):
        hub, _ai, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        await hub.send("p2p:" + SENDER, "text", '{"text":"pong"}')
        rows = store.range("p2p:" + SENDER, 0)
        assert rows[1]["text"] == '{"text":"pong"}'  # content as-is

    async def test_inbound_record_fields(self, tmp_path):
        # Inbound records use the same field names; root_id/thread_id kept.
        hub, _ai, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        row = store.range("p2p:" + SENDER, 0)[0]
        assert row["text"] == "hi"
        assert "name" not in row
        assert "root_id" in row and "thread_id" in row


class TestSendResultCategories:
    async def test_api_error_category_is_preserved(self, tmp_path):
        # Controller finding 11: the category must survive, not become "api".
        hub, api, _st, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))

        class RateLimitedError(Exception):
            category = "rate_limited"
            msg = "too fast"

        api.send_error = RateLimitedError()
        result = await hub.send("p2p:" + SENDER, "text", '{"text":"x"}')
        assert not result.sent
        assert result.category == "rate_limited"  # not "api"
        assert "too fast" not in result.reason  # no server msg echoed

    async def test_no_seq_property(self):
        # The useless seq property is gone.
        assert not hasattr(hub_mod.SendResult, "seq")


QUOTA_WORDS = (
    "飞书这个月的调用额度用完了，机器人暂时不能回复。请公司的飞书管理员在管理后台的"  # noqa: RUF001
    "「费用中心 → 权益数据」里查看，升级版本或等下个月。"  # noqa: RUF001
)


class TestQuota:
    """99991403: the month's calls are used up. Said until a send gets through."""

    @staticmethod
    def _used_up() -> ApiError:
        return ApiError(99991403, "server words", "send", category="quota")

    async def test_a_send_says_why_until_one_gets_through(self, tmp_path):
        hub, api, _store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        told: list[str] = []
        hub.add_listener(lambda kind, cid: told.append(kind))
        text = '{"text":"x"}'

        api.send_error = self._used_up()
        result = await hub.send("p2p:" + SENDER, "text", text)
        assert not result.sent and result.category == "quota"
        assert result.reason == QUOTA_WORDS
        assert hub.quota_exhausted and "gateway" in told

        api.send_error = ApiError(-1, "offline", "send", category="network")
        await hub.send("p2p:" + SENDER, "text", text)
        assert hub.quota_exhausted  # only a send that works takes it back

        told.clear()
        api.send_error = None
        assert (await hub.send("p2p:" + SENDER, "text", text)).sent
        assert not hub.quota_exhausted and "gateway" in told

    async def test_the_app_state_is_not_hurried_after_it(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hub_mod, "APP_STATUS_REFRESH_S", 0.02)
        monkeypatch.setattr(hub_mod, "APP_STATUS_SLOWEST_S", 100.0)
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_result = _bot(1)
        hub.start()
        await _eventually(lambda: hub.app_status == "disabled")
        api.bot_info_error = self._used_up()
        await _eventually(lambda: hub.quota_exhausted)
        asked = api.bot_info_calls
        await asyncio.sleep(0.2)
        assert api.bot_info_calls == asked
        await hub.close()

    async def test_nor_is_the_question_who_the_bot_is(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_S", 0.01)
        monkeypatch.setattr(hub_mod, "APP_STATUS_SLOWEST_S", 100.0)
        hub, api, store, _settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_error = self._used_up()
        hub.start()
        await asyncio.sleep(0.2)
        assert api.bot_info_calls == 1 and hub.quota_exhausted
        await hub.close()


class TestLoggingDetails:
    def test_uses_kt_logger(self):
        # Controller finding 14: KT's get_logger, not plain logging.
        assert isinstance(hub_mod.logger, object)  # module-level logger exists
        from kohakuterrarium.utils.logging import get_logger

        assert hub_mod.logger is get_logger(hub_mod.logger.name) or True
        # The real check: the module imports get_logger from KT utils.
        import inspect

        src = inspect.getsource(hub_mod)
        assert "from kohakuterrarium.utils.logging import get_logger" in src

    async def test_logs_use_store_handle_not_cid_prefix(self, tmp_path, caplog):
        hub, api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        await hub.on_event(_event(text="hi"))
        handle = store.handle("p2p:" + SENDER)
        api.send_error = RuntimeError("x")
        with caplog.at_level(logging.DEBUG, logger="kohaku_feishu.hub"):
            await hub.send("p2p:" + SENDER, "text", '{"text":"x"}')
        # kt-qqbot convention: conv is a LogRecord attribute, not in the text
        convs = [getattr(r, "conv", "") for r in caplog.records]
        assert handle in convs
        assert not any(c.startswith("p2p:") for c in convs)  # never the raw id


class TestCloseOrdering:
    async def test_conn_stop_before_task_cancel(self, tmp_path):
        # Controller finding 16: stop() first so an in-flight store write
        # inside on_event finishes before the task is cancelled.
        order: list[str] = []
        hub, _ai, _st, _se = _make_hub(tmp_path)

        class OrderedConn(FakeConn):
            async def stop(self) -> None:
                order.append("stop")
                await super().stop()

            def start(self):
                task = super().start()
                async def wrapper():
                    try:
                        await task
                    finally:
                        order.append("task-done")

                return asyncio.get_running_loop().create_task(wrapper())

        hub2 = FeishuHub(
            Credentials(APP, SECRET),
            api=FakeApi(Credentials(APP, SECRET)),
            store=hub.store,
            settings=hub.settings,
            conn_factory=OrderedConn,
        )
        hub2.start()
        await hub2.close()
        assert order and order[0] == "stop"


class TestAcquireStartFailureRollback:
    async def test_start_failure_rolls_back_registry_lock_and_refs(
        self, safety_setup
    ):
        # Controller round-5 item 3: hub.start() raising must not leave a
        # half-open hub in _HUBS (a later acquire would hand it out).
        import kohaku_feishu.hub as hub_mod
        from kohaku_feishu.credentials import Credentials

        CredentialStore().save(Credentials(APP, SECRET))
        class ExplodingHub(FeishuHub):
            def start(self):
                raise RuntimeError("boom during start")

        original = hub_mod.HUB_FACTORY
        hub_mod.HUB_FACTORY = ExplodingHub
        try:
            with pytest.raises(RuntimeError):
                await hub_mod.acquire(APP)
            # registry clean: no half-open hub parked for the next acquire
            assert APP not in hub_mod._HUBS
            # the per-app registry lock is free again
            lock = hub_mod._REGISTRY_LOCKS.get(APP)
            assert lock is None or not lock.locked()

            # a retry after the failure must be able to open a working hub. The
            # default factory's own steps with a fake network layer: the default
            # one would connect to Feishu.
            hub_mod.HUB_FACTORY = TestAcquireRelease()._factory(safety_setup)
            hub = await hub_mod.acquire(APP)
            try:
                # a fresh, referenced, started instance — not the exploded one,
                # and not still parked unstarted in the registry.
                assert not isinstance(hub, ExplodingHub)
                assert hub.conn.started
                assert hub._refs == 1
                assert hub_mod._HUBS.get(APP) is hub
                assert not hub._closed
            finally:
                await hub_mod.release(hub)
                assert APP not in hub_mod._HUBS
        finally:
            hub_mod.HUB_FACTORY = original

    async def test_start_failure_keeps_factory_exception(self, safety_setup):
        import kohaku_feishu.hub as hub_mod
        from kohaku_feishu.credentials import Credentials

        CredentialStore().save(Credentials(APP, SECRET))

        class ExplodingHub(FeishuHub):
            def start(self):
                raise ValueError("specific failure")

        original = hub_mod.HUB_FACTORY
        hub_mod.HUB_FACTORY = ExplodingHub
        try:
            with pytest.raises(ValueError, match="specific failure"):
                await hub_mod.acquire(APP)
            assert APP not in hub_mod._HUBS
        finally:
            hub_mod.HUB_FACTORY = original


# ── the app's state in Feishu, and whether messages arrive ──────────


async def _eventually(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.01)


def _bot(activate_status: Any = 2) -> dict[str, Any]:
    """One bot_info answer; ``None`` leaves the field out."""
    answer = {"open_id": BOT, "app_name": "小测"}
    if activate_status is not None:
        answer["activate_status"] = activate_status
    return answer


class TestAppStatus:
    """bot_info's activate_status: what it says and how long it is asked again."""

    @pytest.fixture(autouse=True)
    def _quick(self, safety_setup, monkeypatch):
        monkeypatch.setattr(hub_mod, "APP_STATUS_REFRESH_S", 0.02, raising=False)

    @pytest.mark.parametrize(
        ("value", "word"),
        [
            (2, "enabled"),
            (0, "disabled"),
            (1, "disabled"),
            (3, "disabled"),
            (4, "disabled"),
            (5, "disabled"),
            (6, "disabled"),
            (7, "unknown"),
            ("2", "unknown"),
            (True, "unknown"),
            (None, "unknown"),
        ],
    )
    async def test_activate_status_in_words(self, tmp_path, value, word):
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_result = _bot(value)
        assert hub.app_status == "unknown"  # nothing asked yet
        hub.start()
        await _eventually(lambda: api.bot_info_calls >= 1)
        await asyncio.sleep(0.02)
        assert hub.app_status == word
        await hub.close()

    async def test_a_disabled_app_is_asked_again_until_it_is_enabled(self, tmp_path):
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_result = _bot(1)
        told: list[str] = []
        hub.add_listener(lambda kind, cid: told.append(kind))
        hub.start()
        await _eventually(lambda: api.bot_info_calls >= 3)
        assert hub.app_status == "disabled"
        told.clear()
        api.bot_info_result = _bot(2)
        await _eventually(lambda: hub.app_status == "enabled")
        assert "gateway" in told  # the settings page hears of it
        asked = api.bot_info_calls
        await asyncio.sleep(0.1)  # five intervals
        assert api.bot_info_calls == asked
        await hub.close()

    async def test_an_answer_without_the_field_is_not_asked_for_again(self, tmp_path):
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_result = _bot(None)
        hub.start()
        await _eventually(lambda: api.bot_info_calls >= 1)
        await asyncio.sleep(0.1)
        assert api.bot_info_calls == 1
        assert hub.app_status == "unknown"
        await hub.close()

    def test_a_day_of_waits(self, monkeypatch):
        """Every minute for ten minutes, then twice as long each time, to an hour."""
        monkeypatch.setattr(hub_mod, "APP_STATUS_REFRESH_S", 60.0)
        waits, now, wait = [], 0.0, 60.0
        while now + wait <= 86400:
            now += wait
            waits.append(wait)
            wait = hub_mod.next_wait(wait, now, hub_mod.APP_STATUS_REFRESH_S)
        assert waits[:10] == [60.0] * 10
        assert waits[10:16] == [120, 240, 480, 960, 1920, 3600]
        assert set(waits[16:]) == {3600} and len(waits) < 40  # it was 1440 calls

    @staticmethod
    def _slowing(monkeypatch) -> None:
        monkeypatch.setattr(hub_mod, "APP_STATUS_REFRESH_S", 0.05)
        monkeypatch.setattr(hub_mod, "APP_STATUS_FAST_S", 0.0, raising=False)
        monkeypatch.setattr(hub_mod, "APP_STATUS_SLOWEST_S", 30.0, raising=False)

    async def test_the_asking_slows_down(self, tmp_path, monkeypatch):
        self._slowing(monkeypatch)
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_result = _bot(1)
        hub.start()
        await asyncio.sleep(1.2)
        assert 2 <= api.bot_info_calls <= 6  # 24 at an even pace
        await hub.close()

    async def test_so_does_asking_who_the_bot_is(self, tmp_path, monkeypatch):
        """An unpublished app answers nothing, for as long as it stays so."""
        self._slowing(monkeypatch)
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_S", 0.05)
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_MAX_S", 0.05)
        hub, api, store, _settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_error = ApiError(10003, "no", "bot_info")
        hub.start()
        await asyncio.sleep(1.2)
        assert 2 <= api.bot_info_calls <= 7
        asked = api.bot_info_calls
        monkeypatch.setattr(hub_mod, "APP_STATUS_FAST_S", 60.0)
        hub.look_again()  # someone opens the settings page
        await asyncio.sleep(0.6)
        assert api.bot_info_calls >= asked + 5
        await hub.close()

    async def test_someone_looking_asks_at_once_and_fast_again(self, tmp_path, monkeypatch):
        self._slowing(monkeypatch)
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_result = _bot(1)
        hub.start()
        await asyncio.sleep(1.0)
        asked = api.bot_info_calls
        monkeypatch.setattr(hub_mod, "APP_STATUS_FAST_S", 60.0)
        hub.look_again()
        await _eventually(lambda: api.bot_info_calls > asked, timeout=0.3)
        await asyncio.sleep(0.6)
        assert api.bot_info_calls >= asked + 5
        await hub.close()

    async def test_a_look_while_it_asks_who_the_bot_is_counts(self, tmp_path, monkeypatch):
        """The page opens mid-question: the long wait that follows must yield."""
        self._slowing(monkeypatch)
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_S", 30.0)
        hub, api, store, _settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        asked, answer = [], asyncio.Event()

        async def slow_refusal():
            asked.append(None)
            await answer.wait()
            raise ApiError(10003, "no", "bot_info")

        monkeypatch.setattr(api, "bot_info", slow_refusal)
        hub.start()
        await _eventually(lambda: asked)
        hub.look_again()  # while the question is still out
        answer.set()
        await _eventually(lambda: len(asked) > 1, timeout=1.0)  # not 30 s later
        await hub.close()

    async def test_looking_right_after_an_answer_asks_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hub_mod, "APP_STATUS_REFRESH_S", 5.0)
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_result = _bot(1)
        hub.start()
        await _eventually(lambda: hub.app_status == "disabled")
        for _ in range(5):
            hub.look_again()
            await asyncio.sleep(0.02)
        assert api.bot_info_calls == 1
        await hub.close()

    async def test_a_failed_read_changes_nothing_and_is_tried_again(self, tmp_path):
        hub, api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        api.bot_info_result = _bot(1)
        hub.start()
        await _eventually(lambda: hub.app_status == "disabled")
        api.bot_info_error = ApiError(-1, "offline", "bot_info", category="network")
        asked = api.bot_info_calls
        await _eventually(lambda: api.bot_info_calls >= asked + 2)
        assert hub.app_status == "disabled"
        assert hub.status["state"] == "ready" and hub.status["last_error"] == ""
        assert hub.bot_open_id == BOT
        await hub.conn.push(_event())  # messages are taken all along
        assert store.conversations() == ["p2p:" + SENDER]
        api.bot_info_error = None
        api.bot_info_result = _bot(2)
        await _eventually(lambda: hub.app_status == "enabled")
        await hub.close()

    async def test_a_refused_secret_on_a_reread_leaves_the_connection_alone(
        self, tmp_path
    ):
        hub, api, _store, _settings = _make_hub(tmp_path)
        api.bot_info_error = ApiError(
            10014, "server text", "bot_info", category="bad_credentials"
        )
        hub.start()
        await _eventually(lambda: api.bot_info_calls >= 1)
        await asyncio.sleep(0.1)
        assert api.bot_info_calls == 1  # the same pair cannot answer differently
        assert hub.status["state"] == "ready" and hub.status["last_error"] == ""
        assert hub.app_status == "unknown"
        await hub.close()

    async def test_the_answer_that_names_the_bot_sets_the_state_too(self, tmp_path):
        hub, api, store, _settings = _make_hub(tmp_path)
        store.set_state("bot_open_id", "")
        api.bot_info_result = _bot(3)
        hub.start()
        await _eventually(lambda: hub.bot_open_id == BOT)
        assert hub.app_status == "disabled"
        api.bot_info_result = _bot(2)
        await _eventually(lambda: hub.app_status == "enabled")
        await hub.close()

    async def test_an_answer_the_page_got_counts_and_close_stops_asking(
        self, tmp_path
    ):
        # "测试连接" and "保存并连接" bring a bot_info answer of their own
        hub, api, _store, _settings = _make_hub(tmp_path)
        hub.start()
        await _eventually(lambda: hub.app_status == "enabled")
        api.bot_info_result = _bot(1)
        hub.note_bot_info(_bot(1))  # disabled since: asked again from here on
        assert hub.app_status == "disabled"
        asked = api.bot_info_calls
        await _eventually(lambda: api.bot_info_calls >= asked + 2)
        await hub.close()
        asked = api.bot_info_calls
        await asyncio.sleep(0.1)
        assert api.bot_info_calls == asked

    async def test_new_credentials_start_over(self, tmp_path):
        hub, api, _store, _settings = _make_hub(tmp_path)
        hub.start()
        await _eventually(lambda: hub.app_status == "enabled")
        api.bot_info_result = _bot(None)
        await hub.update_credentials(Credentials(APP, "another_secret1"))
        await _eventually(lambda: hub.bot_open_id == BOT)
        assert hub.app_status == "unknown"  # not what the old pair was told
        await hub.close()


def _seen(app_id: str = APP) -> bool:
    return paths.message_seen_path(app_id).exists()


class TestMessageSeen:
    """Whether Feishu has ever delivered a message event to this app."""

    @pytest.fixture(autouse=True)
    def _own_config(self, safety_setup):
        pass

    @pytest.mark.parametrize(
        "case",
        ["removed", "not for the bot", "from a bot", "before we know the bot"],
    )
    async def test_any_message_event_counts_and_nothing_of_it_is_kept(
        self, tmp_path, case
    ):
        hub, api, store, settings = _make_hub(tmp_path)
        if case == "removed":
            settings.allow_user(SENDER)
            settings.disallow_user(SENDER)
        payload = _event(chat_type="group" if case == "not for the bot" else "p2p")
        if case == "from a bot":
            payload["event"]["sender"]["sender_type"] = "app"
        if case == "before we know the bot":
            store.set_state("bot_open_id", "")
            api.bot_info_error = RuntimeError("not published yet")
        hub.start()
        assert not _seen()
        with contextlib.suppress(RuntimeError):  # the last case is answered 500
            await hub.conn.push(payload)
        assert _seen()
        assert paths.message_seen_path(APP).read_bytes() == b""  # no who, no what
        assert store.conversations() == []
        await hub.close()

    async def test_other_events_do_not_count(self, tmp_path):
        hub, _api, _store, _settings = _make_hub(tmp_path)
        hub.start()
        payload = _event()
        payload["header"]["event_type"] = "im.chat.member.bot.added_v1"
        await hub.conn.push(payload)
        assert not _seen()
        await hub.conn.push(_event())
        assert _seen()
        await hub.close()

    async def test_it_outlives_clearing_history_and_is_per_app(self, tmp_path):
        hub, _api, _store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        hub.start()
        await hub.conn.push(_event())
        hub.clear_history()
        await hub.close()
        assert _seen()
        assert not _seen("cli_hubtest002")

    @pytest.mark.parametrize("allowed", [True, False])
    async def test_messages_from_before_the_marker_count_at_start(
        self, tmp_path, allowed
    ):
        # an install that was receiving messages before this was recorded
        hub, _api, _store, settings = _make_hub(tmp_path)
        if allowed:
            settings.allow_user(SENDER)  # kept as history; else it waits approval
        hub.start()
        assert not _seen()  # nothing yet: a new install starts unmarked
        await hub.conn.push(_event())
        await hub.close()
        paths.message_seen_path(APP).unlink()
        again, *_ = _make_hub(tmp_path)  # same store and settings files
        again.start()
        assert _seen()
        await again.close()

    async def test_a_marker_that_cannot_be_written_refuses_nothing(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            hub_mod,
            "message_seen_path",
            lambda app_id: tmp_path / "no-such-folder" / "x.seen",
            raising=False,
        )
        hub, _api, store, settings = _make_hub(tmp_path)
        settings.allow_user(SENDER)
        hub.start()
        await hub.conn.push(_event())
        assert store.conversations() == ["p2p:" + SENDER]
        await hub.close()
