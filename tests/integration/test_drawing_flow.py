"""From a Feishu message to the picture sent back, on a real engine.

The model is a stand-in that makes the tool calls a test lists, and the drawing
service is a fake HTTP server on this computer: no real picture is ever asked for.
"""

from __future__ import annotations

import asyncio
import base64
import io
import itertools
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import kohakuterrarium.bootstrap.agent_init as agent_init_mod
import kohakuterrarium.bootstrap.llm as bootstrap_llm_mod
import pytest
import yaml
from kohakuterrarium.llm.base import NativeToolCall
from kohakuterrarium.modules.output.widgets.service import WidgetMessage
from kohakuterrarium.studio.node.creature.asking import choose_for_one
from kohakuterrarium.testing.llm import ScriptedLLM
from PIL import Image

from kohaku_feishu import drawing
from kohaku_feishu.drawing import DrawingSettings
from tests.chat_env import refused
from tests.integration import test_journey as journey
from tests.integration.world import U1, U2, World, user_texts

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

KEY = "sk-flow-drawing-key-0123456789"
SLOW_S = 2.0
SEND = ("feishu_send", {"text": "给你", "images": ["latest"]})


def picture(colour: str) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), colour).save(out, "PNG")
    return out.getvalue()


@pytest.fixture(autouse=True)
def own_drawing_files(tmp_path, monkeypatch):
    """The switch one test turns on must not leak into another."""
    monkeypatch.setattr(drawing, "settings_path", lambda: tmp_path / "drawing.json")
    monkeypatch.setattr(drawing, "state_path", lambda: tmp_path / "drawing-state.json")


