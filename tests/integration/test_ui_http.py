"""The settings page through KT's own web API.

The package is installed into a temporary config directory and served by KT's
``create_app()``. This covers what the unit tests cannot: that KT accepts the
``ui:`` section of kohaku.yaml, loads the handler, serves the page's files,
passes on who is calling, and delivers each push to the right people.

Nothing here connects to Feishu: credentials are written straight to the
credential file, and the page connects on its own only after the user has
pressed the connect button.
"""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from kohakuterrarium.api import deps
from kohakuterrarium.api.app import create_app
from kohakuterrarium.api.auth.accounts.tokens import create_token
from kohakuterrarium.api.auth.accounts.users import create_user
from kohakuterrarium.api.auth.db import connection, ensure_migrated
from kohakuterrarium.api.ext import owners
from kohakuterrarium.packages.install import install_package
from kohakuterrarium.packages.slots.ui import invalidate_ui_cache
from kohakuterrarium.studio.identity import ui_extensions

from kohaku_feishu.credentials import Credentials, CredentialStore

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "kohaku-feishu-bot"
OWNER = f"package:{PACKAGE}"
PUSHES = "/ws/extensions/owner"
APP = "cli_testapp0001"
SECRET = "test_secret_do_not_log"
# Settings of the machine that would change what create_app() builds.
HOST_ENV = (
    "KT_AUTH_MULTI_USER",
    "KT_AUTH_HOST_TOKEN",
    "KT_AUTH_HOST_TOKEN_FILE",
    "KT_AUTH_ADMIN_TOKEN",
    "KT_AUTH_ADMIN_TOKEN_FILE",
    "KT_AUTH_DB",
    "KT_DESKTOP_LAUNCH_TOKEN",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
)


def _forget_host_state() -> None:
    """Drop what KT keeps from one app to the next in the same process."""
    deps.set_service(None)
    owners.HANDLERS._cache.clear()
    invalidate_ui_cache()


@pytest.fixture()
def installed(monkeypatch, _own_config_dir):
    """This package installed into the test's own, empty KT config dir."""
    for name in HOST_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KT_SESSION_DIR", str(_own_config_dir / "sessions"))
    install_package(str(PACKAGE_ROOT), editable=True, deps="never")
    _forget_host_state()
    yield
    _forget_host_state()


@pytest.fixture()
def saved_app(installed):
    """Credentials on disk, as after an earlier setup."""
    CredentialStore().save(Credentials(app_id=APP, app_secret=SECRET))


@pytest.fixture()
def accounts(installed, monkeypatch, tmp_path) -> dict[str, dict[str, str]]:
    """Accounts are required, and the package's page is on (off by default).

    The headers that an administrator and somebody else send, by role.
    """
    monkeypatch.setenv("KT_AUTH_MULTI_USER", "required")
    monkeypatch.setenv("KT_AUTH_DB", str(tmp_path / "auth.db"))
    ui_extensions.set_enabled(PACKAGE, True)
    invalidate_ui_cache()
    headers = {}
    ensure_migrated()
    with connection() as conn:
        for role in ("admin", "user"):
            user = create_user(conn, f"the-{role}", "a password", role=role, bcrypt_rounds=4)
            token, _ = create_token(conn, user.id, "test")
            headers[role] = {"Authorization": f"Bearer {token}"}
    return headers


@contextlib.contextmanager
def serving():
    """A running KT web app; the page's backend is closed before it stops."""
    app = create_app()
    with TestClient(app) as client:
        try:
            yield client
        finally:
            for _fingerprint, handler in list(owners.HANDLERS._cache.values()):
                client.portal.call(owners.close_handler, handler)


def listed(client) -> dict:
    reply = client.get("/api/extensions/ui")
    assert reply.status_code == 200, reply.text
    [package] = [p for p in reply.json()["packages"] if p["package"] == PACKAGE]
    return package


def read_state(client, **kwargs) -> dict:
    reply = client.post(
        "/api/extensions/owner/state", json={"owner": OWNER}, **kwargs
    )
    assert reply.status_code == 200, reply.text
    assert SECRET not in reply.text
    return reply.json()["state"]


def call(client, action: str, args: dict | None = None, **kwargs):
    body = {"owner": OWNER, "action": action, "args": args or {}}
    reply = client.post("/api/extensions/owner/call", json=body, **kwargs)
    assert SECRET not in reply.text
    return reply


def subscribe(socket) -> None:
    socket.send_json({"op": "subscribe", "id": "page", "owner": OWNER})
    assert socket.receive_json()["type"] == "subscribed"


