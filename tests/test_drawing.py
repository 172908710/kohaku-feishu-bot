# ruff: noqa: RUF001
"""feishu_draw: the holes that must stay shut (no real picture is ever made)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from kohakuterrarium.builtins.kt_ui.spec import validate_spec
from kohakuterrarium.llm.codex.image import client as kt_images
from kohakuterrarium.llm.codex.image.client import IMAGE_MODEL, CodexImageClient
from kohakuterrarium.modules.tool.base import ExecutionMode
from PIL import Image, UnidentifiedImageError

from kohaku_feishu import drawing
from kohaku_feishu.drawing import Askers, DrawingSettings, FeishuDrawTool
from kohaku_feishu.errors import ApiError
from kohaku_feishu.pictures import generated_picture
from kohaku_feishu.plugins.guard import FeishuGuardPlugin, PluginBlockError
from kohaku_feishu.trigger import cleared_key

ALICE, BOB = "ou_alice0000001", "ou_bob00000001"
KEY = "sk-secret-drawing-key-0123456789"
URL = "https://pictures.example.invalid/v1"
P2P, GROUP = f"p2p:{ALICE}", "group:oc_1"


def picture(colour: str = "red", fmt: str = "PNG", size=(8, 8)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, fmt)
    return out.getvalue()


def data_url(data: bytes, mime: str = "png") -> str:
    return f"data:image/{mime};base64,{base64.b64encode(data).decode()}"


class Server:
    """The drawing service: records requests, answers as told."""

    def __init__(self):
        self.requests: list[tuple[str, dict, str]] = []
        self.answers: list = []
        self.made = 0
        self.gate: asyncio.Event | None = None
        self.asked = asyncio.Event()  # set once a request has arrived

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            (str(request.url), json.loads(request.content), request.headers["authorization"])
        )
        self.asked.set()
        if self.gate is not None:
            await self.gate.wait()
        self.made += 1
        new = picture((self.made * 7 % 256, 9, 9))
        answer = self.answers.pop(0) if self.answers else new
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        data = base64.b64encode(answer).decode()
        return httpx.Response(200, json={"data": [{"b64_json": data}]})

    def references(self) -> list[str]:
        return [image["image_url"] for image in self.requests[-1][1].get("images", [])]


class Session:
    """The part of a session store the tool needs, laid out as KT does."""

    def __init__(self, root: Path, session_id: str = "s1"):
        self.artifacts_dir = root / f"{session_id}.artifacts"
        self.meta = {"session_id": session_id, "created_at": "2026-12-25T00:00:00"}

    def write_artifact(self, filename: str, data: bytes) -> Path:
        path = self.artifacts_dir / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class Chat:
    """One conversation as the bot's computer keeps it, and Feishu's downloads."""

    def __init__(self, cid: str = P2P):
        self.cid = cid
        self.messages: dict[int, dict] = {}
        self.pictures: dict[tuple[str, str], bytes] = {}
        self.state: dict[str, int] = {}
        self.downloads: list[str] = []
        self.broken = False

    def add(self, seq, author=ALICE, *, images=(), direct=True, parent="", self_=False):
        keys = []
        for index, data in enumerate(images):
            key = f"img_{seq}_{index}"
            self.pictures[(f"om_{seq}", key)] = data
            keys.append(key)
        self.messages[seq] = {
            "seq": seq,
            "conv": self.cid,
            "message_id": f"om_{seq}",
            "author": author,
            "images": keys,
            "direct": direct,
            "self": self_,
            "parent_id": f"om_{parent}" if parent else "",
        }

    # the store
    def get(self, cid, seq):
        return self.messages.get(seq) if cid == self.cid else None

    def range(self, cid, after, upto=None):
        return [m for s, m in sorted(self.messages.items()) if after < s <= upto]

    def recent(self, cid, limit, before=None):
        top = max(self.messages, default=0) if before is None else before - 1
        return self.range(cid, top - limit, top)[::-1]

    def head(self, cid):
        return max(self.messages, default=0)

    def find(self, message_id):
        seq = int(message_id.split("_")[1])
        return (self.cid, seq) if seq in self.messages else None

    def get_state(self, name, default=None):
        return self.state.get(name, default)

    def cursor(self, subscriber, cid):
        return max(self.messages, default=0)

    def resolve_handle(self, handle):
        return self.cid if handle == "g_x" else None

    # the Feishu API
    async def download_resource(self, message_id, key, **kwargs):
        self.downloads.append(key)
        if self.broken:
            raise ApiError(234038, "restricted", "download_resource", "restricted")
        return self.pictures[(message_id, key)]


def feed_of(chat: Chat, *, selection=None, blocked="", allowed=True, serves=True):
    hub = SimpleNamespace(store=chat, api=chat, app_id="cli_app")
    return SimpleNamespace(
        hub=hub,
        subscriber="sub",
        _selection=lambda: chat.cid if selection is None else selection,
        blocked_reason=lambda: blocked,
        _on_allow_list=lambda c: allowed,
        serves=lambda c: serves,
    )


@pytest.fixture
def server(monkeypatch):
    value = Server()
    monkeypatch.setattr(
        drawing,
        "_client",
        lambda base_url, api_key: CodexImageClient(
            base_url=base_url, api_key=api_key, transport=httpx.MockTransport(value.handle)
        ),
    )
    return value


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(drawing, "settings_path", lambda: tmp_path / "cfg" / "drawing.json")
    monkeypatch.setattr(drawing, "state_path", lambda: tmp_path / "cfg" / "drawing-state.json")
    drawing.save_settings(DrawingSettings(enabled=True))
    return tmp_path


class Page:
    """KT's page as a tool reaches it: the cards that were put into the chat."""

    def __init__(self):
        self.cards: list[tuple[str, dict, dict]] = []
        self.broken = False

    async def open(self, renderer, spec, **options):
        if self.broken:
            raise RuntimeError("no page")
        self.cards.append((renderer, spec, options))


