"""Round-trip tests: fake Feishu (real HTTP + real WebSocket) → feed → send.

One chain, three scenarios (private, group, image): the fake server pushes
an event through a real WebSocket long connection, the hub stores it, the
feed delivers it, ``feishu_send`` answers over real HTTP, and the fake
server records the message. Only the real LongConn / FeishuApi / FeishuHub /
FeishuFeedTrigger / FeishuSendTool stack runs; the fakes are servers.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from kohaku_feishu.api import FeishuApi
from kohaku_feishu.credentials import Credentials
from kohaku_feishu.hub import FeishuHub
from kohaku_feishu.longconn import ConnState, LongConn
from kohaku_feishu.settings import Settings
from kohaku_feishu.store import ChatStore
from kohaku_feishu.tools import FeishuSendTool
from kohaku_feishu.trigger import FeishuFeedTrigger
from tests.fake_feishu import APP_ID, APP_SECRET, FakeHttp, FakeWs
from tests.test_hub import FakePlugins

BOT_ID = "ou_bot_open_id"
SENDER = "ou_roundtrip001"
CHAT = "oc_roundchat01"
APP_DIR = "cli_roundtrip"

PNG = bytes.fromhex("89504e470d0a1a0a") + b"IDAT-roundtrip"


async def _wait_until(predicate, timeout: float = 15.0, what: str = "condition") -> None:
    """Await ``predicate()`` to become truthy; refuse coroutine results.

    Passing an async function as the condition is a foot-gun (the coroutine
    object is always truthy), so it is rejected loudly instead of silently
    passing.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        outcome = predicate()
        if asyncio.iscoroutine(outcome) or asyncio.isfuture(outcome):
            if asyncio.iscoroutine(outcome):
                outcome.close()
            raise AssertionError(
                "_wait_until predicate returned a coroutine/future; "
                "await it inside the predicate instead"
            )
        if outcome:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{what} not reached in {timeout}s")


class _Manager:
    def __init__(self, triggers):
        self._triggers = triggers

    def list(self):
        return [type("I", (), {"trigger_id": str(i)})() for i in range(len(self._triggers))]

    def get_trigger(self, tid):
        return self._triggers[int(tid)]


class _Agent:
    def __init__(self, feeds):
        self.trigger_manager = _Manager(feeds)
        self.plugins = FakePlugins("feishu_guard", "sandbox")
        self.config = SimpleNamespace(tool_format="native")
        self.is_processing = False
        self.session_store = None


class _Context:
    def __init__(self, agent, working_dir):
        self.agent = agent
        self.working_dir = working_dir


def _event(
    *,
    text: str = "hello",
    chat_type: str = "p2p",
    chat_id: str = CHAT,
    sender: str = SENDER,
    message_id: str = "om_round_1",
    mentions: list[dict] | None = None,
) -> dict[str, Any]:
    if chat_type == "p2p":
        chat_id = sender
    if mentions is None:
        mentions = (
            [{"key": "@_user_1", "id": {"open_id": BOT_ID}, "name": "小测"}]
            if chat_type == "group"
            else []
        )
    return {
        "schema": "2.0",
        "header": {
            "event_id": "e_" + message_id,
            "event_type": "im.message.receive_v1",
            "token": "v",
        },
        "event": {
            "message": {
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_id": message_id,
                "message_type": "text",
                "content": json.dumps({"text": text}),
                "mentions": mentions,
            },
            "sender": {"sender_type": "user", "sender_id": {"open_id": sender}},
        },
    }


