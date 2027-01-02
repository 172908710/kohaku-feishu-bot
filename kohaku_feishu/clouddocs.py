"""A person's own Feishu documents, from their private chat.

Here: the switch, the words a person says to the program, and the desk of one
hub, which asks a person for access and waits for their answer.

The rules that live here:

- Only in a private chat, and only for the person whose chat it is. Who that is
  comes from the chat a message arrived in, never from anything the AI wrote.
- Before the link, the person is told what agreeing means: what they let the AI
  read is sent to the AI model, stays in the record on the administrator's
  computer, and the administrator can see it; and their grant is kept on that
  computer, in the administrator's hands.
- The link goes to their private chat alone. The local record of the chat, and
  with it the AI and the settings page, gets the notice without the link.
- Nobody is asked over and over because an AI keeps trying.
- No token reaches the AI, a log or the record.
- Nothing is changed for an AI. A change waits here, shown to the person in the
  program's own words, until that person answers 「确认修改」 in their private
  chat; then the program makes it, once, if what they were shown is still so.
  It waits as long as they take to read it: no clock drops it. It is kept in
  this process alone, so it is gone when the process ends; the hub connecting
  anew with the same app keeps it.
- That yes is the very next thing they write after the notice. Until then no
  AI writes into the chat, and anything else they write drops the change: so
  a yes is never to something an AI put between, nor to an older notice.
  What they write while the bot is not connected is not heard, and drops
  nothing: of that only their own later yes can come.
- One notice for what a person wrote and the program took in. The next is
  shown only after they wrote again, and by then the program has told them
  what became of the one before: two notices never stand one upon the other.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import httpx
from kohakuterrarium.utils.logging import get_logger

from .api import DEFAULT_BASE_URL
from .control import _ENDS
from .docsapi import DocsApi, DocsError
from .errors import FeishuError
from .grants import Grants, NotGranted, WrongPerson, ran_out
from .paths import root_dir
from .userauth import UserAuth, UserAuthError
from .usertokens import Grant, TokensUnavailable, UserTokens

logger = get_logger("kohaku_feishu.clouddocs")

_T = TypeVar("_T")

__all__ = [
    "HELD",
    "READ_SCOPES",
    "WORDS",
    "WRITE_SCOPES",
    "Change",
    "Desk",
    "DocsRefused",
    "DocsSettings",
    "Unsure",
    "command_of",
    "load_settings",
    "person_of",
    "save_settings",
]

# What a person is asked for. To look and to search:
READ_SCOPES = (
    "docx:document:readonly",
    "wiki:wiki:readonly",
    "sheets:spreadsheet:readonly",
    "bitable:app:readonly",
    "search:docs:read",
)
# and, only once they want something changed, on top of the above:
WRITE_SCOPES = (
    *READ_SCOPES,
    "docx:document:write_only",
    "docx:document:create",
    "sheets:spreadsheet",
    "base:record:create",
    "base:record:update",
)


# ── the switch ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class DocsSettings:
    enabled: bool = True  # what holds while nobody has set it


def settings_path() -> Path:
    return root_dir() / "clouddocs.json"


def load_settings() -> DocsSettings:
    """The setting: on when there is none. One that is there but cannot be
    read or understood means off, as it may be one somebody switched off.
    """
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8-sig"))
        enabled = data.get("enabled")
    except FileNotFoundError:
        return DocsSettings()
    except (OSError, ValueError, AttributeError, RecursionError):
        return DocsSettings(enabled=False)
    return DocsSettings(enabled is True)


def save_settings(settings: DocsSettings) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps({"enabled": settings.enabled}), encoding="utf-8")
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


# ── what a person says to the program ───────────────────────────────

ASK = "docs_ask"
ASK_WRITE = "docs_ask_write"
TAKE_BACK = "docs_take_back"
STATE = "docs_state"
CONFIRM = "docs_confirm"
CANCEL = "docs_cancel"
WORDS = {
    "文档授权": ASK,
    "授权文档": ASK,
    "文档修改授权": ASK_WRITE,
    "取消文档授权": TAKE_BACK,
    "文档授权状态": STATE,
    "确认修改": CONFIRM,
    "取消修改": CANCEL,
}


def command_of(record: dict) -> str:
    """One of the words above, or "": plain text quoting nothing, that word and no more."""
    if record.get("type") != "text" or record.get("parent_id") or record.get("root_id"):
        return ""
    words = str(record.get("text") or "").strip().rstrip(_ENDS)
    return WORDS.get(words, "")


def quoted_by(record: dict) -> str:
    """The id of the message this one is a reply to, "" when it is a reply to none.
    Within a thread that began elsewhere it is no id at all: never that of a notice."""
    parent = str(record.get("parent_id") or "")
    root = str(record.get("root_id") or "")
    if not parent and not root:
        return ""
    if parent and root in ("", parent):
        return parent
    return f"{root}/{parent}"


def person_of(cid: str) -> str:
    """Whose private chat ``cid`` is; "" for a group or anything else."""
    kind, _, ident = str(cid or "").partition(":")
    return ident if kind == "p2p" else ""


# ── what the person is told ─────────────────────────────────────────

_NOTICE_READ = (
    "要让我看你的飞书文档，需要你本人同意一次。同意之前请先知道：\n"  # noqa: RUF001
    "1. 我只在咱们这个私聊里用它，只能看到你自己本来就能看的文档、知识库、表格和多维表格。\n"  # noqa: RUF001
    "2. 你让我看的内容会发给 AI 模型处理，也会留在运行这个机器人的那台电脑的聊天记录里，"  # noqa: RUF001
    "管理员看得到。\n"
    "3. 你的授权凭证加密保存在那台电脑上，由管理员保管。\n"  # noqa: RUF001
    "4. 这次只是「看」和「搜」。要改的时候会另外问你。\n"
    "5. 随时可以发「取消文档授权」收回。\n"
    "同意的话，请在 {minutes} 分钟内打开下面的链接，用你自己的飞书账号点同意"  # noqa: RUF001
    "（不要把链接转给别人）："  # noqa: RUF001
)
_NOTICE_WRITE = (
    "要让我改你的飞书文档，需要你本人同意一次。同意之前请先知道：\n"  # noqa: RUF001
    "1. 我只在咱们这个私聊里用它，只能动你自己本来就能改的文档、表格和多维表格。\n"  # noqa: RUF001
    "2. 每次改之前，程序会把要改的内容原样发给你，你回「确认修改」才会真的改；"  # noqa: RUF001
    "不回就不改。\n"
    "3. 文档内容会发给 AI 模型处理，也会留在运行这个机器人的那台电脑的聊天记录里，"  # noqa: RUF001
    "管理员看得到。\n"
    "4. 你的授权凭证加密保存在那台电脑上，由管理员保管。\n"  # noqa: RUF001
    "5. 随时可以发「取消文档授权」收回。\n"
    "同意的话，请在 {minutes} 分钟内打开下面的链接，用你自己的飞书账号点同意"  # noqa: RUF001
    "（不要把链接转给别人）："  # noqa: RUF001
)
# what the record keeps in place of the link
_LINK_NOT_KEPT = "\n（链接只发给了本人，这里不保存。）"  # noqa: RUF001
_AGREED = "授权好了，现在可以让我看你的飞书文档了。请把刚才的要求再说一遍。"  # noqa: RUF001
_AGREED_WRITE = (
    "授权好了。请把刚才的要求再说一遍；每次改之前我还会把要改的内容发给你确认。"  # noqa: RUF001
)
_ALREADY_SENT = "授权链接刚才已经发给你了，就在上面那条消息里，还能用。"  # noqa: RUF001
_ALREADY_AGREED = "你已经授权过了（{what}）。要收回的话发「取消文档授权」。"  # noqa: RUF001
_TAKEN_BACK = (
    "已取消文档授权：你的凭证已经从这台电脑上删掉，也已经请飞书作废。"  # noqa: RUF001
    "以后要用，再发「文档授权」。"  # noqa: RUF001
)
_NOTHING_TAKEN_BACK = "你现在没有文档授权，不需要取消。"  # noqa: RUF001
_LINK_DROPPED = "好的，刚才发给你的授权链接不再等了，你没有授权任何东西。"  # noqa: RUF001
_STATE_NONE = "你还没有授权我看你的飞书文档。需要的话发「文档授权」。"
# mostly through a week without use; why it is so this time the program does not know
_STATE_LAPSED = (
    "你以前的授权已经过期了（一般是因为连续 7 天没用）。"  # noqa: RUF001
    "还要用的话，发「文档授权」。"  # noqa: RUF001
)
_STATE_HELD = "你已经授权（{what}），授权时间 {since}。要收回的话发「取消文档授权」。"  # noqa: RUF001
_STATE_OFF = "管理员现在没有打开文档功能。"
_STATE_OFF_HELD = (
    "管理员现在没有打开文档功能。你以前的授权还在，发「取消文档授权」可以收回。"  # noqa: RUF001
)
_CAN_READ = "只能看"
_CAN_WRITE = "能看，也能在你确认后修改"  # noqa: RUF001
_OFF = "管理员现在没有打开文档功能，所以用不了。"  # noqa: RUF001
_FAILED = "没能处理好这条指令，请让管理员看一下 KohakuTerrarium 的日志。"  # noqa: RUF001
_WRONG_PERSON = (
    "这次授权没有保存：点同意的不是你本人的账号。"  # noqa: RUF001
    "请你自己打开链接；需要新的链接就再发「文档授权」。"  # noqa: RUF001
)
_NOT_KEPT = "你点了同意，但这台电脑没能把授权保存下来，所以没有生效。请告诉管理员。"  # noqa: RUF001
# why no link was sent, or why nothing came of it: our own words, never the server's
_NOT_ASKED = {
    "app": (
        "这个机器人的飞书应用现在还不能授权（常见原因：新版本正在等公司管理员审核）。"  # noqa: RUF001
        "请告诉管理员，过后再发「文档授权」试试。"  # noqa: RUF001
    ),
    "scope": "这个机器人的飞书应用还没开通文档相关的权限，请告诉管理员在飞书后台加上。",  # noqa: RUF001
    "person": "你的账号不能使用这个飞书应用，请告诉管理员。",  # noqa: RUF001
    "network": "现在连不上飞书，过一会儿再发「文档授权」试试。",  # noqa: RUF001
    "temporary": "飞书那边暂时没有回应，过一会儿再发「文档授权」试试。",  # noqa: RUF001
}
_NOT_ASKED_OTHER = "没能向飞书要到授权链接，请告诉管理员。"  # noqa: RUF001
_NOT_AGREED = {
    "denied": "你没有同意授权，所以我看不了你的文档。以后想用，再发「文档授权」。",  # noqa: RUF001
    "expired": "授权链接过期了。还需要的话，再发「文档授权」要一个新的。",  # noqa: RUF001
    **_NOT_ASKED,
}
_NOT_AGREED_OTHER = "授权没有成功。还需要的话，再发「文档授权」试一次。"  # noqa: RUF001

# why hub.send takes nothing from an AI for a chat: for the AI, as the reason of a send
# that failed
HELD = (
    "a change waits for this person's answer. Until the program has told them what came "
    "of it, only the program writes into this chat. End your turn."
)
# a change that waits for the person's word: around what the change itself shows
_CHANGE_HEAD = "【待你确认的修改】"
_CHANGE_FOOT = (
    "回「确认修改」我才会改。回「取消修改」或者别的任何话，都不改。"  # noqa: RUF001
    "不限时间，你可以看完再回。\n"  # noqa: RUF001
    "（粗体的字是程序写的，不是 AI 写的。「>」开头的行是文档里的内容，或者要写进去的内容。）"  # noqa: RUF001
)
# what the record keeps of it: nothing of the documents themselves
_CHANGE_KEPT = (
    "（程序已把要改的内容原样发给本人，等本人回「确认修改」或「取消修改」；"  # noqa: RUF001
    "现在还没有改。）"  # noqa: RUF001
)
# also when one waited and the process was started anew since: it kept nothing of it
_NOTHING_WAITS = (
    "现在没有等你确认的修改，所以什么都没有改。"  # noqa: RUF001
    "（之前有一条的话，它已经不等了，比如程序重启过。）"  # noqa: RUF001
    "还要改的话，再跟我说一遍。"  # noqa: RUF001
)
# they wrote something that is no answer to it
_CHANGE_VOID = "你说了别的话，上面那条待确认的修改就不改了。还要改的话，再跟我说一遍。"  # noqa: RUF001
# their yes or no was a reply to some other message than the notice
_CHANGE_ELSEWHERE = (
    "你引用的不是我最后发的那条通知，所以没有改，那条待确认的修改也不改了。"  # noqa: RUF001
    "还要改的话，再跟我说一遍。"  # noqa: RUF001
)
_CHANGE_TOO_SOON = "修改内容刚刚才发给你。请先看一下上面那条，没问题再回「确认修改」。"  # noqa: RUF001
_CHANGE_DROPPED = "好的，不改了。"  # noqa: RUF001
_CHANGE_OFF = "管理员已经关掉了文档功能，这次没有改。"  # noqa: RUF001
_CHANGE_OUTDATED = (
    "没有改：在你确认之前，要改的那部分内容已经变了（可能有人刚改过）。"  # noqa: RUF001
    "请让我重新看一遍再改。"
)
_CHANGE_UNSURE = (
    "飞书没有回应，不确定改成了没有。请打开看一下；没改的话，再跟我说一遍。"  # noqa: RUF001
)
_NO_GRANT_NOW = (
    "没有改：飞书不接受你的授权了。请发「取消文档授权」，再发「文档修改授权」，"  # noqa: RUF001
    "然后重新跟我说一遍。"
)
_NO_ANSWER_NOW = "没有改：现在连不上飞书。过一会儿再跟我说一遍。"  # noqa: RUF001
# why a confirmed change was not made: our own words, never the server's
_NOT_CHANGED = {
    "denied": "没有改：你在飞书里没有编辑它的权限。",  # noqa: RUF001
    "missing": "没有改：飞书里找不到它了（可能被删了）。",  # noqa: RUF001
    "token": _NO_GRANT_NOW,
    "not_agreed": _NO_GRANT_NOW,
    "app_scope": "没有改：机器人的飞书应用还没开通这项权限，请告诉管理员。",  # noqa: RUF001
    "app": "没有改：机器人的飞书应用现在不能这样用，请告诉管理员。",  # noqa: RUF001
    "limit": "没有改：飞书说现在请求太多。过一会儿再跟我说一遍。",  # noqa: RUF001
    "large": "没有改：内容太大，飞书不收。",  # noqa: RUF001
    "bad": "没有改：飞书不接受这次修改（位置、名称或内容的格式不对）。",  # noqa: RUF001
    "network": _NO_ANSWER_NOW,
    "temporary": _NO_ANSWER_NOW,
}
_NOT_CHANGED_OTHER = "没有改成。请告诉管理员看一下 KohakuTerrarium 的日志。"

# ── what the AI is told when a tool cannot go on ────────────────────

_SAID = {
    "off": (
        "the documents feature is switched off on this bot. Tell the person that the "
        "administrator has to switch it on. Do not try again."
    ),
    "not_private": (
        "a person's documents can only be used in that person's own private chat with "
        "the bot, never in a group. Say so, and do not try again here."
    ),
    "not_allowed": "this person is not on the bot's list any more. Do not try again.",
    "not_asked": (
        "a person's documents are used only in a turn that took in their own messages "
        "from Feishu and nothing else, and this is not such a turn. Do not try again "
        "until they write again."
    ),
    "sent": (
        "the person has not allowed this yet. The program has just sent them a notice and "
        "a link in this chat. Tell them in one sentence to open it and agree, then end "
        "your turn. Try again only after they tell you they agreed. You cannot agree for "
        "them, and you do not get to see the link."
    ),
    "already": (
        "the person has not allowed this yet. The program sent them the link a moment ago "
        "and it is still good. Remind them once, then end your turn."
    ),
    "quiet": (
        "the person has not allowed this, and was asked several times lately, so the "
        "program does not ask again for now. Tell them they can send 「文档授权」 "
        "themselves when they want it. Do not try again."
    ),
    "unsent": (
        "the notice could not be sent to the person. Do not try again before they write "
        "to you again."
    ),
    "waiting": (
        "a change is already waiting for this person's answer. Nothing was added. While it "
        "waits nothing you send reaches this chat, and nothing else can be proposed before "
        "they wrote to you again. End your turn."
    ),
    "shown": (
        "the person was shown a change and has not written to you since. Nothing was "
        "added: one notice is shown for what they wrote, and the next only after they "
        "write again. End your turn."
    ),
    "app": (
        "this bot's Feishu app may not do this: it is switched off, not installed, or "
        "not allowed this way. Tell the person that the administrator has to look at "
        "it. Do not try again."
    ),
    "scope": (
        "this bot's Feishu app has not been given the document permissions in the Feishu "
        "developer console. Tell the person that the administrator has to add them. Do "
        "not try again."
    ),
    "person": "this person's account may not use the bot's Feishu app. Do not try again.",
    "network": "Feishu could not be reached just now. Try once more later.",
    "temporary": "Feishu did not answer just now. Try once more later.",
    "store": (
        "this computer could not read what the person allowed. Tell them that the "
        "administrator has to look at it. Do not try again."
    ),
    # what Feishu said to a request made with the person's token
    "token": (
        "Feishu does not take this person's authorization just now. Tell them to send "
        "「取消文档授权」 and then 「文档授权」. Do not try again before they did."
    ),
    "not_agreed": (
        "what this person allowed does not include this. Tell them to send "
        "「取消文档授权」 and then 「文档授权」; if it stays so, the administrator has to add "
        "the permission to the bot's app in the Feishu developer console. Do not try "
        "again before they did."
    ),
    "app_scope": (
        "this bot's Feishu app has not been given the permission for this in the Feishu "
        "developer console. Tell the person that the administrator has to add it. Do "
        "not try again."
    ),
    "denied": (
        "this person may not open or change that in Feishu: it is not theirs and not "
        "shared with them in that way. Say so. Do not try it again."
    ),
    "missing": (
        "Feishu has no such document, sheet, table or record: it was deleted, or the "
        "reference is wrong. Ask the person for the link, or look for it with "
        "feishu_docs_find."
    ),
    "large": "that is too large to be fetched. Say so. Do not try it again.",
    "limit": "Feishu says there were too many requests. Wait a moment, then try once more.",
    "bad": (
        "Feishu did not accept what was asked for: a wrong reference, range or value. "
        "Correct it and try once; if it fails again, say so."
    ),
    "other": "that did not work. Tell the person, and do not try again.",
}


class DocsRefused(FeishuError):
    """Why nothing of a person's documents can be touched just now.

    ``why`` is a key of ``_SAID``; ``said`` is that sentence, for the AI, with the
    permissions Feishu named as missing, if it named any.
    """

    def __init__(self, why: str, *, scopes: Iterable[str] = ()) -> None:
        self.why = why if why in _SAID else "other"
        named = ", ".join(scopes)
        self.said = f"NOT DONE: {_SAID[self.why]}" + (f" (Feishu named: {named})" if named else "")
        super().__init__(f"documents refused: {self.why}")


class Unsure(FeishuError):
    """The request that changes was sent and no answer came: it may have been made."""

    def __init__(self) -> None:
        super().__init__("documents: no answer to a change")


@dataclass(frozen=True)
class Change:
    """One change, settled word for word before the person sees it.

    ``shown`` is what the person is asked to confirm, in the program's words:
    what is there now and what it would become. ``make(api, token)`` sends the
    request that makes exactly that change and returns what to tell them; it
    raises ``Unsure`` when Feishu did not answer that request, and ``DocsError``
    otherwise. ``still_so(api, token)`` reads again and says whether what was
    shown as being there now is still there; a change that only adds has none.
    """

    shown: str
    make: Callable[[DocsApi, str], Awaitable[str]]
    still_so: Callable[[DocsApi, str], Awaitable[bool]] | None = None


# ── the desk ────────────────────────────────────────────────────────

# a link with less than this left is not pointed at any more: a new one is sent
_STILL_GOOD = 60.0
# how often an AI may have a person asked, and within how long
_OFFERS_MAX = 3
_QUIET_WINDOW = 1800.0
# a yes that comes sooner after the notice was not written with the notice in view
_READ_FIRST = 3.0


@dataclass
class _Asking:
    """A link that is out, and the task that waits for its answer."""

    scopes: frozenset[str]
    until: float
    task: asyncio.Task


@dataclass
class _Waiting:
    """A change the person has been shown and has not answered. It waits until
    they write: no time ends it."""

    change: Change
    shown_at: float
    sent_at: float  # Feishu's own time of the notice, or 0.0 when it did not say
    notice: str  # Feishu's id of the notice, or ""


def _writes(scopes: Iterable[str]) -> bool:
    return bool(set(scopes) - set(READ_SCOPES))


def _what(grant: Grant) -> str:
    return _CAN_WRITE if grant.covers(WRITE_SCOPES) else _CAN_READ


class Desk:
    """One hub's dealings with people about their documents."""

    def __init__(
        self,
        hub: Any,
        *,
        auth_factory: Callable[[Any], Any] | None = None,
        tokens_factory: Callable[[str], UserTokens] | None = None,
        api: Any = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._hub = hub
        self._auth_factory = auth_factory or self._default_auth
        self._tokens_factory = tokens_factory or UserTokens
        self._api = api
        self._now = now
        self._made_for: tuple[str, str] | None = None
        self._grants: Grants | None = None
        self._tokens: UserTokens | None = None
        self._http: httpx.AsyncClient | None = None
        self._asking: dict[str, _Asking] = {}
        self._offers: dict[str, list[float]] = {}  # when an AI had this person asked
        self._waiting: dict[str, _Waiting] = {}  # one change a person, at most
        # whose chat is the program's alone right now: a notice is on its way, or
        # their answer is being carried out
        self._showing: set[str] = set()
        # who was shown a notice, and nothing they wrote was taken in since
        self._noticed: set[str] = set()
        # who is being told that what waited is off, and by which task
        self._telling: dict[str, asyncio.Task] = {}
        # whose change went off through a message that nobody took in: they are
        # told so once they are heard again. Nothing of the change itself.
        self._unsaid: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self._jobs: set[asyncio.Task] = set()
        self._closed = False

    # ── the parts ──────────────────────────────────────────────────

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(30.0))
        return self._http

    def _base_url(self) -> str:
        return getattr(self._hub.api, "base_url", None) or DEFAULT_BASE_URL

    def _default_auth(self, creds: Any) -> UserAuth:
        return UserAuth(
            creds.app_id, creds.app_secret, base_url=self._base_url(), http_client=self._client()
        )

    @property
    def api(self) -> DocsApi:
        """The document requests; whose they are is the token each one is given."""
        if self._api is None:
            self._api = DocsApi(base_url=self._base_url(), http_client=self._client())
        return self._api

    def grants(self) -> Grants:
        """The grants of the app the hub has now."""
        creds = self._hub.creds
        made_for = (creds.app_id, creds.app_secret)
        if self._grants is None or self._made_for != made_for:
            self._stop_asking()  # what the earlier app was asked is not waited for
            self._waiting.clear()  # nor is a change that was meant for it
            self._unsaid.clear()
            self._tokens = self._tokens_factory(creds.app_id)
            self._grants = Grants(self._auth_factory(creds), self._tokens, now=self._now)
            self._made_for = made_for
        return self._grants

    def _lock(self, open_id: str) -> asyncio.Lock:
        return self._locks.setdefault(open_id, asyncio.Lock())

    def _start(self, work: Any) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)
        return task

    def _stop_asking(self, open_id: str | None = None) -> None:
        people = list(self._asking) if open_id is None else [open_id]
        for who in people:
            pending = self._asking.pop(who, None)
            if pending is not None:
                pending.task.cancel()

    def _allowed(self, open_id: str) -> bool:
        return bool(self._hub._is_allowed({"chat_type": "p2p", "sender_id": open_id}))

    async def _say(self, cid: str, text: str, *, shown: str | None = None) -> bool:
        content = json.dumps({"text": text}, ensure_ascii=False)
        sent = await self._hub.send(
            cid, "text", content, display=text if shown is None else shown, program=True
        )
        if not sent.sent:
            logger.warning("a word about documents was not delivered: %s", sent.category)
        return bool(sent.sent)

    async def _show(self, cid: str, lines: list[str], *, kept: str) -> Any:
        """Send ``lines`` to be read exactly as they stand; the record keeps ``kept``.
        Returns what the hub says of the sending.

        A text message would not do: Feishu reads ``**``, ``<i>``, ``[…](…)`` and
        ``<at …>`` in one as marks, and what a person confirms must look as it
        will be written. In a rich text message a ``text`` piece is only text.
        """
        # The program's own lines are bold, and nothing in a line that begins with
        # "> " can be: so where a long line of those is broken by the screen, what
        # runs on below it does not pass for the program's.
        pieces = [
            [{"tag": "text", "text": line or " "}]
            if line.startswith("> ")
            else [{"tag": "text", "text": line or " ", "style": ["bold"]}]
            for line in lines
        ]
        content = json.dumps({"zh_cn": {"content": pieces}}, ensure_ascii=False)
        sent = await self._hub.send(cid, "post", content, display=kept, program=True)
        if not sent.sent:
            logger.warning("a change was not shown: %s", sent.category)
        return sent

    # ── what the hub asks ──────────────────────────────────────────

    def word_of(self, record: dict) -> str:
        """The word of this private message that is for the desk, or ""."""
        word = command_of(record) or self._quoted_answer(record)
        if not word:
            return ""
        try:
            return word if self._takes(word, str(record.get("sender_id") or "")) else ""
        except Exception as exc:  # the message is then answered by the program, not lost
            logger.warning("a word about documents could not be weighed: %s", type(exc).__name__)
            return word

    def _takes(self, word: str, open_id: str) -> bool:
        """Whether the program answers: otherwise the words are ordinary speech."""
        if not open_id:
            return False
        if word in (CONFIRM, CANCEL):
            if self._waits(open_id) is not None:
                return True
            # Nothing waits. Who allowed changes is answered by the program all the
            # same: a "notice" that an AI made up gets no yes that reaches an AI.
            # For everybody else these are words like any other.
            return load_settings().enabled and self._may_change(open_id)
        if load_settings().enabled or open_id in self._asking:
            return True
        if word in (TAKE_BACK, STATE):  # also after the feature was switched off
            self.grants()
            return self._tokens is not None and self._tokens.get(open_id) is not None
        return False

    @staticmethod
    def _quoted_answer(record: dict) -> str:
        """「确认修改」 or 「取消修改」 written as a reply to another message: many
        answer a notice so. What it replies to is weighed with the answer."""
        if record.get("type") != "text" or not quoted_by(record):
            return ""
        word = WORDS.get(str(record.get("text") or "").strip().rstrip(_ENDS), "")
        return word if word in (CONFIRM, CANCEL) else ""

    def _may_change(self, open_id: str) -> bool:
        """Whether this person has agreed to changes, as far as this machine knows."""
        self.grants()
        held = self._tokens.get(open_id) if self._tokens is not None else None
        return held is not None and held.covers(WRITE_SCOPES)

    def obey(
        self, cid: str, word: str, *, written: float = 0.0, quoted: str = ""
    ) -> asyncio.Task:
        """Carry out a person's word in a task of its own. ``written`` is Feishu's
        time of their message, when it is known; ``quoted`` what ``quoted_by``
        says of it."""
        return self._start(self._obey(cid, word, written, quoted))

    def holds(self, cid: str) -> bool:
        """Whether a change waits for the person of this private chat, its notice is
        on the way, or they are being told what became of it. One that went off
        through a message that nobody took in counts until they are heard again,
        as if they had written nothing: they were not told yet. Until then only
        the program writes there: what an AI sent after the notice could pass for
        it, or stand between it and the program's line about it. However long the
        person takes. Never raises."""
        open_id = person_of(cid)
        if open_id in self._showing or open_id in self._telling:
            return True
        return open_id in self._unsaid or open_id in self._waiting

    def said_else(self, cid: str, *, told: bool = True) -> None:
        """The person of this private chat wrote something that is no answer to a
        change. One that waited for their yes is off: a yes is the very next thing
        they write after the notice, or it is none. They are told so. Where
        ``told`` is false, the message was not taken in: nobody answers it, so
        they are told once they are heard again, and no notice is shown for it.
        Never raises."""
        try:
            open_id = person_of(cid)
            waiting = self._waiting.pop(open_id, None)
            if not told:
                if waiting is not None:
                    self._unsaid.add(open_id)  # they are owed a line about it
                return
            self._noticed.discard(open_id)  # for what they wrote now, one may be shown
            owed = open_id in self._unsaid
            self._unsaid.discard(open_id)
            if waiting is None and not owed:
                return
            # Until that line is out the chat stays the program's, and no notice is
            # shown: the line is about the one above it.
            self._telling[open_id] = self._start(self._tell(cid, open_id, _CHANGE_VOID))
        except Exception as exc:
            logger.warning("a waiting change was not dropped: %s", type(exc).__name__)

    async def _tell(self, cid: str, open_id: str, text: str) -> None:
        """Say ``text`` with the person's lock held: it stands above the next notice,
        which is shown with that lock held too."""
        try:
            async with self._lock(open_id):
                await self._say(cid, text)
        finally:
            if self._telling.get(open_id) is asyncio.current_task():
                del self._telling[open_id]

    async def _obey(self, cid: str, word: str, written: float = 0.0, quoted: str = "") -> None:
        open_id = person_of(cid)
        if not open_id:
            return
        answer = word in (CONFIRM, CANCEL)
        # They are told what came of it before the lock is let go: so that line
        # stands above whatever notice comes next. Until then the chat stays the
        # program's, as it was while the change waited.
        async with self._lock(open_id):
            if answer:
                self._showing.add(open_id)
            try:
                try:
                    text = await self._carry_out(cid, open_id, word, written, quoted)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "a word about documents was not carried out: %s", type(exc).__name__
                    )
                    text = _FAILED
                if text:
                    await self._say(cid, text)
            finally:
                if answer:
                    self._showing.discard(open_id)

    async def _carry_out(
        self, cid: str, open_id: str, word: str, written: float = 0.0, quoted: str = ""
    ) -> str:
        if word in (CONFIRM, CANCEL):
            return await self._answered(
                open_id, confirmed=word == CONFIRM, written=written, quoted=quoted
            )
        grants = self.grants()
        if word == TAKE_BACK:
            was_asked = open_id in self._asking
            self._stop_asking(open_id)
            self._offers.pop(open_id, None)
            self._waiting.pop(open_id, None)  # what waited is not made without a grant
            self._unsaid.discard(open_id)
            if await grants.take_back(open_id):
                return _TAKEN_BACK
            return _LINK_DROPPED if was_asked else _NOTHING_TAKEN_BACK
        held = await grants.held(open_id)
        # One that ran out is none: they agree anew, as the page tells the admin.
        gone = held is not None and ran_out(held, self._now())
        if gone:
            held = None
        enabled = load_settings().enabled
        if word == STATE:
            if not enabled:
                return _STATE_OFF_HELD if held else _STATE_OFF
            if held is None:
                return _STATE_LAPSED if gone else _STATE_NONE
            since = time.strftime("%Y-%m-%d", time.localtime(held.since))
            return _STATE_HELD.format(what=_what(held), since=since)
        if word in (ASK, ASK_WRITE):
            if not enabled:
                return _OFF
            scopes = WRITE_SCOPES if word == ASK_WRITE else READ_SCOPES
            if held is not None and held.covers(scopes):
                return _ALREADY_AGREED.format(what=_what(held))
            outcome = await self._offer(cid, open_id, scopes, by_person=True)
            if outcome == "sent":
                return ""  # the notice is the answer
            if outcome == "already":
                return _ALREADY_SENT
            return _NOT_ASKED.get(outcome, _NOT_ASKED_OTHER)
        return ""

    # ── asking a person ────────────────────────────────────────────

    async def _offer(
        self, cid: str, open_id: str, scopes: Iterable[str], *, by_person: bool
    ) -> str:
        """Send the person the notice and a link, and wait for their answer in a
        task. Returns ``sent``, ``already``, ``quiet``, ``unsent`` or why Feishu
        gave no link. The caller holds the person's lock.
        """
        wanted = frozenset(scopes)
        now = self._now()
        pending = self._asking.get(open_id)
        if pending is not None and not pending.task.done():
            if wanted <= pending.scopes and pending.until - now > _STILL_GOOD:
                return "already"
        recent = [at for at in self._offers.get(open_id, []) if now - at < _QUIET_WINDOW]
        if not by_person and len(recent) >= _OFFERS_MAX:
            return "quiet"
        grants = self.grants()
        try:
            code = await grants.ask(sorted(wanted))
        except UserAuthError as exc:
            logger.info("no authorization link was given: %s", exc.kind)
            return exc.kind
        minutes = max(1, int(code.expires_in // 60))
        notice = (_NOTICE_WRITE if _writes(wanted) else _NOTICE_READ).format(minutes=minutes)
        if not await self._say(cid, f"{notice}\n{code.link}", shown=notice + _LINK_NOT_KEPT):
            return "unsent"
        self._stop_asking(open_id)  # an earlier link is no longer waited for
        if not by_person:
            self._offers[open_id] = [*recent, now]
        task = self._start(self._finish(grants, cid, open_id, code, tuple(sorted(wanted))))
        self._asking[open_id] = _Asking(wanted, now + code.expires_in, task)
        return "sent"

    async def _finish(
        self, grants: Grants, cid: str, open_id: str, code: Any, scopes: tuple[str, ...]
    ) -> None:
        """Wait for the answer to one link and tell the person what came of it."""
        try:
            await grants.finish(open_id, code, scopes)
            text = _AGREED_WRITE if _writes(scopes) else _AGREED
        except asyncio.CancelledError:
            raise
        except WrongPerson:
            text = _WRONG_PERSON
        except UserAuthError as exc:
            if exc.kind == "denied":  # their no stands: an AI does not ask again soon
                self._offers[open_id] = [self._now()] * _OFFERS_MAX
            text = _NOT_AGREED.get(exc.kind, _NOT_AGREED_OTHER)
        except TokensUnavailable:
            text = _NOT_KEPT
        except Exception as exc:
            logger.warning("an authorization was not finished: %s", type(exc).__name__)
            text = _NOT_AGREED_OTHER
        finally:
            pending = self._asking.get(open_id)
            if pending is not None and pending.task is asyncio.current_task():
                del self._asking[open_id]
        await self._say(cid, text)

    # ── a change and the person's word on it ───────────────────────

    def _waits(self, open_id: str) -> _Waiting | None:
        """The change this person was shown and has not answered."""
        self.grants()  # what was meant for another app, or another secret, is dropped there
        return self._waiting.get(open_id)

    def room_for(self, cid: str) -> None:
        """Raise ``DocsRefused`` when a change of this person waits, or they were
        shown one and nothing they wrote was taken in since: before anything is
        read for another."""
        open_id = person_of(cid)
        if self._waits(open_id) is not None:
            raise DocsRefused("waiting")
        if open_id in self._noticed:
            raise DocsRefused("shown")

    async def propose(self, cid: str, change: Change) -> None:
        """Show the person of ``cid`` this change and keep it for their answer.

        One change waits at a time, and none takes its place: the person answers
        it or writes something else (which drops it), whenever that is. After it
        no other is shown before they wrote again, and then the program has told
        them what became of this one. So a yes is always to the one notice that
        stands last in the chat, and none stands there unanswered above it.
        Raises ``DocsRefused``; without their grant for changes they have been
        sent the notice and a link by then.
        """
        open_id = person_of(cid)
        await self.token(cid, WRITE_SCOPES)  # on, on the list, and agreed to changes
        while True:
            # What became of the last one is said before the next is shown.
            while (telling := self._telling.get(open_id)) is not None:
                await asyncio.wait({telling})
                if self._telling.get(open_id) is telling:  # it ended without a word
                    del self._telling[open_id]
            async with self._lock(open_id):
                if open_id in self._telling:
                    continue  # they wrote again while this stood in line: that first
                await self._propose(cid, open_id, change)
                return

    async def _propose(self, cid: str, open_id: str, change: Change) -> None:
        """Show it and keep it. The caller holds the person's lock."""
        self.room_for(cid)
        lines = [_CHANGE_HEAD, *change.shown.split("\n"), *_CHANGE_FOOT.split("\n")]
        self._showing.add(open_id)  # from here on no AI writes into this chat
        try:
            async with self._hub.send_gate(cid):  # and what one was sending is out
                sent = await self._show(cid, lines, kept=_CHANGE_KEPT)
            if not sent.sent:
                raise DocsRefused("unsent")
            self._waiting[open_id] = _Waiting(
                change,
                self._now(),
                max(float(sent.created or 0.0), 0.0),
                str(sent.message_id or ""),
            )
        finally:
            self._showing.discard(open_id)
            # Also when the sending failed, for it may have arrived all the same;
            # and what they wrote while it was on its way was not about it.
            self._noticed.add(open_id)

    async def _answered(
        self, open_id: str, *, confirmed: bool, written: float = 0.0, quoted: str = ""
    ) -> str:
        """The person's yes or no to the change they were shown. ``written`` is
        Feishu's time of their message, ``quoted`` the message it replies to, if
        any. The caller holds their lock."""
        self._unsaid.discard(open_id)  # what became of it is said here
        waiting = self._waits(open_id)
        if waiting is None:
            return _NOTHING_WAITS
        now = self._now()
        # a reply to anything but the notice is no answer to it, and ends the waiting
        elsewhere = bool(quoted) and quoted != waiting.notice
        # by this machine's clock, and by Feishu's own where it gave both times: a
        # yes that was written before the notice may arrive long after it
        unread = now - waiting.shown_at < _READ_FIRST or (
            written > 0 and waiting.sent_at > 0 and written - waiting.sent_at < _READ_FIRST
        )
        if confirmed and unread and not elsewhere:
            return _CHANGE_TOO_SOON  # and it goes on waiting
        del self._waiting[open_id]  # one answer, one change: whatever comes of it
        if elsewhere:
            return _CHANGE_ELSEWHERE
        if not confirmed:
            return _CHANGE_DROPPED
        change = waiting.change
        sending = False
        try:
            if refusal := self._no_change_now(open_id):
                return refusal
            grants = self.grants()
            token = await grants.token(open_id, WRITE_SCOPES)
            if change.still_so is not None:
                try:
                    same = await change.still_so(self.api, token)
                except DocsError as exc:
                    if exc.kind != "token":
                        raise
                    # reading again is safe to ask twice; the change itself is sent once
                    token = await grants.token(open_id, WRITE_SCOPES, refused=token)
                    same = await change.still_so(self.api, token)
                if not same:
                    return _CHANGE_OUTDATED
            if refusal := self._no_change_now(open_id):  # switched off while Feishu answered
                return refusal
            sending = True
            return await change.make(self.api, token)
        except NotGranted:
            return _NO_GRANT_NOW
        except UserAuthError as exc:
            return _NO_ANSWER_NOW if exc.kind in ("network", "temporary") else _NO_GRANT_NOW
        except TokensUnavailable:
            return _NOT_CHANGED_OTHER
        except Unsure:
            logger.warning("a confirmed change was sent and Feishu did not answer")
            return _CHANGE_UNSURE
        except DocsError as exc:
            logger.info("a confirmed change was not made: %s", exc)
            return _NOT_CHANGED.get(exc.kind, _NOT_CHANGED_OTHER)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # broken off in the middle: once the request was on its way, nobody knows
            logger.warning("a confirmed change broke off: %s", type(exc).__name__)
            return _CHANGE_UNSURE if sending else _NOT_CHANGED_OTHER

    def _no_change_now(self, open_id: str) -> str:
        """Why nothing of this person's may be changed right now, or ""."""
        if not load_settings().enabled:
            return _CHANGE_OFF
        return "" if self._allowed(open_id) else _NOT_CHANGED_OTHER

    # ── what the tools ask ─────────────────────────────────────────

    async def use(
        self, cid: str, scopes: Iterable[str], call: Callable[[DocsApi, str], Awaitable[_T]]
    ) -> _T:
        """``call(api, token)`` with the token of the person whose private chat ``cid`` is.

        A token Feishu turns down is renewed once. Raises ``DocsRefused``.
        """
        wanted = tuple(scopes)
        token = await self.token(cid, wanted)
        try:
            try:
                return await call(self.api, token)
            except DocsError as exc:
                if exc.kind != "token":
                    raise
            token = await self.token(cid, wanted, refused=token)
            return await call(self.api, token)
        except DocsError as exc:
            logger.info("a request for a person's documents was not answered: %s", exc)
            raise DocsRefused(exc.kind, scopes=exc.scopes) from None

    async def token(self, cid: str, scopes: Iterable[str], *, refused: str = "") -> str:
        """An access token of the person whose private chat ``cid`` is.

        ``refused`` is one Feishu has just turned down. Raises ``DocsRefused`` with
        what to tell the AI. When the person has not agreed (to enough), they
        have been sent the notice and a link by then.
        """
        open_id = person_of(cid)
        if not open_id:
            raise DocsRefused("not_private")
        if not load_settings().enabled:
            raise DocsRefused("off")
        if not self._allowed(open_id):
            raise DocsRefused("not_allowed")
        wanted = tuple(scopes)
        try:
            return await self.grants().token(open_id, wanted, refused=refused)
        except NotGranted:
            pass
        except UserAuthError as exc:
            raise DocsRefused(exc.kind) from None
        except TokensUnavailable:
            raise DocsRefused("store") from None
        async with self._lock(open_id):
            try:
                outcome = await self._offer(cid, open_id, wanted, by_person=False)
            except TokensUnavailable:
                outcome = "store"
        raise DocsRefused(outcome)

    # ── forgetting ─────────────────────────────────────────────────

    async def forget(self, open_id: str) -> bool:
        """This person is done with: no link is waited for, no grant is kept."""
        self._stop_asking(open_id)
        self._offers.pop(open_id, None)
        self._waiting.pop(open_id, None)
        self._unsaid.discard(open_id)
        return await self.grants().take_back(open_id)

    async def forget_all(self) -> int:
        self._stop_asking()
        self._offers.clear()
        self._waiting.clear()
        self._unsaid.clear()
        return await self.grants().take_back_all()

    async def close(self) -> None:
        """Stop waiting for anybody. What people allowed stays kept."""
        self._closed = True
        self._asking.clear()
        self._waiting.clear()
        self._unsaid.clear()
        jobs = list(self._jobs)
        for job in jobs:
            job.cancel()
        for job in jobs:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job
        self._telling.clear()  # one that was stopped before it began has not cleared itself
        if self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.aclose()
            self._http = None