class Turn:
    """A tool in one AI's turn: the messages it was shown so far."""

    def __init__(self, tmp_path, monkeypatch, *, chat=None, session=None, endpoint=(URL, KEY)):
        self.chat = chat or Chat()
        if chat is None:
            self.chat.add(1)
        self.session = session or Session(tmp_path)
        self.askers = Askers()
        self.askers.seen = set(self.chat.messages)
        self.tool = FeishuDrawTool(self.askers)
        agent = SimpleNamespace(
            llm=SimpleNamespace(image_endpoint=endpoint), session_store=self.session
        )
        self.page = Page()
        self.context = SimpleNamespace(agent=agent, widgets=self.page)
        monkeypatch.setattr(drawing, "feeds_of", lambda agent_: [feed_of(self.chat)])

    async def draw(self, **args):
        args.setdefault("prompt", "一只猫")
        return await self.tool.execute(args, context=self.context)


# ── the parameters ──────────────────────────────────────────────


def test_the_three_parameters():
    schema = FeishuDrawTool(Askers()).get_parameters_schema()
    assert sorted(schema["properties"]) == ["based_on", "message", "prompt"]
    assert schema["properties"]["based_on"]["enum"] == ["nothing", "sent", "last_drawn"]
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize(
    "extra",
    [
        {"referenced_image_paths": ["C:/secret.png"]},
        {"image_url": "https://example.invalid/a.png"},
        {"path": "../a.png"},
        {"num_last_images_to_include": 1},
        {"model": "other"},
        {"quality": "max"},
        {"change_last": True},
        {"message": "m1"},  # only goes with based_on=sent
        {"based_on": "file"},
        {"based_on": "sent", "message": "C:/secret.png"},
        {"based_on": "sent", "message": "https://example.invalid/a.png"},
        {"based_on": "sent", "message": "om_1"},
        {"based_on": "sent", "message": 1},
        {"prompt": ""},
        {"prompt": 3},
    ],
)
async def test_any_other_parameter_refuses_the_whole_call(tmp_path, monkeypatch, server, extra):
    turn = Turn(tmp_path, monkeypatch)
    turn.chat.add(1, images=[picture()])
    assert (await turn.draw(**extra)).error
    assert not server.requests and not turn.chat.downloads


# ── drawing from words ──────────────────────────────────────────


