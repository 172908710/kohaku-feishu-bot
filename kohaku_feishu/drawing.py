# ruff: noqa: RUF001 -- what colleagues read is Chinese (full-width punctuation)
"""``feishu_draw``: pictures for a chat, on until someone switches it off.

KT's own picture tools read any picture on this computer and take links, so a
Feishu chat never gets them. This one takes words and, as references, only
pictures of its own conversation that the program picks itself: what colleagues
sent there (fetched from Feishu again), or the last picture it drew in this
session. No path, link or file of this computer can be named. Who asked and
whether it is switched on are decided here, never by what the AI says.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from kohakuterrarium.core.tools.output import artifact_served_url
from kohakuterrarium.llm.codex.image.client import CodexImageClient
from kohakuterrarium.modules.tool.base import (
    BaseTool,
    ExecutionMode,
    ToolContext,
    ToolResult,
)
from PIL import Image, ImageOps

from .errors import ApiError, DownloadAborted
from .filelock import FileLock
from .media import MAX_IMAGE_BYTES
from .paths import root_dir
from .pictures import _own
from .trigger import cleared_key, feeds_of

logger = logging.getLogger(__name__)

TOOL_NAME = "feishu_draw"
# no more than KT's client takes for one edit (its MAX_EDIT_IMAGES): with more it
# refuses before anything is sent
MAX_REFERENCES = 5
MAX_REFERENCE_SIDE = 2048
MAX_PIXELS = 40_000_000  # decoded size a small file may not exceed
MAX_PROMPT_CHARS = 4000
TIMEOUT_S = 300.0
DOWNLOAD_TIMEOUT_S = 30.0

_BASES = ("nothing", "sent", "last_drawn")
_MESSAGE = re.compile(r"m(\d{1,12})(?:\.(\d{1,3}))?")
_FORMATS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp", "GIF": "gif"}
# the only decoders of PIL that get to see a picture from a chat or from the service:
# left to itself it tries every format it knows, some with programs of their own
_OPENED = ("PNG", "JPEG", "WEBP", "GIF")
# people with a drawing on its way, across every AI in this process
_DRAWING: set[str] = set()


@dataclass
class _Underway:
    """The drawing one AI is at, for 「停」."""

    request: asyncio.Task | None = None  # set once the request goes out
    stopped: bool = False
    saved: str = ""  # where the finished picture is, inside the session's files


_UNDERWAY: dict[int, _Underway] = {}  # by id of the agent, only while drawing


def stop_drawing(agent: Any) -> bool | None:
    """「停」 for a drawing: give it up, so that no picture is kept or sent.

    None: nothing was being drawn. False: it was stopped before anything went
    to the drawing service. True: the request had gone out and may be charged.
    """
    drawing = _UNDERWAY.get(id(agent))
    if drawing is None:
        return None
    drawing.stopped = True
    if drawing.request is None:
        return False
    drawing.request.cancel()  # nothing to do if the answer is already in
    return True


class DrawingRefused(Exception):
    """Why no picture is made, in words for the colleague."""


# ── the switch ─────────────────────────────────────────────────


@dataclass(frozen=True)
class DrawingSettings:
    enabled: bool = True  # what holds while nobody has set it


def settings_path() -> Path:
    return root_dir() / "drawing.json"


def load_settings() -> DrawingSettings:
    """The setting: on when there is none. One that is there but cannot be
    read or understood means off, as it may be one somebody switched off.
    """
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8-sig"))
        enabled = data.get("enabled")
    except FileNotFoundError:
        return DrawingSettings()
    except (OSError, ValueError, AttributeError, RecursionError):
        return DrawingSettings(enabled=False)
    return DrawingSettings(enabled is True)


def save_settings(settings: DrawingSettings) -> None:
    _write(settings_path(), {"enabled": settings.enabled})


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:  # Windows: somebody is just reading it
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        temporary.unlink(missing_ok=True)


# ── what is remembered: each session's last picture, the last failure ──


def state_path() -> Path:
    return root_dir() / "drawing-state.json"


def _read_state() -> dict:
    """The record; a damaged one only forgets, so it is started over.

    A file that cannot be opened raises, so that it is not overwritten.
    """
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (ValueError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("pictures"), dict):
        data["pictures"] = {}
    return data


def _update(change) -> None:
    """Read, change and write the record while no other process does."""
    with FileLock(state_path().with_suffix(".lock")):
        data = _read_state()
        change(data)
        _write(state_path(), data)


def last_failure() -> dict | None:
    try:
        failure = _read_state().get("failure")
    except OSError:
        return None
    return failure if isinstance(failure, dict) else None


def _note_failure(reason: str) -> None:
    """Keep a reason in our own words: never what the service said."""
    try:
        _update(lambda data: data.update(failure={"at": time.time(), "reason": reason}))
    except OSError:
        logger.warning("feishu_draw: the last failure could not be recorded")


def _session_key(store: Any) -> str:
    """One session: its folder and its identity, so a fork or a successor differs."""
    meta = getattr(store, "meta", None)
    identity = [str(meta[k]) if meta and k in meta else "" for k in ("session_id", "created_at")]
    folder = os.path.normcase(os.path.abspath(store.artifacts_dir))
    return "|".join([folder, *identity])


def _save(store: Any, data: bytes, extension: str) -> str:
    """A new file where KT keeps generated pictures, and remember it.

    Either both happen or no file is left: ``feishu_send`` sends what is there.
    """
    digest = hashlib.sha256(data).hexdigest()
    relative = f"generated_images/{digest}/feishu-draw-{uuid.uuid4().hex}.{extension}"
    try:
        store.write_artifact(relative, data)
        _update(
            lambda state: state["pictures"].__setitem__(
                _session_key(store), {"file": relative, "sha256": digest}
            )
        )
    except BaseException:
        (Path(store.artifacts_dir) / relative).unlink(missing_ok=True)
        raise
    return relative


async def _show(context: ToolContext | None, store: Any, relative: str) -> None:
    """Put the picture into the chat on KT's page, for whoever reads it there.

    A card, not a part of the tool's result: a result goes to the model, and with
    it would go an address of this computer. The picture is made and paid for, so
    a card that fails is only logged.
    """
    widgets = getattr(context, "widgets", None)
    if widgets is None:
        return
    try:
        url = artifact_served_url(store, relative, Path(store.artifacts_dir) / relative)
        await widgets.open(
            "kt.ui",
            {"root": {"type": "image", "src": url, "alt": "机器人画的图", "width": 480}},
            interactive=False,  # nothing on it can write to the AI
            unseen=True,  # nobody needs to have the page open
        )
    except Exception as exc:
        logger.warning("feishu_draw: not shown on the page: %s", type(exc).__name__)


def _last_picture(store: Any) -> bytes:
    """The last picture drawn in this session, checked, or why not."""
    gone = DrawingRefused("上一张图找不到了或者被改过，没法在它上面改，请重新画一张。")
    entry = _read_state()["pictures"].get(_session_key(store))
    if not isinstance(entry, dict):
        raise DrawingRefused("这个会话里我还没有画过图，没有可以改的。")
    digest = str(entry.get("sha256") or "")
    parts = Path(str(entry.get("file") or "")).parts
    # generated_images/<hash of the content>/<name>, and nothing else
    if len(parts) != 3 or parts[:2] != ("generated_images", digest) or ".." in parts:
        raise gone
    path = Path(store.artifacts_dir)
    for index, part in enumerate(("", *parts)):
        path = path / part if part else path
        info = _own(path)  # None for a link or a junction
        if info is None:
            raise gone
        wanted = stat.S_ISREG if index == len(parts) else stat.S_ISDIR
        if not wanted(info.st_mode):
            raise gone
    if info.st_nlink > 1 or info.st_size > MAX_IMAGE_BYTES:
        raise gone
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise gone from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise gone
    return data


def _format_of(data: bytes) -> str:
    """The format the content shows, if it is a picture Feishu takes."""
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("size")
    with Image.open(io.BytesIO(data), formats=_OPENED) as image:  # reads the header only
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("pixels")
        found = image.format
        image.load()  # a cut-off file fails here
    return _FORMATS[found]


def _as_reference(data: bytes) -> tuple[str, bytes]:
    """``(data URL, the bytes in it)``: upright, no larger than KT sends one."""
    extension = _format_of(data)
    with Image.open(io.BytesIO(data), formats=_OPENED) as image:
        turned = image.getexif().get(0x0112, 1) != 1
        if turned or max(image.size) > MAX_REFERENCE_SIDE or extension == "gif":
            upright = ImageOps.exif_transpose(image)
            upright.thumbnail((MAX_REFERENCE_SIDE, MAX_REFERENCE_SIDE))
            out = io.BytesIO()
            if extension == "jpg":
                upright.convert("RGB").save(out, "JPEG", quality=92)
            else:
                upright.convert("RGBA").save(out, "PNG")
                extension = "png"
            data = out.getvalue()
    mime = "jpeg" if extension == "jpg" else extension
    return f"data:image/{mime};base64,{base64.b64encode(data).decode()}", data


# ── who asked ──────────────────────────────────────────────────

_BLOCK = re.compile(r"<feishu_update\b[^>\n]*>\n(.*?)\n</feishu_update>", re.S)
# a row of a delivery starts the line; a continuation line is indented
_ROW = re.compile(r"(?m)^\[[^\]\n]*\] m(\d+) ")


class Askers:
    """The numbers of the messages the model was shown in the turn under way."""

    def __init__(self) -> None:
        self.floor = 0  # the highest number a finished turn had
        self.seen: set[int] = set()
        # the newest message there was when a drawing last failed: until someone
        # says something after it, no drawing is tried again
        self.failed_at: int | None = None

    def note(self, messages: list[dict]) -> None:
        """Take in a request: what arrived after the model's last reply."""
        start = 0
        for index, message in enumerate(messages):
            if message.get("role") == "assistant" and not message.get("tool_calls"):
                start = index + 1
        for message in messages[start:]:
            role = message.get("role")
            # a held send hands new messages over in its result; nothing else
            # a tool returns counts, whatever it looks like
            if role != "user" and not (role == "tool" and message.get("name") == "feishu_send"):
                continue
            for text in _texts(message.get("content")):
                for body in _BLOCK.findall(text):
                    self.seen.update(n for n in map(int, _ROW.findall(body)) if n > self.floor)

    def end_turn(self) -> None:
        self.floor = max(self.seen, default=self.floor)
        self.seen = set()

    @property
    def newest(self) -> int:
        return max(self.seen, default=self.floor)


