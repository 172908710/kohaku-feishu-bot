# ruff: noqa: RUF001 -- the settings page speaks Chinese (full-width punctuation)
"""Package-wide UI owner behind the dashboard's Feishu settings section.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/ui_owner.py`` with
changes: one app per page, App ID / App Secret entry instead of QR binding,
approval of people and groups, a connection that the page holds itself (and
takes again after a restart), rate-limited state pushes per user, and all
user-facing text in Simplified Chinese.

KohakuTerrarium builds one instance per process, the first time anything asks
for it (``ui.handler``).
Nothing returned, pushed or logged here ever carries a secret, a token or a
connection address.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from kohakuterrarium.modules.ui_owner import (
    OwnerArgumentError,
    OwnerForbiddenError,
    UIOwnerMixin,
)
from kohakuterrarium.utils.logging import get_logger

from . import __version__, clouddocs, drawing
from . import hub as hub_mod
from .api import FeishuApi
from .credentials import (
    ENV_APP_ID,
    ENV_SECRET,
    Credentials,
    CredentialsError,
    CredentialsMissing,
    CredentialStore,
    InvalidAppId,
    InvalidAppSecret,
    check_format,
    valid_app_id,
)
from .errors import QUOTA_TEXT, ApiError
from .filelock import FileLock
from .grants import ran_out
from .paths import credentials_path, message_seen_path, root_dir, router_work_dir
from .settings import MAX_LABEL_CHARS, Settings, SettingsError, SettingsUnavailable
from .store import ChatStore, ClearNotCompleteError
from .usertokens import UserTokens

logger = get_logger("kohaku_feishu.ui")

__all__ = [
    "CredentialCheck",
    "FeishuBotUI",
    "UiMemory",
    "check_credentials",
    "env_app_id",
]

PUSH_INTERVAL_S = 1.0
RETRY_INTERVAL_S = 30.0
POLL_INTERVAL_S = 5.0
PROVIDER_TIMEOUT_S = 30.0  # KT itself gives the provider 15, then asks models.dev

# Models that make pictures and hold no conversation. KT leaves out most of what
# is not for chatting; these get through where the provider reports only a name.
_PICTURE_MODEL = re.compile("banana|image", re.IGNORECASE)
# How much of a chat a model added here is sent at most, however much it takes:
# every message carries the whole chat along, and the user pays for that.
_MAX_CONTEXT = 272_000

ABOUT = {
    "package": "kohaku-feishu-bot",
    "version": __version__,
    "text": "基于 KohakuTerrarium",
    "url": "https://github.com/Kohaku-Lab/KohakuTerrarium",
}

STATE_TEXT = {
    "no_credentials": "还没填凭证",
    "disconnected": "没连接",
    "connecting": "连接中",
    "connected": "已连接",
    "reconnecting": "重连中",
    "bad_credentials": "App ID 或 App Secret 不正确",
    "in_use": "被另一个 KohakuTerrarium 占用",
    "offline": "网络不通",
    "error": "连接出错",
}

# How the long connection words "cannot reach Feishu" (longconn.py).
_UNREACHABLE = "连不上飞书服务器"
_TOKEN_ENDPOINT = "tenant_access_token"
_ROUTER_PLUGIN = "feishu_router"
# What the page's "启动" button opens KohakuTerrarium's new-session dialog with.
_ROUTER_CONFIG = "@kohaku-feishu-bot/creatures/feishu-router"
# The connection is up, but Feishu has the app turned off or not released.
_APP_DISABLED = (
    "应用在飞书里还没有启用，现在收不到消息。请发布版本并等管理员审批；"
    "已经发布过的话，请公司的飞书管理员在管理后台启用它。启用后这里会自动更新。"
)
# What "测试连接" answers when the credentials are right but the app is like that.
_TEST_APP_DISABLED = (
    "凭证没问题，但应用在飞书里还没有启用，现在收不到消息。请发布版本并等管理员审批；"
    "已经发布过的话，请公司的飞书管理员在管理后台启用它。"
)
_FORBIDDEN = "只有管理员可以操作"
# What people allowed for their documents went from this computer, and Feishu was
# not asked to void it, or it is not known that it was. Nobody can use it any more:
# it was kept here alone. A week is how long Feishu lets a renewal be had.
_GRANTS_ONLY_HERE = (
    "机器人现在没连着飞书，所以只删掉了这台电脑上存的授权凭证，没有请飞书作废；"
    "飞书那边的最长 7 天后自己失效。"
)
# The way through the bot broke off. Mostly that is this computer's doing, before
# Feishu was asked at all; what Feishu itself turns down breaks nothing off.
_GRANTS_FEISHU_UNKNOWN = (
    "取消的过程中程序出了错，所以只能确定这台电脑上存的授权凭证已经删掉，"
    "不确定有没有请到飞书作废；飞书那边的最长 7 天后自己失效。"
)
# How to move an AI to the current app. A feed or router without a fixed app
# asks for the default one each time it starts (FeishuFeedTrigger._acquire_hub,
# FeishuRouterPlugin.on_agent_start).
_SWITCH_AI = (
    "把这些 AI 停掉再启动，它们就会改用现在的应用 {current}"
    "（用 feishu-router 的，停掉再启动 router 就行）；"
    "配置里写明了应用的 AI 除外，要改它的配置。"
)
_FILL_FIRST = "先在下面填好凭证，然后把这些 AI 停掉再启动。"
# The long connection is up before bot_info answers (hub.start); until it
# does, the hub refuses every event.
_NO_BOT_INFO = (
    "已连上飞书，但还读不到机器人信息，现在收不到消息。应用发布版本并审批通过后"
    "会自动恢复；一直这样的话，请到飞书开放平台确认应用已开启「机器人」能力。"
)
# One process holds the connection of a bot. The page runs in the server's own, so
# the AIs have to be there too; the names are those of KT's settings.
_OWN_PROCESS = (
    "KohakuTerrarium 现在让 AI 在单独的进程里运行，飞书机器人不支持这种方式，所以没有连接。"
    "请到「设置 → 行为 → 高级」，把「生物在哪里运行」改成「在服务器里」，"
    "再重新启动 KohakuTerrarium。"
)
# Added to what the long connection says when Feishu turned it down for good and
# the credentials are not the reason. Quoted by the user documentation.
_NOT_RETRIED = (
    "这种情况不会自动重试。如果应用还没发布，请先在飞书开放平台发布版本并审批通过，"
    "再回到这里点「保存并连接」（App Secret 框可以留空）。"
)


# ── checking a pair of credentials ──────────────────────────────────


@dataclass(frozen=True)
class CredentialCheck:
    """What Feishu said about one App ID / App Secret pair (display text).

    ``token_error`` means the pair was not accepted; ``bot_error`` means the
    pair works but the bot's own information could not be read.
    """

    token_error: str = ""
    bot_name: str = ""
    bot_error: str = ""
    bot: dict | None = None  # the bot_info answer itself, when there was one
    error: ApiError | None = None  # what Feishu refused with


def default_api(creds: Credentials) -> FeishuApi:
    return FeishuApi(creds.app_id, creds.app_secret)


async def check_credentials(
    creds: Credentials, api_factory: Callable[[Credentials], FeishuApi] = default_api
) -> CredentialCheck:
    """Fetch a token and the bot's information; save nothing, connect nothing."""
    api = api_factory(creds)
    try:
        bot = await api.bot_info()  # fetches the token first
    except ApiError as exc:
        if exc.endpoint == _TOKEN_ENDPOINT:
            return CredentialCheck(token_error=_token_problem(exc), error=exc)
        return CredentialCheck(bot_error=_bot_problem(exc), error=exc)
    finally:
        with contextlib.suppress(Exception):
            await api.aclose()
    if not bot.get("open_id"):
        return CredentialCheck(
            bot_error="应用还没有开启「机器人」能力，请到飞书开放平台开启并发布版本",
            bot=bot,
        )
    return CredentialCheck(bot_name=str(bot.get("app_name") or ""), bot=bot)