async def test_a_picture_is_saved_where_feishu_send_looks(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [picture("blue")]
    result = await turn.draw(prompt="一只橘猫")
    assert not result.error and "latest" in result.output
    assert generated_picture(turn.session, "latest") == picture("blue")
    ((url, body, auth),) = server.requests
    assert url == f"{URL}/images/generations" and auth == f"Bearer {KEY}"
    assert body["prompt"] == "一只橘猫" and "images" not in body
    assert body["model"] == IMAGE_MODEL
    assert KEY not in str(result.output) + str(result.metadata)


async def test_the_picture_is_a_card_on_kt_s_page(tmp_path, monkeypatch, server):
    """For whoever opens the chat there, now or later; what the model is told stays text."""
    turn = Turn(tmp_path, monkeypatch)
    result = await turn.draw()
    assert isinstance(result.output, str) and "artifacts" not in result.output
    (saved,) = turn.session.artifacts_dir.rglob("*.*")
    where = saved.relative_to(turn.session.artifacts_dir).as_posix()
    ((renderer, spec, options),) = turn.page.cards
    assert renderer == "kt.ui"
    assert spec["root"]["src"] == f"/api/sessions/s1/artifacts/{where}"
    assert validate_spec(spec)
    # kept when nobody has the page open; nothing on it can write to the AI
    assert options["unseen"] is True and options["interactive"] is False


async def test_a_call_that_draws_nothing_puts_no_card(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [b"<html>login</html>"]
    assert (await turn.draw()).error
    assert not turn.page.cards


async def test_a_stop_while_the_card_is_put_does_not_claim_the_picture_is_gone(
    tmp_path, monkeypatch, server
):
    """It is kept by then, so 「停」 must not say that a drawing was given up."""
    turn = Turn(tmp_path, monkeypatch)
    answers = []

    async def stopped_meanwhile(renderer, spec, **options):
        answers.append(drawing.stop_drawing(turn.context.agent))

    turn.page.open = stopped_meanwhile
    assert not (await turn.draw()).error
    assert answers == [None]
    assert generated_picture(turn.session, "latest")


async def test_a_picture_that_cannot_be_shown_there_is_still_made(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    turn.page.broken = True
    server.answers = [picture()]
    result = await turn.draw()
    assert not result.error and "latest" in result.output
    assert generated_picture(turn.session, "latest") == picture()
    turn.context.widgets = None  # an AI without a page
    turn.chat.add(2)
    assert not (await turn.draw()).error


async def test_every_picture_is_a_new_file(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    await turn.draw()
    await turn.draw()
    assert len(list(turn.session.artifacts_dir.rglob("*.png"))) == 2


async def test_no_daily_limit(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    for _ in range(15):
        assert not (await turn.draw()).error


@pytest.mark.parametrize(
    "endpoint", [(None, None), (URL, None), (None, KEY), ("", KEY), (URL, ""), None]
)
async def test_without_its_own_address_and_key_nothing_is_asked(
    tmp_path, monkeypatch, server, endpoint
):
    """Never the ChatGPT login: the client falls back to it when a key is missing."""
    turn = Turn(tmp_path, monkeypatch, endpoint=endpoint)
    result = await turn.draw()
    assert result.error and "画不了" in result.error and not server.requests


@pytest.mark.parametrize(
    "answer",
    [
        b"<html>login</html>",
        b"",
        b"\x89PNG\r\n\x1a\nnot really",
        picture(fmt="BMP"),
        picture() + b"0" * (10 * 1024 * 1024),
    ],
    ids=["html", "empty", "broken", "bmp", "huge"],
)
async def test_what_is_not_a_usable_picture_is_refused(tmp_path, monkeypatch, server, answer):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [answer]
    assert (await turn.draw()).error
    assert not list(turn.session.artifacts_dir.rglob("*.*"))


# ── changing what a colleague sent ──────────────────────────────


async def test_the_picture_in_the_message_that_asked(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture("red")])
    turn.askers.seen = set()
    turn.chat.add(2, images=[picture("blue"), picture("green")])
    turn.askers.seen = {2}
    assert not (await turn.draw(based_on="sent", prompt="换成夜景")).error
    assert server.requests[-1][0] == f"{URL}/images/edits"
    assert server.references() == [data_url(picture("blue")), data_url(picture("green"))]


async def test_then_the_picture_it_quotes(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture("red")])
    turn.chat.add(2, images=[picture("blue")])
    turn.chat.add(3, parent=1)
    turn.askers.seen = {3}
    assert not (await turn.draw(based_on="sent")).error
    assert server.references() == [data_url(picture("red"))]


async def test_else_the_latest_that_person_sent(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat(GROUP))
    turn.chat.add(1, images=[picture("red")], direct=False)
    turn.chat.add(2, images=[picture("blue")], direct=False)
    turn.chat.add(3, BOB, images=[picture("green")], direct=False)
    turn.chat.add(4)  # "@bot 把背景换成蓝色"
    turn.askers.seen = {4}
    assert not (await turn.draw(based_on="sent")).error
    assert server.references() == [data_url(picture("blue"))]


async def test_a_message_named_by_its_number(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat(GROUP))
    turn.chat.add(1, BOB, images=[picture("green")], direct=False)
    turn.chat.add(2, images=[picture("red")])
    turn.chat.add(3)
    turn.askers.seen = {3}
    for named in ("m1", "m1.1"):
        assert not (await turn.draw(based_on="sent", message=named)).error
        assert server.references() == [data_url(picture("green"))]


@pytest.mark.parametrize("named", ["m9", "m2", "m3", "m5"])
async def test_a_number_that_is_no_received_picture(tmp_path, monkeypatch, server, named):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture()])
    turn.chat.add(2)  # no picture
    turn.chat.add(3, images=[picture()], self_=True)  # the bot's own
    turn.chat.add(4)
    turn.askers.seen = {2, 4}
    turn.chat.add(5, images=[picture()])  # arrived, but the AI has not been shown it
    assert (await turn.draw(based_on="sent", message=named)).error
    assert not server.requests


async def test_five_at_most(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    colours = [picture((n * 30, 0, 0)) for n in range(7)]
    turn.chat.add(1, images=colours)
    turn.askers.seen = {1}
    assert not (await turn.draw(based_on="sent")).error
    assert server.references() == [data_url(c) for c in colours[-5:]]


def test_no_more_references_than_kt_s_client_takes_for_one_edit():
    """With more, KT's client refuses before it sends, and the person would be told
    of a service that may have charged them."""
    most = getattr(kt_images, "MAX_EDIT_IMAGES", None)
    if most is None:  # a KT that names it otherwise: the test above still sends five
        pytest.skip("this KT does not say how many it takes")
    assert drawing.MAX_REFERENCES <= most


async def test_nothing_was_sent(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    result = await turn.draw(based_on="sent")
    assert result.error and "发" in result.error and not server.requests


async def test_before_a_new_conversation_only_what_is_quoted(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture("red")])
    turn.chat.add(2)  # 新对话
    turn.chat.state[cleared_key(P2P)] = 2
    turn.chat.add(3)
    turn.askers.seen = {3}
    assert (await turn.draw(based_on="sent")).error
    assert (await turn.draw(based_on="sent", message="m1")).error
    assert not server.requests
    turn.chat.add(4, parent=1)
    turn.askers.seen = {4}
    assert not (await turn.draw(based_on="sent")).error
    assert server.references() == [data_url(picture("red"))]


@pytest.mark.parametrize("problem", ["not a picture", "bmp", "no permission"])
async def test_a_reference_that_cannot_be_used(tmp_path, monkeypatch, server, problem):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    data = {"not a picture": b"MZ\x90\x00", "bmp": picture(fmt="BMP")}.get(problem, picture())
    turn.chat.add(1, images=[data])
    turn.chat.broken = problem == "no permission"
    turn.askers.seen = {1}
    assert (await turn.draw(based_on="sent")).error and not server.requests


async def test_a_large_photo_is_scaled_and_turned_upright(tmp_path, monkeypatch, server):
    out = io.BytesIO()
    photo = Image.new("RGB", (4000, 1000), "red")
    exif = photo.getexif()
    exif[0x0112] = 6  # the camera was held upright
    photo.save(out, "JPEG", exif=exif)
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[out.getvalue()])
    turn.askers.seen = {1}
    assert not (await turn.draw(based_on="sent")).error
    (url,) = server.references()
    sent = Image.open(io.BytesIO(base64.b64decode(url.partition(",")[2])))
    assert sent.size == (512, 2048)


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP", "GIF"])
async def test_the_original_never_comes_back(tmp_path, monkeypatch, server, fmt):
    """Handed back unchanged it would be sendable as something drawn here."""
    original = picture("red", fmt)
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[original])
    turn.askers.seen = {1}
    server.answers = [original]
    result = await turn.draw(based_on="sent")
    assert result.error and "原样" in result.error
    assert not list(turn.session.artifacts_dir.rglob("*.*"))