@pytest.fixture
def service():
    """Records what is asked; answers each request with the next picture."""
    asked: list[tuple[str, dict, str]] = []
    pictures = [picture("red"), picture("blue"), picture("green")]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            asked.append((self.path, body, self.headers["authorization"]))
            time.sleep(SLOW_S)  # a real picture takes far longer than a send
            data = base64.b64encode(pictures[len(asked) - 1]).decode()
            reply = json.dumps({"data": [{"b64_json": data}]}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", asked, pictures
    finally:
        server.shutdown()
        server.server_close()


class Model:
    """What the stand-in model does and what it was given."""

    def __init__(self):
        self.turns: dict[str, list[tuple[str, dict]]] = {}  # word -> tool calls
        self.offered: set[str] = set()
        self.given: list[list[dict]] = []
        self.endpoint: tuple | None = None

    def everything(self) -> str:
        return json.dumps(self.given, ensure_ascii=False)


@pytest.fixture
def model(world: World, monkeypatch):
    value = Model()
    ids = itertools.count()

    class Stand(ScriptedLLM):
        def __init__(self):
            super().__init__([""])
            self.last_tool_calls: list[NativeToolCall] = []
            self.queue: list[tuple[str, dict]] = []

        @property
        def image_endpoint(self):
            return value.endpoint

        async def chat(self, messages, *, stream=True, **kwargs):
            seen = self._normalize_messages(messages)
            value.given.append(seen)
            value.offered.update(tool.name for tool in kwargs.get("tools") or [])
            if seen[-1].get("role") == "user":
                (last,) = user_texts(seen[-1:])
                for word in [w for w in value.turns if w in last]:
                    self.queue = list(value.turns.pop(word))
            self.last_tool_calls = []
            if self.queue:
                name, args = self.queue.pop(0)
                self.last_tool_calls = [
                    NativeToolCall(
                        id=f"draw_{next(ids)}", name=name, arguments=json.dumps(args)
                    )
                ]
                yield ""
            else:
                yield "(done)"

    for module in (bootstrap_llm_mod, agent_init_mod):
        monkeypatch.setattr(module, "create_llm_provider", lambda *a, **k: Stand())
    return value


def _data_url(data: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode()


async def _until(predicate, what: str, timeout: float = 45.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{what} not reached in {timeout}s")


def cards(store) -> list[dict]:
    """What the session keeps of the cards that KT's page shows in the chat."""
    return [
        event
        for agent in store.load_meta()["agents"]
        for event in store.get_events(agent)
        if event.get("type") == "widget"
    ]


def drawn_for_the_page(store) -> list[str]:
    """The addresses of the pictures on those cards."""
    return [card["spec"]["root"]["src"] for card in cards(store)]


def assert_the_model_got_no_drawn_picture(model) -> None:
    said = [m for call in model.given for m in call if m.get("name") == "feishu_draw"]
    assert said and all(isinstance(m["content"], str) for m in said), said
    for word in ("generated_images", "/artifacts/", "kt.ui"):
        assert word not in model.everything()


def sent_pictures(world: World) -> list[bytes]:
    return list(world.http.state.image_uploads)


async def test_off_the_ai_neither_sees_nor_runs_it(world, service, model):
    drawing.save_settings(DrawingSettings(enabled=False))
    url, asked, _ = service
    model.endpoint = (url, KEY)
    model.turns = {"msg-one": [("feishu_draw", {"prompt": "a cat"})]}
    engine = world.engine()
    await world.add(engine, world.own_config())
    await world.say("msg-one")
    await _until(lambda: refused("feishu_draw", model.everything()), "the call refused")
    assert not asked
    # the prompt names it on a condition; the AI is not given the tool itself
    assert "feishu_send" in model.offered and "feishu_draw" not in model.offered


@pytest.mark.parametrize("switched_on", [False, True])
async def test_the_model_s_own_picture_tool_is_never_handed_to_it(
    world, monkeypatch, switched_on
):
    """A provider with a built-in image tool, which KT adds to the AI by itself."""
    drawing.save_settings(DrawingSettings(enabled=switched_on))
    handed: list[list[str]] = []

    class OwnPictures(ScriptedLLM):
        provider_name = "codex"
        provider_native_tools = frozenset({"image_gen"})
        last_tool_calls = ()

        async def chat(self, messages, *, stream=True, **kwargs):
            native = kwargs.get("provider_native_tools") or []
            handed.append([tool.tool_name for tool in native])
            yield "(done)"

    for module in (bootstrap_llm_mod, agent_init_mod):
        monkeypatch.setattr(module, "create_llm_provider", lambda *a, **k: OwnPictures([""]))
    engine = world.engine()
    creature = await world.add(engine, world.own_config())
    agent = engine.get_creature(creature).agent
    assert "image_gen" in agent.registry.list_tools()  # KT did add it
    await world.say("msg-one")
    await _until(lambda: handed, "the model asked")
    assert handed == [[]]


async def test_an_ai_that_asks_first_still_answers_by_itself(world, service, model):
    """Nobody sits at KT to say yes, and a chat must not wait for it."""
    url, _, pictures = service
    model.endpoint = (url, KEY)
    model.turns = {
        "msg-one": [("feishu_history", {}), ("feishu_draw", {"prompt": "a cat"}), SEND]
    }
    engine = world.engine()
    creature = await world.add(engine, world.own_config())
    told = await choose_for_one(  # what the page does when its owner picks "ask first"
        SimpleNamespace(engine=engine),
        creature_id=creature,
        choice="ask",
        settings={
            "ask": True,
            "options": {"gated_tools": [], "allowlist": [], "skip_unchanging": True},
        },
    )
    assert told["asks"] is True
    await world.say("msg-one")
    await _until(lambda: sent_pictures(world) == pictures[:1], "picture sent", 20.0)


async def test_a_picture_from_words_and_a_change_after_a_restart(
    world, service, model
):
    url, asked, pictures = service
    drawing.save_settings(DrawingSettings(enabled=True))
    model.endpoint = (url, KEY)
    model.turns = {"msg-one": [("feishu_draw", {"prompt": "a cat"}), SEND]}
    first = world.engine()
    creature = await world.add(first, world.own_config())
    await world.say("msg-one")
    await _until(lambda: sent_pictures(world) == pictures[:1], "picture sent")
    store = first.get_creature(creature).agent.session_store
    (shown,) = drawn_for_the_page(store)  # nobody has the page open
    relative = shown.partition("/artifacts/")[2]
    assert (store.artifacts_dir / relative).read_bytes() == pictures[0]
    assert "feishu_draw" in model.offered
    ((path, body, auth),) = asked
    assert path == "/v1/images/generations" and body["prompt"] == "a cat"
    assert auth == f"Bearer {KEY}"
    assert KEY not in model.everything()
    assert "Running in background" not in model.everything()
    # what Askers reads a held send's new messages from; the picture can be out
    # before the model is called with the send's result
    await _until(
        lambda: any(
            m.get("role") == "tool" and m.get("name") == "feishu_send"
            for call in model.given
            for m in call
        ),
        "the send's result given to the model",
    )
    assert_the_model_got_no_drawn_picture(model)
    await world.shutdown(first)

    model.turns = {
        "msg-two": [
            ("feishu_draw", {"prompt": "bluer", "based_on": "last_drawn"}),
            SEND,
        ]
    }
    (saved,) = (world.root / "sessions").glob("*.kohakutr")
    second = world.engine()
    connections = world.ws.connections
    await second.adopt_session(str(saved))
    await world.until(lambda: world.ws.connections > connections, "reconnected")
    (restored,) = second.list_creatures()
    (card,) = cards(restored.agent.session_store)
    assert card["spec"]["root"]["src"] == shown
    widgets = restored.agent.output_router.widgets
    assert not widgets.find(card["widget_id"]).closed
    # with the card, the page can neither wake the AI nor write to it
    message = WidgetMessage(card["widget_id"], "click", {"text": "hello"})
    assert widgets.submit_message(message) == "unknown"
    await world.say("msg-two")
    await _until(lambda: sent_pictures(world) == pictures[:2], "changed picture sent")
    path, body, _ = asked[1]
    assert path == "/v1/images/edits"
    assert body["images"] == [{"image_url": _data_url(pictures[0])}]
    assert_the_model_got_no_drawn_picture(model)  # nor from the resumed conversation


async def test_a_colleague_s_picture_is_changed_and_only_the_new_one_sent(
    world, service, model
):
    url, asked, pictures = service
    drawing.save_settings(DrawingSettings(enabled=True))
    model.endpoint = (url, KEY)
    theirs = picture("yellow")
    world.http.state.resources["img_theirs"] = theirs
    change = ("feishu_draw", {"prompt": "换成夜景", "based_on": "sent"})
    model.turns = {"msg-one": [change, SEND]}
    engine = world.engine()
    await world.add(engine, world.own_config())

    photo = journey._event("x", sender=U1, message_id="om_photo")
    photo["event"]["message"]["message_type"] = "image"
    photo["event"]["message"]["content"] = json.dumps({"image_key": "img_theirs"})
    await world.ws.send_event(photo)
    await _until(lambda: "[image m" in model.everything(), "the photo delivered")
    await world.say("msg-one")

    await _until(lambda: sent_pictures(world) == pictures[:1], "the new picture sent")
    ((path, body, _),) = asked
    assert path == "/v1/images/edits"
    assert body["images"] == [{"image_url": _data_url(theirs)}]
    assert theirs not in sent_pictures(world)


async def test_in_a_group_who_called_the_bot_is_read_from_the_real_delivery(
    world, service, model
):
    """The names come from the delivery text and the store, not from the AI."""
    url, asked, pictures = service
    drawing.save_settings(DrawingSettings(enabled=True))
    model.endpoint = (url, KEY)
    theirs = picture("yellow")
    world.http.state.resources["img_theirs"] = theirs
    change = ("feishu_draw", {"prompt": "换成夜景", "based_on": "sent"})
    model.turns = {"msg-one": [change, SEND]}
    world._settings().allow_chat(journey.G1)
    world._settings().set_store_unmentioned(True)
    config = yaml.safe_load(world.own_config().read_text(encoding="utf-8"))
    (feed,) = [t for t in config["triggers"] if t["name"] == "feishu_feed"]
    feed["conversations"] = [f"group:{journey.G1}"]
    path = world.root / "own" / "group.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    engine = world.engine()
    await world.add(engine, path)

    def group_event(word, sender, message_id, **kwargs):
        return journey._event(
            word, chat_type="group", sender=sender, message_id=message_id, **kwargs
        )

    # a photo without an @, then another person's, then the first one asks
    for sender, key, message_id in ((U1, "img_theirs", "om_p1"), (U2, "img_b", "om_p2")):
        photo = group_event("x", sender, message_id, mentions_bot=False)
        photo["event"]["message"]["message_type"] = "image"
        photo["event"]["message"]["content"] = json.dumps({"image_key": key})
        await world.ws.send_event(photo)
    await asyncio.sleep(1.0)
    await world.ws.send_event(group_event("msg-one", U1, "om_ask"))

    await _until(lambda: sent_pictures(world) == pictures[:1], "the new picture sent")
    ((_, body, _),) = asked
    assert body["images"] == [{"image_url": _data_url(theirs)}]