def _texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [
        str(part.get("text") or "")
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    ]


@dataclass(frozen=True)
class Asked:
    """The conversation of an AI, and who in it this turn is for."""

    hub: Any
    subscriber: str
    cid: str
    people: list[str]  # open ids

    def turn_messages(self, askers: Askers) -> list[dict]:
        """What these people said in the turn under way."""
        if not askers.seen:
            return []
        found = self.hub.store.range(self.cid, min(askers.seen) - 1, max(askers.seen))
        return [
            m
            for m in found
            if m.get("seq") in askers.seen
            and not m.get("self")
            and str(m.get("author")) in self.people
        ]


def who_asked(agent: Any, askers: Askers) -> Asked | None:
    """Whom a picture is for; None when that cannot be told."""
    for feed in feeds_of(agent):
        if feed.hub is None or feed.blocked_reason():
            continue
        cid = feed._selection()
        if cid and ":" not in cid:
            cid = feed.hub.store.resolve_handle(cid) or ""
        kind, _, ident = cid.partition(":")
        # an AI the hub does not give this chat to is told nothing of it
        if not ident or not feed.serves(cid) or not feed._on_allow_list(cid):
            continue
        if kind == "p2p":
            people = [ident]
        elif askers.seen:
            found = feed.hub.store.range(cid, min(askers.seen) - 1, max(askers.seen))
            people = sorted(
                {
                    str(m["author"])
                    for m in found
                    if m.get("seq") in askers.seen
                    and m.get("direct")
                    and not m.get("self")
                    and m.get("author")
                }
            )
        else:
            people = []
        return Asked(feed.hub, feed.subscriber, cid, people) if people else None
    return None