def wait_push(socket, wanted, timeout: float = 15.0) -> dict:
    """The first pushed state that ``wanted`` accepts.

    Pings while waiting, so that a push that never comes fails the test
    instead of blocking it.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        socket.send_json({"op": "ping"})
        while (frame := socket.receive_json())["type"] != "pong":
            if frame["type"] == "event" and frame["event"] == "state":
                assert SECRET not in json.dumps(frame)
                if wanted(frame["data"]):
                    return frame["data"]
        time.sleep(0.1)
    raise AssertionError("the state was not pushed")


def test_kt_accepts_the_ui_section(installed):
    with serving() as client:
        package = listed(client)
    assert package["error"] == ""
    assert package["enabled"] and package["has_handler"]
    [section] = package["contributes"]
    assert (section["kind"], section["id"]) == ("settings", "feishu-bot")
    assert section["label"] == "飞书机器人"
    assert section["owner"] == OWNER


def test_the_page_files_are_served_as_they_are(installed):
    with serving() as client:
        package = listed(client)
        reply = client.post("/api/extensions/ui/asset-token", json={"package": PACKAGE})
        assert reply.status_code == 200, reply.text
        token = reply.json()["token"]
        files = [package["entry"], *package["styles"]]
        kinds = []
        for name in files:
            served = client.get(f"/api/ext/{PACKAGE}/ui/{token}/{name}")
            assert served.status_code == 200, name
            assert served.content == (PACKAGE_ROOT / "ui" / Path(name).name).read_bytes()
            # a browser refuses to import a module served as anything else
            kinds.append(served.headers["content-type"].split(";")[0])
    assert [Path(name).name for name in files] == ["index.js", "style.css"]
    assert kinds[0] in ("text/javascript", "application/javascript")
    assert kinds[1] == "text/css"


def test_before_anything_is_saved(installed):
    with serving() as client:
        state = read_state(client)
        assert state["admin"] is True
        assert state["connection"]["state"] == "no_credentials"
        assert state["app"]["app_id"] == ""
        assert state["about"]["url"] == "https://github.com/Kohaku-Lab/KohakuTerrarium"
        # the page greys this switch out for the same reason
        reply = call(client, "set_store_unmentioned", {"value": True})
        assert reply.json()["result"] == {"ok": False, "message": "还没填凭证。"}


def test_reads_the_state_and_runs_an_action(saved_app):
    with serving() as client:
        state = read_state(client)
        assert state["app"] == {"app_id": APP, "has_secret": True, "from_env": False}
        assert state["connection"]["state"] == "disconnected"
        assert state["store_unmentioned"] is True

        reply = call(client, "set_store_unmentioned", {"value": False})
        assert reply.status_code == 200, reply.text
        assert reply.json()["result"]["ok"] is True, reply.text
        assert read_state(client)["store_unmentioned"] is False

        assert call(client, "set_store_unmentioned", {"value": "no"}).status_code == 400
        assert call(client, "no_such_action").status_code == 400


def test_a_change_is_pushed_to_the_open_page(saved_app):
    with serving() as client, client.websocket_connect(PUSHES) as socket:
        subscribe(socket)
        assert call(client, "set_store_unmentioned", {"value": False}).status_code == 200
        pushed = wait_push(socket, lambda state: state.get("store_unmentioned") is False)
    assert pushed["admin"] is True


def test_only_an_admin_sees_and_changes_the_settings(saved_app, accounts):
    with serving() as client:
        anonymous = client.post("/api/extensions/owner/state", json={"owner": OWNER})
        assert anonymous.status_code == 401
        assert read_state(client, headers=accounts["admin"])["app"]["app_id"] == APP

        seen = read_state(client, headers=accounts["user"])
        assert sorted(seen) == ["about", "admin", "connection"]
        assert seen["admin"] is False
        assert sorted(seen["connection"]) == ["state", "text"]

        change = ("set_store_unmentioned", {"value": False})
        refused = call(client, *change, headers=accounts["user"])
        assert refused.status_code == 403
        assert refused.json()["detail"]["message"] == "只有管理员可以操作"
        assert read_state(client, headers=accounts["admin"])["store_unmentioned"] is True
        assert call(client, *change, headers=accounts["admin"]).status_code == 200
        assert read_state(client, headers=accounts["admin"])["store_unmentioned"] is False


def test_the_lists_are_pushed_to_the_admin_only(saved_app, accounts):
    with serving() as client:
        with (
            client.websocket_connect(PUSHES, headers=accounts["admin"]) as mine,
            client.websocket_connect(PUSHES, headers=accounts["user"]) as theirs,
        ):
            subscribe(mine)
            subscribe(theirs)
            # the page backend learns who is watching when they read the state
            read_state(client, headers=accounts["admin"])
            read_state(client, headers=accounts["user"])
            change = ("set_store_unmentioned", {"value": False})
            assert call(client, *change, headers=accounts["admin"]).status_code == 200
            full = wait_push(mine, lambda state: state.get("store_unmentioned") is False)
            limited = wait_push(theirs, lambda state: True)
    assert full["admin"] is True and {"allowed", "ignored"} <= set(full)
    assert sorted(limited) == ["about", "admin", "connection"]
    assert limited["admin"] is False
