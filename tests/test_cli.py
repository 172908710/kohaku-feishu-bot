# ruff: noqa: RUF001 -- the command line speaks Chinese (full-width punctuation)
"""The ``kohaku-feishu-bot`` command line, against the fake Feishu."""

from __future__ import annotations

import builtins
import getpass
import io
import sys
from pathlib import Path

import httpx
import pytest

from kohaku_feishu import cli
from kohaku_feishu.api import FeishuApi
from kohaku_feishu.credentials import Credentials, CredentialStore
from kohaku_feishu.paths import root_dir
from kohaku_feishu.ui_owner import UiMemory

from . import fake_feishu
from .fake_feishu import SECOND_TOKEN, TENANT_TOKEN, FakeHttp

APP = "cli_testapp0001"
OTHER_APP = "cli_testapp0002"
SECRET = fake_feishu.APP_SECRET
WRONG_SECRET = "wrong_secret_value_1234"
URL = "https://github.com/Kohaku-Lab/KohakuTerrarium"


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(fake_feishu, "APP_ID", APP)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    server = FakeHttp()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def run(http, monkeypatch, capsys):
    """Run one command; returns (exit code, everything printed)."""

    def _run(*argv, app_id=APP, secret=SECRET, api_factory=None):
        monkeypatch.setattr(builtins, "input", lambda prompt="": print(prompt, end="") or app_id)
        monkeypatch.setattr(getpass, "getpass", lambda prompt="": print(prompt, end="") or secret)

        def factory(creds):
            return FeishuApi(creds.app_id, creds.app_secret, base_url=http.base_url)

        try:
            code = cli.main(list(argv), api_factory=api_factory or factory)
        except SystemExit as exc:
            code = exc.code
        captured = capsys.readouterr()
        text = captured.out + captured.err
        for hidden in (SECRET, WRONG_SECRET, TENANT_TOKEN, SECOND_TOKEN):
            assert hidden not in text
        text.encode("gbk")  # printable on a Chinese Windows console
        return code, text

    return _run


class TestLogin:
    def test_success(self, run):
        code, text = run("login", app_id=f" {APP} ")
        assert code == 0, text
        assert "已保存" in text and "TestBot" in text
        assert "保存并连接" in text and "或重启它" not in text
        assert CredentialStore().load(APP).app_secret == SECRET
        assert CredentialStore().default_app_id() == APP
        assert UiMemory().auto_connect(APP) is False

    def test_says_when_the_environment_wins(self, run, monkeypatch):
        monkeypatch.setenv("FEISHU_APP_ID", OTHER_APP)
        monkeypatch.setenv("FEISHU_APP_SECRET", SECRET)
        code, text = run("login")
        assert code == 0 and "环境变量" in text and OTHER_APP in text, text

    def test_redirected_output_survives_an_unusual_bot_name(self, http, monkeypatch):
        class Api:
            async def bot_info(self) -> dict:
                return {"open_id": "ou_bot", "app_name": "小助手\U0001f916"}  # not GBK

            async def aclose(self) -> None:
                return None

        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="gbk")  # `login > file` on Chinese Windows
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(builtins, "input", lambda prompt="": APP)
        monkeypatch.setattr(getpass, "getpass", lambda prompt="": SECRET)
        code = cli.main(["login"], api_factory=lambda creds: Api())
        out.flush()
        text = raw.getvalue().decode("gbk")
        assert code == 0 and "小助手?" in text and "出错了" not in text, text

    def test_wrong_secret_is_not_saved(self, run):
        code, text = run("login", secret=WRONG_SECRET)
        assert code == 1
        assert "App ID 或 App Secret 不正确" in text and "没有保存" in text
        assert CredentialStore().list_app_ids() == []

    def test_offline_is_not_saved(self, run):
        def refuse(request):
            raise httpx.ConnectError("refused")

        def offline(creds):
            client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
            return FeishuApi(creds.app_id, creds.app_secret, http_client=client)

        code, text = run("login", api_factory=offline)
        assert code == 1 and "连不上飞书服务器" in text
        assert CredentialStore().list_app_ids() == []

    @pytest.mark.parametrize(
        ("app_id", "secret", "expected"),
        [
            (SECRET, SECRET, "App ID 格式不对"),
            (APP, "has space in it", "App Secret 格式不对"),
            ("", SECRET, "请填写 App ID"),
            (APP, "", "请填写 App Secret"),
        ],
    )
    def test_bad_format(self, run, http, app_id, secret, expected):
        code, text = run("login", app_id=app_id, secret=secret)
        assert code == 1 and expected in text
        assert "has space" not in text
        assert http.state.token_requests == 0
        assert CredentialStore().list_app_ids() == []

    def test_cancelled(self, run, monkeypatch, capsys):
        def interrupt(prompt=""):
            raise KeyboardInterrupt

        monkeypatch.setattr(builtins, "input", interrupt)
        assert cli.main(["login"]) == 130
        assert "已取消" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "argv",
        [
            ("login", SECRET),
            ("login", "--app-secret", SECRET),
            ("login", f"--secret={SECRET}"),
            (f"--app-secret={SECRET}", "login"),
            (SECRET,),
            ("status", SECRET),
            ("logout", APP, SECRET),
        ],
    )
    def test_secret_on_the_command_line_is_refused(self, run, http, argv):
        CredentialStore().save(Credentials(APP, SECRET))
        code, text = run(*argv)
        assert code == 2
        assert "App Secret 不能写在命令行里" in text
        assert http.state.token_requests == 0
        assert CredentialStore().load(APP).app_secret == SECRET