# ── the pictures colleagues sent ───────────────────────────────


def _quotes(asked: Asked, message: dict) -> dict | None:
    """The received message of this chat that ``message`` quotes."""
    parent = str(message.get("parent_id") or "")
    found = asked.hub.store.find(parent) if parent else None
    if not found or found[0] != asked.cid:
        return None
    record = asked.hub.store.get(asked.cid, found[1])
    return None if not record or record.get("self") else record


def _slots(message: dict) -> list[tuple[str, str]]:
    return [(str(message.get("message_id") or ""), str(k)) for k in message.get("images") or []]


def _chosen(
    asked: Asked, askers: Askers, number: int | None, index: int | None
) -> list[tuple[str, str]]:
    """``(message id, image key)`` of the pictures to work from.

    Everything comes from the conversation's own record. What came before the
    last 新对话 counts only where the person quotes it.
    """
    store, cid = asked.hub.store, asked.cid
    cut = int(store.get_state(cleared_key(cid), 0) or 0)
    upto = max(askers.seen) if askers.seen else int(store.cursor(asked.subscriber, cid) or 0)
    # what these people said to the bot in this turn, not their talk among others
    mine = [m for m in asked.turn_messages(askers) if m.get("direct")]
    quoting = [(m, q) for m in mine if (q := _quotes(asked, m)) is not None]
    if number is not None:
        record = store.get(cid, number)
        allowed = record is not None and not record.get("self") and number <= upto
        if allowed and number <= cut:
            allowed = any(q.get("seq") == number for _, q in quoting)
        slots = _slots(record) if allowed else []
        if index is not None:
            slots = slots[index - 1 : index] if index > 0 else []
        if not slots:
            raise DrawingRefused(f"m{number} 不是这个会话里可以用的图片消息。")
        return slots[-MAX_REFERENCES:]
    # a quote says which picture is meant; then what came with the request
    pointed = [
        slot
        for message, quoted in quoting
        if _slots(quoted)
        for slot in (*_slots(quoted), *_slots(message))
    ]
    for slots in (pointed, [slot for message in mine for slot in _slots(message)]):
        if slots:
            return slots[-MAX_REFERENCES:]
    for record in store.recent(cid, upto, before=upto + 1):  # newest first
        if int(record["seq"]) <= cut:
            break
        if record.get("images") and not record.get("self") and record.get("author") in asked.people:
            return _slots(record)[-MAX_REFERENCES:]
    if cid.startswith("group:"):
        raise DrawingRefused("没找到可以当参考的图。群里请把图和 @我 放在同一条消息里发。")
    raise DrawingRefused("没找到可以当参考的图，请让对方把图发给我，或者引用那条图片消息。")