async def test_the_reference_as_it_was_sent_is_not_a_drawing_either(
    tmp_path, monkeypatch, server
):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture(size=(3000, 100))])
    turn.askers.seen = {1}

    async def echo(request):
        url = json.loads(request.content)["images"][0]["image_url"]
        payload = {"data": [{"b64_json": url.partition(",")[2]}]}
        return httpx.Response(200, json=payload)

    server.handle = echo
    monkeypatch.setattr(
        drawing,
        "_client",
        lambda u, k: CodexImageClient(base_url=u, api_key=k, transport=httpx.MockTransport(echo)),
    )
    result = await turn.draw(based_on="sent")
    assert result.error and "原样" in result.error


async def test_one_picture_of_a_message_by_its_number(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture("red"), picture("blue")])
    turn.askers.seen = {1}
    assert not (await turn.draw(based_on="sent", message="m1.2")).error
    assert server.references() == [data_url(picture("blue"))]
    assert (await turn.draw(based_on="sent", message="m1.3")).error


async def test_a_quoted_picture_wins_over_older_ones_of_the_same_delivery(
    tmp_path, monkeypatch, server
):
    """Unread chat arrives together with the request that quotes one picture."""
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture("red")])
    turn.chat.add(2, images=[picture("blue")])
    turn.chat.add(3, parent=1)
    turn.askers.seen = {2, 3}
    assert not (await turn.draw(based_on="sent")).error
    assert server.references() == [data_url(picture("red"))]