class TestStatus:
    def test_nothing_saved(self, run):
        code, text = run("status")
        assert code == 1 and "还没有保存" in text and "login" in text

    def test_lists_apps_and_checks_the_default(self, run):
        CredentialStore().save(Credentials(OTHER_APP, SECRET))
        CredentialStore().save(Credentials(APP, SECRET))
        code, text = run("status")
        assert code == 0, text
        assert f"{APP}（默认）" in text and OTHER_APP in text
        assert f"{OTHER_APP}（默认）" not in text
        assert "TestBot" in text

    def test_failing_check(self, run):
        CredentialStore().save(Credentials(APP, WRONG_SECRET))
        code, text = run("status")
        assert code == 1 and "App ID 或 App Secret 不正确" in text

    def test_damaged_credentials_file(self, run):
        root_dir().mkdir(parents=True, exist_ok=True)
        (root_dir() / "credentials.json").write_text("{bad", encoding="utf-8")
        code, text = run("status")
        assert code == 1 and "凭证文件读不了" in text


class TestLogout:
    def test_default_app(self, run):
        CredentialStore().save(Credentials(APP, SECRET))
        UiMemory().set_auto_connect(APP, True)
        code, text = run("logout")
        assert code == 0, text
        assert APP in text and "断开" in text and "重启" in text
        assert CredentialStore().list_app_ids() == []
        assert UiMemory().auto_connect(APP) is False

    def test_says_which_app_is_next_and_stops_connecting(self, run):
        CredentialStore().save(Credentials(OTHER_APP, SECRET))
        CredentialStore().save(Credentials(APP, SECRET))
        UiMemory().set_auto_connect(OTHER_APP, True)
        code, text = run("logout")
        assert code == 0 and f"现在默认的应用是 {OTHER_APP}" in text, text
        assert UiMemory().auto_connect(OTHER_APP) is False

    def test_named_app(self, run):
        CredentialStore().save(Credentials(APP, SECRET))
        CredentialStore().save(Credentials(OTHER_APP, SECRET))
        code, _ = run("logout", APP)
        assert code == 0
        assert CredentialStore().list_app_ids() == [OTHER_APP]

    @pytest.mark.parametrize("name", [OTHER_APP, "not-an-app-id"])
    def test_unknown_app(self, run, name):
        CredentialStore().save(Credentials(APP, SECRET))
        code, text = run("logout", name)
        assert code == 1 and name not in text
        assert CredentialStore().list_app_ids() == [APP]


class TestHelp:
    @pytest.mark.parametrize(
        "argv",
        [("--help",), ("--version",), ("login", "--help"), ("status", "--help")],
    )
    def test_names_kohakuterrarium(self, run, argv):
        code, text = run(*argv)
        assert code == 0
        assert "KohakuTerrarium" in text and URL in text

    def test_help_is_chinese_and_version_is_shown(self, run):
        _, help_text = run("--help")
        for word in ("用法", "login", "status", "logout", "命令", "选项"):
            assert word in help_text
        assert "usage:" not in help_text and "options:" not in help_text
        _, version = run("--version")
        assert "0.3.2" in version

    def test_no_command(self, run):
        code, text = run()
        assert code == 2 and "login" in text

    def test_console_script_is_declared(self):
        project = (Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8")
        assert '[project.scripts]\nkohaku-feishu-bot = "kohaku_feishu.cli:main"\n' in project