async def _fetch(asked: Asked, slots: list[tuple[str, str]]) -> list[tuple[str, list[bytes]]]:
    """Each picture from Feishu as ``(data URL, the bytes to compare against)``."""
    references = []
    for message_id, key in slots:
        try:
            data = await asyncio.wait_for(
                asked.hub.api.download_resource(message_id, key, max_bytes=MAX_IMAGE_BYTES),
                DOWNLOAD_TIMEOUT_S,
            )
            url, sent = await asyncio.to_thread(_as_reference, data)
        except (ApiError, DownloadAborted, asyncio.TimeoutError) as exc:
            raise DrawingRefused(
                "那张图取不下来（可能对方设了禁止下载，或者太大）。"
            ) from exc
        except Exception as exc:  # whatever PIL makes of a file that is no picture
            raise DrawingRefused("那个文件不是能用的图片（支持 PNG、JPEG、WEBP、GIF）。") from exc
        references.append((url, [data, sent]))
    return references


# ── the service ────────────────────────────────────────────────


def _client(base_url: str, api_key: str) -> CodexImageClient:
    return CodexImageClient(base_url=base_url, api_key=api_key, timeout=TIMEOUT_S)


def _client_for(context: ToolContext | None) -> CodexImageClient:
    """A client for the AI's own provider; never the ChatGPT login.

    ``CodexImageClient`` signs in with that login whenever the key is missing,
    so both the address and the key have to be there.
    """
    llm = getattr(getattr(context, "agent", None), "llm", None)
    endpoint = getattr(llm, "image_endpoint", None)
    if not (isinstance(endpoint, tuple) and len(endpoint) == 2 and all(endpoint)):
        raise DrawingRefused("这个 AI 用的模型服务没有自己的画图接口地址和密钥，画不了。")
    return _client(str(endpoint[0]), str(endpoint[1]))


_STATUS = re.compile(r"\(HTTP (\d{3})\)")
_NO_MONEY = re.compile(r"insufficient|balance|billing|quota|余额|欠费", re.I)
_REFUSED = {
    400: "画图服务不接受这个要求（可能是内容不允许），换个说法试试。",
    401: "画图服务不认这个密钥，请联系管理员。",
    402: "画图账号的余额或额度不够了，请联系管理员。",
    403: "画图还没开通，请联系管理员。",
    404: "画图服务那边没有画图接口，请联系管理员。",
    429: "画图服务现在限速或太忙，过一会儿再试。",
}
# what the settings page adds for the administrator
_FOR_ADMIN = {
    403: (
        "到中转站后台 → 飞书这把密钥所在的分组 →「图片生成计费」→"
        "打开「允许当前分组生图」。"
    ),
}
_UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol)
_STOPPED_AFTER = (
    "对方叫停了，图不发。告诉对方：画图请求已经发出，可能已经用掉额度。不要自己再画。"
)


