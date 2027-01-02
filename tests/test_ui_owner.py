# ruff: noqa: RUF001 -- the settings page speaks Chinese (full-width punctuation)
"""The settings page backend, against the fake Feishu (no external network)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from kohaku_feishu.usertokens import Grant, UserTokens
from kohakuterrarium.api.ext import UICallContext
from kohakuterrarium.llm.discovery import DiscoveredModel, ModelDiscoveryError
from kohakuterrarium.llm.discovery import cache as catalog_cache
from kohakuterrarium.llm.profiles import backend_registry, backends, resolve
from kohakuterrarium.modules.ui_owner import (
    OwnerArgumentError,
    OwnerForbiddenError,
    accepts_context,
    bind_publisher,
    owner_call,
    owner_state,
)
from kohakuterrarium.studio.identity import node_settings
from kohakuterrarium.studio.identity.llm import default as llm_default
from kohakuterrarium.utils.config_dir import config_dir

from kohaku_feishu import clouddocs, drawing, paths, ui_owner
from kohaku_feishu import credentials as credentials_mod
from kohaku_feishu import hub as hub_mod
from kohaku_feishu.api import FeishuApi
from kohaku_feishu.credentials import Credentials, CredentialStore
from kohaku_feishu.errors import ApiError
from kohaku_feishu.longconn import LongConn
from kohaku_feishu.paths import cache_dir, credentials_path, lock_path, settings_path, vault_path
from kohaku_feishu.plugins.router import FeishuRouterPlugin
from kohaku_feishu.store import ChatStore, ClearNotCompleteError
from kohaku_feishu.trigger import FeishuFeedTrigger
from kohaku_feishu.ui_owner import FeishuBotUI, UiMemory, check_credentials

from . import fake_feishu
from .fake_feishu import SECOND_TOKEN, TENANT_TOKEN, FakeHttp, FakeWs

APP = "cli_testapp0001"
SECRET = fake_feishu.APP_SECRET
NEW_SECRET = "rotated_secret_0002"
WRONG_SECRET = "wrong_secret_value_1234"
USER = "ou_a3f9c2d1e0b4"
OTHER_USER = "ou_77aa88bb99cc"
CHAT = "oc_9c12ab34cd56"
BOT = "ou_bot_open_id"
TICKET = "conn-ticket-do-not-log"

ACTIONS: list[tuple[str, dict]] = [
    ("save_connect", {"app_id": APP, "app_secret": SECRET}),
    ("test", {}),
    ("set_label", {"type": "p2p", "id": USER, "label": "张三"}),
    ("remove", {"type": "p2p", "id": USER}),
    ("restore", {"type": "p2p", "id": USER}),
    ("set_store_unmentioned", {"value": True}),
    ("set_drawing", {"value": True}),
    ("set_docs", {"value": True}),
    ("forget_docs", {"id": USER}),
    ("clear_history", {}),
    ("disconnect", {}),
    ("delete_credentials", {}),
    ("prepare_router", {}),
    ("list_models", {}),
    ("list_provider_models", {}),
    ("set_model", {"id": "fake/m-a"}),
]


# ── the fake Feishu ─────────────────────────────────────────────────


class FakeFeishu:
    """HTTP + long-connection fakes and the factories that point the package at them."""

    def __init__(self) -> None:
        self.http = FakeHttp()
        self.ws = FakeWs()
        self.secrets_posted: list[str] = []
        self.endpoint_down = False
        self.endpoint_code: int | None = None  # turned down with this code

    def api_factory(self, creds: Credentials) -> FeishuApi:
        return FeishuApi(creds.app_id, creds.app_secret, base_url=self.http.base_url)

    def _endpoint(self, request: httpx.Request) -> httpx.Response:
        if self.endpoint_down:
            raise httpx.ConnectError("refused")
        secret = json.loads(request.content)["AppSecret"]
        self.secrets_posted.append(secret)
        if secret != fake_feishu.APP_SECRET:  # real Feishu refuses it here too
            # what the real endpoint answered made-up credentials
            # (measured 2026-12-23)
            return httpx.Response(
                200,
                json={
                    "code": 1000040345,
                    "msg": "app_id or app_secret is invalid",
                    "data": {"URL": ""},
                },
            )
        if self.endpoint_code is not None:
            body = {"code": self.endpoint_code, "msg": "server words", "data": {"URL": ""}}
            return httpx.Response(200, json=body)
        url = self.ws.ws_url_for("dev_test_1") + f"&ticket={TICKET}"
        config = {"ReconnectInterval": 1, "ReconnectNonce": 0, "PingInterval": 3600}
        return httpx.Response(200, json={"code": 0, "data": {"URL": url, "ClientConfig": config}})

    def conn_factory(self, app_id, app_secret, on_event, *, on_state=None) -> LongConn:
        return LongConn(
            app_id,
            app_secret,
            on_event,
            on_state=on_state,
            base_url="http://endpoint.invalid",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._endpoint)),
        )

    def hub_factory(self, creds: Credentials) -> hub_mod.FeishuHub:
        lock = hub_mod.HubLock(hub_mod.lock_path(creds.app_id))
        lock.acquire()
        try:
            return hub_mod.FeishuHub(
                creds, lock=lock, api_factory=self.api_factory, conn_factory=self.conn_factory
            )
        except BaseException:
            lock.release()
            raise


@pytest.fixture
async def feishu(monkeypatch):
    monkeypatch.setattr(fake_feishu, "APP_ID", APP)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    env = FakeFeishu()
    env.http.start()
    env.ws.start()
    monkeypatch.setattr(hub_mod, "HUB_FACTORY", env.hub_factory)
    try:
        yield env
    finally:
        for hub in list(hub_mod.running_hubs().values()):
            hub._refs = 1
            await hub_mod.release(hub)
        hub_mod._REGISTRY_LOCKS.clear()  # an asyncio.Lock stays bound to its loop
        env.ws.stop()
        env.http.stop()


@pytest.fixture
async def make_ui(feishu):
    made: list[FeishuBotUI] = []

    def _make(**kwargs) -> FeishuBotUI:
        kwargs.setdefault("api_factory", feishu.api_factory)
        kwargs.setdefault("push_interval", 0.05)
        ui = FeishuBotUI(**kwargs)
        ui.pushes = []
        bind_publisher(ui, lambda event, data, user_id: ui.pushes.append((event, data, user_id)))
        made.append(ui)
        return ui

    yield _make
    for ui in made:
        await ui.aclose()


@pytest.fixture(autouse=True)
def no_real_sign_ins(monkeypatch):
    """KT counts a provider as usable by reading sign-ins in the home folder and
    keys in the environment; these tests read neither."""
    monkeypatch.setattr(resolve.CodexTokens, "load", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(resolve.GrokTokens, "available", staticmethod(lambda: False))
    for name in resolve.PROVIDER_KEY_MAP.values():
        monkeypatch.delenv(name, raising=False)


# ── helpers ─────────────────────────────────────────────────────────


async def _until(predicate, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached in time")


def api_error(endpoint: str, code: int) -> ApiError:
    return ApiError(code, "server text", endpoint)


async def call(ui: FeishuBotUI, action: str, args: dict | None = None, context=None) -> dict:
    args = dict(args or {})
    if action in ("delete_credentials", "clear_history"):
        # the page sends the app it is showing
        args.setdefault("app_id", ui.ui_state()["app"]["app_id"])
    return await ui.ui_call(action, args, context=context)


async def save(ui: FeishuBotUI, app_id: str = APP, secret: str = SECRET) -> dict:
    return await call(ui, "save_connect", {"app_id": app_id, "app_secret": secret})


def conn(ui: FeishuBotUI) -> dict:
    return ui.ui_state()["connection"]


async def connected(ui: FeishuBotUI) -> None:
    """Connected, and the bot knows who it is: events are refused before."""
    await _until(
        lambda: conn(ui)["state"] == "connected" and not conn(ui)["detail"]
    )


async def online(feishu, make_ui, **kwargs) -> FeishuBotUI:
    """A UI that saved the credentials and whose bot is connected."""
    ui = make_ui(**kwargs)
    result = await save(ui)
    assert result["ok"], result
    await connected(ui)
    return ui


def event(
    message_id: str,
    *,
    sender: str = USER,
    chat_type: str = "p2p",
    chat_id: str = "oc_private_chat",
    text: str = "hello",
    mention_bot: bool = False,
) -> dict:
    mentions = (
        [{"key": "@_user_1", "id": {"open_id": BOT}, "name": "TestBot"}] if mention_bot else []
    )
    return {
        "header": {"event_type": "im.message.receive_v1", "event_id": f"ev_{message_id}"},
        "event": {
            "sender": {"sender_id": {"open_id": sender}, "sender_type": "user"},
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


async def deliver(feishu, message_id: str, **kwargs) -> None:
    """Push one message and wait until the client acknowledged it."""
    before = len(feishu.ws.ack_codes())
    await feishu.ws.send_event(event(message_id, **kwargs), message_id=f"frame_{message_id}")
    await _until(lambda: len(feishu.ws.ack_codes()) > before)


def the_hub() -> hub_mod.FeishuHub:
    return hub_mod.running_hubs()[APP]


def stored(message_id: str) -> bool:
    """Whether the message is in the on-disk chat log."""
    hub = hub_mod.running_hubs().get(APP)
    if hub is not None:
        return hub.store.find(message_id) is not None
    store = ChatStore(vault_path(APP))
    try:
        return store.find(message_id) is not None
    finally:
        store.close()


def lock_is_free(app_id: str = APP) -> bool:
    lock = hub_mod.HubLock(lock_path(app_id))
    try:
        lock.acquire()
    except hub_mod.BotInUse:
        return False
    lock.release()
    return True


class Feed:
    """Stands for one AI: what a FeishuFeedTrigger does to the hub."""

    def __init__(
        self,
        conversations,
        subscriber: str = "creature:shared",
        *,
        name: str = "chat",
        blocked: str = "",
    ) -> None:
        self.conversations = conversations
        self.subscriber = subscriber
        self.ai_name = name
        self.blocked = blocked  # why it is handed nothing, if it is not

    def matches(self, cid: str) -> bool:
        return self.conversations == "all" or cid in self.conversations

    def blocked_reason(self) -> str:
        return self.blocked


async def add_feed(feed: Feed) -> hub_mod.FeishuHub:
    hub = await hub_mod.acquire(APP)
    hub.attach_feed(feed)
    return hub


async def remove_feed(hub: hub_mod.FeishuHub, feed: Feed) -> None:
    hub.detach_feed(feed)
    await hub_mod.release(hub)


def context(*, admin: bool, user_id: int = 2) -> UICallContext:
    return UICallContext(
        user_id=user_id,
        role="admin" if admin else "user",
        owner="package:kohaku-feishu-bot",
        creature_id="",
        multi_user=True,
        is_admin=admin,
    )


# ── the object KT builds ────────────────────────────────────────────


class TestOwnerContract:
    def test_builds_without_arguments_and_outside_a_loop(self):
        ui = FeishuBotUI()
        assert accepts_context(ui.ui_state)
        assert accepts_context(ui.ui_call)
        assert ui.ui_state()["connection"]["state"] == "no_credentials"

    async def test_works_through_kt_owner_helpers(self, feishu, make_ui):
        ui = make_ui()
        state = await owner_state(ui, context(admin=True))
        assert state["admin"] is True
        result = await owner_call(ui, "test", {}, context(admin=True))
        assert result["ok"] is False

    async def test_empty_state(self, feishu, make_ui):
        state = make_ui().ui_state()
        assert state["admin"] is True
        assert state["app"] == {"app_id": "", "has_secret": False, "from_env": False}
        assert state["connection"]["state"] == "no_credentials"
        assert state["connection"]["text"] == "还没填凭证"
        assert state["allowed"] == state["ignored"] == [] and "pending" not in state
        assert state["store_unmentioned"] is True
        assert state["warnings"] == [] and state["settings_error"] == ""
        assert state["about"]["package"] == "kohaku-feishu-bot"
        assert state["about"]["version"] == "0.3.4"
        assert "基于 KohakuTerrarium" in state["about"]["text"]
        assert state["about"]["url"] == "https://github.com/Kohaku-Lab/KohakuTerrarium"
        json.dumps(state)  # goes over a WebSocket

    async def test_unknown_action_and_bad_argument_types(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        with pytest.raises(OwnerArgumentError):
            await call(ui, "no_such_action")
        for action, args in (
            ("save_connect", {"app_id": 5, "app_secret": SECRET}),
            ("restore", {"type": "room", "id": USER}),
            ("remove", {"type": "p2p"}),
            ("set_store_unmentioned", {"value": "false"}),
            ("set_drawing", {"value": "true"}),
            ("set_docs", {"value": "true"}),
            ("set_docs", {}),
            ("forget_docs", {"id": " "}),
            ("forget_docs", {"id": 7}),
            ("forget_docs", {}),
            ("delete_credentials", {"clear_history": "false"}),
            ("set_label", {"type": "p2p", "id": USER, "label": 3}),
        ):
            with pytest.raises(OwnerArgumentError):
                await call(ui, action, args)
        assert CredentialStore().list_app_ids() == [APP]

    async def test_unexpected_error_names_only_the_type(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)

        def boom(*args, **kwargs):
            raise KeyError("something private")

        monkeypatch.setattr("kohaku_feishu.settings.Settings.set_store_unmentioned", boom)
        result = await call(ui, "set_store_unmentioned", {"value": True})
        assert result["ok"] is False
        assert "KeyError" in result["message"]
        assert "private" not in result["message"]


# ── save and connect ────────────────────────────────────────────────


class TestSaveConnect:
    async def test_success(self, feishu, make_ui):
        ui = make_ui()
        result = await save(ui, f"  {APP} ", f" {SECRET}\n")
        assert result["ok"], result
        assert "已保存" in result["message"] and "TestBot" in result["message"]
        assert CredentialStore().load(APP).app_secret == SECRET
        await connected(ui)
        state = ui.ui_state()
        assert state["app"] == {"app_id": APP, "has_secret": True, "from_env": False}
        assert state["connection"]["text"] == "已连接"
        assert state["connection"]["bot_name"] == "TestBot"
        assert state["connection"]["held_by_settings"] is True
        assert state["connection"]["auto_connect"] is True
        assert state["connection"]["ai_count"] == 0
        assert list(hub_mod.running_hubs()) == [APP]

    async def test_saving_twice_holds_one_reference(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        assert (await save(ui))["ok"]
        assert (await call(ui, "disconnect"))["ok"]
        assert hub_mod.running_hubs() == {}

    async def test_wrong_secret_is_not_saved(self, feishu, make_ui):
        ui = make_ui()
        result = await save(ui, secret=WRONG_SECRET)
        assert result["ok"] is False
        assert "App ID 或 App Secret 不正确" in result["message"]
        assert "没有保存" in result["message"]
        assert CredentialStore().list_app_ids() == []
        assert hub_mod.running_hubs() == {}
        assert conn(ui)["state"] == "no_credentials"
        assert conn(ui)["auto_connect"] is False

    async def test_wrong_secret_keeps_the_old_one_and_the_connection(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        hub = the_hub()
        assert (await save(ui, secret=WRONG_SECRET))["ok"] is False
        assert CredentialStore().load(APP).app_secret == SECRET
        assert the_hub() is hub and hub.creds.app_secret == SECRET
        assert conn(ui)["state"] == "connected"

    async def test_offline_is_not_saved(self, feishu, make_ui):
        def refuse(request):
            raise httpx.ConnectError("refused")

        def offline_api(creds):
            client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
            return FeishuApi(creds.app_id, creds.app_secret, http_client=client)

        ui = make_ui(api_factory=offline_api)
        result = await save(ui)
        assert result["ok"] is False
        assert "连不上飞书服务器" in result["message"] and "没有保存" in result["message"]
        assert CredentialStore().list_app_ids() == []
        assert hub_mod.running_hubs() == {}

    async def test_other_refusal_is_not_saved(self, feishu, make_ui):
        feishu.http.state.fail["token"] = {"code": 99999, "msg": "nope server text"}
        ui = make_ui()
        result = await save(ui)
        assert result["ok"] is False
        assert "99999" in result["message"] and "server text" not in result["message"]
        assert CredentialStore().list_app_ids() == []

    async def test_bot_info_failure_still_saves(self, feishu, make_ui, monkeypatch):
        async def no_bot(self):
            raise api_error("bot_info", 11205)

        monkeypatch.setattr(FeishuApi, "bot_info", no_bot)
        ui = make_ui()
        result = await save(ui)
        assert result["ok"], result
        assert "机器人" in result["message"]
        assert CredentialStore().load(APP).app_secret == SECRET

    @pytest.mark.parametrize(
        ("app_id", "secret", "expected"),
        [
            ("", SECRET, "请填写 App ID"),
            (APP, "", "请填写 App Secret"),
            ("abc_not_an_id", SECRET, "App ID 格式不对"),
            (SECRET, SECRET, "App ID 格式不对"),
            (APP, "has space in it", "App Secret 格式不对"),
        ],
    )
    async def test_bad_format(self, feishu, make_ui, app_id, secret, expected):
        result = await save(make_ui(), app_id, secret)
        assert result["ok"] is False
        assert expected in result["message"]
        for typed in (app_id, secret):
            assert not typed or typed not in result["message"]
        assert feishu.http.state.token_requests == 0
        assert CredentialStore().list_app_ids() == []

    async def test_empty_secret_reuses_the_saved_one(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await call(ui, "disconnect")
        result = await save(ui, secret="")
        assert result["ok"], result
        await connected(ui)

    async def test_blank_secret_is_the_saved_one_not_the_environment(
        self, feishu, make_ui, monkeypatch
    ):
        CredentialStore().save(Credentials(APP, SECRET))
        monkeypatch.setattr(fake_feishu, "APP_SECRET", NEW_SECRET)
        monkeypatch.setenv("FEISHU_APP_ID", APP)
        monkeypatch.setenv("FEISHU_APP_SECRET", NEW_SECRET)
        result = await save(make_ui(), secret="")
        assert result["ok"] is False, result  # Feishu no longer takes the saved one
        text = credentials_path().read_text(encoding="utf-8")
        assert SECRET in text and NEW_SECRET not in text

    async def test_delete_never_reaches_past_the_app_on_the_page(
        self, feishu, make_ui, monkeypatch
    ):
        other = "cli_savedapp0002"
        CredentialStore().save(Credentials(other, SECRET))
        monkeypatch.setenv("FEISHU_APP_ID", APP)
        monkeypatch.setenv("FEISHU_APP_SECRET", SECRET)
        wiped: list[str] = []

        async def spy(app_id: str) -> None:
            wiped.append(app_id)

        monkeypatch.setattr(hub_mod, "clear_app_history", spy)
        ui = make_ui()
        assert ui.ui_state()["app"]["app_id"] == APP
        result = await call(ui, "delete_credentials", {"clear_history": True})
        assert result["ok"] is False and "环境变量" in result["message"], result
        assert CredentialStore().list_app_ids() == [other]
        assert wiped == []

    async def test_environment_credentials_are_announced(self, feishu, make_ui, monkeypatch):
        monkeypatch.setenv("FEISHU_APP_ID", APP)
        monkeypatch.setenv("FEISHU_APP_SECRET", SECRET)
        ui = make_ui()
        result = await save(ui)
        assert result["ok"], result
        state = ui.ui_state()
        assert state["app"]["from_env"] is True
        assert any("环境变量" in w for w in state["warnings"])

    async def test_new_secret_keeps_feeds_working(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)
        feed = Feed("all")
        hub = await add_feed(feed)
        wake = asyncio.Event()
        hub.subscribe(wake)
        hub.settings.allow_user(USER)
        await deliver(feishu, "om_1")
        assert stored("om_1")

        monkeypatch.setattr(fake_feishu, "APP_SECRET", NEW_SECRET)
        old_socket = feishu.ws._connected_client
        result = await save(ui, secret=NEW_SECRET)
        assert result["ok"], result
        assert the_hub() is hub and feed in hub.feeds
        await _until(
            # a new one: the fake forgets a connection that has ended (None)
            lambda: feishu.ws._connected_client not in (None, old_socket)
            and hub.status["state"] == "ready"
            and hub.bot_open_id
        )
        wake.clear()
        await deliver(feishu, "om_2")
        await _until(wake.is_set)
        assert stored("om_2")
        sent = await hub.send(f"p2p:{USER}", "text", json.dumps({"text": "hi"}))
        assert sent.sent, sent
        assert feishu.secrets_posted[-1] == NEW_SECRET
        await remove_feed(hub, feed)

    async def test_saving_again_restarts_a_fatal_connection(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        hub = the_hub()
        hub.conn.state = "fatal"
        broken = hub.conn
        assert (await save(ui))["ok"]
        assert hub.conn is not broken
        await connected(ui)


# ── test connection ─────────────────────────────────────────────────


BOT_UNREADABLE = (
    "读不到机器人信息（错误码 11205）。应用还没发布版本时会这样，发布并审批通过后会自动恢复；"
    "一直这样的话，请到飞书开放平台确认应用已开启「机器人」能力"
)


class TestTestConnection:
    async def test_without_credentials(self, feishu, make_ui):
        result = await call(make_ui(), "test")
        assert result["ok"] is False and "还没填凭证" in result["message"]

    async def test_ok_and_changes_nothing(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        ui = make_ui()
        result = await call(ui, "test")
        assert result["ok"] is True
        assert result["message"] == "连接正常，机器人名字：TestBot。"
        assert hub_mod.running_hubs() == {}
        assert conn(ui)["state"] == "disconnected"
        assert conn(ui)["auto_connect"] is False

    async def test_wrong_secret(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, WRONG_SECRET))
        result = await call(make_ui(), "test")
        assert result["ok"] is False
        assert "App ID 或 App Secret 不正确" in result["message"]

    async def test_bot_info_refused(self, feishu, make_ui, monkeypatch):
        async def no_bot(self):
            raise api_error("bot_info", 11205)

        monkeypatch.setattr(FeishuApi, "bot_info", no_bot)
        CredentialStore().save(Credentials(APP, SECRET))
        result = await call(make_ui(), "test")
        assert result["ok"] is False
        assert "11205" in result["message"] and "机器人" in result["message"]

    async def test_an_unreadable_bot_says_unpublished_is_normal(
        self, feishu, make_ui, monkeypatch
    ):
        async def no_bot(self):
            raise api_error("bot_info", 11205)

        monkeypatch.setattr(FeishuApi, "bot_info", no_bot)
        ui = make_ui()
        saved = await save(ui)
        tested = await call(ui, "test")
        assert saved["message"] == f"已保存，正在连接。不过{BOT_UNREADABLE}。"
        assert tested["message"] == f"凭证没问题，但{BOT_UNREADABLE}。"


# ── connection states ───────────────────────────────────────────────


NO_BOT_INFO = (
    "已连上飞书，但还读不到机器人信息，现在收不到消息。应用发布版本并审批通过后"
    "会自动恢复；一直这样的话，请到飞书开放平台确认应用已开启「机器人」能力。"
)


class TestConnectionStates:
    async def test_in_use_elsewhere_then_retries(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        other = hub_mod.HubLock(lock_path(APP))
        other.acquire()
        try:
            ui = make_ui(retry_interval=0.05)
            assert conn(ui)["state"] == "in_use"
            assert conn(ui)["text"] == "被另一个 KohakuTerrarium 占用"
            result = await save(ui)
            assert result["ok"] is False
            assert "另一个 KohakuTerrarium" in result["message"]
            assert hub_mod.running_hubs() == {}
            await asyncio.sleep(0.2)
            assert conn(ui)["state"] == "in_use"
        finally:
            other.release()
        await connected(ui)  # the settings page retried by itself

    async def test_offline_before_the_bot_is_known(self, feishu, make_ui, monkeypatch):
        async def unreachable(self):
            raise ApiError(-1, "ConnectError", "tenant_access_token", "network")

        monkeypatch.setattr(FeishuApi, "bot_info", unreachable)
        feishu.endpoint_down = True  # the long connection cannot get out either
        CredentialStore().save(Credentials(APP, SECRET))
        ui = make_ui()
        hub = await hub_mod.acquire(APP)
        await _until(lambda: conn(ui)["state"] == "offline")
        assert conn(ui)["text"] == "网络不通"
        await hub_mod.release(hub)

    async def test_connected_before_the_bot_is_known(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_S", 0.05)
        monkeypatch.setattr(hub_mod, "BOT_ID_BACKOFF_MAX_S", 0.05)
        published, real = [], FeishuApi.bot_info

        async def bot_info(self):
            if not published:  # the app has no released version yet
                raise api_error("bot_info", 11205)
            return await real(self)

        monkeypatch.setattr(FeishuApi, "bot_info", bot_info)
        ui = make_ui()
        assert (await save(ui))["ok"]
        await _until(lambda: conn(ui)["detail"] == NO_BOT_INFO)
        assert conn(ui)["state"] == "connected" and conn(ui)["text"] == "已连接"
        ui.pushes.clear()
        published.append(True)
        # the page hears of it without asking
        await _until(
            lambda: ui.pushes and ui.pushes[-1][1]["connection"]["detail"] == ""
        )
        assert conn(ui)["state"] == "connected" and conn(ui)["detail"] == ""

    async def test_a_refused_identity_is_not_a_connection_problem(
        self, feishu, make_ui, monkeypatch
    ):
        release, real = asyncio.Event(), LongConn._fetch_endpoint

        async def held(self, *args, **kwargs):
            await release.wait()
            return await real(self, *args, **kwargs)

        async def refused(self):
            raise api_error("bot_info", 11205)

        monkeypatch.setattr(LongConn, "_fetch_endpoint", held)
        monkeypatch.setattr(FeishuApi, "bot_info", refused)
        ui = make_ui()
        assert (await save(ui))["ok"]
        await _until(lambda: the_hub().status["last_error"])
        assert conn(ui)["state"] == "connecting" and conn(ui)["detail"] == ""
        release.set()
        await _until(lambda: conn(ui)["detail"] == NO_BOT_INFO)

    async def test_long_connection_cannot_reach_feishu(self, feishu, make_ui):
        feishu.endpoint_down = True
        ui = make_ui()
        assert (await save(ui))["ok"]
        await _until(lambda: conn(ui)["state"] == "offline")

    async def test_rejected_credentials(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, WRONG_SECRET))
        ui = make_ui()
        hub = await hub_mod.acquire(APP)
        await _until(lambda: conn(ui)["state"] == "bad_credentials")
        assert conn(ui)["text"] == "App ID 或 App Secret 不正确"
        # the long connection is refused in its own right, with Feishu's code
        await _until(lambda: hub.conn.state == "fatal")
        assert "1000040345" in hub.conn.last_error
        # the right secret typed in and saved: back to normal
        assert (await save(ui))["ok"]
        await connected(ui)
        await hub_mod.release(hub)

    async def test_identity_rejected_while_connected(
        self, feishu, make_ui, monkeypatch
    ):
        refusing, real = [True], FeishuApi.bot_info

        async def bot_info(self):
            if refusing:
                raise ApiError(
                    10014, "server text", "bot_info", category="bad_credentials"
                )
            return await real(self)

        monkeypatch.setattr(FeishuApi, "bot_info", bot_info)
        ui = make_ui()
        assert (await save(ui))["ok"]
        await _until(lambda: the_hub().conn.state == "ready")  # it did connect
        await _until(lambda: the_hub()._bot_id_task.done())  # and gave up asking
        assert conn(ui)["state"] == "bad_credentials"
        assert "自动恢复" not in conn(ui)["detail"]
        # put right on Feishu's side: saving the same pair again asks once more
        refusing.clear()
        assert (await save(ui))["ok"]
        await connected(ui)


# ── people and groups ───────────────────────────────────────────────


class TestPeople:
    async def test_the_first_message_lists_them(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1", text="hi")
        [row] = await _until(lambda: ui.ui_state()["allowed"])
        assert (row["type"], row["id"], row["code"]) == ("p2p", USER, "#a3f9")
        assert row["label"] == "" and row["name"] == "" and row["last_seen"] > 0
        assert stored("om_1")
        assert "pending" not in ui.ui_state()

    async def test_group_entry_with_name(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1", chat_type="group", chat_id=CHAT, mention_bot=True)
        [row] = await _until(lambda: ui.ui_state()["allowed"])
        assert (row["type"], row["id"], row["code"]) == ("group", CHAT, "#9c12")
        await _until(lambda: ui.ui_state()["allowed"][0]["name"] == "群-cd56")

    @pytest.mark.parametrize("action", ["allow", "ignore"])
    async def test_there_is_no_approving(self, feishu, make_ui, action):
        ui = await online(feishu, make_ui)
        with pytest.raises(OwnerArgumentError):
            await call(ui, action, {"type": "p2p", "id": USER})

    async def test_remove_takes_effect_at_once_and_restore_undoes_it(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        result = await call(ui, "remove", {"type": "p2p", "id": USER})
        assert result["ok"] and "立刻生效" in result["message"]
        assert "「不回复的」里点恢复" in result["message"]
        state = ui.ui_state()
        assert state["allowed"] == []
        [row] = state["ignored"]
        assert (row["type"], row["id"], row["code"]) == ("p2p", USER, "#a3f9")
        await deliver(feishu, "om_2")
        assert not stored("om_2") and ui.ui_state()["allowed"] == []
        assert (await call(ui, "remove", {"type": "p2p", "id": USER}))["ok"] is False
        result = await call(ui, "restore", {"type": "p2p", "id": USER})
        assert result["ok"] and "下一条消息就会回" in result["message"]
        state = ui.ui_state()
        assert state["ignored"] == [] and [r["id"] for r in state["allowed"]] == [USER]
        await deliver(feishu, "om_3")
        assert stored("om_3")
        assert (await call(ui, "restore", {"type": "p2p", "id": USER}))["ok"] is False

    async def test_a_group_is_removed_and_restored_as_a_group(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1", chat_type="group", chat_id=CHAT, mention_bot=True)
        assert (await call(ui, "remove", {"type": "group", "id": CHAT}))["ok"]
        assert [r["type"] for r in ui.ui_state()["ignored"]] == ["group"]
        assert (await call(ui, "restore", {"type": "group", "id": CHAT}))["ok"]
        assert [r["id"] for r in ui.ui_state()["allowed"]] == [CHAT]

    async def test_labels(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        stranger = await call(ui, "set_label", {"type": "p2p", "id": USER, "label": "x"})
        assert stranger["ok"] is False and "在用的人或群" in stranger["message"]
        await deliver(feishu, "om_1")
        assert (await call(ui, "set_label", {"type": "p2p", "id": USER, "label": "字" * 40}))["ok"]
        result = await call(ui, "set_label", {"type": "p2p", "id": USER, "label": "字" * 41})
        assert result["ok"] is False and "40" in result["message"]
        assert ui.ui_state()["allowed"][0]["label"] == "字" * 40
        assert (await call(ui, "remove", {"type": "p2p", "id": USER}))["ok"]
        # still told apart, to know whom to restore
        assert ui.ui_state()["ignored"][0]["label"] == "字" * 40
        assert (await call(ui, "restore", {"type": "p2p", "id": USER}))["ok"]
        assert (await call(ui, "set_label", {"type": "p2p", "id": USER, "label": "  "}))["ok"]
        assert ui.ui_state()["allowed"][0]["label"] == ""

    async def test_store_unmentioned_toggle(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        assert ui.ui_state()["store_unmentioned"] is True
        assert (await call(ui, "set_store_unmentioned", {"value": False}))["ok"]
        assert ui.ui_state()["store_unmentioned"] is False
        assert the_hub().settings.store_unmentioned() is False
        assert (await call(ui, "set_store_unmentioned", {"value": True}))["ok"]
        assert ui.ui_state()["store_unmentioned"] is True


# ── disconnect, delete, clear ───────────────────────────────────────


class TestDisconnectAndDelete:
    async def test_disconnect(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        result = await call(ui, "disconnect")
        assert result["ok"] and "已断开" in result["message"]
        assert hub_mod.running_hubs() == {}
        assert lock_is_free()
        assert conn(ui)["state"] == "disconnected" and conn(ui)["text"] == "没连接"
        assert conn(ui)["auto_connect"] is False and conn(ui)["held_by_settings"] is False
        assert CredentialStore().load(APP).app_secret == SECRET

    async def test_disconnect_with_an_ai_still_using_it(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        feed = Feed("all")
        hub = await add_feed(feed)
        result = await call(ui, "disconnect")
        assert result["ok"]
        assert "还有 1 个 AI" in result["message"] and "保持" in result["message"]
        assert the_hub() is hub and hub.status["state"] == "ready"
        state = conn(ui)
        assert state["state"] == "connected" and state["held_by_settings"] is False
        assert state["ai_count"] == 1 and state["auto_connect"] is False
        await remove_feed(hub, feed)
        assert hub_mod.running_hubs() == {}

    async def test_disconnect_after_the_command_line_logged_out(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        CredentialStore().remove(APP)  # what `kohaku-feishu-bot logout` does
        assert "之前的连接还在" in conn(ui)["detail"]
        result = await call(ui, "disconnect")  # what the command line tells them
        assert result["ok"], result
        assert hub_mod.running_hubs() == {}

    async def test_delete_keeps_history_by_default(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        await deliver(feishu, "om_2")
        result = await call(ui, "delete_credentials")
        assert result["ok"], result
        assert "聊天记录还留在这台电脑上" in result["message"]
        assert CredentialStore().list_app_ids() == []
        assert hub_mod.running_hubs() == {}
        assert stored("om_2")
        state = ui.ui_state()
        assert state["connection"]["state"] == "no_credentials"
        assert state["connection"]["auto_connect"] is False
        assert state["app"]["app_id"] == "" and state["allowed"] == []
        assert (await call(ui, "delete_credentials"))["ok"] is False
        # the history can still be cleared afterwards
        assert (await call(ui, "clear_history"))["ok"]
        assert not stored("om_2")

    async def test_delete_and_clear_history(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        await deliver(feishu, "om_2")
        picture = cache_dir(APP) / "pic.png"
        picture.write_bytes(b"x")
        result = await call(ui, "delete_credentials", {"clear_history": True})
        assert result["ok"], result
        assert "聊天记录也清空了" in result["message"]
        assert CredentialStore().list_app_ids() == []
        assert not stored("om_2") and not picture.exists()

    async def test_delete_while_an_ai_uses_it(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        feed = Feed("all")
        hub = await add_feed(feed)
        result = await call(ui, "delete_credentials", {"clear_history": True})
        assert result["ok"] and "AI" in result["message"]
        assert hub.unbound and hub.conn is None
        await remove_feed(hub, feed)

    async def test_clear_history_connected_and_disconnected(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        await deliver(feishu, "om_2")
        picture = cache_dir(APP) / "pic.png"
        picture.write_bytes(b"x")
        result = await call(ui, "clear_history")
        assert result["ok"] and "已清空" in result["message"]
        assert "KohakuTerrarium" in result["message"]
        assert not stored("om_2") and not picture.exists()
        assert [r["id"] for r in ui.ui_state()["allowed"]] == [USER]

        await deliver(feishu, "om_3")
        await call(ui, "disconnect")
        assert (await call(ui, "clear_history"))["ok"]
        assert not stored("om_3")
        assert lock_is_free()

    async def test_clear_without_ever_saving(self, feishu, make_ui):
        result = await call(make_ui(), "clear_history")
        assert result["ok"] is False and "没有聊天记录" in result["message"]

    async def test_database_not_fully_cleared(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)

        def stuck(self):
            raise ClearNotCompleteError("a reader is active")

        monkeypatch.setattr(ChatStore, "clear_all", stuck)
        result = await call(ui, "clear_history")
        assert result["ok"] is False and "没有完全清干净" in result["message"]
        both = await call(ui, "delete_credentials", {"clear_history": True})
        assert both["ok"] is False
        assert "凭证已删除" in both["message"] and "没有完全清干净" in both["message"]
        assert CredentialStore().list_app_ids() == []

    async def test_surprise_while_clearing_still_reports_the_deletion(
        self, feishu, make_ui, monkeypatch
    ):
        ui = await online(feishu, make_ui)

        def boom(self):
            raise RuntimeError("private detail")

        monkeypatch.setattr(ChatStore, "clear_all", boom)
        result = await call(ui, "delete_credentials", {"clear_history": True})
        assert result["ok"] is False
        assert "凭证已删除" in result["message"] and "没有清干净" in result["message"]
        assert "RuntimeError" in result["message"] and "private" not in result["message"]
        assert CredentialStore().list_app_ids() == []

    async def test_cache_file_that_resists(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)
        (cache_dir(APP) / "stuck.png").write_bytes(b"x")
        real_unlink = Path.unlink

        def unlink(self, *args, **kwargs):
            if self.name == "stuck.png":
                raise PermissionError("held open")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        result = await call(ui, "clear_history")
        assert result["ok"] is False and "没有完全清干净" in result["message"]

    async def test_clear_while_another_process_has_the_bot(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        other = hub_mod.HubLock(lock_path(APP))
        other.acquire()
        try:
            result = await call(make_ui(), "clear_history")
            assert result["ok"] is False and "另一个 KohakuTerrarium" in result["message"]
        finally:
            other.release()


# ── "online as long as KT runs" ─────────────────────────────────────


class TestAutoConnect:
    async def test_new_object_connects_by_itself(self, feishu, make_ui):
        first = await online(feishu, make_ui)
        await first.aclose()
        assert hub_mod.running_hubs() == {}
        second = make_ui()
        await _until(lambda: APP in hub_mod.running_hubs())  # nothing asked it to
        await connected(second)
        assert conn(second)["held_by_settings"] is True

    async def test_built_outside_a_loop_connects_on_first_request(self, feishu, make_ui):
        first = await online(feishu, make_ui)
        await first.aclose()
        ui = await asyncio.to_thread(FeishuBotUI, api_factory=feishu.api_factory)
        assert hub_mod.running_hubs() == {}
        ui.ui_state()
        await connected(ui)
        await ui.aclose()

    @pytest.mark.parametrize("action", ["disconnect", "delete_credentials"])
    async def test_not_after_disconnect_or_delete(self, feishu, make_ui, action):
        first = await online(feishu, make_ui)
        await call(first, action)
        await first.aclose()
        CredentialStore().save(Credentials(APP, SECRET))
        second = make_ui()
        await second._autostart
        assert hub_mod.running_hubs() == {}
        assert conn(second)["state"] == "disconnected"

    async def test_never_saved_here_never_connects(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        ui = make_ui()
        await ui._autostart
        assert hub_mod.running_hubs() == {}

    async def test_damaged_memory_file_is_reported(self, feishu, make_ui):
        first = await online(feishu, make_ui)
        await first.aclose()
        (lock_path(APP).parent.parent / "ui.json").write_text("{broken", encoding="utf-8")
        second = make_ui()
        await second._autostart
        assert hub_mod.running_hubs() == {}
        assert any("不会自动连接" in w for w in second.ui_state()["warnings"])
        assert (await save(second))["ok"]
        assert second.ui_state()["warnings"] == []


# ── multi-user ──────────────────────────────────────────────────────


class TestMultiUser:
    async def test_non_admin_sees_one_line_and_can_do_nothing(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        state = ui.ui_state(context(admin=False))
        assert set(state) == {"admin", "connection", "about"}
        assert state["admin"] is False
        assert state["connection"] == {"state": "connected", "text": "已连接"}
        text = json.dumps(state, ensure_ascii=False)
        assert APP not in text and USER not in text and "TestBot" not in text
        for action, args in ACTIONS:
            with pytest.raises(OwnerForbiddenError, match="只有管理员可以操作"):
                await call(ui, action, args, context(admin=False))
        assert CredentialStore().load(APP).app_secret == SECRET
        assert APP in hub_mod.running_hubs()
        assert [r["id"] for r in ui.ui_state(context(admin=True))["allowed"]] == [USER]

    async def test_admin_can_act_and_pushes_are_per_user(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        admin, user = context(admin=True, user_id=1), context(admin=False, user_id=2)
        ui.ui_state(admin)
        ui.ui_state(user)
        ui.pushes.clear()
        assert (await call(ui, "set_store_unmentioned", {"value": True}, admin))["ok"]
        await _until(lambda: {uid for _, _, uid in ui.pushes} == {1, 2})
        for _, data, user_id in ui.pushes:
            assert data["admin"] is (user_id == 1)
            assert (APP in json.dumps(data)) is (user_id == 1)


# ── pushes ──────────────────────────────────────────────────────────


class TestPush:
    async def test_new_people_are_pushed_but_not_too_often(self, feishu, make_ui):
        ui = await online(feishu, make_ui, push_interval=0.5)
        await asyncio.sleep(0.8)
        ui.pushes.clear()
        senders = [f"ou_person{i}0000" for i in range(6)]
        for i, sender in enumerate(senders):
            await deliver(feishu, f"om_{i}", sender=sender)
        await _until(lambda: ui.pushes and len(ui.pushes[-1][1]["allowed"]) == 6)
        await asyncio.sleep(0.8)
        assert 1 <= len(ui.pushes) <= 4
        assert {(e, u) for e, _, u in ui.pushes} == {("state", None)}

    async def test_connection_changes_are_pushed(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await asyncio.sleep(0.2)
        ui.pushes.clear()
        feishu.endpoint_down = True
        await feishu.ws.drop_client()
        broken = {"reconnecting", "offline"}
        await _until(lambda: any(d["connection"]["state"] in broken for _, d, _ in ui.pushes))
        feishu.endpoint_down = False
        await _until(lambda: ui.pushes[-1][1]["connection"]["state"] == "connected")

    async def test_pushes_for_a_hub_the_page_does_not_hold(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        ui = make_ui()
        hub = await hub_mod.acquire(APP)
        ui.ui_state()
        await _until(lambda: hub.status["state"] == "ready" and hub.bot_open_id)
        ui.pushes.clear()
        await deliver(feishu, "om_1")
        await _until(lambda: ui.pushes and ui.pushes[-1][1]["allowed"])
        await hub_mod.release(hub)

    async def test_the_other_process_letting_go_is_noticed(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        other = hub_mod.HubLock(lock_path(APP))
        other.acquire()
        ui = make_ui(poll_interval=0.05)
        try:
            assert conn(ui)["state"] == "in_use"
            ui.pushes.clear()
            await asyncio.sleep(0.3)
            assert ui.pushes == []  # still held: nothing to say
        finally:
            other.release()
        await _until(
            lambda: ui.pushes and ui.pushes[-1][1]["connection"]["state"] == "disconnected",
            timeout=8.0,
        )

    async def test_a_hub_opened_after_the_page_looked_is_noticed(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        ui = make_ui(poll_interval=0.05)
        assert conn(ui)["state"] == "disconnected"
        ui.pushes.clear()

        def pushed(state: str) -> bool:
            return bool(ui.pushes) and ui.pushes[-1][1]["connection"]["state"] == state

        hub = await hub_mod.acquire(APP)  # what an AI's feed does when it starts
        await _until(lambda: pushed("connected"), timeout=8.0)
        await hub_mod.release(hub)
        await _until(lambda: pushed("disconnected"), timeout=8.0)


class TestCreaturesInAProcessOfTheirOwn:
    """KT's own default since 3.0. The bot's connection belongs to one process, and
    held by the page it would be kept from the AIs in the other.
    """

    TOLD = (
        "KohakuTerrarium 现在让 AI 在单独的进程里运行，飞书机器人不支持这种方式，所以没有连接。"
        "请到「设置 → 行为 → 高级」，把「生物在哪里运行」改成「在服务器里」，"
        "再重新启动 KohakuTerrarium。"
    )

    async def test_the_page_says_so_and_connects_nothing(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.delenv("KT_NODE_PROCESS")
        CredentialStore().save(Credentials(APP, SECRET))
        UiMemory().set_auto_connect(APP, True)
        ui = make_ui(retry_interval=0.02)
        ui.ui_state()
        await asyncio.sleep(0.3)
        assert hub_mod.running_hubs() == {} and lock_is_free()
        assert ui.ui_state()["warnings"] == [self.TOLD]
        assert (conn(ui)["state"], conn(ui)["detail"]) == ("disconnected", "")

    async def test_an_ai_that_connected_there_is_no_other_kt(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.delenv("KT_NODE_PROCESS")
        CredentialStore().save(Credentials(APP, SECRET))
        its_own = hub_mod.HubLock(lock_path(APP))
        its_own.acquire()
        try:
            assert conn(make_ui())["state"] == "disconnected"
        finally:
            its_own.release()

    async def test_the_credentials_are_saved_all_the_same(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.delenv("KT_NODE_PROCESS")
        result = await save(make_ui())
        assert result == {
            "ok": False,
            "message": "凭证已保存，但现在连不上，原因写在这一页的最上面。",
        }
        assert CredentialStore().load(APP).app_secret == SECRET
        assert UiMemory().auto_connect(APP)  # once it is set right
        assert hub_mod.running_hubs() == {}

    async def test_kts_setting_puts_it_right(self, feishu, make_ui, monkeypatch):
        monkeypatch.delenv("KT_NODE_PROCESS")
        node_settings.save_settings({"process": "same"})
        ui = await online(feishu, make_ui)
        assert ui.ui_state()["warnings"] == []


# ── warnings ────────────────────────────────────────────────────────


class TestWarnings:
    async def test_no_warning_about_two_ways_any_more(self, feishu, make_ui):
        """An AI of many chats is told nothing, so a router beside it is normal."""
        ui = await online(feishu, make_ui)
        broad = Feed("all")
        hub = await add_feed(broad)
        router = FeishuRouterPlugin()
        await router.attach(hub)
        assert ui.ui_state()["warnings"] == []
        await router.on_agent_stop()
        await remove_feed(hub, broad)



class TestRouterShown:
    async def test_an_open_page_learns_of_a_router_and_of_ais(
        self, feishu, make_ui
    ):
        # neither a router nor a feed announces itself to the hub's listeners
        ui = await online(feishu, make_ui, poll_interval=0.05)
        hub = the_hub()
        assert conn(ui)["routers"] == 0

        def pushed(key: str) -> object:
            return ui.pushes and ui.pushes[-1][1]["connection"][key]

        router = FeishuRouterPlugin()
        ui.pushes.clear()
        await router.attach(hub)
        await _until(lambda: pushed("routers") == 1)
        assert conn(ui)["ai_count"] == 0  # the router is not one of the AIs
        feed = Feed("all")
        ui.pushes.clear()
        await add_feed(feed)
        await _until(lambda: pushed("ai_count") == 1)
        await remove_feed(hub, feed)
        ui.pushes.clear()
        await router.on_agent_stop()
        await _until(lambda: ui.pushes and pushed("routers") == 0)

    async def test_none_without_a_hub_or_with_a_broken_state(
        self, feishu, make_ui, monkeypatch
    ):
        assert conn(make_ui())["routers"] == 0
        CredentialStore().save(Credentials(APP, SECRET))
        ui = make_ui()

        def broken(_app_id):
            raise RuntimeError("boom")

        monkeypatch.setattr(ui._memory, "auto_connect", broken)
        assert conn(ui)["state"] == "error" and conn(ui)["routers"] == 0


class TestUnguardedShown:
    """An AI that is handed nothing from Feishu: the page names it, with why."""

    async def test_admins_see_who_gets_nothing_and_others_do_not(
        self, feishu, make_ui
    ):
        ui = await online(feishu, make_ui)
        assert ui.ui_state(context(admin=True))["unguarded"] == []
        feed = Feed("all", name="helper", blocked="no_guard")
        hub = await add_feed(feed)
        assert ui.ui_state(context(admin=True))["unguarded"] == [
            {"name": "helper", "reason": "no_guard"}
        ]
        limited = ui.ui_state(context(admin=False, user_id=3))
        assert set(limited) == {"admin", "connection", "about"}
        assert "helper" not in json.dumps(limited, ensure_ascii=False)
        await remove_feed(hub, feed)
        assert ui.ui_state(context(admin=True))["unguarded"] == []

    async def test_an_open_page_follows_the_guard(self, feishu, make_ui):
        ui = await online(feishu, make_ui, poll_interval=0.05)

        def pushed(key: str, value: object) -> bool:
            return bool(ui.pushes) and ui.pushes[-1][1][key] == value

        feed = Feed("all", name="helper")
        ui.pushes.clear()
        hub = await add_feed(feed)
        await _until(lambda: pushed("unguarded", []))
        await asyncio.sleep(0.3)
        ui.pushes.clear()
        feed.blocked = "wired"  # wired to another AI: nothing announces that
        await _until(
            lambda: pushed("unguarded", [{"name": "helper", "reason": "wired"}])
        )
        ui.pushes.clear()
        feed.blocked = ""
        await _until(lambda: pushed("unguarded", []))
        await remove_feed(hub, feed)

    async def test_an_ai_on_another_app_is_named_too(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        CredentialStore().save(Credentials(SECOND, SECRET), make_default=False)
        hub = await hub_mod.acquire(SECOND)  # an AI whose config names that app
        feed = Feed("all", name="elsewhere", blocked="format")
        hub.attach_feed(feed)
        assert ui.ui_state()["unguarded"] == [{"name": "elsewhere", "reason": "format"}]
        await remove_feed(hub, feed)


# ── broken files ────────────────────────────────────────────────────


class TestBrokenFiles:
    async def test_damaged_settings_file(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        path = settings_path(APP)
        path.write_text("{not json", encoding="utf-8")
        state = ui.ui_state()
        assert "设置文件读不了，机器人现在不会回复任何人" in state["settings_error"]
        assert str(path) in state["settings_error"]
        assert state["allowed"] == state["ignored"] == []
        for action, args in (
            ("restore", {"type": "p2p", "id": USER}),
            ("set_store_unmentioned", {"value": True}),
        ):
            result = await call(ui, action, args)
            assert result["ok"] is False and "设置文件读不了" in result["message"]
        assert path.read_text(encoding="utf-8") == "{not json"

    async def test_damaged_credentials_file(self, feishu, make_ui):
        credentials_path().parent.mkdir(parents=True, exist_ok=True)
        credentials_path().write_text("{not json", encoding="utf-8")
        ui = make_ui()
        state = ui.ui_state()
        assert state["connection"]["state"] == "error"
        assert str(credentials_path()) in state["connection"]["detail"]
        result = await save(ui)
        assert result["ok"] is False and "凭证文件读不了" in result["message"]
        assert credentials_path().read_text(encoding="utf-8") == "{not json"

    async def test_state_survives_an_internal_error(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)

        def boom(self):
            raise RuntimeError("private detail")

        monkeypatch.setattr(hub_mod.FeishuHub, "status", property(boom))
        state = ui.ui_state()
        assert state["connection"]["state"] == "error"
        assert "RuntimeError" in state["connection"]["detail"]
        assert "private" not in json.dumps(state)


# ── secrets, shutdown, concurrency ──────────────────────────────────


class _Everything(logging.Handler):
    """Every record with all its attributes (KT passes log fields as extras)."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.threadName == "fake-feishu-ws":
            return  # the fake server logs the address it is asked for
        self.lines.append(f"{record.getMessage()} {record.__dict__!r}")
        if record.exc_info:
            self.lines.append("".join(traceback.format_exception(*record.exc_info)))


