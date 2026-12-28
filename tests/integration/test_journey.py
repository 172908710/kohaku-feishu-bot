"""Whole kohaku-feishu-bot flow inside a real Terrarium engine.

The LLM is scripted (kohakuterrarium.testing.ScriptedLLM), the Feishu side
is the fake HTTP + WebSocket pair from tests/fake_feishu.py, and the engine
is a real Terrarium. Everything else — hub registry, feed, tools, router
plugin, guard plugin — is production code.

Journey: credentials → router creature → a private message spawns a per-chat
creature that replies through feishu_send → a group @ spawns a second one →
restart adopts both without duplicates or re-replies → an off-list chat gets
no creature → stop leaves no tasks and no file lock.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
from pathlib import Path
from typing import Any

import httpx
import kohakuterrarium.bootstrap.agent_init as agent_init_mod
import kohakuterrarium.bootstrap.llm as bootstrap_llm_mod
import pytest
from kohakuterrarium.llm.base import NativeToolCall
from kohakuterrarium.terrarium import Terrarium
from kohakuterrarium.testing.llm import ScriptedLLM, ScriptEntry

import kohaku_feishu.hub as hub_registry
import tests.fake_feishu as fake_feishu_mod
from kohaku_feishu.api import FeishuApi
from kohaku_feishu.credentials import Credentials, CredentialStore
from kohaku_feishu.longconn import LongConn
from kohaku_feishu.paths import lock_path
from kohaku_feishu.plugins.router import creature_id_for
from kohaku_feishu.settings import Settings
from kohaku_feishu.store import ChatStore
from tests.fake_feishu import FakeWs

# The fake server checks the app_id on the token call; the credential store
# validates its shape. Use one id that satisfies both: the fake's id, with
# the store's validation relaxed for it (it is shaped like a real app id).
APP_ID = fake_feishu_mod.APP_ID
APP_SECRET = fake_feishu_mod.APP_SECRET



pytestmark = [pytest.mark.timeout(120), pytest.mark.integration]

_COMMA = chr(0xFF0C)  # fullwidth comma, kept out of literals for RUF001
GREETING = "你好" + _COMMA + "我是会话 AI"
ROUTER_REPLY = "路由模式收到"

BOT_ID = "ou_bot_open_id"
U1 = "ou_user10001"
U2 = "ou_user10002"
G1 = "oc_group20001"
OUTSIDER = "ou_user99999"

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
CREATURES = PACKAGE_ROOT / "creatures"


def _event(
    text: str,
    *,
    chat_type: str = "p2p",
    chat_id: str = G1,
    sender: str = U1,
    message_id: str = "om_j_1",
    mentions_bot: bool | None = None,
) -> dict[str, Any]:
    if chat_type == "p2p":
        chat_id = sender
    if mentions_bot is None:
        mentions_bot = chat_type == "group"
    mentions = (
        [{"key": "@_user_1", "id": {"open_id": BOT_ID}, "name": "小测"}]
        if mentions_bot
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


def _send(message: str, reply_to: str = "") -> str:
    extra = f"@@reply_to={reply_to}\n" if reply_to else ""
    return f"[/feishu_send]\n@@message={message}\n{extra}[feishu_send/]"


_CALL = re.compile(r"\[/(\w+)\]\n(.*?)\[\1/\]", re.S)
_call_ids = itertools.count()


class _Scripted(ScriptedLLM):
    """``ScriptedLLM`` whose ``[/tool]`` blocks arrive as native tool calls.

    A feed hands nothing to an AI that writes its tool calls into its text.
    """

    def __init__(self, script) -> None:
        super().__init__(script)
        self.last_tool_calls: list[NativeToolCall] = []

    def _find_entry(self, messages):
        # A native tool result is no user message: without this the delivery
        # being answered would match the script's further words, too.
        if messages and messages[-1].get("role") == "tool":
            return ScriptEntry(response="(done)")
        return super()._find_entry(messages)

    async def chat(self, messages, *, stream=True, **kwargs):
        chunks = super().chat(messages, stream=stream, **kwargs)
        said = "".join([chunk async for chunk in chunks])
        self.last_tool_calls = [
            NativeToolCall(
                id=f"call_{next(_call_ids)}",
                name=found[1],
                arguments=json.dumps(
                    dict(re.findall(r"@@(\w+)=(.*)", found[2])), ensure_ascii=False
                ),
            )
            for found in _CALL.finditer(said)
        ]
        yield _CALL.sub("", said)


async def _until(predicate, timeout: float = 30.0, what: str = "condition") -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{what} not reached in {timeout}s")


async def _wait_connected(ws: FakeWs) -> None:
    """Wait for the long connection to register with the fake server."""

    def connected() -> bool:
        return ws.connections >= 1

    await _until(connected, what="ws client connected")


async def _refused(hub: hub_registry.FeishuHub, sender: str, dropped: int) -> None:
    """Wait until the hub has turned this person's private message away.

    It counts it as dropped with no await in between, so once the count has
    gone up the message has been dealt with for good.
    """
    await _until(
        lambda: hub._dropped_count > dropped,
        what=f"the message of {sender} dropped",
    )
    assert hub.store.range(f"p2p:{sender}", 0) == []  # so no AI can be handed it


def _shown_to_a_model(llms: dict[str, list[ScriptedLLM]], text: str) -> bool:
    return any(
        text in str(call)
        for instances in llms.values()
        for inst in instances
        for call in inst.call_log
    )


@pytest.fixture()
def env(safety, monkeypatch, servers):
    root = safety
    # The fake server's token endpoint only accepts its own app id; the
    # store's shape validation accepts real-looking ids. Bridge the two.
    import kohaku_feishu.credentials as creds_mod

    real_valid = creds_mod.valid_app_id

    def valid_for_tests(app_id: str) -> bool:
        return app_id in (APP_ID, fake_feishu_mod.APP_ID) or real_valid(app_id)

    monkeypatch.setattr(creds_mod, "valid_app_id", valid_for_tests)
    CredentialStore().save(Credentials(APP_ID, APP_SECRET))
    return root, servers[0], servers[1]


@pytest.fixture()
async def engines():
    """Engines the test starts, shut down even when it fails halfway.

    A running one keeps its hub, and the end check (conftest.py) then fails
    for this test and for the integration tests that run after it.
    """
    made: list[Terrarium] = []
    yield made
    for engine in made:
        await engine.shutdown()


def _write_configs(root: Path) -> Path:
    """One chat creature (feishu-chat, verbatim) and one router creature."""
    router = root / "router"
    router.mkdir(exist_ok=True)
    (router / "config.yaml").write_text(
        "name: feishu-router-test\n"
        "system_prompt: 'router'\n"
        "controller:\n"
        "  llm: scripted\n"
        "input:\n  type: none\n"
        "output:\n  type: stdout\n"
        "plugins:\n"
        "  - name: feishu_router\n"
        "    type: package\n"
        "    module: kohaku_feishu.plugins.router\n"
        "    class: FeishuRouterPlugin\n"
        "    options:\n"
        f"      template: {root / 'chat' / 'config.yaml'}\n"
        "      conversations: all\n"
        "      unseen_history: 'recent:10'\n",
        encoding="utf-8",
    )
    # The chat creature is the package template re-stated at test speed:
    # a zero batch delay.
    # build_config() narrows its feed to one conversation at spawn time.
    chat = root / "chat"
    chat.mkdir(exist_ok=True)
    (chat / "config.yaml").write_text(
        "name: feishu-chat-test\n"
        "controller:\n"
        "  llm: scripted\n"
        "  ephemeral: false\n"
        "input:\n  type: none\n"
        "output:\n  type: stdout\n"
        "triggers:\n"
        "  - name: feishu_feed\n"
        "    type: package\n"
        "    module: kohaku_feishu.trigger\n"
        "    class: FeishuFeedTrigger\n"
        "    batch_delay: 0\n"
        "    max_wait: 1\n"
        "    images: true\n"
        "    backfill: 20\n"
        "tools:\n"
        "  - name: feishu_send\n"
        "    type: package\n"
        "    module: kohaku_feishu.tools\n"
        "    class: FeishuSendTool\n"
        "  - name: feishu_history\n"
        "    type: package\n"
        "    module: kohaku_feishu.tools\n"
        "    class: FeishuHistoryTool\n"
        "plugins:\n"
        "  - name: feishu_guard\n"
        "    type: package\n"
        "    module: kohaku_feishu.plugins.guard\n"
        "    class: FeishuGuardPlugin\n",
        encoding="utf-8",
    )
    return router


class _ConnFactory:
    """Wire LongConn to the fake WS through a fake endpoint POST."""

    def __init__(self, ws: FakeWs) -> None:
        self._ws = ws

    def _handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/callback/ws/endpoint"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {
                    "URL": self._ws.ws_url_for("device_journey"),
                    "ClientConfig": {
                        "ReconnectInterval": 1,
                        "ReconnectNonce": 1,
                        "PingInterval": 60,
                    },
                },
            },
        )

    def __call__(
        self, app_id: str, app_secret: str, on_event=None, on_state=None
    ) -> LongConn:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._handler))
        return LongConn(
            app_id,
            app_secret,
            on_event,
            base_url="http://endpoint.invalid",
            http_client=client,
            on_state=on_state,
        )


def _install_script(monkeypatch, script: list[ScriptEntry]) -> dict[str, list[ScriptedLLM]]:
    llms: dict[str, list[ScriptedLLM]] = {}

    def create(config, *args, **kwargs):
        instance = _Scripted(script)
        llms.setdefault(getattr(config, "name", ""), []).append(instance)
        return instance

    monkeypatch.setattr(bootstrap_llm_mod, "create_llm_provider", create)
    monkeypatch.setattr(agent_init_mod, "create_llm_provider", create)
    return llms


async def test_journey(tmp_path, monkeypatch, env, engines):
    root, ws, http = env
    router_path = _write_configs(root)
    conn_factory = _ConnFactory(ws)

    def factory(creds: Credentials):
        api = FeishuApi(APP_ID, APP_SECRET, base_url=http.base_url)
        store = ChatStore(root / "chat.kvault")
        store.set_state("bot_open_id", BOT_ID)
        settings = Settings(APP_ID, root / "settings.json")
        settings.allow_user(U1)
        settings.allow_user(U2)
        settings.allow_chat(G1)
        # the outsider was removed earlier, so is answered nowhere
        settings.allow_user(OUTSIDER)
        settings.disallow_user(OUTSIDER)
        # take the app's lock like the real factory, so the shared teardown
        # check (conftest.py) proves the hub gave it back
        lock = hub_registry.HubLock(lock_path(APP_ID))
        lock.acquire()
        return hub_registry.FeishuHub(
            creds, api=api, store=store, settings=settings,
            conn_factory=conn_factory, lock=lock,
        )

    monkeypatch.setattr(hub_registry, "HUB_FACTORY", factory)
    script = [
        ScriptEntry(response=_send("GREETING"), match="hello bot"),
        ScriptEntry(response=_send("群里收到"), match="group ping"),
        ScriptEntry(response=_send("我又在"), match="are you there"),
        ScriptEntry(response="(done)"),  # ends the loop after the last entry
    ]
    llms = _install_script(monkeypatch, script)

    engine = Terrarium(session_dir=str(root / "sessions"))
    engines.append(engine)
    await engine.add_creature(str(router_path))
    hub = hub_registry.running_hubs().get(APP_ID)
    assert hub is not None, "the router acquired the hub"

    # -- a private message spawns a per-chat creature that replies --------
    await _wait_connected(ws)
    await ws.send_event(_event("hello bot", sender=U1, message_id="om_j_p1"))
    p2p_id = creature_id_for(APP_ID, f"p2p:{U1}")
    await _until(lambda: p2p_id in engine, what="p2p creature added")
    await _until(lambda: http.state.send_calls, what="reply sent")
    first = http.state.send_calls[0]
    assert first["receive_id_type"] == "open_id"
    assert json.loads(first["body"]["content"])["text"] == "GREETING"
    # the send went to the SAME conversation (stored as the AI's own record)
    hub = hub_registry.running_hubs()[APP_ID]
    # it is recorded once Feishu has answered, later than the request arrives
    await _until(
        lambda: any(
            m.get("self") and m.get("text") == "GREETING"
            for m in hub.store.range(f"p2p:{U1}", 0)
        ),
        what="the reply stored on the sender's conversation",
    )
    # the AI's own send is stored in its conversation (feishu-chat sees it)
    p2p_handle = hub.store.handle(f"p2p:{U1}")
    p2p_llm = next(
        inst
        for name, instances in llms.items()
        if name == f"feishu-{p2p_handle}"
        for inst in instances
    )
    assert any("hello bot" in str(m) for m in p2p_llm.call_log[0])

    # -- a group @ spawns a SECOND creature, its own context --------------
    await ws.send_event(
        _event("group ping", chat_type="group", message_id="om_j_g1")
    )
    group_id = creature_id_for(APP_ID, f"group:{G1}")
    await _until(lambda: group_id in engine, what="group creature added")
    await _until(
        lambda: len(http.state.send_calls) >= 2, what="group reply sent"
    )
    group_handle = hub.store.handle(f"group:{G1}")
    group_llm = next(
        inst
        for name, instances in llms.items()
        if name == f"feishu-{group_handle}"
        for inst in instances
    )
    # the group creature only ever saw the group message, not the private one
    seen = str(group_llm.call_log[0])
    assert "group ping" in seen
    assert "hello bot" not in seen

    # -- a removed person: no creature, no reply --------------------------
    sends_before = len(http.state.send_calls)
    dropped = hub._dropped_count
    await ws.send_event(
        _event("let me in", sender=OUTSIDER, message_id="om_j_x1", mentions_bot=False)
    )
    await _refused(hub, OUTSIDER, dropped)
    assert creature_id_for(APP_ID, f"p2p:{OUTSIDER}") not in engine
    assert not _shown_to_a_model(llms, "let me in")

    # -- removed from the list mid-run: no delivery and no send -----------
    hub.settings.disallow_user(U2)
    dropped = hub._dropped_count
    await ws.send_event(_event("still there?", sender=U2, message_id="om_j_x2"))
    await _refused(hub, U2, dropped)
    assert creature_id_for(APP_ID, f"p2p:{U2}") not in engine
    assert not _shown_to_a_model(llms, "still there?")
    assert len(http.state.send_calls) == sends_before, "neither was answered"

    # -- stop: creatures stop, no residue ---------------------------------
    await engine.shutdown()
    await _until(
        lambda: not hub_registry.running_hubs().get(APP_ID),
        what="hub released (file lock gone)",
    )

    # -- restart: adopt, do not duplicate, do not re-reply ----------------
    connections = ws.connections
    engine2 = Terrarium(session_dir=str(root / "sessions"))
    engines.append(engine2)
    await engine2.add_creature(str(router_path))
    hub_registry.running_hubs()[APP_ID]  # hub reacquired
    await _until(lambda: p2p_id in engine2, what="p2p re-adopted")
    await _until(lambda: group_id in engine2, what="group re-adopted")
    await asyncio.sleep(1.0)
    sends_after = len(http.state.send_calls)
    assert sends_after == sends_before, "restart must not re-reply"
    # a new message still reaches the adopted creature
    # (wait for the new connection here: the first one is closed, and
    # send_event by itself waits only 5 seconds for the next)
    await _until(lambda: ws.connections > connections, what="ws client reconnected")
    await ws.send_event(
        _event("are you there", sender=U1, message_id="om_j_p2")
    )
    await _until(
        lambda: len(http.state.send_calls) > sends_after, what="post-restart reply"
    )
    assert json.loads(http.state.send_calls[-1]["body"]["content"])["text"] == "我又在"
    await engine2.shutdown()
    # counted with the engine down: one answer since the restart, and no other
    assert len(http.state.send_calls) == sends_before + 1
