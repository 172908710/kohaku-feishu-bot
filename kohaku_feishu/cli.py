# ruff: noqa: RUF001 -- the command line speaks Chinese (full-width punctuation)
"""``kohaku-feishu-bot`` command line: login, status, logout.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/cli.py`` with changes:
App ID / App Secret prompts instead of QR login, credentials verified with
Feishu before they are saved, no command-line way to pass the secret,
arguments never echoed back, and all output in Simplified Chinese (plain
characters only, so a Windows console can print it).
"""

from __future__ import annotations

import asyncio
import getpass
import io
import sys
from collections.abc import Callable

from . import __version__
from .api import FeishuApi
from .credentials import (
    ENV_APP_ID,
    ENV_SECRET,
    Credentials,
    CredentialsError,
    CredentialsMissing,
    CredentialStore,
)
from .paths import credentials_path
from .ui_owner import (
    UiMemory,
    check_credentials,
    default_api,
    env_app_id,
    format_problem,
)

__all__ = ["main"]

PROG = "kohaku-feishu-bot"

ABOUT = (
    f"{PROG}：基于 KohakuTerrarium 的飞书机器人插件\n"
    "https://github.com/Kohaku-Lab/KohakuTerrarium"
)

HELP = f"""用法：{PROG} <命令>

命令：
  login              输入 App ID 和 App Secret（Secret 不显示），验证通过后保存
  status             列出已保存的应用，并检查默认应用能不能用
  logout [APP_ID]    删除保存的凭证（不写 APP_ID 时删默认的那个）

选项：
  -h, --help         显示这段说明
  --version          显示版本

App Secret 不能写在命令行里，只能在 login 的提示里输入。

{ABOUT}"""

# Never quotes what was typed: it may well be a secret.
BAD_COMMAND = (
    "命令写错了。注意：App Secret 不能写在命令行里（会留在命令历史里），"
    f"请运行 {PROG} login，按提示输入。\n运行 {PROG} --help 查看用法。"
)

ApiFactory = Callable[[Credentials], FeishuApi]


def main(argv: list[str] | None = None, *, api_factory: ApiFactory | None = None) -> int:
    """Run one command; return the process exit code."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        # redirected output uses the ANSI code page; a bot name may not fit it
        sys.stdout.reconfigure(errors="replace")
    args = list(sys.argv[1:] if argv is None else argv)
    factory = api_factory or default_api
    if "-h" in args or "--help" in args:
        print(HELP)
        return 0
    if args == ["--version"]:
        print(f"{PROG} {__version__}\n{ABOUT}")
        return 0
    if not args:
        print(HELP)
        return 2
    try:
        match args:
            case ["login"]:
                return _login(factory)
            case ["status"]:
                return _status(factory)
            case ["logout"]:
                return _logout(None)
            case ["logout", app_id] if not app_id.startswith("-"):
                return _logout(app_id)
    except (KeyboardInterrupt, EOFError):
        print("\n已取消。")
        return 130
    except CredentialsError:
        print(f"凭证文件读不了，请检查或删除这个文件后重新填写：{credentials_path()}")
        return 1
    except Exception as exc:
        print(f"出错了（{type(exc).__name__}）。请重试。")
        return 1
    print(BAD_COMMAND)
    return 2


def _login(api_factory: ApiFactory) -> int:
    CredentialStore().list_app_ids()  # fail before asking if unreadable
    app_id = input("App ID：").strip()
    app_secret = getpass.getpass("App Secret（输入时不显示）：").strip()
    problem = format_problem(app_id, app_secret)
    if problem:
        print(problem)
        return 1
    creds = Credentials(app_id, app_secret)
    check = asyncio.run(check_credentials(creds, api_factory))
    if check.token_error:
        print(f"{check.token_error}，没有保存。")
        return 1
    CredentialStore().save(creds)
    if check.bot_error:
        print(f"已保存。不过{check.bot_error}。")
    else:
        print(f"已保存。机器人名字：{check.bot_name}。")
    pinned = env_app_id()
    if pinned:
        print(
            f"注意：设置了环境变量 {ENV_APP_ID} / {ENV_SECRET}（应用 {pinned}），"
            "程序优先使用它们，不用这里保存的。"
        )
    print("如果 KohakuTerrarium 正在运行，请到设置页点「保存并连接」（App Secret 可以留空）。")
    return 0


def _status(api_factory: ApiFactory) -> int:
    store = CredentialStore()
    app_ids, default = store.list_app_ids(), store.default_app_id()
    try:
        creds = store.load(None)
    except CredentialsMissing:
        creds = None
    if app_ids:
        print("已保存的应用：")
        for app_id in app_ids:
            print(f"  {app_id}（默认）" if app_id == default else f"  {app_id}")
    else:
        print(f"还没有保存任何应用。运行 {PROG} login 填写。")
    if creds is None:
        return 1
    if env_app_id() == creds.app_id:
        print(f"注意：设置了环境变量 {ENV_APP_ID}，实际使用的是 {creds.app_id}。")
    check = asyncio.run(check_credentials(creds, api_factory))
    problem = check.token_error or check.bot_error
    if problem:
        print(f"检查 {creds.app_id}：{problem}。")
        return 1
    print(f"检查 {creds.app_id}：正常，机器人名字：{check.bot_name}。")
    return 0


def _logout(app_id: str | None) -> int:
    store = CredentialStore()
    default = store.default_app_id()
    if app_id is None and not default:
        print("没有保存的凭证。")
        return 1
    removed = store.remove(app_id)
    if removed is None:
        print(f"没有保存这个应用的凭证。运行 {PROG} status 看看有哪些。")
        return 1
    if removed == default:  # nothing else gets connected in its place
        UiMemory().set_auto_connect(removed, False)
    print(f"已删除 {removed} 的凭证。聊天记录还留在这台电脑上。")
    next_app = store.default_app_id()
    if removed == default and next_app:
        print(f"现在默认的应用是 {next_app}。")
    print(
        "如果 KohakuTerrarium 正在运行，它现在的连接不会马上断开："
        "请在设置页点「断开」，或重启它。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