class TestNoLeaksNoLeftovers:
    async def test_secrets_never_leave(self, feishu, make_ui, monkeypatch):
        capture = _Everything()
        root = logging.getLogger()
        level = root.level
        root.addHandler(capture)
        root.setLevel(logging.DEBUG)
        seen: list[str] = []
        try:
            ui = make_ui()

            async def act(action, args):
                try:
                    seen.append(repr(await call(ui, action, args)))
                except Exception as exc:
                    seen.append(f"{type(exc).__name__}: {exc}")
                seen.append(json.dumps(ui.ui_state(), ensure_ascii=False))

            pasted = "PastedSecretIntoTheWrongBox99"
            await act("save_connect", {"app_id": pasted, "app_secret": SECRET})
            await act("save_connect", {"app_id": APP, "app_secret": WRONG_SECRET})
            await act("save_connect", {"app_id": APP, "app_secret": "bad secret " + SECRET})
            await act("save_connect", {"app_id": APP, "app_secret": SECRET})
            await connected(ui)
            await deliver(feishu, "om_1")
            for action, args in ACTIONS:
                await act(action, args)
            await act("save_connect", {"app_id": APP, "app_secret": SECRET})
            await feishu.ws.drop_client()
            await asyncio.sleep(0.3)
            feishu.http.state.fail["token"] = {"code": 10015, "msg": f"echo {SECRET}"}
            await act("test", {})
            await act("save_connect", {"app_id": APP, "app_secret": SECRET})
            await act("delete_credentials", {"clear_history": True})
            await asyncio.sleep(0.2)
        finally:
            root.removeHandler(capture)
            root.setLevel(level)
        seen.extend(json.dumps(data, ensure_ascii=False) for _, data, _ in ui.pushes)
        assert ui.pushes and capture.lines
        blob = "\n".join(seen + capture.lines)
        for secret in (SECRET, WRONG_SECRET, pasted, TENANT_TOKEN, SECOND_TOKEN, TICKET, "ws://"):
            assert secret not in blob, secret[:6]

    async def test_aclose_leaves_nothing_behind(self, feishu, make_ui):
        before = asyncio.all_tasks()
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        await ui.aclose()
        assert hub_mod.running_hubs() == {}
        assert lock_is_free()
        await _until(lambda: not (asyncio.all_tasks() - before))
        result = await save(ui)
        assert result["ok"] is False
        assert hub_mod.running_hubs() == {}
        await ui.aclose()  # twice is fine

    async def test_aclose_stops_the_retry(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        other = hub_mod.HubLock(lock_path(APP))
        other.acquire()
        before = asyncio.all_tasks()
        try:
            ui = make_ui(retry_interval=0.05)
            await save(ui)
            await ui.aclose()
        finally:
            other.release()
        await asyncio.sleep(0.2)
        assert hub_mod.running_hubs() == {}
        assert not (asyncio.all_tasks() - before)

    async def test_simultaneous_actions_queue_up(self, feishu, make_ui):
        ui = make_ui()
        results = await asyncio.gather(save(ui), save(ui), call(ui, "disconnect"), save(ui))
        assert all(r["ok"] for r in results), results
        await connected(ui)
        assert the_hub()._refs == 1
        await asyncio.gather(call(ui, "disconnect"), call(ui, "disconnect"))
        assert hub_mod.running_hubs() == {}


# ── what this block added to other modules ──────────────────────────


class TestAdditions:
    def test_store_name_lookup_and_short_code(self, tmp_path):
        store = ChatStore(tmp_path / "s.kvault")
        try:
            assert store.sender_names() == {}
            store.set_name(f"group:{CHAT}", USER, "张三")
            keys = sorted(store._vault.keys())
            assert store.sender_names() == {USER: "张三"}
            assert sorted(store._vault.keys()) == keys  # reading writes nothing
        finally:
            store.close()
        assert ChatStore.short_code(USER) == "#a3f9"
        assert ChatStore.short_code(CHAT) == "#9c12"

    def test_credentials_format_check(self):
        credentials_mod.check_format(f" {APP} ", SECRET)
        with pytest.raises(credentials_mod.InvalidAppId):
            credentials_mod.check_format("nope", SECRET)
        with pytest.raises(credentials_mod.InvalidAppSecret):
            credentials_mod.check_format(APP, "a b")
        assert not credentials_path().exists()

    async def test_hub_feeds_and_listeners_are_copies(self, feishu):
        CredentialStore().save(Credentials(APP, SECRET))
        feed = Feed("all")
        hub = await add_feed(feed)

        def listener(kind, conv):
            return None

        hub.add_listener(listener)
        hub.feeds.clear()
        hub.listeners.clear()
        assert hub.feeds == [feed] and hub.listeners == [listener]
        await remove_feed(hub, feed)

    async def test_hub_restart_leaves_the_rejected_state(self, feishu, monkeypatch):
        CredentialStore().save(Credentials(APP, WRONG_SECRET))
        hub = await hub_mod.acquire(APP)
        await _until(lambda: hub.status["state"] == "fatal")
        monkeypatch.setattr(fake_feishu, "APP_SECRET", WRONG_SECRET)  # now accepted
        await hub.restart()
        assert hub.status["state"] != "fatal"
        await _until(lambda: hub.status["state"] == "ready")
        await hub_mod.release(hub)
        await hub.restart()  # a closed hub stays closed
        assert hub.conn is None and hub.status["state"] == "stopped"

    async def test_hub_held_elsewhere(self, feishu):
        CredentialStore().save(Credentials(APP, SECRET))
        assert hub_mod.held_elsewhere(APP) is False
        other = hub_mod.HubLock(lock_path(APP))
        other.acquire()
        try:
            assert hub_mod.held_elsewhere(APP) is True
        finally:
            other.release()
        hub = await hub_mod.acquire(APP)
        assert hub_mod.held_elsewhere(APP) is False  # ours
        await hub_mod.release(hub)

    async def test_hub_clear_app_history_without_a_connection(self, feishu):
        store = ChatStore(vault_path(APP))
        store.append(
            {
                "conv": f"p2p:{USER}",
                "kind": "p2p",
                "message_id": "om_1",
                "author": USER,
                "text": "hi",
                "ts": 1.0,
                "recv": 1.0,
                "images": [],
                "files": [],
                "self": False,
                "direct": True,
            }
        )
        store.close()
        picture = cache_dir(APP) / "pic.png"
        picture.write_bytes(b"x")
        await hub_mod.clear_app_history(APP)
        assert not stored("om_1") and not picture.exists()
        assert hub_mod.running_hubs() == {} and lock_is_free()


# ── wrong targets and wrong blame ───────────────────────────────────

OLDER = "cli_olderapp0002"


class _FailingApi:
    def __init__(self, error: ApiError) -> None:
        self.error = error

    async def bot_info(self) -> dict:
        raise self.error

    async def aclose(self) -> None:
        return None


class TestWrongTargets:
    async def test_delete_hands_nothing_over_to_an_older_app(self, feishu, make_ui):
        CredentialStore().save(Credentials(OLDER, SECRET))
        CredentialStore().save(Credentials(APP, SECRET))  # as the command line does
        UiMemory().set_auto_connect(OLDER, True)  # the page connected it once
        result = await call(make_ui(), "delete_credentials")
        assert result["ok"], result
        assert OLDER in result["message"]
        assert "点「清空聊天记录」" not in result["message"]
        assert UiMemory().auto_connect(OLDER) is False
        assert CredentialStore().list_app_ids() == [OLDER]

    @pytest.mark.parametrize("action", ["delete_credentials", "clear_history"])
    async def test_refused_when_the_app_changed_under_the_page(self, feishu, make_ui, action):
        ui = await online(feishu, make_ui)
        newer = "cli_newerapp0003"
        CredentialStore().save(Credentials(newer, SECRET))  # the page still shows APP
        result = await call(ui, action, {"app_id": APP})
        assert result["ok"] is False and "页面上的应用已经变了" in result["message"], result
        assert sorted(CredentialStore().list_app_ids()) == sorted([APP, newer])
        with pytest.raises(OwnerArgumentError):
            await ui.ui_call(action, {})

    def test_one_app_at_a_time_connects_by_itself(self):
        memory = UiMemory()
        memory.set_auto_connect(OLDER, True)
        memory.set_auto_connect(APP, True)
        assert memory.auto_connect(APP) and not memory.auto_connect(OLDER)

    async def test_environment_pins_the_app(self, feishu, make_ui, monkeypatch):
        monkeypatch.setenv("FEISHU_APP_ID", OLDER)
        monkeypatch.setenv("FEISHU_APP_SECRET", SECRET)
        result = await save(make_ui())
        assert result["ok"] is False and "环境变量" in result["message"], result
        assert CredentialStore().list_app_ids() == []
        assert hub_mod.running_hubs() == {}

    async def test_environment_secret_wins_and_the_reply_says_so(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.setenv("FEISHU_APP_ID", APP)
        monkeypatch.setenv("FEISHU_APP_SECRET", NEW_SECRET)
        result = await save(make_ui())
        assert result["ok"] and "环境变量" in result["message"], result

    async def test_cancelled_action_still_frees_the_bot(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)
        close = hub_mod.FeishuHub.close

        async def slow_close(self):
            await asyncio.sleep(0.3)
            await close(self)

        monkeypatch.setattr(hub_mod.FeishuHub, "close", slow_close)
        task = asyncio.create_task(call(ui, "disconnect"))
        await _until(lambda: APP not in hub_mod.running_hubs())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _until(lock_is_free, timeout=5.0)


class TestWrongBlame:
    @pytest.mark.parametrize(
        ("error", "field", "expected"),
        [
            (ApiError(99991400, "", "bot_info", "rate_limited"), "bot_error", "限流"),
            (ApiError(500, "", "bot_info", http_status=500), "bot_error", "暂时"),
            (ApiError(234019, "", "tenant_access_token", "temporary"), "token_error", "暂时"),
            (ApiError(502, "", "tenant_access_token", http_status=502), "token_error", "暂时"),
        ],
    )
    async def test_temporary_trouble_is_not_blamed_on_the_setup(self, error, field, expected):
        check = await check_credentials(
            Credentials(APP, SECRET), lambda creds: _FailingApi(error)
        )
        text = getattr(check, field)
        assert expected in text, text
        assert "「机器人」" not in text and "没有接受" not in text

    @pytest.mark.parametrize("category", ["temporary", "rate_limited", "other"])
    def test_a_failed_identity_question_is_not_a_connection_problem(self, category):
        status = {"state": "connecting", "last_error": category}
        hub = SimpleNamespace(status=status, conn=object(), bot_open_id="")
        assert ui_owner._describe(hub) == ("connecting", "")

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            ("飞书拒绝了连接(状态 514)", "飞书拒绝了连接"),
            ("unexpected error (KeyError)", "KeyError"),
            ("refusing non-loopback ws endpoint", "会自动重试"),
        ],
    )
    def test_a_dropped_connection_reads_as_reconnecting_in_chinese(self, error, expected):
        status = {"state": "reconnecting", "last_error": error}
        hub = SimpleNamespace(status=status, conn=object(), bot_open_id="ou_bot")
        state, detail = ui_owner._describe(hub)
        assert state == "reconnecting" and expected in detail, (state, detail)
        assert not detail.isascii()

    async def test_clearing_does_not_invent_a_last_seen(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        assert ui.ui_state()["allowed"][0]["last_seen"] > 0
        assert (await call(ui, "clear_history"))["ok"]
        assert ui.ui_state()["allowed"][0]["last_seen"] is None

    async def test_surprise_while_connecting_says_what_was_saved(
        self, feishu, make_ui, monkeypatch
    ):
        async def boom(app_id=None):
            raise OSError("private detail")

        monkeypatch.setattr(hub_mod, "acquire", boom)
        result = await save(make_ui())
        assert result["ok"] is False and "凭证已保存" in result["message"], result
        assert "OSError" in result["message"] and "private" not in result["message"]


# ── another app still connected (lead's probe S14) ──────────────────

SECOND = "cli_secondapp0004"


async def switch_to_second(ui: FeishuBotUI, monkeypatch) -> dict:
    monkeypatch.setattr(fake_feishu, "APP_ID", SECOND)  # the user's other app
    return await save(ui, SECOND)


class TestAnotherAppStillConnected:
    async def test_says_which_app_how_many_and_what_to_do(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui, poll_interval=0.05)
        feed = Feed("all")
        hub = await add_feed(feed)  # an AI on the first app
        result = await switch_to_second(ui, monkeypatch)
        assert result["ok"], result
        [warning] = ui.ui_state()["warnings"]
        for words in (APP, "1 个 AI", "停掉再启动", SECOND, "配置里写明了应用"):
            assert words in warning, warning
        assert warning in result["message"], result
        await asyncio.sleep(0.3)
        ui.pushes.clear()
        await remove_feed(hub, feed)  # that AI stops
        await _until(lambda: ui.pushes and ui.pushes[-1][1]["warnings"] == [], timeout=8.0)

    async def test_nothing_to_say_when_no_ai_was_on_the_old_app(
        self, feishu, make_ui, monkeypatch
    ):
        ui = await online(feishu, make_ui)
        result = await switch_to_second(ui, monkeypatch)
        assert result["ok"] and APP not in result["message"], result
        assert ui.ui_state()["warnings"] == []

    async def test_an_ai_on_another_app_that_starts_later_is_pushed(self, feishu, make_ui):
        ui = await online(feishu, make_ui, poll_interval=0.05)
        CredentialStore().save(Credentials(SECOND, SECRET), make_default=False)
        await asyncio.sleep(0.3)
        ui.pushes.clear()
        hub = await hub_mod.acquire(SECOND)  # an AI whose config names that app
        feed = Feed("all")
        hub.attach_feed(feed)
        await _until(
            lambda: ui.pushes and SECOND in "".join(ui.pushes[-1][1]["warnings"]),
            timeout=8.0,
        )
        await remove_feed(hub, feed)

    async def test_a_router_counts_as_an_ai_using_it(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)
        router = FeishuRouterPlugin()
        await router.attach(await hub_mod.acquire(APP), owned=True)
        await switch_to_second(ui, monkeypatch)
        [warning] = ui.ui_state()["warnings"]
        assert APP in warning and "1 个 AI" in warning, warning
        await router.on_agent_stop()
        assert ui.ui_state()["warnings"] == []

    async def test_a_deleted_app_still_held_by_an_ai(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        feed = Feed("all")
        hub = await add_feed(feed)
        assert (await call(ui, "delete_credentials"))["ok"]
        [warning] = ui.ui_state()["warnings"]
        for words in (APP, "1 个 AI", "收不到也发不出", "填好凭证"):
            assert words in warning, warning
        await remove_feed(hub, feed)
        assert ui.ui_state()["warnings"] == []

    async def test_the_page_alone_on_the_old_app(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        CredentialStore().save(Credentials(SECOND, SECRET))  # command line login
        [warning] = ui.ui_state()["warnings"]
        assert APP in warning and "保存并连接" in warning and "AI" not in warning, warning

    async def test_stop_and_start_really_moves_a_feed_without_a_fixed_app(
        self, feishu, make_ui, monkeypatch
    ):
        CredentialStore().save(Credentials(APP, SECRET))
        trigger = FeishuFeedTrigger(mid_turn=False)
        await trigger.start()
        assert trigger.hub.app_id == APP
        await switch_to_second(make_ui(), monkeypatch)
        assert trigger.hub.app_id == APP  # it does not move by itself
        await trigger.stop()
        await trigger.start()
        assert trigger.hub.app_id == SECOND
        await trigger.stop()


# ── the lists outlive the credentials (lead's probe S17) ────────────


class TestDeleteSaysWhatIsKept:
    @pytest.mark.parametrize("clear", [False, True])
    async def test_the_lists_stay_and_the_reply_says_so(self, feishu, make_ui, clear):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        labelled = await call(ui, "set_label", {"type": "p2p", "id": USER, "label": "张三"})
        assert labelled["ok"], labelled
        result = await call(ui, "delete_credentials", {"clear_history": clear})
        assert result["ok"], result
        for words in ("在用和不回复的名单", "继续生效"):
            assert words in result["message"], result
        assert (await save(ui))["ok"]  # the same app again: what the sentence promises
        assert [row["id"] for row in ui.ui_state()["allowed"]] == [USER]


# ── starting KohakuTerrarium alone connects nothing ─────────────────


class TestNoPromiseAboutStartup:
    AGAIN = "启动使用飞书的 AI 时仍然会连上"

    async def test_after_disconnect(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        message = (await call(ui, "disconnect"))["message"]
        for words in ("不在线", "打开设置页时不会自动连接", self.AGAIN):
            assert words in message, message
        assert "启动 KohakuTerrarium" not in message

    async def test_after_disconnect_with_an_ai(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        feed = Feed("all")
        hub = await add_feed(feed)
        message = (await call(ui, "disconnect"))["message"]
        assert "打开设置页时不会自动连接" in message and self.AGAIN in message, message
        assert "启动时" not in message
        await remove_feed(hub, feed)

    async def test_after_disconnect_while_another_process_has_the_bot(self, feishu, make_ui):
        CredentialStore().save(Credentials(APP, SECRET))
        other = hub_mod.HubLock(lock_path(APP))
        other.acquire()
        try:
            message = (await call(make_ui(), "disconnect"))["message"]
        finally:
            other.release()
        assert "另一个 KohakuTerrarium" in message and "不在线" not in message, message

    async def test_after_disconnect_without_credentials(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        CredentialStore().remove(APP)  # command line logout: nothing can connect again
        message = (await call(ui, "disconnect"))["message"]
        assert "不在线" in message and self.AGAIN not in message, message

    async def test_damaged_memory_file(self, feishu, make_ui):
        first = await online(feishu, make_ui)
        await first.aclose()
        (lock_path(APP).parent.parent / "ui.json").write_text("{broken", encoding="utf-8")
        [warning] = make_ui().ui_state()["warnings"]
        assert "打开设置页时不会自动连接" in warning and "启动后" not in warning, warning

    async def test_connect_error_after_saving(self, feishu, make_ui, monkeypatch):
        async def boom(app_id=None):
            raise OSError("private detail")

        monkeypatch.setattr(hub_mod, "acquire", boom)
        message = (await save(make_ui()))["message"]
        assert "打开这个页面" in message, message


# ── Feishu turns the long connection down although the credentials are fine ──

# both quoted as they are by the user documentation
TOO_MANY = (
    "这个应用的长连接数超过了飞书的上限，会自动重试。"
    "请停掉其他用同一个 App ID 连接飞书的程序。"
)
NOT_RETRIED = (
    "这种情况不会自动重试。如果应用还没发布，请先在飞书开放平台发布版本并审批通过，"
    "再回到这里点「保存并连接」（App Secret 框可以留空）。"
)


class TestLongConnectionRefused:
    @pytest.mark.parametrize(
        ("code", "handshake", "words"),
        [
            (1000040399, None, "飞书不接受这个应用的长连接(code 1000040399)"),
            (None, (403, {}), "飞书拒绝了连接(无权访问, 状态 403)"),
        ],
        ids=["endpoint code", "handshake 403"],
    )
    async def test_not_retried_says_what_to_do_and_saving_again_connects(
        self, feishu, make_ui, code, handshake, words
    ):
        feishu.endpoint_code = code
        feishu.ws.script.handshake_reject = handshake
        ui = make_ui()
        assert (await save(ui))["ok"]  # the credentials themselves are fine
        await _until(lambda: conn(ui)["state"] == "error")
        assert conn(ui)["text"] == "连接出错"
        assert conn(ui)["detail"] == f"{words}。{NOT_RETRIED}"
        # Feishu lets the app in now, and the user does what the page says
        feishu.endpoint_code = None
        feishu.ws.script.handshake_reject = None
        assert (await save(ui, secret=""))["ok"]
        await connected(ui)

    async def test_the_credentials_code_still_blames_the_credentials(self, feishu, make_ui):
        feishu.endpoint_code = 1000040345
        ui = make_ui()
        assert (await save(ui))["ok"]
        await _until(lambda: conn(ui)["state"] == "bad_credentials")
        assert conn(ui)["detail"] == (
            "请到飞书开放平台复制正确的 App ID 和 App Secret，重新点「保存并连接」。"
        )

    @pytest.mark.parametrize(
        ("code", "handshake"),
        [(1000040350, None), (None, (514, {"handshake-autherrcode": "1000040350"}))],
        ids=["endpoint code", "handshake 514"],
    )
    async def test_too_many_connections_is_said_on_the_page(
        self, feishu, make_ui, code, handshake
    ):
        feishu.endpoint_code = code
        feishu.ws.script.handshake_reject = handshake
        ui = make_ui()
        assert (await save(ui))["ok"]
        await _until(lambda: conn(ui)["state"] == "reconnecting")
        assert conn(ui)["detail"] == TOO_MANY
        # the other program is stopped: nothing to click
        feishu.endpoint_code = None
        feishu.ws.script.handshake_reject = None
        await connected(ui)


# ── the facts behind the setup steps ────────────────────────────────

ROUTER_REF = "@kohaku-feishu-bot/creatures/feishu-router"
APP_DISABLED = (
    "应用在飞书里还没有启用，现在收不到消息。请发布版本并等管理员审批；"
    "已经发布过的话，请公司的飞书管理员在管理后台启用它。启用后这里会自动更新。"
)


TEST_DISABLED = (
    "凭证没问题，但应用在飞书里还没有启用，现在收不到消息。请发布版本并等管理员审批；"
    "已经发布过的话，请公司的飞书管理员在管理后台启用它。"
)


def setup_facts(ui: FeishuBotUI) -> dict:
    return ui.ui_state()["setup"]


def listing(folder: Path) -> list[str] | None:
    """What is in the folder; None when there is no folder."""
    return [p.name for p in folder.iterdir()] if folder.is_dir() else None


def write_default_model(name: str) -> None:
    """What "设为默认" in KT's settings leaves in this test's config folder."""
    path = config_dir() / "llm_profiles.yaml"
    path.write_text(yaml.safe_dump({"default_model": name}), encoding="utf-8")


class TestSetup:
    async def test_an_admin_gets_the_facts(self, feishu, make_ui):
        ui = make_ui()
        assert setup_facts(ui) == {
            "app_status": "unknown",
            "message_seen": False,
            "default_model": False,
            "router_config": ROUTER_REF,
            "router_workdir": str(paths.root_dir() / "work" / "router"),
        }
        assert (await save(ui))["ok"]
        await connected(ui)
        await _until(lambda: setup_facts(ui)["app_status"] == "enabled")

    async def test_others_get_none_of_it(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        assert "setup" not in ui.ui_state(context(admin=False))
        assert "setup" in ui.ui_state(context(admin=True))

    async def test_a_message_is_remembered_after_disconnecting(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        assert setup_facts(ui)["message_seen"] is False
        await deliver(feishu, "om_1")  # not on the list yet
        assert setup_facts(ui)["message_seen"] is True
        assert (await call(ui, "disconnect"))["ok"]
        assert APP not in hub_mod.running_hubs()
        assert setup_facts(ui)["message_seen"] is True

    async def test_a_disabled_app_is_not_shown_as_all_fine(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.setattr(hub_mod, "APP_STATUS_REFRESH_S", 0.05, raising=False)
        feishu.http.state.activate_status = 1
        ui = make_ui()
        assert (await save(ui))["ok"]
        await _until(
            lambda: conn(ui)["state"] == "connected"
            and setup_facts(ui)["app_status"] == "disabled"
        )
        assert conn(ui)["text"] == "已连接"
        assert conn(ui)["detail"] == APP_DISABLED
        ui.pushes.clear()
        feishu.http.state.activate_status = 2  # the Feishu admin turned it on
        await _until(
            lambda: any(d["setup"]["app_status"] == "enabled" for _, d, _ in ui.pushes)
        )
        assert conn(ui)["detail"] == ""

    @pytest.mark.parametrize("action", ["test", "save_connect"])
    async def test_testing_and_saving_read_the_app_state_again(
        self, feishu, make_ui, action
    ):
        ui = await online(feishu, make_ui)
        await _until(lambda: setup_facts(ui)["app_status"] == "enabled")
        feishu.http.state.activate_status = 1  # enabled apps are not polled
        result = await (call(ui, "test") if action == "test" else save(ui))
        assert result["ok"] is (action == "save_connect"), result  # saved anyway
        assert setup_facts(ui)["app_status"] == "disabled"

    async def test_opening_the_page_asks_about_the_app_and_reading_it_does_not(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.setattr(hub_mod, "APP_STATUS_REFRESH_S", 0.02)
        monkeypatch.setattr(hub_mod, "APP_STATUS_FAST_S", 0.0, raising=False)
        monkeypatch.setattr(hub_mod, "APP_STATUS_SLOWEST_S", 100.0, raising=False)
        feishu.http.state.activate_status = 1
        ui = make_ui()
        assert (await save(ui))["ok"]
        # waits have doubled to seconds: nothing is due for a while
        await _until(lambda: feishu.http.state.bot_info_calls >= 8)
        asked = feishu.http.state.bot_info_calls
        for _ in range(20):
            ui.ui_state()
            await asyncio.sleep(0.01)
        assert feishu.http.state.bot_info_calls == asked
        await call(ui, "list_models")  # what the page does as it opens
        await _until(lambda: feishu.http.state.bot_info_calls > asked, timeout=1.0)

    async def test_testing_says_the_quota_is_used_up(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        feishu.http.state.bot_info_code = 99991403
        result = await call(ui, "test")
        assert not result["ok"] and "额度用完了" in result["message"]
        assert "。。" not in result["message"]
        assert conn(ui)["detail"].startswith("飞书这个月的调用额度用完了")

    async def test_a_used_up_quota_does_not_stop_saving(self, feishu, make_ui):
        feishu.http.state.bot_info_code = 99991403
        result = await save(make_ui())
        assert result["ok"] and "已保存" in result["message"]
        assert "额度用完了" in result["message"] and "。。" not in result["message"]
        assert CredentialStore().saved(APP).app_secret == SECRET

    async def test_a_token_refused_for_quota_is_not_a_wrong_secret(self, feishu, make_ui):
        feishu.http.state.fail["token"] = {"code": 99991403, "status": 429}
        result = await save(make_ui())
        assert not result["ok"] and "额度用完了" in result["message"]
        assert "没有保存" in result["message"] and "Secret" not in result["message"]

    async def test_a_used_up_quota_is_said_until_a_send_gets_through(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        hub = the_hub()
        hub.settings.allow_user(USER)
        await deliver(feishu, "om_1")  # nothing is sent to a chat never heard from
        feishu.http.state.fail["send"] = {"code": 99991403, "status": 429}
        content = '{"text":"x"}'
        refused = await hub.send(f"p2p:{USER}", "text", content)
        assert not refused.sent and refused.category == "quota"
        assert conn(ui)["state"] == "connected"
        assert conn(ui)["detail"].startswith("飞书这个月的调用额度用完了")
        del feishu.http.state.fail["send"]
        assert (await hub.send(f"p2p:{USER}", "text", content)).sent
        assert conn(ui)["detail"] == ""

    @pytest.mark.parametrize("running", [True, False])
    async def test_a_disabled_app_does_not_test_as_fine(self, feishu, make_ui, running):
        ui = await online(feishu, make_ui)
        if not running:  # the answer itself says it, with no hub to ask
            assert (await call(ui, "disconnect"))["ok"]
            assert APP not in hub_mod.running_hubs()
        feishu.http.state.activate_status = 1
        result = await call(ui, "test")
        assert result["ok"] is False and result["message"] == TEST_DISABLED, result

    @pytest.mark.parametrize("value", [2, None, 7])
    async def test_only_a_disabled_answer_fails_the_test(self, feishu, make_ui, value):
        ui = await online(feishu, make_ui)
        feishu.http.state.activate_status = value
        result = await call(ui, "test")
        assert result["ok"] and result["message"] == "连接正常，机器人名字：TestBot。"

    async def test_default_model_means_the_user_chose_one(
        self, feishu, make_ui, monkeypatch
    ):
        ui = make_ui()
        assert setup_facts(ui)["default_model"] is False
        # KT falls back to any provider it has a key for; nobody chose that one
        monkeypatch.setattr(resolve, "_is_available", lambda *a, **k: True)
        assert resolve.get_default_model()
        assert setup_facts(ui)["default_model"] is False
        write_default_model("openrouter/some-model")
        assert setup_facts(ui)["default_model"] is True

        def broken() -> dict:
            raise OSError("unreadable")

        monkeypatch.setattr(backends, "load_yaml_store", broken)
        assert setup_facts(ui)["default_model"] is None
        assert conn(ui)["state"] == "no_credentials"  # the rest of the page is fine

    async def test_a_default_model_chosen_elsewhere_reaches_the_page(
        self, feishu, make_ui
    ):
        ui = make_ui(poll_interval=0.05)
        assert setup_facts(ui)["default_model"] is False
        ui.pushes.clear()
        write_default_model("openrouter/some-model")
        await _until(
            lambda: any(d["setup"]["default_model"] for _, d, _ in ui.pushes)
        )

    def test_asking_where_the_new_files_go_creates_nothing(self):
        # reading the state asks, and reading the state writes nothing
        paths.message_seen_path(APP)
        paths.router_work_dir()
        assert listing(config_dir() / paths.ROOT_NAME) is None

    async def test_prepare_router_makes_the_folder_reading_state_does_not(
        self, feishu, make_ui
    ):
        ui = await online(feishu, make_ui)
        folder = Path(setup_facts(ui)["router_workdir"])
        ui.ui_state()
        assert listing(folder) is None
        for _ in range(2):  # pressing the button again is fine
            result = await call(ui, "prepare_router")
            assert result["ok"] and result["path"] == str(folder), result
        assert listing(folder) == []
        # never a conversation's folder: those are work/<App ID>/<handle>
        assert folder.parent == paths.root_dir() / "work"
        assert not credentials_mod.valid_app_id(folder.name)


# ── choosing the model on the page ───────────────────────────

MODEL_KEY = "sk-model-key-do-not-log"
MODEL_URL = "http://127.0.0.1:9/v1"  # nothing listens: listing calls nobody
FAR_URL = "https://models.invalid/v1"  # not on this computer: needs a key
NOT_USABLE = "这个模型现在不能用，请重新选一个。"
NOT_SAVED = "没有保存成功，请再试一次。"
UNSETTABLE_NAME = (
    "没有保存成功：KohakuTerrarium 设不了名字里带 @ 的模型。"
    "到「设置 → 模型」里给它换个不带 @ 的名字再选。"
)


def add_models(
    *names: str, provider: str = "fake", key: str = MODEL_KEY, url: str = ""
) -> None:
    """Add a provider and its models, as KT's settings pages would."""
    url = url or (MODEL_URL if key else FAR_URL)
    resolve.save_backend(
        resolve.LLMBackend(name=provider, backend_type="openai", base_url=url)
    )
    if key:
        resolve.save_api_key(provider, key)
    for name in names:
        preset = resolve.LLMPreset(name=name, model=name, provider=provider)
        resolve.save_profile(preset)


def stored_default() -> str:
    return str(backends.load_yaml_store().get("default_model") or "")


def listed(name: str, provider: str = "fake", **over) -> dict:
    """One entry of KT's ``list_all()``, as far as the page's list reads it."""
    entry = {"name": name, "provider": provider, "backend_type": "openai"}
    entry |= {"available": True, "exclusive_to": None, "is_default": False}
    return {**entry, **over}


def model(name: str, provider: str = "fake") -> dict:
    return {"id": f"{provider}/{name}", "name": name, "provider": provider}


def config_files() -> dict[str, bytes]:
    root = config_dir()
    files = (p for p in root.rglob("*") if p.is_file())
    return {str(p.relative_to(root)): p.read_bytes() for p in files}


class TestModels:
    async def test_the_list_is_what_can_be_used_and_nothing_more(
        self, feishu, make_ui
    ):
        add_models("m-a", "m-b")
        add_models("m-z", provider="nokey", key="")
        result = await call(make_ui(), "list_models")
        assert result == {
            "ok": True,
            "message": "",
            "models": [model("m-a"), model("m-b")],
            "current": "",
        }
        text = json.dumps(result)
        assert MODEL_KEY not in text and "127.0.0.1" not in text

    async def test_a_service_on_this_computer_needs_no_key(self, feishu, make_ui):
        add_models("m-a", provider="mine", key="", url=MODEL_URL)
        ui = make_ui()
        assert (await call(ui, "list_models"))["models"] == [model("m-a", "mine")]
        assert (await call(ui, "set_model", {"id": "mine/m-a"}))["ok"]
        assert stored_default() == "mine/m-a"

    @pytest.mark.parametrize("exclusive_to", ["pkg.Creature", None])
    async def test_a_backend_with_its_own_kind_of_ai_is_left_out(
        self, feishu, make_ui, monkeypatch, exclusive_to
    ):
        # such a model makes KT build that AI instead of feishu-chat, so it is
        # left out whether or not other AIs may use it too
        bound = listed(
            "m", provider="bound", backend_type="own", exclusive_to=exclusive_to
        )
        monkeypatch.setattr(resolve, "list_all", lambda: [listed("m-a"), bound])
        monkeypatch.setattr(
            backend_registry,
            "bound_backend",
            lambda kind: object() if kind == "own" else None,
        )
        ui = make_ui()
        assert (await call(ui, "list_models"))["models"] == [model("m-a")]
        result = await call(ui, "set_model", {"id": "bound/m"})
        assert result == {"ok": False, "message": NOT_USABLE}
        assert stored_default() == ""

    async def test_no_current_model_until_the_user_chose_one(self, feishu, make_ui):
        add_models("m-a")
        resolve.save_api_key("openrouter", MODEL_KEY)  # KT would fall back to it
        assert resolve.get_default_model()
        assert (await call(make_ui(), "list_models"))["current"] == ""

    @pytest.mark.parametrize(
        ("stored", "current"),
        [
            ("fake/m-b", "fake/m-b"),
            ("fake/m-b@reasoning=high", "fake/m-b"),
            ("m-b", "fake/m-b"),  # how older versions of KT saved it
            ("nokey/m-z", "nokey/m-z"),  # cannot be used now: still said
            ("gone/removed", "gone/removed"),
        ],
    )
    async def test_the_current_model_is_the_one_kt_has(
        self, feishu, make_ui, stored, current
    ):
        add_models("m-a", "m-b")
        add_models("m-z", provider="nokey", key="")
        resolve.set_default_model(stored)
        assert (await call(make_ui(), "list_models"))["current"] == current

    async def test_listing_writes_nothing(self, feishu, make_ui):
        add_models("m-a")
        resolve.set_default_model("m-a")  # a spelling KT upgrades as it reads
        ui = make_ui()
        ui.ui_state()
        await asyncio.sleep(0.2)
        before = config_files()
        assert (await call(ui, "list_models"))["current"] == "fake/m-a"
        assert config_files() == before

    @pytest.mark.parametrize(
        ("action", "args"),
        [("list_models", {}), ("set_model", {"id": "fake/m-a"})],
    )
    async def test_the_list_is_read_off_the_event_loop(
        self, feishu, make_ui, monkeypatch, action, args
    ):
        def slow() -> list:
            time.sleep(0.4)
            return []

        monkeypatch.setattr(resolve, "list_all", slow)
        ui, ticks = make_ui(), []

        async def tick() -> None:
            while True:
                await asyncio.sleep(0.02)
                ticks.append(1)

        beat = asyncio.create_task(tick())
        try:
            await call(ui, action, args)
        finally:
            beat.cancel()
        assert len(ticks) >= 5

    async def test_an_unreadable_list_names_nothing(
        self, feishu, make_ui, monkeypatch
    ):
        def broken() -> list:
            raise OSError(f"cannot read {config_dir()} {MODEL_KEY}")

        monkeypatch.setattr(resolve, "list_all", broken)
        ui = make_ui()
        assert await call(ui, "list_models") == {
            "ok": False,
            "message": "读不出模型列表。",
            "models": [],
            "current": "",
        }
        result = await call(ui, "set_model", {"id": "fake/m-a"})
        assert result == {"ok": False, "message": NOT_SAVED}

    async def test_the_state_never_reads_the_list(self, feishu, make_ui, monkeypatch):
        reads = []
        monkeypatch.setattr(resolve, "list_all", lambda: reads.append(1) or [])
        ui = make_ui(poll_interval=0.02)
        ui.ui_state()
        await asyncio.sleep(0.2)
        assert reads == []

    async def test_the_chosen_model_becomes_kts_default(self, feishu, make_ui):
        add_models("m-a", "m-b")
        ui = make_ui()
        assert setup_facts(ui)["default_model"] is False
        ui.pushes.clear()
        result = await call(ui, "set_model", {"id": "fake/m-b"})
        assert result == {"ok": True, "message": "已设为默认模型：m-b（fake）。"}
        assert stored_default() == "fake/m-b" == resolve.get_default_model()
        assert setup_facts(ui)["default_model"] is True
        await _until(lambda: any(d["setup"]["default_model"] for _, d, _ in ui.pushes))
        assert (await call(ui, "list_models"))["current"] == "fake/m-b"

    async def test_choosing_the_one_in_use_keeps_how_it_is_set_up(
        self, feishu, make_ui
    ):
        add_models("m-a", "m-b")
        resolve.set_default_model("fake/m-b@reasoning=high")
        result = await call(make_ui(), "set_model", {"id": "fake/m-b"})
        assert result == {"ok": True, "message": "已设为默认模型：m-b（fake）。"}
        assert stored_default() == "fake/m-b@reasoning=high"

    async def test_a_default_stored_by_name_alone_is_written_in_full(
        self, feishu, make_ui
    ):
        add_models("m-b")
        resolve.set_default_model("m-b")
        assert (await call(make_ui(), "set_model", {"id": "fake/m-b"}))["ok"]
        assert stored_default() == "fake/m-b"

    async def test_a_name_kt_cannot_set_is_told_apart(self, feishu, make_ui):
        add_models("m-a", "m@c")  # KT lists such a name and cannot look it up
        resolve.set_default_model("fake/m-a")
        ui = make_ui()
        assert model("m@c") in (await call(ui, "list_models"))["models"]
        result = await call(ui, "set_model", {"id": "fake/m@c"})
        assert result == {"ok": False, "message": UNSETTABLE_NAME}
        assert stored_default() == "fake/m-a"

    async def test_a_name_with_a_slash_can_be_chosen(self, feishu, make_ui):
        add_models("m-a", "org/m-c")
        ui = make_ui()
        result = await call(ui, "set_model", {"id": "fake/org/m-c"})
        assert result == {"ok": True, "message": "已设为默认模型：org/m-c（fake）。"}
        assert (await call(ui, "list_models"))["current"] == "fake/org/m-c"
        chosen = resolve.resolve_controller_llm({})
        assert (chosen.provider, chosen.model) == ("fake", "org/m-c")

    @pytest.mark.parametrize(
        "chosen",
        ["", "m-b", "fake/nope", "nokey/m-z", "fake/m-b@reasoning=high"],
    )
    async def test_only_a_listed_model_can_be_chosen(self, feishu, make_ui, chosen):
        add_models("m-a", "m-b")
        add_models("m-z", provider="nokey", key="")
        resolve.set_default_model("fake/m-a")
        result = await call(make_ui(), "set_model", {"id": chosen})
        assert result == {"ok": False, "message": NOT_USABLE}
        assert stored_default() == "fake/m-a"

    @pytest.mark.parametrize("args", [{}, {"id": 5}])
    async def test_set_model_needs_an_id(self, feishu, make_ui, args):
        with pytest.raises(OwnerArgumentError, match="id"):
            await call(make_ui(), "set_model", args)

    @pytest.mark.parametrize("failure", ["raises", "refuses"])
    async def test_a_failed_save_says_only_that(
        self, feishu, make_ui, monkeypatch, failure
    ):
        add_models("m-a", "m-b")
        resolve.set_default_model("fake/m-a")
        detail = f"{config_dir() / 'llm_profiles.yaml'} {MODEL_KEY}"

        def fail(name: str) -> tuple[str, str]:
            if failure == "raises":
                raise OSError(detail)
            return "", detail

        monkeypatch.setattr(llm_default, "resolve_and_set_default", fail)
        result = await call(make_ui(), "set_model", {"id": "fake/m-b"})
        assert result == {"ok": False, "message": NOT_SAVED}
        assert stored_default() == "fake/m-a"


@pytest.fixture(autouse=True)
def catalogs(monkeypatch) -> dict:
    """What each provider answers when KT asks it for its models; nobody is asked.

    A list of models, or the exception KT raises. ``asked`` collects the names.
    """
    answers: dict = {"asked": []}

    async def answer(name: str, **kwargs) -> catalog_cache.CatalogSnapshot:
        answers["asked"].append(name)
        reply = answers.get(name, [])
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = await reply()
        return catalog_cache.CatalogSnapshot(tuple(reply), time.time())

    monkeypatch.setattr(catalog_cache, "cached_discover_models", answer)
    return answers


def saved_presets() -> dict:
    return backends.load_yaml_store().get("presets") or {}


class TestProviderModels:
    """What the providers have and KT does not know yet: listed, added when chosen."""

    async def test_lists_what_is_not_added_yet(self, feishu, make_ui, catalogs):
        add_models("m-a")
        catalogs["fake"] = [DiscoveredModel(id=i) for i in ("m-a", "m-b", "org/m-c")]
        ui = make_ui()
        result = await call(ui, "list_provider_models")
        assert result == {
            "ok": True,
            "message": "",
            "models": [model("m-b"), model("org-m-c")],
            "failed": [],
        }
        assert (await call(ui, "list_models"))["models"] == [model("m-a")]

    async def test_models_that_make_pictures_are_left_out(self, feishu, make_ui, catalogs):
        add_models()
        names = ("gemini-nano-banana-3", "gemini-3-pro-image-preview", "gemini-3.8-flash")
        catalogs["fake"] = [DiscoveredModel(id=i) for i in names]
        result = await call(make_ui(), "list_provider_models")
        assert result["models"] == [model("gemini-3.8-flash")]

    async def test_only_providers_that_can_be_used_are_asked(
        self, feishu, make_ui, catalogs, monkeypatch
    ):
        add_models()
        add_models(provider="nokey", key="")
        add_models(provider="bound")
        resolve.save_backend(
            resolve.LLMBackend(name="bound", backend_type="anthropic", base_url=MODEL_URL)
        )
        monkeypatch.setattr(
            ui_owner, "_builds_another_ai", lambda kind: kind == "anthropic"
        )
        assert (await call(make_ui(), "list_provider_models"))["ok"]
        assert catalogs["asked"] == ["fake"]

    async def test_one_that_does_not_answer_is_named_and_hides_no_other(
        self, feishu, make_ui, catalogs, caplog
    ):
        add_models()
        add_models(provider="other")
        catalogs["fake"] = ModelDiscoveryError(f"{MODEL_URL} {MODEL_KEY}", 502)
        catalogs["other"] = [DiscoveredModel(id="m-b")]
        result = await call(make_ui(), "list_provider_models")
        assert result == {
            "ok": True,
            "message": "",
            "models": [model("m-b", "other")],
            "failed": ["fake"],
        }
        assert MODEL_KEY not in caplog.text

    async def test_one_that_never_answers_is_given_up(
        self, feishu, make_ui, catalogs, monkeypatch
    ):
        monkeypatch.setattr(ui_owner, "PROVIDER_TIMEOUT_S", 0.05)
        add_models()

        async def never() -> list:
            await asyncio.sleep(60)
            return []

        catalogs["fake"] = never
        result = await call(make_ui(), "list_provider_models")
        assert (result["models"], result["failed"]) == ([], ["fake"])

    def test_python_3_10_can_ask_too(self):
        """pyproject.toml allows it; these two came with 3.11, and a provider that
        could not be asked for lack of them would only look silent."""
        for source in Path(ui_owner.__file__).parent.rglob("*.py"):
            text = source.read_text(encoding="utf-8")
            assert "asyncio.timeout" not in text, source.name
            assert "TaskGroup" not in text, source.name

    async def test_a_slow_provider_holds_up_no_other_action(
        self, feishu, make_ui, catalogs
    ):
        add_models("m-a")
        let_go = asyncio.Event()

        async def slow() -> list:
            await let_go.wait()
            return [DiscoveredModel(id="m-b")]

        catalogs["fake"] = slow
        ui = make_ui()
        asking = asyncio.create_task(call(ui, "list_provider_models"))
        await _until(lambda: catalogs["asked"])
        choice = call(ui, "set_model", {"id": "fake/m-a"})
        assert (await asyncio.wait_for(choice, 5))["ok"]
        assert not asking.done()
        let_go.set()
        assert (await asking)["models"] == [model("m-b")]

    async def test_unreadable_providers_name_nothing(self, feishu, make_ui, monkeypatch):
        def broken() -> list:
            raise OSError(f"cannot read {config_dir()} {MODEL_KEY}")

        monkeypatch.setattr(ui_owner, "_providers_to_ask", broken)
        assert await call(make_ui(), "list_provider_models") == {
            "ok": False,
            "message": "读不出供应商的模型列表。",
            "models": [],
            "failed": [],
        }

    async def test_the_state_and_the_short_list_ask_nobody(self, feishu, make_ui, catalogs):
        add_models("m-a")
        ui = make_ui(poll_interval=0.02)
        ui.ui_state()
        await call(ui, "list_models")
        await asyncio.sleep(0.2)
        assert catalogs["asked"] == []

    async def test_choosing_one_adds_it_and_makes_it_the_default(
        self, feishu, make_ui, catalogs
    ):
        add_models("m-a")
        resolve.set_default_model("fake/m-a")
        big = DiscoveredModel(id="org/m-big", max_context=1_050_000, max_output=128_000)
        catalogs["fake"] = [DiscoveredModel(id="m-a"), big]
        ui = make_ui()
        (offer,) = (await call(ui, "list_provider_models"))["models"]
        before = saved_presets()
        result = await call(ui, "set_model", {"id": offer["id"]})
        assert result == {"ok": True, "message": "已设为默认模型：org-m-big（fake）。"}
        assert stored_default() == "fake/org-m-big"
        assert before != saved_presets()
        listing = await call(ui, "list_models")
        assert listing["current"] == "fake/org-m-big"
        assert listing["models"] == [model("m-a"), model("org-m-big")]
        assert (await call(ui, "list_provider_models"))["models"] == []
        added = resolve.load_presets()[("fake", "org-m-big")]
        assert added.model == "org/m-big"  # what the provider calls it
        # a long chat is not carried along up to the last token the model can take
        assert (added.max_context, added.max_output) == (272_000, 128_000)

    async def test_a_smaller_model_keeps_its_own_size(self, feishu, make_ui, catalogs):
        add_models()
        catalogs["fake"] = [DiscoveredModel(id="m-s", max_context=64_000)]
        ui = make_ui()
        await call(ui, "list_provider_models")
        assert (await call(ui, "set_model", {"id": "fake/m-s"}))["ok"]
        assert resolve.load_presets()[("fake", "m-s")].max_context == 64_000

    async def test_choosing_twice_adds_it_once(self, feishu, make_ui, catalogs):
        add_models()
        catalogs["fake"] = [DiscoveredModel(id="m-b")]
        ui = make_ui()
        await call(ui, "list_provider_models")
        for _ in range(2):
            assert (await call(ui, "set_model", {"id": "fake/m-b"}))["ok"]
        assert (await call(ui, "list_models"))["models"] == [model("m-b")]

    async def test_what_was_never_listed_is_not_added(self, feishu, make_ui, catalogs):
        add_models()
        catalogs["fake"] = [DiscoveredModel(id="m-b")]
        ui = make_ui()
        result = await call(ui, "set_model", {"id": "fake/m-b"})  # nobody asked yet
        assert result == {"ok": False, "message": NOT_USABLE}
        await call(ui, "list_provider_models")
        result = await call(ui, "set_model", {"id": "fake/m-c"})
        assert result == {"ok": False, "message": NOT_USABLE}
        assert stored_default() == "" and not resolve.load_presets()

    async def test_one_whose_key_is_gone_is_not_added(self, feishu, make_ui, catalogs):
        add_models(url=FAR_URL)
        catalogs["fake"] = [DiscoveredModel(id="m-b")]
        ui = make_ui()
        await call(ui, "list_provider_models")
        resolve.save_api_key("fake", "")
        result = await call(ui, "set_model", {"id": "fake/m-b"})
        assert result == {"ok": False, "message": NOT_USABLE}
        assert not resolve.load_presets()


class TestNoComputerControl:
    @pytest.mark.parametrize("action", ["bind_computer", "test_computer", "unbind_computer"])
    async def test_the_page_knows_no_computer_action(self, make_ui, action):
        ui = make_ui()
        with pytest.raises(OwnerArgumentError):
            await call(ui, action, {"id": USER, "address": "https://pc.example.com/mcp/x"})
        assert "computer" not in json.dumps(ui.ui_state(), ensure_ascii=False)


class TestDrawing:
    """The switch of feishu_draw, and why the last picture was not made."""

    @pytest.fixture(autouse=True)
    def own_drawing_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(drawing, "settings_path", lambda: tmp_path / "drawing.json")
        monkeypatch.setattr(drawing, "state_path", lambda: tmp_path / "drawing-state.json")

    async def test_on_until_switched_off_here(self, make_ui):
        ui = make_ui()
        assert ui.ui_state()["drawing"] == {"enabled": True, "last_failure": None}
        assert (await call(ui, "set_drawing", {"value": False}))["ok"]
        assert not drawing.load_settings().enabled
        assert ui.ui_state()["drawing"]["enabled"] is False
        reply = await call(ui, "set_drawing", {"value": True})
        assert reply["ok"] and "额度" in reply["message"]
        assert drawing.load_settings().enabled

    def test_the_box_is_right_even_when_the_rest_cannot_be_read(self, make_ui, monkeypatch):
        ui = make_ui()

        def broken():
            raise RuntimeError("synthetic")

        monkeypatch.setattr(ui, "_current", broken)
        assert ui.ui_state()["drawing"]["enabled"] is True

    async def test_the_last_failure_in_our_own_words(self, make_ui):
        drawing._note_failure("画图还没开通（403）")
        failure = make_ui().ui_state()["drawing"]["last_failure"]
        assert failure["reason"] == "画图还没开通（403）" and failure["at"] > 0

    async def test_a_setting_that_cannot_be_saved(self, make_ui, monkeypatch):
        def refuse(settings):
            raise PermissionError("synthetic")

        monkeypatch.setattr(drawing, "save_settings", refuse)
        ui = make_ui()
        reply = await call(ui, "set_drawing", {"value": False})
        assert not reply["ok"] and "没有保存" in reply["message"]
        assert ui.ui_state()["drawing"]["enabled"] is True


# ── a person's own documents ────────────────────────────────────────


def allows(
    who: str = USER, scopes=clouddocs.READ_SCOPES, *, since: float = 1000.0, unused: float = 0.0
) -> Grant:
    """This person let the AI into their documents: kept as the program keeps it.
    ``unused`` is for how many seconds nothing was done with it."""
    grant = Grant(
        access_token=f"u-ACCESS-secret-of-{who}",
        refresh_token=f"ur-REFRESH-secret-of-{who}",
        access_until=time.time() - unused + 7200.0,
        refresh_until=time.time() - unused + 604800.0,
        scopes=tuple(scopes),
        since=since,
    )
    UserTokens(APP).put(who, grant)
    return grant


def accounts(hub: hub_mod.FeishuHub, *, reached: bool = True) -> list[tuple[str, str]]:
    """Feishu's side of taking a grant back, for this hub: what was taken back
    there, or with ``reached`` false what Feishu was asked for in vain."""
    revoked: list[tuple[str, str]] = []

    async def revoke(token: str, hint: str = "refresh_token") -> bool:
        revoked.append((token, hint))
        return reached

    auth = SimpleNamespace(revoke=revoke)
    hub.docs = clouddocs.Desk(hub, auth_factory=lambda creds: auth)
    return revoked


def granted(ui: FeishuBotUI) -> list[str]:
    return [person["id"] for person in ui.ui_state()["docs"]["people"]]


class TestDocs:
    """A person's own documents: the switch, who allowed it, and taking that back."""

    async def test_on_until_switched_off_here(self, make_ui):
        ui = make_ui()
        docs = ui.ui_state()["docs"]
        assert docs == {"enabled": True, "people": [], "error": ""}
        reply = await call(ui, "set_docs", {"value": False})
        assert reply["ok"] and "不用重新授权" in reply["message"]
        assert not clouddocs.load_settings().enabled
        assert ui.ui_state()["docs"]["enabled"] is False
        reply = await call(ui, "set_docs", {"value": True})
        assert reply["ok"] and "私聊" in reply["message"] and "确认修改" in reply["message"]
        assert clouddocs.load_settings().enabled
        assert ui.ui_state()["docs"]["enabled"] is True

    @pytest.mark.parametrize("enabled", [True, False])
    def test_the_box_is_right_even_when_the_rest_cannot_be_read(
        self, make_ui, monkeypatch, enabled
    ):
        clouddocs.save_settings(clouddocs.DocsSettings(enabled=enabled))
        ui = make_ui()

        def broken():
            raise RuntimeError("synthetic")

        monkeypatch.setattr(ui, "_current", broken)
        docs = ui.ui_state()["docs"]
        assert docs == {"enabled": enabled, "people": [], "error": ""}

    async def test_a_setting_that_cannot_be_saved(self, make_ui, monkeypatch):
        def refuse(settings):
            raise PermissionError("synthetic")

        monkeypatch.setattr(clouddocs, "save_settings", refuse)
        ui = make_ui()
        reply = await call(ui, "set_docs", {"value": False})
        assert not reply["ok"] and "没有保存" in reply["message"]
        assert ui.ui_state()["docs"]["enabled"] is True  # as it was: the page shows what holds

    async def test_who_allowed_it_and_how_far(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        assert (await call(ui, "set_label", {"type": "p2p", "id": USER, "label": "张三"}))["ok"]
        later = allows(OTHER_USER, clouddocs.WRITE_SCOPES, since=2000.0)
        first = allows(USER, since=1000.0)
        state = ui.ui_state()
        assert state["docs"]["error"] == ""
        one, other = state["docs"]["people"]  # in the order in which they agreed
        assert one | {"name": ""} == {
            "id": USER,
            "label": "张三",
            "name": "",
            "code": "#a3f9",
            "can_change": False,
            "since": 1000.0,
            "lapsed": False,
        }
        assert one["name"] == state["allowed"][0]["name"]
        assert (other["id"], other["label"], other["code"]) == (OTHER_USER, "", "#77aa")
        assert (other["can_change"], other["since"], other["lapsed"]) == (True, 2000.0, False)
        text = json.dumps(state, ensure_ascii=False)
        for grant in (first, later):
            assert grant.access_token not in text and grant.refresh_token not in text
        assert "secret-of" not in text
        # and nobody but an administrator is told who
        assert "docs" not in ui.ui_state(context(admin=False))

    @pytest.mark.parametrize(
        ("unused", "lapsed"),
        [
            (3 * 86400.0, False),  # its token is past its time, a renewal is to be had
            (604800.0 - 120.0, False),
            (604800.0 - 30.0, True),  # so close to the end no renewal is tried any more
            (8 * 86400.0, True),
        ],
    )
    async def test_one_that_ran_out_is_marked(self, feishu, make_ui, unused, lapsed):
        """By the rule by which the program asks them to agree anew."""
        ui = await online(feishu, make_ui)
        mine = allows(USER, unused=unused)
        [person] = ui.ui_state()["docs"]["people"]
        assert person["lapsed"] is lapsed
        assert ui_owner.ran_out(mine, time.time()) is lapsed

    async def test_grants_that_no_key_opens_any_more_are_nobody_s(self, feishu, make_ui):
        """Without the key they are worth nothing, to anybody: the page shows
        nobody, and no failure."""
        ui = await online(feishu, make_ui)
        allows(USER)
        UserTokens(APP).keeper.forget()
        docs = ui.ui_state()["docs"]
        assert docs == {"enabled": True, "people": [], "error": ""}

    async def test_a_list_that_cannot_be_read(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)
        allows()

        def broken(self):
            raise PermissionError("synthetic")

        monkeypatch.setattr(UserTokens, "people", broken)
        state = ui.ui_state()
        assert state["docs"]["people"] == [] and "PermissionError" in state["docs"]["error"]
        assert state["connection"]["state"] == "connected" and not state["settings_error"]

    async def test_taking_one_back_here_and_at_feishu(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        revoked = accounts(the_hub())
        mine, theirs = allows(USER), allows(OTHER_USER)
        reply = await call(ui, "forget_docs", {"id": USER})
        assert reply["ok"] and "已取消" in reply["message"]
        assert "作废" not in reply["message"]  # Feishu was asked: nothing to add
        assert UserTokens(APP).people() == {OTHER_USER: theirs}
        assert revoked == [
            (mine.refresh_token, "refresh_token"),
            (mine.access_token, "access_token"),
        ]
        assert granted(ui) == [OTHER_USER]
        reply = await call(ui, "forget_docs", {"id": USER})
        assert not reply["ok"] and "没有文档授权" in reply["message"]
        assert UserTokens(APP).people() == {OTHER_USER: theirs}

    async def test_taking_one_back_where_feishu_does_not_answer(self, feishu, make_ui):
        """What this computer keeps goes all the same: nobody can use it then."""
        ui = await online(feishu, make_ui)
        asked = accounts(the_hub(), reached=False)
        mine = allows(USER)
        reply = await call(ui, "forget_docs", {"id": USER})
        assert reply["ok"] and "已取消" in reply["message"], reply
        assert UserTokens(APP).people() == {} and granted(ui) == []
        assert (mine.refresh_token, "refresh_token") in asked

    async def test_taking_one_back_while_not_connected(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        assert (await call(ui, "disconnect"))["ok"]
        assert hub_mod.running_hubs() == {}
        allows(USER)
        theirs = allows(OTHER_USER)
        assert granted(ui) == [USER, OTHER_USER] or granted(ui) == [OTHER_USER, USER]
        reply = await call(ui, "forget_docs", {"id": USER})
        assert reply["ok"], reply
        # and the admin is told that Feishu knows nothing of it
        assert "没连着飞书" in reply["message"] and "没有请飞书作废" in reply["message"]
        assert "7 天" in reply["message"]
        assert UserTokens(APP).people() == {OTHER_USER: theirs}

    async def test_a_hub_that_lost_its_app_takes_nothing_back_at_feishu(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        hub = the_hub()
        asked = accounts(hub)
        allows(USER)
        hub.unbound = True
        reply = await call(ui, "forget_docs", {"id": USER})
        assert reply["ok"] and "没有请飞书作废" in reply["message"], reply
        assert UserTokens(APP).people() == {} and asked == []

    async def test_taking_one_back_before_there_are_credentials(self, make_ui):
        reply = await call(make_ui(), "forget_docs", {"id": USER})
        assert not reply["ok"] and "还没填凭证" in reply["message"]

    async def test_one_that_could_not_be_forgotten_is_said(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)
        accounts(the_hub())
        allows(USER)

        def broken(self, open_id):
            raise PermissionError("synthetic")

        monkeypatch.setattr(UserTokens, "drop", broken)
        reply = await call(ui, "forget_docs", {"id": USER})
        assert not reply["ok"] and "PermissionError" in reply["message"]
        assert granted(ui) == [USER]

    async def test_where_the_way_through_the_bot_breaks_off_it_is_forgotten_here_all_the_same(
        self, feishu, make_ui, monkeypatch
    ):
        """Whether Feishu was asked by then, nobody knows: the admin is told that."""
        ui = await online(feishu, make_ui)
        allows(USER)

        async def broken(open_id):
            raise RuntimeError("synthetic")

        monkeypatch.setattr(the_hub().docs, "forget", broken)
        reply = await call(ui, "forget_docs", {"id": USER})
        assert reply["ok"], reply
        assert "不确定有没有请到飞书作废" in reply["message"] and "没连着" not in reply["message"]
        assert UserTokens(APP).people() == {}

    @pytest.mark.parametrize("everybody", [False, True])
    async def test_what_went_before_the_way_broke_off_counts_as_taken_back(
        self, feishu, make_ui, everybody
    ):
        """The grant is dropped here first, then Feishu is asked: where that raises,
        the admin is not told that there was none."""
        ui = await online(feishu, make_ui)
        allows(USER)
        allows(OTHER_USER)

        async def revoke(token: str, hint: str = "refresh_token") -> bool:
            raise RuntimeError("synthetic")

        auth = SimpleNamespace(revoke=revoke)
        the_hub().docs = clouddocs.Desk(the_hub(), auth_factory=lambda creds: auth)
        if everybody:
            reply = await call(ui, "delete_credentials")
            assert reply["ok"] and "2 个人的文档授权也一起清掉了" in reply["message"], reply
            assert not UserTokens(APP).path.exists()
        else:
            reply = await call(ui, "forget_docs", {"id": USER})
            assert reply["ok"] and "已取消他的文档授权" in reply["message"], reply
            assert list(UserTokens(APP).people()) == [OTHER_USER]
        assert "不确定有没有请到飞书作废" in reply["message"]

    async def test_nothing_of_a_token_is_logged_or_told(
        self, feishu, make_ui, monkeypatch, debug_log_cap
    ):
        ui = await online(feishu, make_ui)
        accounts(the_hub(), reached=False)
        await deliver(feishu, "om_1")
        held = [allows(USER, clouddocs.WRITE_SCOPES), allows(OTHER_USER)]
        told = [json.dumps(ui.ui_state(), ensure_ascii=False)]
        told.append(str(await call(ui, "forget_docs", {"id": OTHER_USER})))

        async def broken(open_id):
            raise RuntimeError(f"synthetic {held[0].access_token}")

        monkeypatch.setattr(the_hub().docs, "forget", broken)
        told.append(str(await call(ui, "remove", {"type": "p2p", "id": USER})))
        held.append(allows(USER))

        def unreadable(self):
            raise PermissionError(f"synthetic {held[0].refresh_token}")

        monkeypatch.setattr(UserTokens, "drop_all", unreadable)
        told.append(str(await call(ui, "delete_credentials")))
        assert "PermissionError" in told[-1]
        everything = "\n".join([*told, *debug_log_cap])
        assert "secret-of" not in everything
        for grant in held:
            assert grant.access_token not in everything
            assert grant.refresh_token not in everything

    async def test_removing_a_person_takes_their_grant_back(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        revoked = accounts(the_hub())
        await deliver(feishu, "om_1")
        mine = allows(USER, clouddocs.WRITE_SCOPES)
        theirs = allows(OTHER_USER)
        reply = await call(ui, "remove", {"type": "p2p", "id": USER})
        assert reply["ok"] and "立刻生效" in reply["message"]
        assert "文档授权也一起取消了" in reply["message"] and "作废" not in reply["message"]
        assert UserTokens(APP).people() == {OTHER_USER: theirs}
        assert (mine.refresh_token, "refresh_token") in revoked and len(revoked) == 2

    async def test_removing_a_person_while_not_connected_says_what_feishu_was_not_asked(
        self, feishu, make_ui
    ):
        ui = await online(feishu, make_ui)
        await deliver(feishu, "om_1")
        assert (await call(ui, "disconnect"))["ok"]
        allows(USER)
        reply = await call(ui, "remove", {"type": "p2p", "id": USER})
        assert reply["ok"] and "文档授权也一起取消了" in reply["message"], reply
        assert "没有请飞书作废" in reply["message"]
        assert UserTokens(APP).people() == {}

    async def test_removing_says_nothing_of_documents_where_there_is_no_grant(
        self, feishu, make_ui
    ):
        ui = await online(feishu, make_ui)
        revoked = accounts(the_hub())
        await deliver(feishu, "om_1")
        await deliver(feishu, "om_2", chat_type="group", chat_id=CHAT, mention_bot=True)
        theirs = allows(OTHER_USER)
        for target in ({"type": "p2p", "id": USER}, {"type": "group", "id": CHAT}):
            reply = await call(ui, "remove", target)
            assert reply["ok"] and "文档" not in reply["message"], reply
        assert UserTokens(APP).people() == {OTHER_USER: theirs} and revoked == []

    async def test_removing_says_so_when_the_grant_stayed(self, feishu, make_ui, monkeypatch):
        ui = await online(feishu, make_ui)
        accounts(the_hub())
        await deliver(feishu, "om_1")
        assert (await call(ui, "set_label", {"type": "p2p", "id": USER, "label": "张三"}))["ok"]
        allows(USER)

        def broken(self, open_id):
            raise PermissionError("synthetic")

        monkeypatch.setattr(UserTokens, "drop", broken)
        reply = await call(ui, "remove", {"type": "p2p", "id": USER})
        assert reply["ok"] and "立刻生效" in reply["message"]  # removed they are
        assert "文档授权没有清掉（PermissionError）" in reply["message"]
        assert "再移除一次" in reply["message"]
        state = ui.ui_state()
        assert state["allowed"] == []
        [person] = state["docs"]["people"]  # still to be found there, by the same name
        assert (person["id"], person["label"]) == (USER, "张三")

    async def test_deleting_the_credentials_takes_every_grant_back(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        revoked = accounts(the_hub())
        mine, theirs = allows(USER), allows(OTHER_USER, clouddocs.WRITE_SCOPES)
        reply = await call(ui, "delete_credentials")
        assert reply["ok"] and "2 个人的文档授权也一起清掉了" in reply["message"], reply
        assert "作废" not in reply["message"]
        assert not UserTokens(APP).path.exists()
        assert sorted(revoked) == sorted(
            (token, hint)
            for grant in (mine, theirs)
            for token, hint in (
                (grant.refresh_token, "refresh_token"),
                (grant.access_token, "access_token"),
            )
        )

    async def test_deleting_them_while_not_connected_forgets_here(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        assert (await call(ui, "disconnect"))["ok"]
        allows(USER)
        reply = await call(ui, "delete_credentials")
        assert reply["ok"] and "1 个人的文档授权也一起清掉了" in reply["message"], reply
        # disconnected first, nobody asks Feishu: the admin is told
        assert "没有请飞书作废" in reply["message"]
        assert not UserTokens(APP).path.exists()

    async def test_deleting_them_without_any_grant_says_nothing_of_documents(
        self, feishu, make_ui
    ):
        ui = await online(feishu, make_ui)
        reply = await call(ui, "delete_credentials")
        assert reply["ok"] and "文档" not in reply["message"], reply

    async def test_deleting_what_the_environment_has_too_keeps_the_grants(
        self, feishu, make_ui, monkeypatch
    ):
        monkeypatch.setenv("FEISHU_APP_ID", APP)
        monkeypatch.setenv("FEISHU_APP_SECRET", SECRET)
        ui = await online(feishu, make_ui)
        revoked = accounts(the_hub())
        mine = allows(USER)
        reply = await call(ui, "delete_credentials")
        assert reply["ok"] and "程序仍会使用它" in reply["message"], reply
        assert "文档" not in reply["message"]
        assert UserTokens(APP).people() == {USER: mine} and revoked == []

    async def test_deleting_says_where_the_grants_are_when_they_stayed(
        self, feishu, make_ui, monkeypatch
    ):
        ui = await online(feishu, make_ui)
        accounts(the_hub())
        allows(USER)

        def broken(self):
            raise PermissionError("synthetic")

        monkeypatch.setattr(UserTokens, "drop_all", broken)
        reply = await call(ui, "delete_credentials")
        assert reply["ok"] and "凭证已删除" in reply["message"], reply
        assert "文档授权没有清掉（PermissionError）" in reply["message"]
        assert str(UserTokens(APP).path) in reply["message"]
        assert CredentialStore().list_app_ids() == []

    async def test_clearing_the_history_leaves_the_grants(self, feishu, make_ui):
        ui = await online(feishu, make_ui)
        revoked = accounts(the_hub())
        await deliver(feishu, "om_1")
        mine = allows(USER)
        assert (await call(ui, "clear_history"))["ok"]
        assert UserTokens(APP).people() == {USER: mine} and revoked == []
