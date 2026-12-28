"""Shared fixtures: fail-closed test isolation.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``tests/safety.py`` with changes:
the whole test process is re-homed when this file is imported, before any
test module can import KohakuTerrarium, an audit hook refuses every write
below the real config directory, the variables of a KohakuTerrarium
launcher the tests were started under are dropped, and the process can
neither look up another machine nor open anything on the user's screen.
"""

from __future__ import annotations

import atexit
import logging
import os
import socket
import sys
import tempfile
import webbrowser
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Fail-closed isolation: active for every test, whether or not it asks for it
# ---------------------------------------------------------------------------


def _norm(path: object) -> str:
    return os.path.normcase(os.path.abspath(os.fsdecode(path)))  # type: ignore[arg-type]


_REAL_ROOTS = tuple(
    {
        _norm(root)
        for root in (
            os.path.join(os.path.expanduser("~"), ".kohakuterrarium"),
            os.environ.get("KT_CONFIG_DIR"),
        )
        if root
    }
)
_SECRET_FILES = ("api_keys.yaml", "auth.db", "llm_profiles.yaml", "codex-auth.json")
_WRITE_EVENTS = {
    "os.mkdir",
    "os.remove",
    "os.rename",
    "os.rmdir",
    "os.link",
    "os.symlink",
    "os.truncate",
    "shutil.rmtree",
    "sqlite3.connect",
}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _is_real(path: object) -> bool:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False  # an already open file descriptor
    full = _norm(path)
    return any(full == root or full.startswith(root + os.sep) for root in _REAL_ROOTS)


def _audit(event: str, args: tuple) -> None:  # pragma: no cover - audit hook
    if event == "open":
        path, _mode, flags = args
        if not _is_real(path):
            return
        writes = isinstance(flags, int) and bool(flags & _WRITE_FLAGS)
        if writes or os.path.basename(_norm(path)) in _SECRET_FILES:
            raise RuntimeError(f"test touched the real KohakuTerrarium config: {event}")
    elif event in _WRITE_EVENTS and any(_is_real(arg) for arg in args[:2]):
        raise RuntimeError(f"test touched the real KohakuTerrarium config: {event}")


_SESSION_HOME = tempfile.TemporaryDirectory(prefix="kt-feishu-tests-", ignore_cleanup_errors=True)
_SESSION_CONFIG = Path(_SESSION_HOME.name, "kt-config")
_SESSION_CONFIG.mkdir()
os.environ["KT_CONFIG_DIR"] = str(_SESSION_CONFIG)
os.environ.pop("KT_SESSION_DIR", None)
# The bot needs the AIs in the process of the settings page (see the README).
os.environ["KT_NODE_PROCESS"] = "same"
# A shell inside a running KohakuTerrarium hands its launcher's variables down
# to the tests. KT_PYTHON names the interpreter KohakuTerrarium runs pip with:
# left in place, an install made from this environment runs pip with the
# user's own KohakuTerrarium interpreter instead of this one.
for _name in (
    "KT_PYTHON",
    "KT_LAUNCHER_EXEC",
    "KT_BOOTSTRAP_DIR",
    "KT_BUNDLED_RELEASE_DIR",
    "KT_DESKTOP_SHELL",
    "KT_STARTUP_SURFACE",
):
    os.environ.pop(_name, None)
sys.addaudithook(_audit)


def _remove_session_home() -> None:  # pragma: no cover - runs at interpreter exit
    """Remove the session directory when the process ends.

    KohakuTerrarium opens its log file below it at import, and Windows cannot
    delete an open file: without this every test process left its directory
    behind in the system temp folder. Registered after the directory was
    made; exit handlers run last-in first-out, so this runs before the
    directory's own best-effort cleanup.
    """
    home = _norm(_SESSION_HOME.name)
    names = list(logging.root.manager.loggerDict)
    for logger in [logging.getLogger(), *(logging.getLogger(name) for name in names)]:
        for handler in list(logger.handlers):
            target = getattr(handler, "baseFilename", None)
            if target and _norm(target).startswith(home + os.sep):
                logger.removeHandler(handler)
                handler.close()
    _SESSION_HOME.cleanup()