def _failure(exc: Exception) -> tuple[str, str]:
    """``(for the colleague, for the settings page)``.

    Only our own words come out of this: the service's message and the
    exception text can hold the address or the key.
    """
    cause = exc.__cause__
    if isinstance(cause, _UNSENT):
        return "连不上画图服务，这次没有发出去。", "连不上画图服务"
    if isinstance(cause, httpx.TransportError):
        return (
            "画图服务没回应，不知道画没画成，可能已经收费。先别马上重试。",
            "发出请求后画图服务没回应（超时或中断）",
        )
    found = _STATUS.search(str(exc))
    status = int(found.group(1)) if found else 0
    if 400 <= status < 500:
        key = 402 if status == 429 and _NO_MONEY.search(str(exc)) else status
        said = _REFUSED.get(key, "画图服务拒绝了这个要求。")
        return said, f"{said}（{status}）{_FOR_ADMIN.get(key, '')}"
    if status:
        return "画图服务出错了，不确定有没有收费。", f"画图服务出错（{status}）"
    return (
        "画图服务回来的不是可用的图片，可能已经收费。",
        "画图服务回来的不是可用的图片",
    )


def _picture_of(parts: list) -> tuple[bytes, str]:
    head, _, payload = str(parts[0].url).partition(",")
    if not head.startswith("data:") or len(payload) > MAX_IMAGE_BYTES * 2:
        raise ValueError("not a picture")
    data = base64.b64decode(payload, validate=True)
    return data, _format_of(data)


# ── the tool ───────────────────────────────────────────────────