def _is_outage(exc: ApiError) -> bool:
    """Feishu's own trouble, nothing the user set up wrong."""
    return exc.category == "temporary" or (exc.http_status or 0) >= 500


def _bot_problem(exc: ApiError) -> str:
    if exc.category == "quota":
        return QUOTA_TEXT.rstrip("。")  # the callers end the sentence
    if exc.category == "network":
        return "现在读不到机器人信息（网络不通）"
    if exc.category == "rate_limited":
        return "现在读不到机器人信息（飞书限流了，过一分钟再点「测试连接」）"
    if _is_outage(exc):
        return "现在读不到机器人信息（飞书暂时出了问题）"
    return (
        f"读不到机器人信息（错误码 {exc.code}）。应用还没发布版本时会这样，"
        "发布并审批通过后会自动恢复；一直这样的话，请到飞书开放平台确认应用已开启「机器人」能力"
    )


def _token_problem(exc: ApiError) -> str:
    match exc.category:
        case "bad_credentials":
            return "App ID 或 App Secret 不正确"
        case "network":
            return "连不上飞书服务器，请检查这台电脑的网络"
        case "rate_limited":
            return "飞书限流了，请过一分钟再试"
        case "quota":
            return "飞书这个月的调用额度用完了，现在验证不了这组凭证"
    if _is_outage(exc):
        return "飞书暂时出了问题，请过一会儿再试"
    return f"飞书没有接受这组凭证（错误码 {exc.code}）"


def format_problem(app_id: str, app_secret: str) -> str:
    """Why a typed pair cannot be used, or "" — never quoting what was typed."""
    if not app_id:
        return "请填写 App ID。"
    if not app_secret:
        return "请填写 App Secret。"
    try:
        check_format(app_id, app_secret)
    except InvalidAppId:
        return (
            "App ID 格式不对：应该是 cli_ 开头的一串字母和数字。"
            "请到飞书开放平台的「凭证与基础信息」里复制。"
        )
    except InvalidAppSecret:
        return "App Secret 格式不对：请重新复制，中间不要有空格。"
    return ""


# ── what the page remembers between runs ────────────────────────────


class UiMemory:
    """``feishu-bot/ui.json``: which app connects by itself, the last app used,
    and when an earlier version saw the ids it queued. No secrets, no message
    content.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or root_dir() / "ui.json"

    @staticmethod
    def _empty() -> dict:
        return {"auto_connect": [], "last_app": "", "seen": {}}

    def _read(self) -> tuple[dict, bool]:
        """Return (data, damaged); a damaged file reads as empty."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._empty(), False
        except (OSError, ValueError):
            return self._empty(), True
        if not (
            isinstance(data, dict)
            and isinstance(data.get("auto_connect"), list)
            and isinstance(data.get("last_app"), str)
            and isinstance(data.get("seen"), dict)
        ):
            return self._empty(), True
        return data, False

    def _update(self, mutate: Callable[[dict], None]) -> None:
        """Locked read-modify-write; a damaged file is replaced."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self.path.with_name(self.path.name + ".lock")):
            data, _ = self._read()
            mutate(data)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    @property
    def damaged(self) -> bool:
        return self._read()[1]

    def auto_connect(self, app_id: str) -> bool:
        return app_id in self._read()[0]["auto_connect"]

    def set_auto_connect(self, app_id: str, value: bool) -> None:
        """Connect ``app_id`` by itself from now on, or stop connecting any.

        The page manages one app, so at most one is ever marked: an older mark
        must not bring that app online after a disconnect or a deletion.
        """

        def mutate(data: dict) -> None:
            data["auto_connect"] = [app_id] if value else []
            data["last_app"] = app_id

        self._update(mutate)

    def last_app(self) -> str:
        return str(self._read()[0]["last_app"])

    def seen(self, app_id: str) -> dict[str, tuple[float, float]]:
        """Return id -> (first seen, last seen)."""
        rows = self._read()[0]["seen"].get(app_id)
        result: dict[str, tuple[float, float]] = {}
        if isinstance(rows, dict):
            for ident, pair in rows.items():
                with contextlib.suppress(TypeError, ValueError, IndexError):
                    result[ident] = (float(pair[0]), float(pair[1]))
        return result

# ── helpers ─────────────────────────────────────────────────────────


def env_app_id() -> str:
    """The app the environment provides (both variables set), or ""."""
    app_id = os.environ.get(ENV_APP_ID, "").strip()
    secret = os.environ.get(ENV_SECRET, "").strip()
    return app_id if secret and valid_app_id(app_id) else ""


def _is_admin(context: Any) -> bool:
    """Single-user hosts have one user; on a multi-user host only admins pass."""
    if context is None or not getattr(context, "multi_user", False):
        return True
    return bool(getattr(context, "is_admin", False))


def _public_view(state: dict) -> dict:
    """What a signed-in user who is not an admin may see."""
    connection = state["connection"]
    return {
        "admin": False,
        "connection": {"state": connection["state"], "text": connection["text"]},
        "about": dict(ABOUT),
    }


def _ok(message: str) -> dict:
    return {"ok": True, "message": message}


def _fail(message: str) -> dict:
    return {"ok": False, "message": message}


def _text(args: dict, key: str, *, required: bool = True) -> str:
    value = args.get(key, None if required else "")
    if not isinstance(value, str):
        raise OwnerArgumentError(f"参数 {key} 应该是文字。")
    return value.strip()


def _flag(args: dict, key: str, default: bool | None = None) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise OwnerArgumentError(f"参数 {key} 应该是 true 或 false。")
    return value


def _target(args: dict) -> tuple[str, str]:
    kind, ident = _text(args, "type"), _text(args, "id")
    if kind not in ("p2p", "group") or not ident:
        raise OwnerArgumentError("参数 type 应该是 p2p 或 group，id 不能为空。")
    return kind, ident


def _name_scopes(hub: hub_mod.FeishuHub | None, rows: list[dict]) -> list[str]:
    """The permissions to open so the nameless rows get names, as the console
    calls them; empty when no permission is what is missing.
    """
    if hub is None:
        return []
    missing = hub.names_missing
    nameless = {row["type"] for row in rows if not row["name"]}
    wanted = []
    if "p2p" in nameless and "contact" in missing:
        wanted += ["获取通讯录基本信息", "获取用户基本信息"]
    elif "p2p" in nameless and "user_name" in missing:
        wanted.append("获取用户基本信息")
    if "group" in nameless and "chat" in missing:
        wanted.append("查看群信息")
    return wanted


def _allow_key(kind: str) -> str:
    return "allow_users" if kind == "p2p" else "allow_chats"


def _note_app_state(hub: hub_mod.FeishuHub | None, check: CredentialCheck) -> None:
    """Let a running hub take what a check just read, and resume asking often."""
    if hub is None:
        return
    if check.error is not None:
        hub.note_api_error(check.error)
    if check.bot is not None:
        hub.note_bot_info(check.bot)
    # a refused token means bot_info was never asked: that is still owed
    hub.look_again(asked=not check.token_error)


def _default_model_chosen() -> bool | None:
    """Whether the user set a default model in KT; None when that cannot be told.

    Not ``get_default_model()``: with nothing set it falls back to whichever
    provider has a key, which nobody chose.
    """
    try:
        from kohakuterrarium.llm.profiles.backends import load_yaml_store

        return bool(load_yaml_store().get("default_model"))
    except Exception as exc:
        logger.debug("default model not read", error=type(exc).__name__)
        return None


def _model_id(entry: dict) -> str:
    return f"{entry['provider']}/{entry['name']}"


def _builds_another_ai(backend_type: str) -> bool:
    """Whether KT builds a package's own kind of AI for such a model.

    ``feishu-chat`` and ``feishu-router`` would not be what runs then.
    """
    from kohakuterrarium.llm.profiles.backend_registry import bound_backend

    return bound_backend(backend_type) is not None


def _read_models() -> tuple[list[dict], str]:
    """(the models an AI here can use, the one the user made the default).

    Reads KT's files and sign-ins and writes nothing; not for the event loop.
    """
    from kohakuterrarium.llm.profiles.backends import load_yaml_store
    from kohakuterrarium.llm.profiles.resolve import list_all

    entries = list_all()
    usable = [
        {"id": _model_id(e), "name": e["name"], "provider": e["provider"]}
        for e in entries
        if e.get("available") and not _builds_another_ai(e.get("backend_type", ""))
    ]
    current = str(load_yaml_store().get("default_model") or "")
    if current:  # KT marks the entry it means, however the default is spelled
        meant = next((e for e in entries if e.get("is_default")), None)
        current = _model_id(meant) if meant else current.partition("@")[0]
    return usable, current


def _providers_to_ask() -> list[str]:
    """The providers that can be used here and can say which models they have."""
    from kohakuterrarium.studio.identity.llm.backends import list_backends

    return [
        row["name"]
        for row in list_backends()
        if row.get("available")
        and row.get("model_discovery")
        and not _builds_another_ai(row["backend_type"])
    ]


async def _ask_provider(provider: str) -> list[dict]:
    """The models of ``provider`` that KT has no preset for, each as KT's draft.

    Goes over the network the way KT's own "浏览服务商模型" does; KT keeps the
    answer for ten minutes.
    """
    from kohakuterrarium.llm.discovery.cache import cached_discover_models
    from kohakuterrarium.llm.presets.drafts import catalog_rows

    asked = cached_discover_models(provider)
    snapshot = await asyncio.wait_for(asked, PROVIDER_TIMEOUT_S)
    rows = await asyncio.to_thread(catalog_rows, provider, list(snapshot.models))
    return [
        row["preset"]
        for row in rows
        if not row["has_preset"] and not _PICTURE_MODEL.search(row["id"])
    ]


def _add_model(draft: dict) -> dict:
    """Save a draft of ``_ask_provider`` as a preset, as KT's settings would."""
    from kohakuterrarium.studio.identity.llm.profiles import save_profile_record

    fields = dict(draft)
    if (fields.get("max_context") or 0) > _MAX_CONTEXT:
        fields["max_context"] = _MAX_CONTEXT
    save_profile_record(**fields, create_only=True, catalog_model_id=draft["model"])
    return {"id": _model_id(draft), "name": draft["name"], "provider": draft["provider"]}


