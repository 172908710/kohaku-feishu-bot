"""Load the package the way a user would and run its example creatures.

``kohaku.yaml`` is installed (editable, into a temporary KT_CONFIG_DIR —
never the user's real one) and its creatures run in a real Terrarium
engine: the feishu-router spawning per-chat creatures from the packaged
template, and a user's own AI on that template naming one chat. A message in,
a reply out. The LLM is scripted; the Feishu side is the fake HTTP +
WebSocket pair. Only the router is listed for a user to start.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import kohakuterrarium.bootstrap.agent_init as agent_init_mod
import kohakuterrarium.bootstrap.llm as bootstrap_llm_mod
import pytest
from kohakuterrarium.packages.install import install_package
from kohakuterrarium.packages.walk import list_packages
from kohakuterrarium.terrarium import Terrarium
from kohakuterrarium.testing.llm import ScriptedLLM, ScriptEntry

import kohaku_feishu.credentials as creds_mod
import kohaku_feishu.hub as hub_registry
import tests.fake_feishu as fake_feishu_mod
from kohaku_feishu.api import FeishuApi
from kohaku_feishu.credentials import Credentials, CredentialStore
from kohaku_feishu.paths import lock_path
from kohaku_feishu.plugins.router import creature_id_for
from kohaku_feishu.settings import Settings
from kohaku_feishu.store import ChatStore
from tests.fake_feishu import FakeHttp, FakeWs
from tests.integration.test_journey import (
    _ConnFactory,
    _event,
    _Scripted,
    _send,
    _wait_connected,
)

pytestmark = [pytest.mark.timeout(120)]

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
U1 = "ou_user20001"
U2 = "ou_user20002"


def _script() -> list[ScriptEntry]:
    return [
        ScriptEntry(response=_send("单会话收到"), match="own hello"),
        ScriptEntry(response=_send("路由模式收到"), match="router hello"),
        ScriptEntry(response="(done)"),
    ]


async def _until(predicate, timeout: float = 30.0, what: str = "condition") -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{what} not reached in {timeout}s")


@pytest.fixture()
def isolated_config(monkeypatch, _own_config_dir):
    """Install the package into this test's own KT_CONFIG_DIR."""
    root = _own_config_dir
    monkeypatch.setenv("KT_SESSION_DIR", str(root / "sessions"))
    # Install the package from the repo root, editable, no dependency work.
    ref = install_package(str(PACKAGE_ROOT), editable=True, deps="never")
    yield root, ref


@pytest.fixture()
async def engines():
    """Engines a test starts, shut down even when it fails halfway."""
    made: list[Terrarium] = []
    yield made
    for engine in made:
        await engine.shutdown()


def _prepare(monkeypatch, root: Path, ws: FakeWs, http: FakeHttp) -> dict:
    """Credentials, hub factory and scripted LLMs against the fake servers."""
    real_valid = creds_mod.valid_app_id

    def valid_for_tests(app_id: str) -> bool:
        return app_id in (fake_feishu_mod.APP_ID,) or real_valid(app_id)

    monkeypatch.setattr(creds_mod, "valid_app_id", valid_for_tests)
    CredentialStore().save(
        Credentials(fake_feishu_mod.APP_ID, fake_feishu_mod.APP_SECRET)
    )

    def factory(creds):
        api = FeishuApi(
            fake_feishu_mod.APP_ID,
            fake_feishu_mod.APP_SECRET,
            base_url=http.base_url,
        )
        store = ChatStore(root / "chat.kvault")
        store.set_state("bot_open_id", "ou_bot_open_id")
        settings = Settings(fake_feishu_mod.APP_ID, root / "settings.json")
        settings.allow_user(U1)
        settings.allow_user(U2)
        # as the real factory does; checked by the teardown in conftest.py
        lock = hub_registry.HubLock(lock_path(fake_feishu_mod.APP_ID))
        lock.acquire()
        return hub_registry.FeishuHub(
            creds,
            api=api,
            store=store,
            settings=settings,
            conn_factory=_ConnFactory(ws),
            lock=lock,
        )

    monkeypatch.setattr(hub_registry, "HUB_FACTORY", factory)
    llms: dict[str, list[ScriptedLLM]] = {}

    def create(config, *args, **kwargs):
        instance = _Scripted(_script())
        llms.setdefault(getattr(config, "name", ""), []).append(instance)
        return instance

    monkeypatch.setattr(bootstrap_llm_mod, "create_llm_provider", create)
    monkeypatch.setattr(agent_init_mod, "create_llm_provider", create)
    return llms


def test_only_the_router_is_offered_to_start(isolated_config):
    """feishu-chat stays in the package as the router's template (the tests
    below load it) but KT does not list it for a user to start."""
    (package,) = [p for p in list_packages() if p["name"] == "kohaku-feishu-bot"]
    assert [c["name"] for c in package["creatures"]] == ["feishu-router"]
    assert (PACKAGE_ROOT / "templates" / "feishu-chat" / "config.yaml").is_file()


