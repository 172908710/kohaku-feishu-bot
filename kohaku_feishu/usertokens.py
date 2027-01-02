"""What people allowed this app to do in their own name, sealed on this computer.

One file per app, ``<config>/feishu-bot/user-tokens/<app_id>.json``, one entry per
person. An entry is that person's tokens under AES-256-GCM, bound to the app and
to the person: moved to another person's place it does not open. The one key of
the folder is made on first use and kept by this computer:

- Windows: wrapped by DPAPI (``CryptProtectData``, called directly), so only the
  Windows account that runs KohakuTerrarium opens it. A copy of the folder is of
  no use on another computer or to another account.
- elsewhere: a file beside the entries, mode 0600. That keeps a copy of the one
  file without the other useless, no more.

Whoever runs programs as the same account can read the tokens either way.

A key that is gone or does not open for this account loses every entry made
with it: they count as absent, the people agree once more, and the next write
starts with a new key.

Nothing here logs a token, an open_id or what a file holds, and no error carries
them.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import secrets
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from kohakuterrarium.utils.logging import get_logger

from .credentials import valid_app_id
from .errors import FeishuError
from .filelock import FileLock
from .paths import user_tokens_dir

logger = get_logger("kohaku_feishu.usertokens")

__all__ = ["DpapiKey", "FileKey", "Grant", "KeyKeeper", "TokensUnavailable", "UserTokens"]

_KEY_BYTES = 32
_NONCE_BYTES = 12
_IO_RETRIES = 10
_IO_RETRY_SLEEP = 0.05
# what DPAPI mixes in besides the Windows account: a blob of another program does not open
_ENTROPY = b"kohaku-feishu-bot user tokens v1"


class TokensUnavailable(FeishuError):
    """The folder of the sealed entries cannot be read or written just now."""

    def __init__(self, what: str) -> None:
        super().__init__(f"the people's tokens cannot be used: {what}")
        self.what = what


@dataclass(frozen=True)
class Grant:
    """What one person allowed, and until when (seconds of ``time.time()``)."""

    access_token: str
    refresh_token: str
    access_until: float
    refresh_until: float
    scopes: tuple[str, ...]
    # when they agreed; Feishu wants a new agreement a year after
    since: float

    def __repr__(self) -> str:
        return f"Grant(scopes={self.scopes!r}, tokens=***)"

    def covers(self, wanted: Any) -> bool:
        return set(wanted) <= set(self.scopes)


def _grant_of(data: Any) -> Grant | None:
    try:
        grant = Grant(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]),
            access_until=float(data["access_until"]),
            refresh_until=float(data["refresh_until"]),
            scopes=tuple(str(scope) for scope in data["scopes"]),
            since=float(data["since"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return grant if grant.access_token else None


# ── files ───────────────────────────────────────────────────────────


def _write_private(path: Path, data: bytes) -> None:
    """Replace ``path`` in one step, readable by this account only where that is honored."""
    tmp = path.with_name(path.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    last: OSError | None = None
    for _ in range(_IO_RETRIES):
        try:
            with os.fdopen(os.open(tmp, flags, 0o600), "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            return
        except OSError as exc:  # Windows: a reader holds the file for an instant
            last = exc
            time.sleep(_IO_RETRY_SLEEP)
    raise TokensUnavailable("a file cannot be written") from last


def _read_bytes(path: Path) -> bytes | None:
    last: OSError | None = None
    for _ in range(_IO_RETRIES):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            last = exc
            time.sleep(_IO_RETRY_SLEEP)
    raise TokensUnavailable("a file cannot be read") from last


# ── the key ─────────────────────────────────────────────────────────


def _dpapi(protect: bool, data: bytes) -> bytes:
    """``CryptProtectData`` / ``CryptUnprotectData`` for the current Windows account."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = (("size", wintypes.DWORD), ("data", ctypes.c_void_p))

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    call.argtypes = (
        ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob), ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob),
    )  # fmt: skip
    call.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p

    # the two buffers stay in these names until the call is over
    source_bytes = ctypes.create_string_buffer(data, len(data))
    entropy_bytes = ctypes.create_string_buffer(_ENTROPY, len(_ENTROPY))
    source = Blob(len(data), ctypes.cast(source_bytes, ctypes.c_void_p))
    entropy = Blob(len(_ENTROPY), ctypes.cast(entropy_bytes, ctypes.c_void_p))
    out = Blob()
    no_window = 0x1  # CRYPTPROTECT_UI_FORBIDDEN: fail instead of asking on the screen
    done = call(
        ctypes.byref(source), None, ctypes.byref(entropy), None, None, no_window, ctypes.byref(out)
    )
    if not done:
        raise OSError(ctypes.get_last_error(), "DPAPI refused")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        kernel32.LocalFree(out.data)


