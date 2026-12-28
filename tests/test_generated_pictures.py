"""Only pictures generated in the AI's own session can be sent to Feishu.

A real KT engine with a scripted model (:mod:`tests.chat_env`).
No image generation is switched on for this: the pictures are kept with KT's
own function, the one every picture a model makes goes through.
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

import pytest
from kohakuterrarium.core.tools.output import materialize_image_part
from kohakuterrarium.llm.message import ImagePart
from kohakuterrarium.studio.persistence.fork import fork_session_handler
from kohakuterrarium.terrarium import Terrarium

from tests import chat_env
from tests.chat_env import engine_in, say, until
from tests.test_local_access import AI, chat_ai, tries
from tests.test_tools import PNG

world = chat_env.world


def picture(label: str) -> bytes:
    return PNG + label.encode()


def digest_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def artifacts_of(agent) -> Path:
    """``<session>.artifacts``, without creating it."""
    saved = Path(agent.session_store.path)
    return saved.parent / f"{saved.stem}.artifacts"


def generate(agent, data: bytes, name: str = "call_1", *, at: int = 0) -> Path:
    """Keep a picture the way KT keeps one its model made."""
    url = "data:image/png;base64," + base64.b64encode(data).decode()
    materialize_image_part(
        ImagePart(url=url, source_name=name),
        agent.session_store,
        subdir="generated_images",
    )
    path = artifacts_of(agent) / "generated_images" / digest_of(data) / f"{name}.png"
    assert path.read_bytes() == data
    if at:
        os.utime(path, (at, at))
    return path


def put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def send(world, images) -> str:
    """The AI answers a message with ``feishu_send``: what it was told."""
    _offered, (told,) = await tries(world, ("feishu_send", {"images": images}))
    return told


async def resume(world, engine, saved: Path):
    await engine.adopt_session(str(saved), pwd=str(world.path / "work"))
    return engine.get_creature(AI).agent


class TestWhatCanBeSent:
    async def test_the_newest_and_the_one_before(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            generate(agent, picture("first"), at=1_000_000)
            generate(agent, picture("second"), "call_2", at=2_000_000)
            told = await send(world, ["latest", "latest.2"])
        finally:
            await engine.shutdown()
        assert world.api.uploads == [picture("second"), picture("first")], told

    async def test_nothing_generated_yet(self, world):
        engine = engine_in(world)
        try:
            await chat_ai(world, engine)
            put(world.path / "work" / "chart.png", picture("working folder"))
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert "NOT SENT" in told and "generated in this session" in told
        assert world.api.uploads == []

    async def test_not_one_somebody_posted_in_the_chat(self, world):
        engine = engine_in(world)
        try:
            await chat_ai(world, engine)
            world.turns.append("看到了")
            await say(world, kind="image", content={"image_key": "key_1"})
            await until(lambda: world.requests)
            seen = str(world.requests[0]["messages"])
            told = [await send(world, spec) for spec in ("latest", "m1.1")]
        finally:
            await engine.shutdown()
        assert "'type': 'image_url'" in seen  # the AI was handed the picture
        assert all("NOT SENT" in answer for answer in told), told
        assert world.api.uploads == [] and world.api.sent == []

    async def test_no_path_of_the_models_is_read(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            made = generate(agent, picture("made here"))
            chart = put(world.path / "work" / "chart.png", picture("working folder"))
            specs = [
                "chart.png",
                str(chart),
                "../work/chart.png",
                str(made),  # even its own picture is not named by a path
                f"generated_images/{made.parent.name}/{made.name}",
                "latest/../chart.png",
                "m1.1",  # a picture somebody posted in the chat
                "https://example.com/a.png",
                "latest.0",
                "latest.2",  # there is only one
            ]
            told = [await send(world, spec) for spec in specs]
        finally:
            await engine.shutdown()
        for spec, answer in zip(specs, told, strict=True):
            assert "NOT SENT" in answer, (spec, answer)
        assert world.api.uploads == [] and world.api.sent == []


class TestWhatOnlyLooksGenerated:
    async def test_another_sessions_picture(self, world):
        data = picture("someone else's")
        other = world.path / "sessions" / "other.artifacts" / "generated_images"
        put(other / digest_of(data) / "call_1.png", data)
        engine = engine_in(world)
        try:
            await chat_ai(world, engine)
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert "NOT SENT" in told and world.api.uploads == [], told

    async def test_a_copy_put_in_under_another_name(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            data = picture("copied in")
            root = artifacts_of(agent) / "generated_images"
            for folder in (root, root / "renamed", root / ("0" * 64)):
                put(folder / "cat.png", data)
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert "NOT SENT" in told and world.api.uploads == [], told

    async def test_one_whose_content_was_swapped(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            generate(agent, picture("as made")).write_bytes(picture("swapped in"))
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert "NOT SENT" in told and world.api.uploads == [], told

    async def test_a_hard_link(self, world):
        data = picture("somewhere else")
        outside = put(world.path / "work" / "secret.png", data)
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            folder = artifacts_of(agent) / "generated_images" / digest_of(data)
            folder.mkdir(parents=True)
            os.link(outside, folder / "call_1.png")
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert "NOT SENT" in told and world.api.uploads == [], told

    @pytest.mark.parametrize(
        "level", ["artifacts", "generated_images", "its folder", "the picture"]
    )
    async def test_a_link_leading_elsewhere(self, world, level):
        data = picture("elsewhere")
        parts = ("generated_images", digest_of(data), "call_1.png")
        # laid out as a session's own, so that only the link gives it away
        outside = world.path / "elsewhere" / "x.artifacts"
        put(outside.joinpath(*parts), data)
        depth = ["artifacts", "generated_images", "its folder", "the picture"].index(level)
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            link = artifacts_of(agent).joinpath(*parts[:depth])
            if link.is_dir():
                link.rmdir()  # KT made it, still empty
            link.parent.mkdir(parents=True, exist_ok=True)
            make_link(outside.joinpath(*parts[:depth]), link)
            assert artifacts_of(agent).joinpath(*parts).read_bytes() == data
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert "NOT SENT" in told and world.api.uploads == [], told


def make_link(target: Path, at: Path) -> None:
    """A junction for a folder on Windows, which needs no right; else a symlink."""
    if os.name == "nt" and target.is_dir():
        import _winapi

        _winapi.CreateJunction(str(target), str(at))
        return
    try:
        os.symlink(target, at, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("this account may not make symbolic links")


class TestLaterInTheSession:
    async def test_after_a_restart(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            generate(agent, picture("kept"))
            await tries(world, ("feishu_history", {}))
        finally:
            await engine.shutdown()
        (saved,) = (world.path / "sessions").glob("*.kohakutr")
        engine = engine_in(world)
        try:
            await resume(world, engine, saved)
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert world.api.uploads == [picture("kept")], told

    async def test_in_a_fork_of_the_session(self, world):
        engine = engine_in(world)
        try:
            agent = await chat_ai(world, engine)
            generate(agent, picture("before the fork"))
            await tries(world, ("feishu_history", {}))
            store = agent.session_store
            events = [event for _key, event in store.get_all_events()]
            forked = await fork_session_handler(
                Path(store.path),
                at_event_id=max(event.get("event_id", 0) for event in events),
                mutate_kind=None,
                mutate_args=None,
                name="fork",
                store=store,
            )
        finally:
            await engine.shutdown()
        engine = engine_in(world)
        try:
            agent = await resume(world, engine, Path(forked["path"]))
            assert Path(agent.session_store.path) == Path(forked["path"])
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert world.api.uploads == [picture("before the fork")], told

    async def test_an_ai_that_keeps_no_session(self, world):
        (world.path / "work").mkdir(exist_ok=True)
        engine = Terrarium(pwd=str(world.path / "work"))
        try:
            agent = await chat_ai(world, engine)
            assert agent.session_store is None
            told = await send(world, "latest")
        finally:
            await engine.shutdown()
        assert "NOT SENT" in told and "keeps no session" in told
        assert world.api.uploads == []