atexit.register(_remove_session_home)

# ---------------------------------------------------------------------------
# A test process stays on this machine and opens nothing on the user's screen
# ---------------------------------------------------------------------------
# KohakuTerrarium builds a model provider in more places than the chat turn: a
# session summary after a turn, compaction, a sub-agent's own model. A creature
# left on the default model then starts that provider's sign-in, which opens
# the user's browser and asks the provider's server for a code. Whatever a test
# or a probe forgot to replace, neither may happen from here.
#
# Names are refused, not addresses: a connection to a literal address of
# another machine is not caught.
#
# A proxy would do the looking up itself, out of sight of that refusal: an HTTP
# client then connects to the proxy, often on this very machine, and asks it
# for the other host. So no proxy is used either: not one from the
# environment, and not Windows' own setting, which urllib and httpx consult
# only while the environment names none.

_THIS_MACHINE = frozenset(
    {"", "localhost", "127.0.0.1", "::1", "0.0.0.0", "::", socket.gethostname().lower()}  # noqa: S104
)
refused: list[str] = []  # what was asked for and not done
_getaddrinfo = socket.getaddrinfo


def _local_getaddrinfo(host, *args, **kwargs):
    name = host.decode("ascii", "replace") if isinstance(host, (bytes, bytearray)) else host
    if name is None or str(name).lower() in _THIS_MACHINE:
        return _getaddrinfo(host, *args, **kwargs)
    refused.append(f"lookup {name}")
    raise socket.gaierror(
        socket.EAI_NONAME, f"kt-feishu tests stay on this machine: {name!r} was not looked up"
    )


def _no_browser(url, *args, **kwargs) -> bool:
    refused.append(f"browser {url}")
    return False


class _NoBrowser:
    open = open_new = open_new_tab = staticmethod(_no_browser)


def _no_startfile(path, *args, **kwargs) -> None:
    refused.append(f"browser {path}")


for _name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_name, None)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"

socket.getaddrinfo = _local_getaddrinfo
webbrowser.open = _no_browser
webbrowser.get = lambda *args, **kwargs: _NoBrowser()
if hasattr(os, "startfile"):
    os.startfile = _no_startfile


_said: list[bool] = []  # a pytest run has listed what was refused


def pytest_terminal_summary(terminalreporter) -> None:  # pragma: no cover
    """Say so when something tried to leave this machine during the run."""
    if refused:
        _said.append(True)
        terminalreporter.section("kt-feishu isolation")
        terminalreporter.line(f"refused {len(refused)} times: {sorted(set(refused))[:20]}")


def _say_what_was_refused() -> None:  # pragma: no cover - runs at interpreter exit
    """A probe is no pytest run and gets no summary: say it on the way out."""
    if refused and not _said:
        sys.stderr.write(
            f"kt-feishu isolation: refused {len(refused)} times: {sorted(set(refused))[:20]}\n"
        )


atexit.register(_say_what_was_refused)


@pytest.fixture(autouse=True)
def _stays_on_this_machine():
    """Fail the test whose code asked for another machine or the user's screen.

    The request was refused either way. But a test that passes while the code
    under it goes for the real service does not test what it says, and before
    the refusal existed it did reach the real service, on every run.
    """
    before = len(refused)
    yield
    asked = refused[before:]
    if asked:
        pytest.fail(f"asked for and refused: {sorted(set(asked))}", pytrace=False)


@pytest.fixture(autouse=True)
def _own_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give every test its own empty config directory."""
    root = tmp_path / "isolated-kt-config"
    root.mkdir()
    monkeypatch.setenv("KT_CONFIG_DIR", str(root))
    return root


@pytest.fixture
def safety(_own_config_dir: Path) -> Path:
    """Return this test's isolated config root."""
    return _own_config_dir


@pytest.fixture
def debug_log_cap() -> list[str]:
    """Capture all log records (any level) for leak assertions."""
    records: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            try:
                message = record.getMessage()
            except Exception:  # pragma: no cover
                message = "<unformattable>"
            records.append(f"{record.name}: {message}")

    handler = _Cap(level=logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield records
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