class KeyKeeper(Protocol):
    """Who keeps the one key of the folder."""

    kind: str

    def key(self) -> bytes | None:
        """The key; None when there is none or it does not open for this account."""

    def new(self) -> bytes:
        """Make a key and keep it in place of any other."""

    def forget(self) -> None:
        """Throw the key away."""


class _KeyInFile:
    """A key kept in one file of the folder; subclasses say how it is wrapped."""

    kind = ""
    name = ""

    def __init__(self, folder: Path) -> None:
        self.path = folder / self.name

    def _wrap(self, key: bytes) -> bytes:
        return key

    def _unwrap(self, held: bytes) -> bytes:
        return held

    def key(self) -> bytes | None:
        held = _read_bytes(self.path)
        if held is None:
            return None
        try:
            key = self._unwrap(held)
        except OSError:
            key = b""
        if len(key) != _KEY_BYTES:
            logger.warning("the key of the people's tokens does not open; it counts as lost")
            return None
        return key

    def new(self) -> bytes:
        key = secrets.token_bytes(_KEY_BYTES)
        try:
            wrapped = self._wrap(key)
        except OSError:
            raise TokensUnavailable("this account cannot keep a key") from None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _write_private(self.path, wrapped)
        return key

    def forget(self) -> None:
        self.path.unlink(missing_ok=True)


class DpapiKey(_KeyInFile):
    """Windows: the key is wrapped for the Windows account that runs this."""

    kind = "dpapi"
    name = "key.dpapi"

    def _wrap(self, key: bytes) -> bytes:
        return _dpapi(True, key)

    def _unwrap(self, held: bytes) -> bytes:
        return _dpapi(False, held)


class FileKey(_KeyInFile):
    """Elsewhere: the key lies beside the entries, mode 0600."""

    kind = "file"
    name = "key.bin"


def default_keeper(folder: Path) -> KeyKeeper:
    return DpapiKey(folder) if sys.platform == "win32" else FileKey(folder)


# ── the entries ─────────────────────────────────────────────────────


def _sealed_in(path: Path) -> dict[str, str]:
    """Every entry as it lies in a file. A damaged file counts as empty: the next
    write starts it anew, and the people it held agree once more.
    """
    raw = _read_bytes(path)
    if raw is None:
        return {}
    try:
        people = json.loads(raw.decode("utf-8"))["people"]
        if not isinstance(people, dict):
            raise TypeError
        return {str(who): str(sealed) for who, sealed in people.items()}
    except (ValueError, KeyError, TypeError):
        logger.warning("a file of the people's tokens is damaged; it counts as empty")
        return {}