async def test_in_a_group_only_what_called_the_bot_is_this_turn(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat(GROUP))
    turn.chat.add(1, images=[picture("red")], direct=False)  # talk among themselves
    turn.chat.add(2, images=[picture("blue")])  # "@bot change this"
    turn.chat.add(3, images=[picture("green")], direct=False)
    turn.askers.seen = {1, 2, 3}
    assert not (await turn.draw(based_on="sent")).error
    assert server.references() == [data_url(picture("blue"))]


async def test_a_huge_picture_is_not_decoded(tmp_path, monkeypatch, server):
    out = io.BytesIO()
    Image.new("1", (12000, 12000)).save(out, "PNG")
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[out.getvalue()])
    turn.askers.seen = {1}
    assert (await turn.draw(based_on="sent")).error and not server.requests


@pytest.mark.parametrize("fmt", ["BMP", "TIFF", "PPM", "EPS"])
def test_a_picture_in_any_other_format_is_not_opened_at_all(fmt):
    # PIL reads dozens of formats, EPS with a program of its own (Ghostscript)
    with pytest.raises(UnidentifiedImageError):
        drawing._format_of(picture(fmt=fmt))


def test_both_places_that_open_a_picture_name_the_four_formats(monkeypatch):
    named, real = [], Image.open

    def opened(fp, mode="r", formats=None):
        named.append(formats)
        return real(fp, mode, formats)

    monkeypatch.setattr(Image, "open", opened)
    drawing._as_reference(picture())
    assert named == [("PNG", "JPEG", "WEBP", "GIF")] * 2