def _save_default_model(
    model_id: str, offers: dict[str, dict]
) -> tuple[dict | None, bool]:
    """Make a model of ``_read_models`` KT's default, or one of ``offers``.

    ``offers`` are drafts by id; the one chosen is added first.
    (the model, or None for any other id; whether KT took it).
    """
    from kohakuterrarium.llm.profiles.backends import load_yaml_store
    from kohakuterrarium.studio.identity.llm.default import resolve_and_set_default

    model = next((m for m in _read_models()[0] if m["id"] == model_id), None)
    if model is None:
        draft = offers.get(model_id)
        if draft is None or draft["provider"] not in _providers_to_ask():
            return None, False
        model = _add_model(draft)
    stored = str(load_yaml_store().get("default_model") or "")
    if stored.partition("@")[0] == model_id:
        return model, True  # writing it again would drop ``@reasoning=high``
    _, error = resolve_and_set_default(model_id)  # what KT's settings call
    return model, not error


def _setup_facts(app_id: str, hub: hub_mod.FeishuHub | None) -> dict:
    """What the page needs to tick off its setup steps. Writes nothing."""
    return {
        "app_status": hub.app_status if hub is not None else "unknown",
        "message_seen": bool(app_id) and message_seen_path(app_id).exists(),
        "default_model": _default_model_chosen(),
        "router_config": _ROUTER_CONFIG,
        # shown where the dashboard has no dialog to fill it in by itself
        "router_workdir": str(router_work_dir()),
    }


def _describe(hub: hub_mod.FeishuHub) -> tuple[str, str]:
    """Map a running hub to (state word, detail for the user)."""
    status = hub.status
    state, error = status["state"], str(status["last_error"] or "")
    if state == "ready":
        if hub.quota_exhausted:
            return "connected", QUOTA_TEXT
        return "connected", "" if hub.bot_open_id else _NO_BOT_INFO
    if state in ("unbound", "stopped"):
        return "disconnected", ""
    if state == "fatal":
        # looked for in the connection's own words, before anything is added:
        # the advice below names the App Secret too
        if "App Secret" in error:
            return "bad_credentials", (
                "请到飞书开放平台复制正确的 App ID 和 App Secret，"
                "重新点「保存并连接」。"
            )
        return "error", f"{error}。{_NOT_RETRIED}"
    if error == "network" or error.startswith(_UNREACHABLE):
        return "offline", "连不上飞书服务器，会自动重试。请检查这台电脑的网络。"
    if not (hub.bot_open_id or getattr(hub.conn, "last_error", "")):
        error = ""  # only the question who the bot is has failed, not this
    if error.startswith("unexpected error"):
        error = "出错了" + error.removeprefix("unexpected error ").strip()
    elif error and error.isascii():  # an internal English reason
        error = "连接出了问题，会自动重试。"
    return ("reconnecting" if state == "reconnecting" else "connecting"), error


def _routers(hub: hub_mod.FeishuHub) -> int:
    """How many ``feishu_router`` AIs are listening on this hub."""
    return sum(
        getattr(getattr(listener, "__self__", None), "name", "") == _ROUTER_PLUGIN
        for listener in hub.listeners
    )


def _creatures_apart() -> bool:
    """Whether KT runs the AIs in a process of their own, as it does unless told not to."""
    from kohakuterrarium.studio.identity.node_settings import runs_separate

    return runs_separate()


def _users(hub: hub_mod.FeishuHub | None) -> tuple[int, int]:
    """(AIs with a feed, routers) on ``hub``: what the connection line counts."""
    return (0, 0) if hub is None else (len(hub.feeds), _routers(hub))


def _unguarded() -> list[dict[str, str]]:
    """The AIs on any connection that get nothing from Feishu, each with why."""
    hubs = hub_mod.running_hubs().values()
    held = {(one["name"], one["reason"]) for hub in hubs for one in hub.unguarded}
    return [{"name": name, "reason": reason} for name, reason in sorted(held)]


# ── the owner ───────────────────────────────────────────────────────