def _endpoint_client(ws: FakeWs) -> httpx.AsyncClient:
    """httpx client whose endpoint POST resolves to the fake WS server."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/callback/ws/endpoint"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {
                    "URL": ws.ws_url_for("device_roundtrip"),
                    "ClientConfig": {
                        "ReconnectInterval": 1,
                        "ReconnectNonce": 1,
                        "PingInterval": 60,
                    },
                },
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture()
def servers():
    ws = FakeWs()
    ws.start()
    http = FakeHttp()
    http.start()
    yield ws, http
    ws.stop()
    http.stop()


@pytest.fixture()
def env(tmp_path, monkeypatch, servers):
    root = tmp_path / "kt-config"
    root.mkdir()
    monkeypatch.setenv("KT_CONFIG_DIR", str(root))
    return root, servers[0], servers[1]


async def _make_chain(
    tmp_path: Path,
    ws: FakeWs,
    http: FakeHttp,
    workdir: Path,
    *,
    chat: str = "p2p:" + SENDER,
):
    """Wire the real stack against the fake servers."""
    creds = Credentials(APP_ID, APP_SECRET)
    api = FeishuApi(APP_ID, APP_SECRET, base_url=http.base_url)
    store = ChatStore(tmp_path / "s.kvault")
    store.set_state("bot_open_id", BOT_ID)
    settings = Settings(APP_DIR, tmp_path / "s.json")
    conn = LongConn(
        APP_ID,
        APP_SECRET,
        None,
        base_url="http://endpoint.invalid",
        http_client=_endpoint_client(ws),
    )
    hub = FeishuHub(
        creds, api=api, store=store, settings=settings,
        conn_factory=lambda *a, **k: conn,
    )
    conn._on_event = hub.on_event
    feed = FeishuFeedTrigger(
        subscriber="round1", conversations=[chat], batch_delay=0.0, max_wait=0.0
    )
    agent = _Agent([feed])
    agent.session_store = SimpleNamespace(artifacts_dir=tmp_path / "s.artifacts")
    feed.bind_host("c1", "chat", agent)
    await feed.attach(hub)
    feed._running = True
    hub.start()
    await _wait_until(lambda: conn.state == ConnState.READY, what="ws ready")
    return feed, hub, store, settings, conn, _Context(agent, workdir)


class TestWaitUntilGuard:
    async def test_async_predicate_rejected(self):
        async def truthy():
            return False

        with pytest.raises(AssertionError):
            await _wait_until(truthy, timeout=1)


class TestRoundTrip:
    async def test_private_roundtrip(self, env, tmp_path):
        _root, ws, http = env
        workdir = tmp_path / "work"
        workdir.mkdir()
        feed, hub, store, settings, _conn, ctx = await _make_chain(
            tmp_path, ws, http, workdir
        )
        settings.allow_user(SENDER)
        hello_zh = "你好\uff0c机器人"
        await ws.send_event(_event(text=hello_zh), message_id="om_r1")
        await _wait_until(lambda: store.head("p2p:" + SENDER) >= 1, what="stored")
        # The hub ACKed the event over the same WebSocket.
        await _wait_until(lambda: ws.acks, what="200 ack")
        assert ws.acks[-1]["payload"].get("code") == 200
        event = await asyncio.wait_for(feed.wait_for_trigger(), timeout=10)
        assert event is not None
        content = str(event.content)
        assert hello_zh in content
        assert "<feishu_update" in content
        tool = FeishuSendTool()
        reply_zh = "收到\uff01"
        result = await tool._execute({"message": reply_zh}, context=ctx)
        assert "NOT SENT" not in str(result.output)
        await _wait_until(lambda: http.state.send_calls, what="send arrived")
        call = http.state.send_calls[-1]
        assert call["receive_id_type"] == "open_id"
        assert json.loads(call["body"]["content"])["text"] == reply_zh
        await hub.close()

    async def test_group_roundtrip(self, env, tmp_path):
        _root, ws, http = env
        workdir = tmp_path / "work"
        workdir.mkdir()
        feed, hub, store, settings, _conn, ctx = await _make_chain(
            tmp_path, ws, http, workdir, chat="group:" + CHAT
        )
        settings.allow_chat(CHAT)
        await ws.send_event(
            _event(text="@小测 群里好", chat_type="group"), message_id="om_r2"
        )
        await _wait_until(lambda: store.head("group:" + CHAT) >= 1, what="stored")
        event = await asyncio.wait_for(feed.wait_for_trigger(), timeout=10)
        content = str(event.content)
        assert "群里好" in content
        assert 'type="group"' in content
        tool = FeishuSendTool()
        result = await tool._execute({"message": "大家好"}, context=ctx)
        assert "NOT SENT" not in str(result.output)
        await _wait_until(lambda: http.state.send_calls, what="send arrived")
        call = http.state.send_calls[-1]
        assert call["receive_id_type"] == "chat_id"
        assert call["body"]["receive_id"] == CHAT
        await hub.close()

    async def test_image_roundtrip(self, env, tmp_path):
        _root, ws, http = env
        workdir = tmp_path / "work"
        workdir.mkdir()
        feed, hub, store, settings, _conn, ctx = await _make_chain(
            tmp_path, ws, http, workdir
        )
        settings.allow_user(SENDER)
        event = _event(text="[图片]", message_id="om_r3")
        event["event"]["message"]["message_type"] = "image"
        event["event"]["message"]["content"] = json.dumps({"image_key": "img_rt_1"})
        event["event"]["message"]["mentions"] = []
        await ws.send_event(event, message_id="om_r3")
        await _wait_until(lambda: store.head("p2p:" + SENDER) >= 1, what="stored")
        delivered = await asyncio.wait_for(feed.wait_for_trigger(), timeout=10)
        content = str(delivered.content)
        assert "[image m1.1]" in content
        # The download went through real HTTP and the model got the image
        # the server sent: the data URL decodes to the server's bytes.
        await _wait_until(lambda: http.state.downloads, what="download")
        assert "img_rt_1" in http.state.downloads
        import base64 as _b64

        from kohaku_feishu.trigger import combine  # noqa: F401  (parts list)
        parts = list(delivered.content) if hasattr(delivered.content, "__iter__") else []
        image_parts = [p for p in parts if type(p).__name__ == "ImagePart"]
        assert image_parts, "model input must carry the image"
        served = await hub.api.download_resource("om_r3", "img_rt_1")
        got = _b64.b64decode(image_parts[0].url.split(",", 1)[1])
        assert got == served  # AI receives exactly what the server sent
        # AI sends a picture generated in its session; the fake server must
        # receive the SAME bytes.
        made = PNG + b"tail"
        folder = tmp_path / "s.artifacts" / "generated_images"
        picture = folder / hashlib.sha256(made).hexdigest() / "call_1.png"
        picture.parent.mkdir(parents=True)
        picture.write_bytes(made)
        tool = FeishuSendTool()
        result = await tool._execute(
            {"message": "截图", "images": ["latest"]}, context=ctx
        )
        out = str(result.output)
        assert "NOT SENT" not in out and "NOT uploaded" not in out, out
        await _wait_until(lambda: http.state.image_uploads, what="upload")
        assert bytes(http.state.image_uploads[0]) == PNG + b"tail"
        text_calls = [
            c for c in http.state.send_calls if "text" in str(c["body"]["content"])
        ]
        assert (
            json.loads(text_calls[-1]["body"]["content"])["text"] == "截图"
        )
        await hub.close()