async def test_a_cut_off_picture_from_the_service_is_not_one(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [picture("red", "JPEG", (64, 64))[:-40]]
    assert (await turn.draw()).error
    assert not list(turn.session.artifacts_dir.rglob("*.*"))


async def test_only_the_ai_that_serves_the_chat_draws(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    monkeypatch.setattr(drawing, "feeds_of", lambda agent: [feed_of(turn.chat, serves=False)])
    assert (await turn.draw()).error and not server.requests


# ── changing the last picture drawn here ────────────────────────


async def test_last_drawn_sends_the_last_picture_this_tool_made(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [picture("red"), picture("blue"), picture("green")]
    await turn.draw()
    await turn.draw()
    assert not (await turn.draw(based_on="last_drawn")).error
    assert server.requests[-1][0] == f"{URL}/images/edits"
    assert server.references() == [data_url(picture("blue"))]


async def test_nothing_drawn_yet(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    # a picture someone else put there
    turn.session.write_artifact("generated_images/" + "a" * 64 + "/x.png", picture())
    assert (await turn.draw(based_on="last_drawn")).error and not server.requests


async def test_the_record_survives_a_restart(tmp_path, monkeypatch, server):
    await Turn(tmp_path, monkeypatch).draw()
    again = Turn(tmp_path, monkeypatch)
    assert not (await again.draw(based_on="last_drawn")).error
    assert server.requests[-1][0].endswith("/images/edits")


@pytest.mark.parametrize("other", ["another session", "a fork", "same name, new session"])
async def test_another_session_has_nothing_to_change(tmp_path, monkeypatch, server, other):
    turn = Turn(tmp_path, monkeypatch)
    await turn.draw()
    if other == "another session":
        theirs = Session(tmp_path, "s2")
    elif other == "a fork":
        theirs = Session(tmp_path, "s1-fork")
        theirs.artifacts_dir.mkdir()
        os.rename(
            turn.session.artifacts_dir / "generated_images",
            theirs.artifacts_dir / "generated_images",
        )
    else:
        theirs = Session(tmp_path)
        theirs.meta["created_at"] = "2026-12-26T00:00:00"
    again = Turn(tmp_path, monkeypatch, session=theirs)
    assert (await again.draw(based_on="last_drawn")).error
    assert len(server.requests) == 1


@pytest.mark.parametrize("how", ["changed", "removed", "hard link", "outside"])
async def test_a_picture_that_is_not_the_recorded_one_is_refused(
    tmp_path, monkeypatch, server, how
):
    turn = Turn(tmp_path, monkeypatch)
    await turn.draw()
    (made,) = turn.session.artifacts_dir.rglob("*.png")
    if how == "changed":
        made.write_bytes(picture("blue"))
    elif how == "removed":
        made.unlink()
    elif how == "hard link":
        os.link(made, tmp_path / "second-name.png")
    else:  # the record is edited to point elsewhere at a file with the same content
        outside = tmp_path / "workspace" / "w.png"
        outside.parent.mkdir()
        outside.write_bytes(made.read_bytes())
        state = json.loads(drawing.state_path().read_text(encoding="utf-8"))
        (entry,) = state["pictures"].values()
        entry["file"] = "../workspace/w.png"
        drawing.state_path().write_text(json.dumps(state), encoding="utf-8")
    assert (await turn.draw(based_on="last_drawn")).error
    assert len(server.requests) == 1


async def test_a_linked_folder_is_not_followed(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    await turn.draw()
    real = tmp_path / "moved"
    os.rename(turn.session.artifacts_dir / "generated_images", real)
    try:
        os.symlink(real, turn.session.artifacts_dir / "generated_images", True)
    except OSError:
        pytest.skip("this account may not create symbolic links")
    assert (await turn.draw(based_on="last_drawn")).error
    assert len(server.requests) == 1


# ── one at a time, never twice ──────────────────────────────────


async def test_one_at_a_time_per_person(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    server.gate = asyncio.Event()
    first = asyncio.create_task(turn.draw())
    await server.asked.wait()
    second = await asyncio.wait_for(turn.draw(), 5)
    assert second.error and len(server.requests) == 1
    server.gate.set()
    assert not (await first).error
    assert not (await turn.draw()).error


async def test_after_a_failure_the_ai_cannot_try_again_by_itself(
    tmp_path, monkeypatch, server
):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [httpx.ReadTimeout("silent")]
    assert (await turn.draw()).error
    assert (await turn.draw()).error and len(server.requests) == 1
    turn.chat.add(2)  # they ask again
    turn.askers.seen.add(2)
    assert not (await turn.draw()).error


async def test_nor_in_a_later_turn_that_nobody_asked_for(tmp_path, monkeypatch, server):
    """A drawing that ran on after its turn ends reports its failure in a new one."""
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [httpx.ReadTimeout("silent")]
    assert (await turn.draw()).error
    turn.askers.end_turn()
    assert (await turn.draw()).error and len(server.requests) == 1
    turn.chat.add(2)
    turn.askers.seen = {2}
    assert not (await turn.draw()).error


def test_the_turn_waits_for_the_picture():
    """KT runs a tool in the background unless it says otherwise; a send right
    after would then find no picture."""
    assert FeishuDrawTool(Askers()).execution_mode == ExecutionMode.DIRECT


async def test_an_interrupted_drawing_does_not_stay_busy(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    server.gate = asyncio.Event()
    task = asyncio.create_task(turn.draw())
    await server.asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    server.gate = None
    turn.chat.add(2)
    turn.askers.seen.add(2)
    assert not (await turn.draw()).error


@pytest.mark.parametrize("content", [b"{", b"[]", b'{"pictures": 3}'])
async def test_a_broken_record_loses_only_the_last_picture(
    tmp_path, monkeypatch, server, content
):
    turn = Turn(tmp_path, monkeypatch)
    drawing.state_path().parent.mkdir(parents=True, exist_ok=True)
    drawing.state_path().write_bytes(content)
    assert (await turn.draw(based_on="last_drawn")).error
    assert not (await turn.draw()).error
    assert not (await turn.draw(based_on="last_drawn")).error


# ── after money may have been spent ─────────────────────────────


async def test_messages_that_arrived_while_drawing_do_not_allow_a_retry(
    tmp_path, monkeypatch, server
):
    turn = Turn(tmp_path, monkeypatch)
    server.gate = asyncio.Event()
    server.answers = [httpx.ReadTimeout("silent")]
    task = asyncio.create_task(turn.draw())
    await server.asked.wait()
    turn.chat.add(2)  # "done yet" while it is being drawn
    server.gate.set()
    assert (await task).error
    turn.askers.seen.add(2)  # the AI is shown it after the failure
    assert (await asyncio.wait_for(turn.draw(), 5)).error and len(server.requests) == 1
    turn.chat.add(3)  # said after the failure
    turn.askers.seen.add(3)
    assert not (await turn.draw()).error


@pytest.mark.parametrize("where", ["writing the file", "writing the record"])
async def test_a_picture_that_cannot_be_kept(tmp_path, monkeypatch, server, where):
    turn = Turn(tmp_path, monkeypatch)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    if where == "writing the file":
        turn.session.write_artifact = full
    else:
        monkeypatch.setattr(drawing, "_update", full)
    result = await turn.draw()
    assert result.error and "收费" in result.error
    assert not list(turn.session.artifacts_dir.rglob("*.png"))  # nothing sendable is left
    assert (await turn.draw()).error and len(server.requests) == 1


async def test_an_interrupted_drawing_counts_as_a_failed_one(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    server.gate = asyncio.Event()
    task = asyncio.create_task(turn.draw())
    await server.asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    server.gate = None
    assert (await turn.draw()).error and len(server.requests) == 1


async def test_stop_gives_up_the_drawing_under_way(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    agent = turn.context.agent
    assert drawing.stop_drawing(agent) is None  # nothing is being drawn
    server.gate = asyncio.Event()
    task = asyncio.create_task(turn.draw())
    await server.asked.wait()
    assert drawing.stop_drawing(agent) is True  # a request had gone out
    result = await asyncio.wait_for(task, 5)
    assert result.error and "可能已经用掉额度" in result.error
    assert not list(turn.session.artifacts_dir.rglob("*.*"))
    assert drawing.stop_drawing(agent) is None


async def test_stop_before_anything_has_gone_out(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch, chat=Chat())
    turn.chat.add(1, images=[picture()])
    turn.askers.seen = {1}
    fetching, go_on = asyncio.Event(), asyncio.Event()

    async def slow(message_id, key, **kwargs):
        fetching.set()
        await go_on.wait()
        return picture()

    turn.chat.download_resource = slow
    task = asyncio.create_task(turn.draw(based_on="sent"))
    await fetching.wait()
    assert drawing.stop_drawing(turn.context.agent) is False  # not sent: nothing charged
    go_on.set()
    result = await asyncio.wait_for(task, 5)
    assert "还没有发给画图服务" in result.error and not server.requests


async def test_stop_after_the_answer_came_in_keeps_nothing(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    real = drawing._picture_of

    def stopped_meanwhile(parts):
        drawing.stop_drawing(turn.context.agent)
        return real(parts)

    monkeypatch.setattr(drawing, "_picture_of", stopped_meanwhile)
    result = await turn.draw()
    assert "可能已经用掉额度" in result.error
    assert not list(turn.session.artifacts_dir.rglob("*.*"))


# ── what a failure says ─────────────────────────────────────────


def refusal(status: int, message: str = "no") -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": f"{message} {URL} {KEY}"}})


@pytest.mark.parametrize(
    "answer, says",
    [
        (refusal(403), "画图还没开通，请联系管理员"),
        (refusal(404), "没有画图接口"),
        (refusal(401), "密钥"),
        (refusal(402), "余额"),
        (refusal(429, "insufficient_quota"), "余额"),
        (refusal(429, "slow down"), "过一会儿"),
        (refusal(400, "content policy"), "换个说法"),
        (httpx.ConnectError(f"cannot reach {URL}"), "连不上"),
        (httpx.ConnectTimeout(f"cannot reach {URL}"), "连不上"),
        (httpx.ReadTimeout(f"silent {URL}"), "没回应"),
        (httpx.RemoteProtocolError(f"cut {URL}"), "没回应"),
        (refusal(500), "出错"),
        (refusal(504), "出错"),
    ],
)
async def test_failures(tmp_path, monkeypatch, server, caplog, answer, says):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [answer]
    with caplog.at_level(logging.DEBUG, logger="kohaku_feishu"):
        result = await turn.draw()
    assert result.error and says in result.error
    assert len(server.requests) == 1  # never retried
    failure = drawing.last_failure()
    assert failure and failure["reason"]
    said = result.error + json.dumps(failure, ensure_ascii=False) + caplog.text
    ours = drawing.state_path().read_text(encoding="utf-8")
    for secret in (KEY, "pictures.example.invalid"):
        assert secret not in said and secret not in ours


async def test_a_refused_key_tells_the_administrator_where_to_open_it(
    tmp_path, monkeypatch, server
):
    turn = Turn(tmp_path, monkeypatch)
    server.answers = [refusal(403)]
    await turn.draw()
    reason = drawing.last_failure()["reason"]
    for step in ("中转站后台", "分组", "图片生成计费", "允许当前分组生图"):
        assert step in reason


# ── the switch ──────────────────────────────────────────────────


def test_on_until_someone_turns_it_off(tmp_path, monkeypatch):
    monkeypatch.setattr(drawing, "settings_path", lambda: tmp_path / "none.json")
    assert drawing.load_settings() == DrawingSettings(enabled=True)


def test_switched_off_by_an_earlier_version_stays_off():
    drawing.settings_path().write_text('{"enabled": false}', encoding="utf-8")
    assert drawing.load_settings().enabled is False


def test_a_setting_that_cannot_be_opened_is_off(tmp_path, monkeypatch):
    monkeypatch.setattr(drawing, "settings_path", lambda: tmp_path)  # a folder
    assert drawing.load_settings().enabled is False


@pytest.mark.parametrize(
    "content",
    [b"{", b"[]", b"{}", b"", b'{"enabled": "true"}', b'{"enabled": 1}', b"\xff\xfe"],
)
def test_an_unreadable_setting_is_off(content):
    drawing.settings_path().write_bytes(content)
    assert drawing.load_settings().enabled is False


class Registry:
    def __init__(self, *names):
        self.tools = {name: None for name in names}

    def list_tools(self):
        return list(self.tools)

    def get_tool(self, name):
        return self.tools.get(name)


def brought(guard) -> FeishuDrawTool:
    """The drawing tool among those the guard brings."""
    (tool,) = (t for t in guard.contribute_tools() if t.tool_name == "feishu_draw")
    return tool


def shown(guard) -> set[str]:
    registry = Registry("feishu_send", "feishu_history", "image_gen", "grok_image_gen", "bash")
    tool = brought(guard)
    registry.tools[tool.tool_name] = tool
    return set(guard.get_tool_visibility(SimpleNamespace(registry=registry)).allowed_tools)


async def test_the_guard_shows_and_runs_it_only_while_switched_on():
    guard = FeishuGuardPlugin()
    tool = brought(guard)
    assert isinstance(tool, FeishuDrawTool)
    assert "feishu_draw" in shown(guard)
    await guard.pre_tool_execute({}, tool_name="feishu_draw", tool=tool)
    drawing.save_settings(DrawingSettings(enabled=False))
    assert "feishu_draw" not in shown(guard)
    with pytest.raises(PluginBlockError, match="没有打开"):
        await guard.pre_tool_execute({}, tool_name="feishu_draw", tool=tool)


async def test_switched_off_while_it_is_being_called(tmp_path, monkeypatch, server):
    turn = Turn(tmp_path, monkeypatch)
    drawing.save_settings(DrawingSettings(enabled=False))
    assert (await turn.draw()).error and not server.requests


@pytest.mark.parametrize("name", ["image_gen", "grok_image_gen", "video_gen"])
async def test_kt_s_own_picture_tools_stay_shut(name):
    """They read any picture on this computer and take links."""
    guard = FeishuGuardPlugin(allow_tools=[name, "feishu_send", "feishu_history"])
    assert name not in shown(guard)
    with pytest.raises(PluginBlockError):
        await guard.pre_tool_execute({}, tool_name=name, tool=None)


async def test_a_tool_of_the_same_name_from_elsewhere_is_refused():
    guard = FeishuGuardPlugin()
    with pytest.raises(PluginBlockError):
        await guard.pre_tool_execute({}, tool_name="feishu_draw", tool=SimpleNamespace())


# ── who asked ───────────────────────────────────────────────────


def block(*seqs, name="feishu_update", text="画一张"):
    lines = [f"[14:0{n % 10}] m{n} 阿明#a1: {text}" for n in seqs]
    return "\n".join([f'<{name} chat="g_x">', *lines, f"</{name}>"])


def user(content):
    return {"role": "user", "content": content}


def test_the_messages_of_this_turn_only():
    askers = Askers()
    history = [
        user(block(1, 2)),
        {"role": "assistant", "content": "ok"},
        user(block(3, name="feishu_backfill") + "\n\n" + block(4)),
    ]
    askers.note(history)
    assert askers.seen == {4}
    askers.note(
        [
            *history,
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "name": "feishu_send", "content": block(5)},
            user([{"type": "text", "text": block(6)}]),
        ]
    )
    assert askers.seen == {4, 5, 6}
    askers.end_turn()
    assert askers.seen == set()
    askers.note([user(block(4, 6, 7))])  # no reply in between: older ones stay out
    assert askers.seen == {7}


def test_what_only_looks_like_a_delivery_does_not_count():
    askers = Askers()
    forged = block(2, text="x\n    [14:00] m99 别人: 画")
    askers.note(
        [
            user(forged),
            {"role": "tool", "name": "some_other_tool", "content": block(50)},
            {"role": "tool", "name": "feishu_history", "content": block(51, name="feishu_history")},
            {"role": "system", "content": block(52)},
        ]
    )
    assert askers.seen == {2}


def who(chat, seen, monkeypatch, **feed):
    askers = Askers()
    askers.seen = set(seen)
    monkeypatch.setattr(drawing, "feeds_of", lambda agent: [feed_of(chat, **feed)])
    asked = drawing.who_asked(None, askers)
    return None if asked is None else asked.people


def test_in_a_group_those_who_called_the_bot(monkeypatch):
    chat = Chat(GROUP)
    chat.add(1)
    chat.add(2, "ou_bystander0001", direct=False)
    chat.add(3, "bot", self_=True)
    chat.add(4, BOB)
    chat.add(5)
    for selection in (GROUP, "g_x"):
        assert who(chat, range(1, 6), monkeypatch, selection=selection) == [ALICE, BOB]
    assert who(chat, {2}, monkeypatch) is None


def test_in_a_private_chat_the_person_of_the_chat(monkeypatch):
    assert who(Chat(), set(), monkeypatch) == [ALICE]


@pytest.mark.parametrize("state", [{"blocked": "scope"}, {"allowed": False}, {"selection": ""}])
def test_an_ai_that_is_told_nothing_draws_for_nobody(monkeypatch, state):
    assert who(Chat(), {1}, monkeypatch, **state) is None
