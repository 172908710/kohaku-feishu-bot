"""The router's template is not offered in 「新对话」, and what 0.2.0
made goes on after the upgrade: the package installed with the old layout,
sessions made on it, then the same folder holding the new one.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kohakuterrarium.packages.install import install_package
from kohakuterrarium.serving.web import _resolve_config_dirs
from kohakuterrarium.studio.catalog.packages import scan

from kohaku_feishu.plugins import router as router_mod
from tests.integration.world import U1

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ROOT = Path(__file__).resolve().parents[2]
ROUTER = "@kohaku-feishu-bot/creatures/feishu-router"
TEMPLATE_WAS = "@kohaku-feishu-bot/creatures/feishu-chat"
TEMPLATE_IS = "@kohaku-feishu-bot/templates/feishu-chat"
U3 = "ou_user10003"


def lay_out(package: Path, *, as_0_2_0: bool) -> None:
    """Put the package's files into ``package``, as they are or as 0.2.0 had them."""
    for name in ("creatures", "templates"):
        shutil.rmtree(package / name, ignore_errors=True)
    package.mkdir(exist_ok=True)
    shutil.copy(ROOT / "kohaku.yaml", package / "kohaku.yaml")
    shutil.copytree(ROOT / "creatures", package / "creatures")
    moved = ROOT / "templates" / "feishu-chat"
    if not as_0_2_0:
        if moved.is_dir():
            shutil.copytree(moved, package / "templates" / "feishu-chat")
        return
    if moved.is_dir():
        shutil.copytree(moved, package / "creatures" / "feishu-chat")
    router = package / "creatures" / "feishu-router" / "config.yaml"
    text = router.read_text(encoding="utf-8").replace(TEMPLATE_IS, TEMPLATE_WAS)
    assert f'template: "{TEMPLATE_WAS}"' in text  # 0.2.0 named it in this file
    router.write_text(text, encoding="utf-8")


@pytest.fixture
def package(world, tmp_path, monkeypatch) -> Path:
    """The package as 0.2.0 installed it, in the test's own KT_CONFIG_DIR."""
    folder = tmp_path / "package"
    lay_out(folder, as_0_2_0=True)
    install_package(str(folder), editable=True, deps="never")
    return folder


def offered(monkeypatch, tmp_path) -> list[str]:
    """What 「新对话」 lists, the way KT's web server finds it at its start."""
    monkeypatch.chdir(tmp_path)  # it also looks in the folder it runs in
    monkeypatch.delenv("KT_CREATURES_DIRS", raising=False)
    monkeypatch.setattr(scan, "_creatures_cache", None)
    creatures, _ = _resolve_config_dirs()
    return sorted(c["name"] for c in scan.scan_creatures_in_dirs(scan.dedupe_dirs(creatures)))


async def start_router(world, engine) -> str:
    creature = await engine.add_creature(ROUTER, is_privileged=True, fallback_llm="scripted")
    await world.until(lambda: world.ws.connections >= 1, "connected")
    return creature.creature_id


def everything_shown_with(world, word: str) -> str:
    """All the model was given in the call that first held ``word``."""
    return next(str(call) for _, call in world.calls() if word in str(call))


async def used_0_2_0(world) -> Path:
    """A router started, U1 chatting, KT closed. The router's saved session."""
    world.script("msg-old")
    engine = world.engine()
    with pytest.MonkeyPatch.context() as then:
        then.setattr(router_mod, "_TEMPLATE_WAS", "")  # 0.2.0 took it as written
        await start_router(world, engine)
        await world.say("msg-old", sender=U1)
        await world.replied("msg-old")
        await world.shutdown(engine)
    (saved,) = (world.root / "sessions").glob("feishu-router*.kohakutr")
    return saved


async def goes_on(world) -> None:
    """The old chat still remembers, and someone new gets an AI."""
    await world.until(lambda: world.ws.connections >= 2, "connected again")
    await world.say("msg-again", sender=U1)
    await world.replied("msg-again")
    assert "msg-old" in everything_shown_with(world, "msg-again")
    await world.say("msg-new", sender=U3)
    await world.replied("msg-new")
    assert "msg-old" not in everything_shown_with(world, "msg-new")


def test_only_the_router_is_offered(package, monkeypatch, tmp_path):
    assert offered(monkeypatch, tmp_path) == ["feishu-chat", "feishu-router"]  # 0.2.0
    lay_out(package, as_0_2_0=False)
    assert offered(monkeypatch, tmp_path) == ["feishu-router"]


async def test_resuming_the_0_2_0_router_session(world, package):
    saved = await used_0_2_0(world)
    lay_out(package, as_0_2_0=False)
    assert not (package / "creatures" / "feishu-chat").exists()
    world.script("msg-again", "msg-new")
    engine = world.engine()
    await engine.adopt_session(str(saved), pwd=str(world.root))
    await goes_on(world)


async def test_resuming_a_chat_ai_started_by_hand_on_0_2_0(world, package):
    """0.2.0 offered the template too, so someone may have a session of it."""
    world.script("msg-old", "msg-again")
    engine = world.engine()
    chat = await engine.add_creature(TEMPLATE_WAS, fallback_llm="scripted")
    await chat.agent.inject_input("msg-old")
    await world.until(lambda: any("msg-old" in str(c) for _, c in world.calls()), "asked")
    await world.shutdown(engine)
    (saved,) = (world.root / "sessions").glob("*.kohakutr")

    lay_out(package, as_0_2_0=False)
    engine = world.engine()
    await engine.adopt_session(str(saved), pwd=str(world.root))
    (resumed,) = engine.list_creatures()
    await resumed.agent.inject_input("msg-again")
    await world.until(lambda: any("msg-again" in str(c) for _, c in world.calls()), "asked")
    assert "msg-old" in everything_shown_with(world, "msg-again")


async def test_a_new_router_session_after_the_upgrade(world, package):
    await used_0_2_0(world)
    lay_out(package, as_0_2_0=False)
    world.script("msg-again", "msg-new")
    await start_router(world, world.engine())
    await goes_on(world)