class FeishuBotUI(UIOwnerMixin):
    """State and actions of the settings page, for the default app."""

    def __init__(
        self,
        *,
        api_factory: Callable[[Credentials], FeishuApi] | None = None,
        push_interval: float = PUSH_INTERVAL_S,
        retry_interval: float = RETRY_INTERVAL_S,
        poll_interval: float = POLL_INTERVAL_S,
    ) -> None:
        self._api_factory = api_factory or default_api
        self._push_interval = push_interval
        self._retry_interval = retry_interval
        self._memory = UiMemory()
        self._apart = _creatures_apart()  # KT, too, reads it only as it starts
        self._hub: hub_mod.FeishuHub | None = None  # the page's own reference
        self._watched: hub_mod.FeishuHub | None = None  # where we listen
        self._seen_app = ""  # the app in the last state handed out
        self._seen_word = ""  # and its connection word
        self._seen_current = ""  # the default app then
        self._seen_others: list[str] = []  # and what it said about other apps
        self._seen_users = (0, 0)  # and how many AIs and routers it counted
        self._seen_unguarded: list[dict[str, str]] = []  # and which AIs get nothing
        self._seen_setup: dict | None = None  # and the facts behind the steps
        self._lock = asyncio.Lock()  # one action or (re)connect at a time
        self._autostart: asyncio.Task[None] | None = None
        self._retry_task: asyncio.Task[None] | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_interval = poll_interval
        self._push_handle: asyncio.TimerHandle | None = None
        self._last_push = float("-inf")
        self._names_wanted = False
        self._offers: dict[str, dict] = {}  # what the providers have, by model id
        # multi-user only: user id -> is admin, for targeted pushes
        self._viewers: dict[int, bool] = {}
        self._closed = False
        self._ensure_started()

    # ── UI owner interface ─────────────────────────────────────────

    def ui_state(self, context: Any = None) -> dict:
        self._ensure_started()
        self._remember_viewer(context)
        if _is_admin(context):
            self._names_wanted = True
        state = self._full_state()
        self._want_names()
        return state if _is_admin(context) else _public_view(state)

    async def ui_call(self, action: str, args: dict, context: Any = None) -> dict:
        self._ensure_started()
        self._remember_viewer(context)
        if not _is_admin(context):
            raise OwnerForbiddenError(_FORBIDDEN)
        run = self._parse(action, args if isinstance(args, dict) else {})
        closed = _fail("设置页后台已经关闭，请刷新页面。")
        if self._closed:
            return closed
        if action == "list_provider_models":  # may take long and changes nothing
            return await self._guarded(action, run)
        async with self._lock:
            if self._closed:
                return closed
            result = await self._guarded(action, run)
        self._changed()
        return result

    async def aclose(self) -> None:
        """Let go of the hub and stop every background job."""
        if self._closed:
            return
        self._closed = True
        if self._push_handle is not None:
            self._push_handle.cancel()
            self._push_handle = None
        tasks = [
            t
            for t in (self._autostart, self._retry_task, self._poll_task)
            if t is not None
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        async with self._lock:
            self._watch(None)
            await self._release()

    # ── actions ────────────────────────────────────────────────────

    def _parse(self, action: str, args: dict) -> Callable[[], Awaitable[dict]]:
        """Check the arguments and return the action ready to run."""
        match action:
            case "save_connect":
                return partial(
                    self._save_connect,
                    _text(args, "app_id"),
                    _text(args, "app_secret", required=False),
                )
            case "test":
                return self._test
            case "disconnect":
                return self._disconnect
            case "delete_credentials":
                return partial(
                    self._delete_credentials,
                    _text(args, "app_id"),
                    _flag(args, "clear_history", False),
                )
            case "clear_history":
                return partial(self._clear_history, _text(args, "app_id"))
            case "set_store_unmentioned":
                return partial(self._set_store_unmentioned, _flag(args, "value"))
            case "set_drawing":
                return partial(self._set_drawing, _flag(args, "value"))
            case "set_docs":
                return partial(self._set_docs, _flag(args, "value"))
            case "forget_docs":
                open_id = _text(args, "id")
                if not open_id:
                    raise OwnerArgumentError("参数 id 不能为空。")
                return partial(self._forget_docs, open_id)
            case "set_label":
                kind, ident = _target(args)
                return partial(self._set_label, kind, ident, _text(args, "label"))
            case "restore":
                return partial(self._restore, *_target(args))
            case "remove":
                return partial(self._remove, *_target(args))
            case "prepare_router":
                return self._prepare_router
            case "list_models":
                return self._list_models
            case "list_provider_models":
                return self._list_provider_models
            case "set_model":
                return partial(self._set_model, _text(args, "id"))
        raise OwnerArgumentError("不认识的操作。")

    async def _guarded(
        self, action: str, run: Callable[[], Awaitable[dict]]
    ) -> dict:
        """Turn every failure into a message; only the type of a surprise."""
        try:
            return await run()
        except SettingsUnavailable as exc:
            return _fail(self._unreadable_settings(exc.app_id))
        except SettingsError:
            return _fail("设置文件写不进去，请检查磁盘后再试。")
        except CredentialsError:
            return _fail(self._unreadable_credentials())
        except Exception as exc:
            name = type(exc).__name__
            logger.warning("settings action failed", action=action, error=name)
            return _fail(
                f"出错了（{name}）。请重试；还不行就看 KohakuTerrarium 的日志。"
            )

    async def _save_connect(self, app_id: str, app_secret: str) -> dict:
        CredentialStore().list_app_ids()  # fail now if the file cannot be read
        if app_id and not app_secret and valid_app_id(app_id):
            with contextlib.suppress(CredentialsMissing):
                app_secret = CredentialStore().saved(app_id).app_secret
        problem = format_problem(app_id, app_secret)
        if problem:
            return _fail(problem)
        pinned, note = env_app_id(), ""
        if pinned and pinned != app_id:
            return _fail(
                f"这台电脑设置了环境变量 {ENV_APP_ID}，程序只会使用它指定的应用 "
                f"{pinned}，填别的应用不会生效，没有保存。要换应用，请先删掉环境变量 "
                f"{ENV_APP_ID} / {ENV_SECRET}，再重启 KohakuTerrarium。"
            )
        if pinned and os.environ.get(ENV_SECRET, "").strip() != app_secret:
            note = "注意：环境变量里的 Secret 和这次填的不一样，实际用的是环境变量里的。"
        creds = Credentials(app_id, app_secret)
        check = await check_credentials(creds, self._api_factory)
        if check.token_error:
            _note_app_state(hub_mod.running_hubs().get(app_id), check)
            return _fail(f"{check.token_error}，没有保存。")
        CredentialStore().save(creds)
        self._memory.set_auto_connect(app_id, True)
        self._cancel_retry()
        if self._apart:
            return _fail("凭证已保存，但现在连不上，原因写在这一页的最上面。")
        try:
            hub = await self._connect(app_id)
            await hub_mod.apply_credentials(app_id)  # a running hub switches over
            if hub.status["state"] == "fatal":
                await hub.restart()
            _note_app_state(hub, check)
        except hub_mod.BotInUse:
            self._schedule_retry()
            return _fail(
                "凭证已保存，但这个机器人正在被另一个 KohakuTerrarium 使用。"
                "请关掉那一个，关掉后这里会自动连上。"
            )
        except Exception as exc:
            name = type(exc).__name__
            logger.warning("connect after save failed", error=name)
            return _fail(
                f"凭证已保存，但连接时出错了（{name}）。"
                "请重启 KohakuTerrarium，再打开这个页面看看。"
            )
        note += "".join(self._other_connections(app_id, app_id))
        if check.bot_error:
            return _ok(f"已保存，正在连接。不过{check.bot_error}。{note}")
        return _ok(f"已保存，正在连接（机器人：{check.bot_name}）。{note}")

    async def _test(self) -> dict:
        creds, error = self._current()
        if error:
            return _fail(error)
        if creds is None:
            return _fail("还没填凭证。请填好后点「保存并连接」。")
        check = await check_credentials(creds, self._api_factory)
        _note_app_state(hub_mod.running_hubs().get(creds.app_id), check)
        if check.token_error:
            return _fail(f"{check.token_error}。")
        if check.bot_error:
            return _fail(f"凭证没问题，但{check.bot_error}。")
        # by the answer just read: there may be no hub to ask
        if hub_mod.app_status_of(check.bot) == "disabled":
            return _fail(_TEST_APP_DISABLED)
        return _ok(f"连接正常，机器人名字：{check.bot_name}。")

    async def _list_models(self) -> dict:
        """The models the page offers. Not part of the state: reading them costs."""
        # asked when the page is opened or returned to, never by its polling
        hub = hub_mod.running_hubs().get(self._app_id())
        if hub is not None:
            hub.look_again()
        try:
            models, current = await asyncio.to_thread(_read_models)
        except Exception as exc:
            logger.warning("model list not read", error=type(exc).__name__)
            return {**_fail("读不出模型列表。"), "models": [], "current": ""}
        return {**_ok(""), "models": models, "current": current}

    async def _list_provider_models(self) -> dict:
        """What the providers have beyond ``_list_models``. Asks them for it."""
        try:
            providers = await asyncio.to_thread(_providers_to_ask)
        except Exception as exc:
            logger.warning("providers not read", error=type(exc).__name__)
            nothing = {"models": [], "failed": []}
            return _fail("读不出供应商的模型列表。") | nothing
        answers = await asyncio.gather(
            *map(_ask_provider, providers), return_exceptions=True
        )
        offers: dict[str, dict] = {}
        failed = []
        for provider, answer in zip(providers, answers, strict=True):
            if isinstance(answer, BaseException):  # its words may name an address
                logger.warning("provider not read", error=type(answer).__name__)
                failed.append(provider)
                continue
            for draft in answer:
                offers.setdefault(_model_id(draft), draft)
        self._offers |= offers  # another page may still show what it was told before
        models = [
            {"id": id_, "name": draft["name"], "provider": draft["provider"]}
            for id_, draft in offers.items()
        ]
        return _ok("") | {"models": models, "failed": failed}

    async def _set_model(self, model_id: str) -> dict:
        not_saved = "没有保存成功，请再试一次。"
        try:
            model, saved = await asyncio.to_thread(
                _save_default_model, model_id, self._offers
            )
        except Exception as exc:  # KT's words may name files: say only that
            logger.warning("default model not saved", error=type(exc).__name__)
            return _fail(not_saved)
        if model is None:
            return _fail("这个模型现在不能用，请重新选一个。")
        if saved:
            return _ok(f"已设为默认模型：{model['name']}（{model['provider']}）。")
        if "@" in model["name"]:  # KT cannot look it up
            return _fail(
                "没有保存成功：KohakuTerrarium 设不了名字里带 @ 的模型。"
                "到「设置 → 模型」里给它换个不带 @ 的名字再选。"
            )
        return _fail(not_saved)

    async def _prepare_router(self) -> dict:
        """Make the folder ``feishu-router`` is started in, and say where it is."""
        folder = router_work_dir()
        folder.mkdir(parents=True, exist_ok=True)  # KT wants it to exist
        return _ok("工作目录已经准备好。") | {"path": str(folder)}

    async def _disconnect(self) -> dict:
        app_id = self._app_id()
        if not app_id:
            return _fail("还没填凭证，没有连接可以断开。")
        self._memory.set_auto_connect(app_id, False)
        self._cancel_retry()
        await self._release()
        hub = hub_mod.running_hubs().get(app_id)
        no_auto = "以后打开设置页时不会自动连接"
        creds, _ = self._current()  # with nothing saved, no AI can connect
        again = "启动使用飞书的 AI 时仍然会连上" if creds else ""
        if hub is None:
            if hub_mod.held_elsewhere(app_id):
                return _ok(
                    f"已断开。这个机器人现在连在另一个 KohakuTerrarium 上。{no_auto}。"
                )
            tail = f"；{again}。" if again else "。"
            return _ok(f"已断开，机器人现在不在线。{no_auto}{tail}")
        if hub.feeds:
            user = f"还有 {len(hub.feeds)} 个 AI 在使用这个机器人"
            until = "它们停止"
        else:
            user = "KohakuTerrarium 里还有功能在使用这个机器人"
            until = "它停止"
        tail = f"之后{again}。" if again else ""
        return _ok(f"设置页已断开，{no_auto}。{user}，连接会保持到{until}。{tail}")

    def _moved_on(self, shown: str) -> str:
        """Why a destructive action must not run, or "": the page is stale."""
        creds, _ = self._current()
        if shown != (creds.app_id if creds else ""):
            return "页面上的应用已经变了，请刷新页面看清楚后再试。"
        return ""

    async def _delete_credentials(self, shown: str, clear_history: bool) -> dict:
        stale = self._moved_on(shown)
        if stale:
            return _fail(stale)
        store = CredentialStore()
        app_id = self._app_id()  # the one on the page, never another
        from_env = bool(app_id) and env_app_id() == app_id
        if app_id not in store.list_app_ids():
            if from_env:
                return _fail(
                    "现在用的是这台电脑环境变量里的凭证，这里没有保存过，删不了。"
                    f"要停用请删掉环境变量 {ENV_APP_ID} / {ENV_SECRET} 后重启。"
                )
            return _fail("没有保存的凭证。")
        self._memory.set_auto_connect(app_id, False)
        self._cancel_retry()
        # What people allowed for their documents was given to this app and goes with
        # it: now, while a hub can still take it back at Feishu. Not when the
        # environment keeps the app in use.
        granted, not_forgotten, only_here = (
            (0, "", "") if from_env else await self._forget_grants(app_id)
        )
        await self._release()
        store.remove(app_id)
        hub = hub_mod.running_hubs().get(app_id)
        await hub_mod.apply_credentials(app_id)  # unbinds a hub others still hold
        message = (
            "凭证已删除。在用和不回复的名单还保留着，"
            "以后重新填写这个应用时会继续生效。"
        )
        if granted:
            message += f"{granted} 个人的文档授权也一起清掉了。{only_here}"
        if not_forgotten:
            message += (
                f"同事的文档授权没有清掉（{not_forgotten}），"
                f"请手动删除这个文件：{UserTokens(app_id).path}。"
            )
        if from_env:
            message += "这台电脑的环境变量里还有这个应用的凭证，程序仍会使用它。"
        elif hub is not None:
            message += "正在使用这个机器人的 AI 现在收不到也发不出消息了。"
        remaining, _ = self._current()
        other = remaining.app_id if remaining else ""
        if other == app_id:
            other = ""
        if other:
            message += f"这台电脑上还保存着另一个应用 {other} 的凭证，页面现在显示的是它。"
        if not clear_history:
            if other:  # the button would now clear the other app's history
                return _ok(
                    message
                    + "刚删除的应用的聊天记录还留在这台电脑上，重新填写它的凭证后才能清空。"
                )
            return _ok(
                message
                + "聊天记录还留在这台电脑上，需要的话点「清空聊天记录」。"
            )
        problem = await self._wipe(app_id)
        if problem:
            return _fail(message + "但是" + problem)
        return _ok(message + "聊天记录也清空了。")

    async def _clear_history(self, shown: str) -> dict:
        stale = self._moved_on(shown)
        if stale:
            return _fail(stale)
        app_id = self._app_id()
        if not app_id:
            return _fail("没有聊天记录可清：还没填过凭证。")
        problem = await self._wipe(app_id)
        if problem:
            return _fail(problem)
        return _ok("聊天记录已清空。KohakuTerrarium 里 AI 自己的对话记录不受影响。")

    async def _wipe(self, app_id: str) -> str:
        """Clear the local history; return "" or why it is not fully cleared."""
        try:
            await hub_mod.clear_app_history(app_id)
        except hub_mod.BotInUse:
            return (
                "这个机器人正被另一个 KohakuTerrarium 使用，这里清不了。"
                "请关掉那一个再清，或者到那一个的设置页里清。"
            )
        except ClearNotCompleteError:
            return (
                "聊天记录没有完全清干净：记录库正在被读取。"
                "请关掉其他打开着的 KohakuTerrarium，再点一次「清空聊天记录」。"
            )
        except hub_mod.ClearIncomplete:
            return (
                "聊天记录没有完全清干净：有缓存文件删不掉（可能正被别的程序打开）。"
                "请关掉打开它的程序，再点一次「清空聊天记录」。"
            )
        except Exception as exc:
            name = type(exc).__name__
            logger.warning("clearing history failed", error=name)
            return (
                f"聊天记录没有清干净：出错了（{name}）。"
                "请重启 KohakuTerrarium 后再点一次「清空聊天记录」。"
            )
        return ""

    async def _restore(self, kind: str, ident: str) -> dict:
        app_id = self._app_id()
        if not app_id:
            return _fail("还没填凭证。")
        settings = Settings(app_id)
        if ident not in settings.snapshot()["ignored"]:
            return _fail("「不回复的」里没有这一项，请刷新页面。")
        if kind == "group":
            settings.allow_chat(ident)
        else:
            settings.allow_user(ident)
        return _ok("已恢复，下一条消息就会回。")

    async def _remove(self, kind: str, ident: str) -> dict:
        app_id = self._app_id()
        if not app_id:
            return _fail("还没填凭证。")
        settings = Settings(app_id)
        if ident not in settings.snapshot()[_allow_key(kind)]:
            return _fail("名单里没有这一项，请刷新页面。")
        removed = "已移除，立刻生效。要再回复，在「不回复的」里点恢复。"
        if kind == "group":
            settings.disallow_chat(ident)
            return _ok(removed)
        settings.disallow_user(ident)
        # nothing of theirs is kept: nor what they allowed for their documents
        granted, not_forgotten, only_here = await self._forget_grants(app_id, ident)
        if not_forgotten:
            return _ok(
                f"{removed}但他的文档授权没有清掉（{not_forgotten}），"
                "请在「不回复的」里点恢复，再移除一次。"
            )
        return _ok(removed + (f"他的文档授权也一起取消了。{only_here}" if granted else ""))

    async def _set_label(self, kind: str, ident: str, label: str) -> dict:
        app_id = self._app_id()
        if not app_id:
            return _fail("还没填凭证。")
        if len(label) > MAX_LABEL_CHARS:
            return _fail(f"备注最多 {MAX_LABEL_CHARS} 个字。")
        settings = Settings(app_id)
        if ident not in settings.snapshot()[_allow_key(kind)]:
            return _fail("只能给在用的人或群写备注。")
        settings.set_label(ident, label)
        return _ok("备注已保存。" if label else "备注已删除。")

    async def _set_store_unmentioned(self, value: bool) -> dict:
        app_id = self._app_id()
        if not app_id:
            return _fail("还没填凭证。")
        Settings(app_id).set_store_unmentioned(value)
        if value:
            return _ok("已打开：群里没 @ 机器人的消息也会存下来当上下文。")
        return _ok("已关闭：群里只存 @ 机器人的消息。")

    async def _set_drawing(self, value: bool) -> dict:
        try:
            drawing.save_settings(drawing.DrawingSettings(enabled=value))
        except OSError:
            return _fail("这项设置没有保存成功，请再试一次。")
        if value:
            return _ok("已打开画图：没有张数上限，会用掉中转站账号的额度。")
        return _ok("已关闭画图。")

    async def _set_docs(self, value: bool) -> dict:
        try:
            clouddocs.save_settings(clouddocs.DocsSettings(enabled=value))
        except OSError:
            return _fail("这项设置没有保存成功，请再试一次。")
        if value:
            return _ok(
                "已打开文档功能，只在私聊里有。同事发「文档授权」并在飞书里点同意之后，"
                "AI 才能看他本人能看的文档；要改，他还要再同意一次，"
                "每次改之前也要他本人回「确认修改」。"
            )
        return _ok(
            "已关闭文档功能，AI 现在看不了也改不了任何人的文档。"
            "已经授权的人不用重新授权，再打开就能接着用。"
        )

    async def _forget_docs(self, open_id: str) -> dict:
        app_id = self._app_id()
        if not app_id:
            return _fail("还没填凭证。")
        granted, not_forgotten, only_here = await self._forget_grants(app_id, open_id)
        if not_forgotten:
            return _fail(f"没有取消成功（{not_forgotten}），请再试一次。")
        if not granted:
            return _fail("这个人现在没有文档授权，请刷新页面。")
        return _ok(
            f"已取消他的文档授权。{only_here}他要再用，重新发「文档授权」并点同意就行。"
        )

    async def _forget_grants(
        self, app_id: str, open_id: str | None = None
    ) -> tuple[int, str, str]:
        """Forget what one person, or everybody, allowed for their documents: with a
        hub that has the app, at Feishu too; else what this computer keeps, which
        is all there is of it. Returns how many grants went, where it failed the
        kind of failure, and where Feishu was not asked to void them, or not
        without a failure, the sentence that tells the admin so. Never raises."""
        tokens = UserTokens(app_id)
        try:
            before = await asyncio.to_thread(tokens.people)
        except Exception:
            before = {}  # what cannot be read is told below, where it is dropped
        held = len(before) if open_id is None else int(open_id in before)
        only_here = _GRANTS_ONLY_HERE
        hub = hub_mod.running_hubs().get(app_id)
        if hub is not None and not hub.unbound:
            try:
                if open_id is None:
                    return await hub.docs.forget_all(), "", ""
                return int(await hub.docs.forget(open_id)), "", ""
            except Exception as exc:
                # what this computer keeps goes all the same, below
                logger.warning("taking document grants back failed", error=type(exc).__name__)
                only_here = _GRANTS_FEISHU_UNKNOWN
        try:
            if open_id is None:
                gone = len(await asyncio.to_thread(tokens.drop_all))
            else:
                gone = int(await asyncio.to_thread(tokens.drop, open_id) is not None)
        except Exception as exc:
            name = type(exc).__name__
            logger.warning("forgetting document grants failed", error=name)
            return 0, name, ""
        # A hub that failed may have dropped them here before it did: they are gone
        # now, and were held when this began.
        return max(gone, held), "", only_here

    # ── the connection the page holds ──────────────────────────────

    def _current(self) -> tuple[Credentials | None, str]:
        """Return the default app's credentials, or why they cannot be read."""
        try:
            return CredentialStore().load(None), ""
        except CredentialsMissing:
            return None, ""
        except CredentialsError:
            return None, self._unreadable_credentials()

    def _app_id(self) -> str:
        """The app the page manages; after a deletion, the one it managed last."""
        creds, _ = self._current()
        if creds is not None:
            return creds.app_id
        if self._hub is not None:
            return self._hub.app_id
        last = self._memory.last_app()
        return last if valid_app_id(last) else ""

    async def _connect(self, app_id: str) -> hub_mod.FeishuHub:
        """Hold exactly one reference on this app's hub."""
        if self._hub is not None and hub_mod.running_hubs().get(app_id) is not self._hub:
            await self._release()
        if self._hub is None:
            self._hub = await hub_mod.acquire(app_id)
        self._watch(self._hub)
        return self._hub

    async def _release(self) -> None:
        hub, self._hub = self._hub, None
        if hub is not None and hub_mod.running_hubs().get(hub.app_id) is hub:
            # runs to the end even if the request is cancelled: a half-closed
            # hub would keep the process lock
            await asyncio.shield(hub_mod.release(hub))

    def _ensure_started(self) -> None:
        """Connect by itself once, as soon as there is an event loop."""
        if self._autostart is not None or self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # built outside a loop: the first request starts it
        self._autostart = loop.create_task(
            self._auto_connect(), name="feishu-ui-autoconnect"
        )
        self._poll_task = loop.create_task(self._poll_hubs(), name="feishu-ui-poll")

    async def _poll_hubs(self) -> None:
        """Look for what nobody announces: a hub an AI opens or closes, and
        another process letting go of the bot.
        """
        while not self._closed:
            await asyncio.sleep(self._poll_interval)
            app_id = self._seen_app
            try:
                moved = bool(app_id) and (
                    hub_mod.running_hubs().get(app_id) is not self._watched
                )
                freed = self._seen_word == "in_use" and not hub_mod.held_elsewhere(
                    app_id
                )
                others = self._other_connections(app_id, self._seen_current)
                users = _users(hub_mod.running_hubs().get(app_id) if app_id else None)
                unguarded = _unguarded()
                setup = _setup_facts(
                    app_id, hub_mod.running_hubs().get(app_id) if app_id else None
                )
            except Exception as exc:
                logger.warning("connection poll failed", error=type(exc).__name__)
                continue
            changed = (
                others != self._seen_others
                or users != self._seen_users
                or unguarded != self._seen_unguarded
                or (self._seen_setup is not None and setup != self._seen_setup)
            )
            if moved or freed or changed:
                self._changed()

    async def _auto_connect(self) -> None:
        if self._apart:
            return
        try:
            async with self._lock:
                creds, _ = self._current()
                if creds is None or not self._memory.auto_connect(creds.app_id):
                    return
                try:
                    await self._connect(creds.app_id)
                except hub_mod.BotInUse:
                    self._schedule_retry()
            self._changed()
        except Exception as exc:
            logger.warning("auto connect failed", error=type(exc).__name__)

    def _schedule_retry(self) -> None:
        """Take over once the other process lets go of the bot."""
        if self._closed or (self._retry_task and not self._retry_task.done()):
            return
        self._retry_task = asyncio.get_running_loop().create_task(
            self._retry_connect(), name="feishu-ui-retry"
        )

    def _cancel_retry(self) -> None:
        if self._retry_task is not None:
            self._retry_task.cancel()
            self._retry_task = None

    async def _retry_connect(self) -> None:
        while not self._closed:
            await asyncio.sleep(self._retry_interval)
            async with self._lock:
                try:
                    creds, _ = self._current()
                    if creds is None or not self._memory.auto_connect(creds.app_id):
                        return
                    await self._connect(creds.app_id)
                except hub_mod.BotInUse:
                    continue
                except Exception as exc:
                    logger.warning("auto connect failed", error=type(exc).__name__)
                    continue
            self._changed()
            return

    # ── state ──────────────────────────────────────────────────────

    def _full_state(self) -> dict:
        """Everything an admin sees. Never raises."""
        state = {
            "admin": True,
            "app": {"app_id": "", "has_secret": False, "from_env": False},
            "connection": {},
            "warnings": [],
            "unguarded": [],
            "settings_error": "",
            "allowed": [],
            "ignored": [],
            "name_scopes": [],
            "store_unmentioned": True,
            # here already: the box must be right whatever else fails below
            "drawing": {
                "enabled": drawing.load_settings().enabled,
                "last_failure": None,
            },
            "docs": {"enabled": clouddocs.load_settings().enabled, "people": [], "error": ""},
            "setup": {
                "app_status": "unknown",
                "message_seen": False,
                "default_model": None,
                "router_config": _ROUTER_CONFIG,
                "router_workdir": "",
            },
            "about": dict(ABOUT),
        }
        try:
            creds, creds_error = self._current()
            if creds is not None:
                state["app"] = {
                    "app_id": creds.app_id,
                    "has_secret": True,
                    "from_env": env_app_id() == creds.app_id,
                }
            app_id = creds.app_id if creds else self._hub and self._hub.app_id
            self._seen_app = app_id or ""
            self._seen_current = creds.app_id if creds else ""
            hub = hub_mod.running_hubs().get(app_id) if app_id else None
            if not self._closed:
                self._watch(hub)
            state["connection"] = self._connection(creds, creds_error, hub)
            self._seen_word = state["connection"]["state"]
            self._seen_users = _users(hub)
            self._seen_others = self._other_connections(
                self._seen_app, self._seen_current
            )
            state["warnings"] = (
                self._warnings(state["app"]["from_env"]) + self._seen_others
            )
            state["drawing"]["last_failure"] = drawing.last_failure()
            state["unguarded"] = self._seen_unguarded = _unguarded()
            state["setup"] = self._seen_setup = _setup_facts(self._seen_app, hub)
            if creds is not None:
                state.update(self._people(creds.app_id, hub))
                known = state["allowed"] + state["ignored"]
                state["docs"].update(self._docs_people(creds.app_id, known))
            if hub is not None and not state["settings_error"]:
                state["settings_error"] = hub.admit_error
        except Exception as exc:
            name = type(exc).__name__
            logger.warning("settings state failed", error=name)
            state["connection"] = self._broken_connection(name)
        return state

    def _connection(
        self,
        creds: Credentials | None,
        creds_error: str,
        hub: hub_mod.FeishuHub | None,
    ) -> dict:
        try:
            app_id = creds.app_id if creds else ""
            auto = bool(app_id) and self._memory.auto_connect(app_id)
            bot_name, detail = "", ""
            if hub is not None:
                bot_name = str(hub.status["bot_name"])
            feeds, routers = _users(hub)
            if creds_error:
                word, detail = "error", creds_error
            elif creds is None:
                word = "no_credentials"
                if hub is not None:
                    detail = (
                        "凭证已经删除，但之前的连接还在。"
                        "点「断开」或重启 KohakuTerrarium。"
                    )
            elif hub is not None:
                word, detail = _describe(hub)
                if word == "connected" and hub.app_status == "disabled":
                    detail = _APP_DISABLED
            elif not self._apart and hub_mod.held_elsewhere(app_id):
                word, detail = "in_use", "请关掉另一个 KohakuTerrarium。"
                if auto:
                    detail += "关掉后这里会自动连上。"
            else:
                word = "disconnected"
            return {
                "state": word,
                "text": STATE_TEXT[word],
                "detail": detail,
                "bot_name": bot_name,
                "held_by_settings": hub is not None and hub is self._hub,
                "auto_connect": auto,
                "ai_count": feeds,
                "routers": routers,
            }
        except Exception as exc:
            name = type(exc).__name__
            logger.warning("connection state failed", error=name)
            return self._broken_connection(name)

    @staticmethod
    def _broken_connection(error_type: str) -> dict:
        return {
            "state": "error",
            "text": STATE_TEXT["error"],
            "detail": f"内部出错（{error_type}）。",
            "bot_name": "",
            "held_by_settings": False,
            "auto_connect": False,
            "ai_count": 0,
            "routers": 0,
        }

    def _warnings(self, from_env: bool) -> list[str]:
        warnings = []
        if self._apart:
            warnings.append(_OWN_PROCESS)
        if self._memory.damaged:
            warnings.append(
                "记录「是否自动连接」的文件读不了，打开设置页时不会自动连接。"
                f"点一次「保存并连接」即可修好。文件位置：{self._memory.path}"
            )
        if from_env:
            warnings.append(
                f"这台电脑设置了环境变量 {ENV_APP_ID} / {ENV_SECRET}，"
                "程序优先使用它们，而不是这里保存的凭证。"
            )
        return warnings

    def _other_connections(self, shown: str, current: str) -> list[str]:
        """One sentence per open connection of an app the page is not showing.

        ``shown`` is the app the connection line describes, ``current`` the one
        an AI would get if it started now ("" with nothing saved).
        """
        lines = []
        for app_id, hub in sorted(hub_mod.running_hubs().items()):
            if app_id == shown:
                continue
            ais = len(hub.feeds) + _routers(hub)
            if not ais:
                lines.append(
                    f"设置页还连着另一个应用 {app_id}。点「保存并连接」会改连现在的应用。"
                    if hub is self._hub
                    else f"KohakuTerrarium 里还有功能连着另一个应用 {app_id}。"
                )
                continue
            if hub.unbound:
                head = (
                    f"应用 {app_id} 的凭证已经删除，还有 {ais} 个 AI 挂在它上面，"
                    "收不到也发不出消息。"
                )
            else:
                head = f"另一个应用 {app_id} 也还连着，有 {ais} 个 AI 在用它收发消息。"
            fix = _SWITCH_AI.format(current=current) if current else _FILL_FIRST
            lines.append(head + fix)
        return lines

    def _people(self, app_id: str, hub: hub_mod.FeishuHub | None) -> dict:
        """Who is answered, who is not any more, and the toggle."""
        try:
            data = Settings(app_id).snapshot()
        except SettingsUnavailable:
            return {"settings_error": self._unreadable_settings(app_id)}
        seen = self._memory.seen(app_id)
        said = hub.store.sender_names() if hub is not None else {}

        def row(kind: str, ident: str, first: float | None, last: float | None):
            name = ""
            if hub is not None and kind == "group":
                name = hub.store.conv_name(f"group:{ident}") or hub.store.page_name(ident)[0]
            elif hub is not None:
                name = hub.store.page_name(ident)[0] or said.get(ident, "")
            return {
                "type": kind,
                "id": ident,
                "label": data["labels"].get(ident, ""),
                "code": ChatStore.short_code(ident),
                "name": hub_mod.clean_name(name),
                "first_seen": first,
                "last_seen": last,
            }

        allowed = []
        for kind in ("p2p", "group"):
            for ident in data[_allow_key(kind)]:
                first, last = seen.get(ident, (None, None))
                meta = hub.store.conv_meta(f"{kind}:{ident}") if hub else None
                # only with messages: clearing the history stamps the time too
                if meta and meta.get("head", 0) >= meta.get("low", 0):
                    last = max(last or 0.0, float(meta.get("last_seen") or 0.0)) or None
                allowed.append(row(kind, ident, first, last))
        ignored = [
            row(
                "group" if ident.startswith("oc_") else "p2p",
                ident,
                *seen.get(ident, (None, None)),
            )
            for ident in data["ignored"]
        ]
        return {
            "name_scopes": _name_scopes(hub, allowed + ignored),
            "allowed": allowed,
            "ignored": ignored,
            "store_unmentioned": data["store_unmentioned"],
        }

    @staticmethod
    def _docs_people(app_id: str, rows: list[dict]) -> dict:
        """Who let the AI into their documents, and how far. Nothing of a token.
        ``rows`` are the people the page knows, for their names. Never raises."""
        try:
            held = UserTokens(app_id).people()
        except Exception as exc:
            name = type(exc).__name__
            logger.warning("document grants unreadable", error=name)
            return {"people": [], "error": f"读不出谁授权过文档（{name}）。"}
        known = {row["id"]: row for row in rows if row["type"] == "p2p"}
        now = time.time()
        people = [
            {
                "id": open_id,
                "label": known.get(open_id, {}).get("label", ""),
                "name": known.get(open_id, {}).get("name", ""),
                "code": ChatStore.short_code(open_id),
                "can_change": grant.covers(clouddocs.WRITE_SCOPES),
                "since": grant.since,
                # unused for a week, Feishu lets it run out: they agree anew then,
                # and the program asks them to, by the same rule as this
                "lapsed": ran_out(grant, now),
            }
            for open_id, grant in held.items()
        ]
        people.sort(key=lambda person: (person["since"], person["id"]))
        return {"people": people, "error": ""}

    @staticmethod
    def _unreadable_settings(app_id: str) -> str:
        return (
            "设置文件读不了，机器人现在不会回复任何人。"
            f"请检查或删除这个文件：{Settings(app_id).path}"
        )

    @staticmethod
    def _unreadable_credentials() -> str:
        return (
            "凭证文件读不了，请检查或删除这个文件后重新填写："
            f"{credentials_path()}"
        )

    # ── pushes ─────────────────────────────────────────────────────

    def _remember_viewer(self, context: Any) -> None:
        if context is not None and getattr(context, "multi_user", False):
            if context.user_id is not None:
                self._viewers[context.user_id] = bool(context.is_admin)

    def _watch(self, hub: hub_mod.FeishuHub | None) -> None:
        """Listen to the hub that exists now (ours or one an AI opened)."""
        if hub is self._watched:
            return
        if self._watched is not None:
            self._watched.remove_listener(self._on_hub_change)
        self._watched = hub
        if hub is not None:
            hub.add_listener(self._on_hub_change)

    def _want_names(self) -> None:
        """After the page was opened, have the hub fill in missing names, as
        soon as there is one: it may still be connecting at that moment.
        """
        if self._names_wanted and self._hub is not None:
            self._names_wanted = False
            self._hub.refresh_names()

    def _on_hub_change(self, kind: str, cid: str) -> None:
        self._changed()

    def _changed(self) -> None:
        """Push soon, at most once per interval; later changes share one push."""
        if self._closed or self._push_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max(0.0, self._last_push + self._push_interval - loop.time())
        self._push_handle = loop.call_later(delay, self._push)

    def _push(self) -> None:
        self._push_handle = None
        if self._closed:
            return
        self._last_push = asyncio.get_running_loop().time()
        self._want_names()
        try:
            state = self._full_state()
            if not self._viewers:
                # KT delivers an untargeted push to single-user subscribers only
                self.ui_emit("state", state)
                return
            for user_id, admin in list(self._viewers.items()):
                view = state if admin else _public_view(state)
                self.ui_emit("state", view, user_id=user_id)
        except Exception as exc:
            logger.warning("settings push failed", error=type(exc).__name__)