class FeishuDrawTool(BaseTool):
    """Draw a picture for this chat, from words or from its own pictures."""

    needs_context = True
    is_concurrency_safe = False
    changes_nothing = True  # drawing needs no approval, and nobody is there to give it

    def __init__(self, askers: Askers):
        super().__init__()
        self.askers = askers

    @property
    def tool_name(self) -> str:
        return TOOL_NAME

    @property
    def execution_mode(self) -> ExecutionMode:
        """The turn waits, so that the send after it finds the picture."""
        return ExecutionMode.DIRECT

    @property
    def description(self) -> str:
        return (
            "Draw a picture. based_on=nothing draws from the prompt alone; "
            "based_on=sent works from pictures a colleague sent in this chat (the "
            "program finds them; name a message like m12 only if they mean a "
            "particular one); based_on=last_drawn changes the last picture you drew "
            "here. Wait for the result, then send it with feishu_send "
            'images=["latest"].'
        )

    def get_parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "What to draw or change."},
                "based_on": {
                    "type": "string",
                    "enum": list(_BASES),
                    "description": "What to work from (default nothing).",
                },
                "message": {
                    "type": "string",
                    "description": "With based_on=sent: the message holding the picture, e.g. m12.",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        }

    async def _execute(
        self, args: dict[str, Any], context: ToolContext | None = None, **kwargs: Any
    ) -> ToolResult:
        try:
            return await self._draw(args, context)
        except DrawingRefused as exc:
            return ToolResult(error=f"没有画。告诉对方：{exc}")
        except OSError as exc:
            logger.warning("feishu_draw: %s", type(exc).__name__)
            return ToolResult(error="没有画成：这台电脑上存取画图记录或图片时出错了。")

    async def _draw(self, args: dict[str, Any], context: ToolContext | None) -> ToolResult:
        prompt, based_on = args.get("prompt"), args.get("based_on") or "nothing"
        message = args.get("message") or ""
        if set(args) - {"prompt", "based_on", "message"}:
            return ToolResult(error="feishu_draw takes only prompt, based_on and message.")
        if not isinstance(prompt, str) or not prompt.strip() or based_on not in _BASES:
            return ToolResult(error=f"prompt must be text, based_on one of {list(_BASES)}.")
        if len(prompt) > MAX_PROMPT_CHARS:
            return ToolResult(error=f"prompt is over {MAX_PROMPT_CHARS} characters.")
        named = index = None
        if message:
            found = _MESSAGE.fullmatch(message) if isinstance(message, str) else None
            if found is None or based_on != "sent":
                return ToolResult(error="message is a number like m12, only with based_on=sent.")
            named = int(found[1])
            index = int(found[2]) if found[2] else None
        if not load_settings().enabled:
            raise DrawingRefused("画图功能没有打开。")
        agent = getattr(context, "agent", None)
        store = getattr(agent, "session_store", None)
        if getattr(store, "artifacts_dir", None) is None:
            raise DrawingRefused("这个 AI 没有保存会话，画不了。")
        asked = who_asked(agent, self.askers)
        if asked is None:
            raise DrawingRefused("看不出是谁让画的，请让对方在群里 @ 我再说一次。")
        if self.askers.failed_at is not None and self.askers.newest <= self.askers.failed_at:
            raise DrawingRefused(
                "刚才那次没画成，不会自动再试（可能重复收费）。要再画，请对方再说一次。"
            )
        try:
            client = _client_for(context)
        except DrawingRefused as exc:
            await asyncio.to_thread(_note_failure, str(exc))
            raise
        people = {f"{asked.hub.app_id}:{p}" for p in asked.people}
        # no await between the check and the claim
        if _DRAWING.intersection(people):
            raise DrawingRefused("上一张还在画，画完再说下一张。")
        _DRAWING.update(people)
        drawing = _UNDERWAY[id(agent)] = _Underway()
        try:
            references: list[tuple[str, list[bytes]]] = []
            if based_on == "sent":
                references = await _fetch(asked, _chosen(asked, self.askers, named, index))
            elif based_on == "last_drawn":
                data = await asyncio.to_thread(_last_picture, store)
                url, sent = await asyncio.to_thread(_as_reference, data)
                references = [(url, [data, sent])]
            if drawing.stopped:
                raise DrawingRefused("对方叫停了，还没有发给画图服务。")
            result = await self._ask(client, asked, drawing, store, prompt, references)
        finally:
            _DRAWING.difference_update(people)
            _UNDERWAY.pop(id(agent), None)
        # only now: a 「停」 from here on finds no drawing it could say it gave up
        if drawing.saved:
            await _show(context, store, drawing.saved)
        return result

    async def _ask(
        self,
        client: CodexImageClient,
        asked: Asked,
        drawing: _Underway,
        store: Any,
        prompt: str,
        references: list[tuple[str, list[bytes]]],
    ) -> ToolResult:
        """One request, never repeated."""

        def may_be_charged() -> None:
            # until someone says something new, nothing is drawn again
            self.askers.failed_at = asked.hub.store.head(asked.cid)

        urls = [url for url, _ in references]
        drawing.request = asyncio.ensure_future(
            client.edit(prompt, urls) if urls else client.generate(prompt)
        )
        try:
            await asyncio.wait({drawing.request})
            if drawing.stopped:
                may_be_charged()
                return ToolResult(error=_STOPPED_AFTER)
            picture, extension = await asyncio.to_thread(_picture_of, drawing.request.result())
        except asyncio.CancelledError:
            drawing.request.cancel()
            may_be_charged()
            raise
        except Exception as exc:
            may_be_charged()
            return await self._failed(*_failure(exc))
        # a reference handed back unchanged must never become something to send
        if any(picture == seen for _, originals in references for seen in originals):
            may_be_charged()
            return await self._failed(
                "画图服务把原图原样退回来了，等于没画成，可能已经收费。",
                "画图服务把参考图原样退了回来",
            )
        # no await from this check to the end of the save: 「停」 cannot slip between
        if drawing.stopped:
            may_be_charged()
            return ToolResult(error=_STOPPED_AFTER)
        try:
            drawing.saved = _save(store, picture, extension)
        except (OSError, ValueError):
            may_be_charged()
            return await self._failed(
                "画好了但这台电脑没能存下来，可能已经收费。", "画好的图存不下来"
            )
        return ToolResult(
            output=(
                'The picture is made. Send it with feishu_send images=["latest"]; '
                "it has not been sent yet."
            ),
            exit_code=0,
        )

    async def _failed(self, said: str, reason: str) -> ToolResult:
        logger.warning("feishu_draw failed: %s", reason)
        await asyncio.to_thread(_note_failure, reason)
        return ToolResult(error=f"没有画成。告诉对方：{said}不要自己再试。")