async def test_one_chat_creature_from_package(
    tmp_path, monkeypatch, isolated_config, servers, engines
):
    root, ref = isolated_config
    ws, http = servers
    assert isinstance(ref, str) and ref
    assert os.environ["KT_CONFIG_DIR"] == str(root), "never the user's real dir"
    _prepare(monkeypatch, root, ws, http)

    engine = Terrarium(session_dir=str(root / "sessions"))
    engines.append(engine)
    # a user's own AI on the packaged creature: one chat, a name of its own
    own_cfg = root / "own.yaml"
    own_cfg.write_text(
        "base_config: '@kohaku-feishu-bot/templates/feishu-chat'\n"
        "name: feishu-chat-test\n"
        "triggers:\n"
        "  - name: feishu_feed\n"
        "    type: package\n"
        "    module: kohaku_feishu.trigger\n"
        "    class: FeishuFeedTrigger\n"
        f"    conversations: ['p2p:{U1}']\n",
        encoding="utf-8",
    )
    creature = await engine.add_creature(
        str(own_cfg), name="own", is_privileged=True, fallback_llm="scripted"
    )
    assert creature
    hub = hub_registry.running_hubs().get(fake_feishu_mod.APP_ID)
    assert hub is not None, "the feed acquired the hub"

    await _wait_connected(ws)
    await ws.send_event(_event("own hello", sender=U1, message_id="om_s1"))
    await _until(lambda: http.state.send_calls, what="its reply")
    assert (
        json.loads(http.state.send_calls[0]["body"]["content"])["text"]
        == "单会话收到"
    )
    # the reply is stored on the sender's conversation as the bot's own line,
    # once Feishu has answered the send
    await _until(
        lambda: any(
            m.get("self") and m.get("text") == "单会话收到"
            for m in hub.store.range(f"p2p:{U1}", 0)
        ),
        what="the reply stored on the sender's conversation",
    )
    await engine.shutdown()
    await _until(
        lambda: not hub_registry.running_hubs().get(fake_feishu_mod.APP_ID),
        what="hub released",
    )


async def test_router_spawns_from_packaged_template(
    tmp_path, monkeypatch, isolated_config, servers, engines
):
    root, ref = isolated_config
    ws, http = servers
    assert isinstance(ref, str) and ref
    _prepare(monkeypatch, root, ws, http)

    engine = Terrarium(session_dir=str(root / "sessions"))
    engines.append(engine)
    # Router overlay: same as the packaged feishu-router, except the spawn
    # template points at an overlay of the packaged chat creature that
    # batches for no time.
    chat_cfg = root / "chat.yaml"
    chat_cfg.write_text(
        "base_config: '@kohaku-feishu-bot/templates/feishu-chat'\n"
        "name: feishu-chat-test\n"
        "triggers:\n"
        "  - name: feishu_feed\n"
        "    type: package\n"
        "    module: kohaku_feishu.trigger\n"
        "    class: FeishuFeedTrigger\n"
        "    batch_delay: 0\n"
        "    max_wait: 1\n",
        encoding="utf-8",
    )
    router_cfg = root / "router.yaml"
    router_cfg.write_text(
        "base_config: '@kohaku-feishu-bot/creatures/feishu-router'\n"
        "name: feishu-router-test\n"
        "plugins:\n"
        "  - name: feishu_router\n"
        "    type: package\n"
        "    module: kohaku_feishu.plugins.router\n"
        "    class: FeishuRouterPlugin\n"
        "    options:\n"
        f"      template: {chat_cfg}\n"
        "      conversations: all\n"
        "      unseen_history: 'recent:10'\n",
        encoding="utf-8",
    )
    router = await engine.add_creature(
        str(router_cfg), name="router", is_privileged=True, fallback_llm="scripted"
    )
    assert router
    hub = hub_registry.running_hubs().get(fake_feishu_mod.APP_ID)
    assert hub is not None, "the router's plugin acquired the hub"

    await _wait_connected(ws)
    await ws.send_event(_event("router hello", sender=U2, message_id="om_r1"))
    spawned = creature_id_for(fake_feishu_mod.APP_ID, f"p2p:{U2}")
    await _until(lambda: spawned in engine, what="router creature spawned")
    await _until(lambda: http.state.send_calls, what="router creature replied")
    assert (
        json.loads(http.state.send_calls[0]["body"]["content"])["text"]
        == "路由模式收到"
    )
    # the spawned creature works under feishu-bot/work/<app>/<handle>
    work_root = root / "feishu-bot" / "work"
    assert any(work_root.glob(f"{fake_feishu_mod.APP_ID}/*"))
    await engine.shutdown()
    await _until(
        lambda: not hub_registry.running_hubs().get(fake_feishu_mod.APP_ID),
        what="hub released",
    )


# all that running the package needs: no tests, no front-end tooling
RELEASE_FILES = (
    "kohaku.yaml",
    "kohaku_feishu",
    "creatures",
    "templates",
    "ui/index.js",
    "ui/style.css",
    "README.md",
    "LICENSE",
    "NOTICE",
    "docs",
    "pyproject.toml",
)


async def test_the_release_files_are_enough_to_answer_someone_new(world, tmp_path):
    release = tmp_path / "release"
    for name in RELEASE_FILES:
        source, target = PACKAGE_ROOT / name, release / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy(source, target)
    install_package(str(release), deps="never")

    world.script("msg-first")
    engine = world.engine()
    await engine.add_creature(
        "@kohaku-feishu-bot/creatures/feishu-router", is_privileged=True, fallback_llm="scripted"
    )
    await world.until(lambda: world.ws.connections >= 1, "connected")
    await world.say("msg-first", sender="ou_user10003")
    await world.replied("msg-first")
