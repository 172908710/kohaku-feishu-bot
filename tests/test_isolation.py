"""The suite must never write to the user's real KohakuTerrarium directory.

Nor may a test process reach another machine or open anything on the user's
screen.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import webbrowser
from pathlib import Path

import pytest

from kohaku_feishu import paths
from tests.conftest import _REAL_ROOTS, _is_real

ROOT = Path(__file__).resolve().parents[1]

# What a shell inside a running KohakuTerrarium hands down to every program it
# starts. KT_PYTHON names the interpreter KohakuTerrarium runs pip with.
LAUNCHER_VARIABLES = (
    "KT_PYTHON",
    "KT_LAUNCHER_EXEC",
    "KT_BOOTSTRAP_DIR",
    "KT_BUNDLED_RELEASE_DIR",
    "KT_DESKTOP_SHELL",
    "KT_STARTUP_SURFACE",
)


@pytest.mark.parametrize("_run", [1, 2])
def test_every_test_is_isolated(_run: int) -> None:
    # Twice on purpose: isolation once covered only the first test.
    assert not _is_real(paths.root_dir())
    assert not _is_real(paths.cache_dir("cli_x"))
    assert not _is_real(os.environ["KT_CONFIG_DIR"])


def test_writes_to_the_real_directory_are_refused() -> None:
    target = Path(_REAL_ROOTS[0], "feishu-bot-must-not-exist")
    with pytest.raises(RuntimeError, match="real KohakuTerrarium config"):
        target.mkdir()
    with pytest.raises(RuntimeError, match="real KohakuTerrarium config"):
        target.write_text("x")
    assert not target.exists()


def test_a_test_process_leaves_no_directory_behind() -> None:
    # KohakuTerrarium opens its log file below the session directory. On
    # Windows an open file cannot be deleted, so every test process used to
    # leave its directory in the system temp folder.
    code = (
        "import tests.conftest as conftest\n"
        "from kohakuterrarium.utils.logging import get_logger\n"
        "get_logger('isolation').info('open the log file')\n"
        "print('HOME=' + conftest._SESSION_HOME.name)\n"
    )
    done = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    homes = [line[5:] for line in done.stdout.splitlines() if line.startswith("HOME=")]
    assert len(homes) == 1 and "kt-feishu-tests-" in homes[0]
    assert not os.path.exists(homes[0])


def test_a_test_process_does_not_follow_the_kohakuterrarium_it_was_started_under() -> None:
    # Tests are often started from a shell inside a running KohakuTerrarium and
    # inherit its launcher's variables. With KT_PYTHON left in place, an install
    # made from this environment ran pip with the user's own KohakuTerrarium
    # interpreter, which then tried to add libraries to that installation.
    code = (
        "import os\n"
        f"names = {LAUNCHER_VARIABLES!r}\n"
        "os.environ.update(dict.fromkeys(names, 'inherited'))\n"
        "import tests.conftest\n"
        "print('LEFT=' + ','.join(name for name in names if name in os.environ))\n"
    )
    done = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "LEFT=" in done.stdout.splitlines(), done.stdout[-500:]


# KohakuTerrarium builds a model provider in more places than the chat turn (a
# session summary after a turn, for one). A check had replaced the chat model
# only: a creature left on the default model then started that provider's
# sign-in, which opened the user's browser and asked the provider's server for
# a code. The first line of each test fails on its own where the guard is
# missing, so nothing below it runs there. What the tests ask for themselves is
# taken off the list again: the run's summary names what nobody expected.


def test_a_test_process_looks_up_no_other_machine() -> None:
    import tests.conftest as conftest

    assert socket.getaddrinfo is getattr(conftest, "_local_getaddrinfo", None)
    before = len(conftest.refused)
    with pytest.raises(socket.gaierror, match="stay on this machine"):
        socket.getaddrinfo("auth.openai.com", 443)
    with pytest.raises(OSError, match="stay on this machine"):
        socket.create_connection(("open.feishu.cn", 443), timeout=5)
    assert conftest.refused[before:] == ["lookup auth.openai.com", "lookup open.feishu.cn"]
    del conftest.refused[before:]
    # this machine is still reachable: the fake servers of the suite live on it
    assert socket.getaddrinfo("127.0.0.1", 80)
    assert socket.getaddrinfo("localhost", 80)
    assert socket.getaddrinfo(None, 80)


def test_a_test_process_opens_nothing_on_the_screen() -> None:
    import tests.conftest as conftest

    assert webbrowser.open is getattr(conftest, "_no_browser", None)
    before = len(conftest.refused)
    url = "https://auth.openai.com/oauth/authorize"
    assert webbrowser.open(url) is False
    assert webbrowser.open_new(url) is False
    assert webbrowser.open_new_tab(url) is False
    assert webbrowser.get().open(url) is False
    if hasattr(os, "startfile"):
        assert os.startfile(url) is None  # noqa: S606 - the stand-in: it starts nothing
    assert set(conftest.refused[before:]) == {f"browser {url}"}
    del conftest.refused[before:]


# Refusing is not enough. One test opened a hub with nothing replaced; the hub
# went for open.feishu.cn, the test passed all the same, and so it had before
# the refusal existed: every run of it reached the real service. A test whose
# code asks for the outside now fails, and names what was asked for.

_ASKS = '''
import socket
import webbrowser


def test_stays_here():
    assert socket.getaddrinfo("127.0.0.1", 80)


def test_asks_for_another_machine():
    try:  # as product code does: the failure is swallowed and retried later
        socket.getaddrinfo("open.feishu.cn", 443)
    except OSError:
        pass


def test_asks_for_the_screen():
    assert webbrowser.open("https://auth.openai.com/oauth/authorize") is False
'''


def test_a_test_that_asks_for_the_outside_fails_and_is_named(tmp_path: Path) -> None:
    target = tmp_path / "test_asks.py"
    target.write_text(_ASKS, encoding="utf-8")
    done = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [
            sys.executable,
            "-m",
            "pytest",
            str(target),
            "-q",
            "-p",
            "tests.conftest",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(tmp_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    out = done.stdout
    assert done.returncode != 0, out[-1500:]
    assert "3 passed, 2 errors" in out, out[-1500:]
    named = [line for line in out.splitlines() if line.startswith("ERROR ")]
    assert len(named) == 2, out[-1500:]
    assert "test_asks_for_another_machine" in named[0], named
    assert "test_asks_for_the_screen" in named[1], named
    assert "asked for and refused: ['lookup open.feishu.cn']" in out, out[-1500:]
    url = "https://auth.openai.com/oauth/authorize"
    assert f"asked for and refused: ['browser {url}']" in out, out[-1500:]


def test_a_probe_says_on_its_way_out_what_it_was_refused() -> None:
    # The lead's probes import tests.conftest and are no pytest run: nothing
    # printed a summary for them.
    code = (
        "import socket\n"
        "import tests.conftest\n"
        "try:\n"
        "    socket.getaddrinfo('open.feishu.cn', 443)\n"
        "except OSError:\n"
        "    pass\n"
        "print('DONE')\n"
    )
    done = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert done.returncode == 0 and "DONE" in done.stdout, done.stderr[-1500:]
    said = [line for line in done.stderr.splitlines() if line.startswith("kt-feishu isolation")]
    want = "kt-feishu isolation: refused 1 times: ['lookup open.feishu.cn']"
    assert said == [want], done.stderr[-800:]
    quiet = subprocess.run(
        [sys.executable, "-c", "import tests.conftest\nprint('DONE')\n"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert quiet.returncode == 0 and "kt-feishu isolation" not in quiet.stderr, quiet.stderr[-800:]


# A proxy does the looking up itself, out of sight of the refusal: with
# HTTPS_PROXY set, an HTTP client connects to the proxy (often on this very
# machine) and asks it for the other host. The listener below stands for such
# a proxy and answers nothing. The host asked for is under .invalid, which no
# resolver knows: should this check ever be broken on a machine with a real
# proxy, that proxy still finds nothing to connect to.

_VIA_A_PROXY = """
import os
import socket
import threading
import time
import urllib.request

listener = socket.socket()
listener.bind(("127.0.0.1", 0))
listener.listen(4)
asked = []


def serve():
    while True:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        asked.append(conn.recv(200))
        conn.close()


threading.Thread(target=serve, daemon=True).start()
for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ[name] = f"http://127.0.0.1:{listener.getsockname()[1]}"
os.environ.pop("NO_PROXY", None)

import httpx

import tests.conftest

try:
    httpx.get("https://kt-feishu-test.invalid/probe", timeout=5)
    outcome = "answered"
except Exception as exc:
    outcome = type(exc).__name__
time.sleep(0.3)
print("OUTCOME", outcome)
print("THE PROXY WAS ASKED", len(asked))
print("REFUSED", sorted(set(tests.conftest.refused)))
print("URLLIB", sorted(urllib.request.getproxies()))
"""


def test_a_proxy_of_the_environment_is_not_used() -> None:
    done = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", _VIA_A_PROXY],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    out = done.stdout
    assert done.returncode == 0, done.stderr[-1500:]
    assert "THE PROXY WAS ASKED 0" in out, out
    assert "REFUSED ['lookup kt-feishu-test.invalid']" in out, out
    assert "OUTCOME ConnectError" in out, out
    assert "URLLIB ['no']" in out, out
