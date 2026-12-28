"""Store bot AppID / AppSecret pairs in a private JSON file.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/auth/credentials.py``
with changes: app ids are format-validated (they end up in file names), the
Feishu env names are used, and errors are local to this module so the shared
``errors.py`` is not extended.

The file is ``<config>/feishu-bot/credentials.json`` — **plain JSON on
purpose** (design decision 10: local storage is not encrypted; the docs say
so). It is written atomically with mode 0600 (which Windows mostly ignores)
and every mutation runs under a file lock so two processes cannot lose one
another's writes. Secrets never appear in ``repr`` or in exception text.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from kohaku_feishu.filelock import FileLock
from kohaku_feishu.paths import credentials_path

ENV_APP_ID = "FEISHU_APP_ID"
ENV_SECRET = "FEISHU_APP_SECRET"

# Feishu app ids look like "cli_" + hex-ish tail, secrets like alphanumeric
# strings. Keeping ids strict stops "../../evil" from escaping the data
# directory through a file name; secrets only need to be non-empty
# printable word-ish text so typos are caught early without rejecting any
# real secret shape the docs might not spell out. ``fullmatch`` (not
# ``match``/``$``) rejects trailing newlines; the settings page may hand
# us pasted text with surrounding whitespace, so both ids and secrets are
# stripped before validation.
_APP_ID_RE = re.compile(r"cli_[A-Za-z0-9]{4,64}")
_APP_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")


class CredentialsError(Exception):
    """Base class for credential-store failures (never carries the secret)."""


class CredentialsMissing(CredentialsError):
    """No credentials matched the request; tell the user how to log in."""

    def __init__(self, app_id: str | None) -> None:
        target = f"app {app_id!r}" if app_id else "the default app"
        super().__init__(
            f"no Feishu credentials for {target}; set them on the settings page "
            "(or export FEISHU_APP_ID and FEISHU_APP_SECRET)"
        )


class InvalidAppId(CredentialsError):
    """An app id that cannot be used in file names.

    The offending value is never echoed: a user who pasted their App
    Secret into the App ID box must not have it reflected back.
    """

    def __init__(self) -> None:
        super().__init__(
            "app id is not a valid Feishu app id (expected cli_…); "
            "refusing to use it in file names"
        )


class InvalidAppSecret(CredentialsError):
    """A secret that does not look like a Feishu app secret."""

    def __init__(self) -> None:
        super().__init__("app secret format is invalid (expected 8-128 word chars)")


def valid_app_id(app_id: str) -> bool:
    """Return whether ``app_id`` can safely become part of a file name."""
    return _APP_ID_RE.fullmatch(app_id or "") is not None


def _clean(value: str) -> str:
    """Strip whitespace the UI/paste may have added."""
    return (value or "").strip()


def _validate(app_id: str, app_secret: str) -> None:
    if not valid_app_id(app_id):
        raise InvalidAppId()
    if _APP_SECRET_RE.fullmatch(app_secret or "") is None:
        raise InvalidAppSecret()


def check_format(app_id: str, app_secret: str) -> None:
    """Raise InvalidAppId / InvalidAppSecret for values that cannot be saved."""
    _validate(_clean(app_id), _clean(app_secret))


def write_private_json(path: Path, data: dict) -> None:
    """Replace ``path`` atomically with ``data``, mode 0600 where honored."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@dataclass(frozen=True)
class Credentials:
    """One app's platform credentials."""

    app_id: str
    app_secret: str

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"Credentials(app_id={self.app_id!r}, app_secret=***)"


class CredentialStore:
    """Read and write the credential file (locked read-modify-write)."""

    def __init__(self, path: Path | None = None):
        self.path = path or credentials_path()

    # ── internals ──────────────────────────────────────────────────

    def _read(self) -> dict:
        if not self.path.exists():
            return {"default": None, "apps": {}}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise CredentialsError("credentials file is not valid UTF-8") from exc
        except OSError as exc:
            raise CredentialsError("credentials file cannot be read") from exc
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            raise CredentialsError("credentials file is not valid JSON") from exc
        if not isinstance(data, dict):
            raise CredentialsError("credentials file has an unexpected shape")
        data.setdefault("default", None)
        apps = data.get("apps")
        if apps is None:
            apps = {}
            data["apps"] = apps
        if not isinstance(apps, dict):
            raise CredentialsError("credentials file has an unexpected apps section")
        return data

    def _lock(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(self.path.with_name(self.path.name + ".lock"))

    def _write(self, data: dict) -> None:
        write_private_json(self.path, data)

    # ── public API ─────────────────────────────────────────────────

    def save(self, creds: Credentials, *, make_default: bool = True) -> None:
        """Add or replace one app's credentials."""
        app_id = _clean(creds.app_id)
        app_secret = _clean(creds.app_secret)
        _validate(app_id, app_secret)
        with self._lock():
            data = self._read()
            data["apps"][app_id] = {
                "app_secret": app_secret,
                "bound_at": int(time.time()),
            }
            if make_default or not data["default"]:
                data["default"] = app_id
            self._write(data)

    def remove(self, app_id: str | None = None) -> str | None:
        """Delete one app (the default when ``app_id`` is None); return the id."""
        with self._lock():
            data = self._read()
            target = app_id or data["default"]
            if not target or target not in data["apps"]:
                return None
            del data["apps"][target]
            if data["default"] == target:
                data["default"] = next(iter(data["apps"]), None)
            self._write(data)
            return target

    def list_app_ids(self) -> list[str]:
        """Return every stored app id."""
        return list(self._read()["apps"])

    def default_app_id(self) -> str | None:
        """Return the app id used when none is named."""
        return self._read()["default"]

    def saved(self, app_id: str) -> Credentials:
        """What the file holds for one app, whatever the environment says."""
        entry = self._read()["apps"].get(app_id)
        if not isinstance(entry, dict) or not entry.get("app_secret"):
            raise CredentialsMissing(app_id)
        return Credentials(app_id, entry["app_secret"])

    def load(self, app_id: str | None = None) -> Credentials:
        """Resolve credentials: environment first, then the file.

        Both env vars must be set (and the env app id must be valid) for the
        environment to win; a half-set pair falls back to the file so a stale
        variable cannot pair a new id with an old secret. Ids read from the
        file are validated too — a hand-edited file must not smuggle a path
        into ``vault_path``.
        """
        env_id = _clean(os.environ.get(ENV_APP_ID, ""))
        env_secret = _clean(os.environ.get(ENV_SECRET, ""))
        if env_id and env_secret and valid_app_id(env_id) and (
            app_id is None or app_id == env_id
        ):
            return Credentials(env_id, env_secret)
        data = self._read()
        target = app_id or data["default"]
        entry = data["apps"].get(target) if target else None
        if (
            not target
            or not valid_app_id(str(target))
            or not isinstance(entry, dict)
            or not entry.get("app_secret")
        ):
            raise CredentialsMissing(app_id)
        return Credentials(str(target), entry["app_secret"])