class UserTokens:
    """The sealed entries of one app. Every call reads the file anew."""

    def __init__(
        self, app_id: str, *, folder: Path | None = None, keeper: KeyKeeper | None = None
    ) -> None:
        if not valid_app_id(app_id):
            raise ValueError("not an app id")
        self.app_id = app_id
        self._folder = folder
        self._keeper = keeper

    @property
    def folder(self) -> Path:
        return self._folder or user_tokens_dir()

    @property
    def path(self) -> Path:
        return self.folder / f"{self.app_id}.json"

    @property
    def keeper(self) -> KeyKeeper:
        return self._keeper or default_keeper(self.folder)

    @contextmanager
    def _writing(self) -> Iterator[None]:
        """One writer in the folder at a time: the key is shared by its apps."""
        self.folder.mkdir(parents=True, exist_ok=True)
        lock = FileLock(self.folder / "lock")
        try:
            lock.acquire()
        except OSError:
            raise TokensUnavailable("the folder is busy") from None
        try:
            yield
        finally:
            lock.release()

    def _bound_to(self, open_id: str) -> bytes:
        return f"kohaku-feishu-bot\x00{self.app_id}\x00{open_id}".encode()

    def _open(self, key: bytes | None, open_id: str, sealed: str) -> Grant | None:
        if key is None:
            return None
        try:
            raw = base64.b64decode(sealed, validate=True)
            nonce, rest = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
            plain = AESGCM(key).decrypt(nonce, rest, self._bound_to(open_id))
            return _grant_of(json.loads(plain.decode("utf-8")))
        except (InvalidTag, ValueError, binascii.Error):
            return None

    def _seal(self, key: bytes, open_id: str, grant: Grant) -> str:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plain = json.dumps(asdict(grant)).encode("utf-8")
        sealed = AESGCM(key).encrypt(nonce, plain, self._bound_to(open_id))
        return base64.b64encode(nonce + sealed).decode("ascii")

    def _write(self, people: dict[str, str]) -> None:
        payload = {"version": 1, "sealed_by": self.keeper.kind, "people": people}
        _write_private(self.path, json.dumps(payload, indent=1).encode("utf-8"))

    def _others_hold_entries(self) -> bool:
        return any(
            _sealed_in(path) for path in self.folder.glob("*.json") if path != self.path
        )

    # ── what the rest of the program uses ──────────────────────────

    def get(self, open_id: str) -> Grant | None:
        """This person's grant, or None: never agreed, taken back, or it does not open."""
        sealed = _sealed_in(self.path).get(open_id)
        if sealed is None:
            return None
        grant = self._open(self.keeper.key(), open_id, sealed)
        if grant is None:
            logger.warning("an entry of the people's tokens does not open; it counts as absent")
        return grant

    def put(self, open_id: str, grant: Grant) -> None:
        """Keep this person's grant in place of any earlier one."""
        if not open_id or not isinstance(open_id, str):
            raise ValueError("no person")
        with self._writing():
            people = _sealed_in(self.path)
            key = self.keeper.key()
            if key is None:
                # no entry anywhere in the folder opens any more: begin anew
                for path in self.folder.glob("*.json"):
                    path.unlink(missing_ok=True)
                people = {}
                key = self.keeper.new()
            people[open_id] = self._seal(key, open_id, grant)
            self._write(people)

    def drop(self, open_id: str) -> Grant | None:
        """Forget this person. Returns what was held, for taking it back at Feishu too."""
        with self._writing():
            people = _sealed_in(self.path)
            sealed = people.pop(open_id, None)
            if sealed is None:
                return None
            self._write(people)
            return self._open(self.keeper.key(), open_id, sealed)

    def people(self) -> dict[str, Grant]:
        """Everybody whose entry opens."""
        sealed = _sealed_in(self.path)
        if not sealed:
            return {}
        key = self.keeper.key()
        opened = {who: self._open(key, who, entry) for who, entry in sealed.items()}
        return {who: grant for who, grant in opened.items() if grant is not None}

    def count(self) -> int:
        """How many entries the file holds, whether they open or not."""
        return len(_sealed_in(self.path))

    def drop_all(self) -> list[Grant]:
        """Forget everybody of this app, also when the key no longer opens. The key
        goes too once no other app has an entry left. Returns what was held.
        """
        with self._writing():
            held = list(self.people().values())
            self.path.unlink(missing_ok=True)
            if not self._others_hold_entries():
                self.keeper.forget()
        return held
