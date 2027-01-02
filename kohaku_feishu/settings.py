"""Per-app lists of who is answered, and toggles (plain JSON).

Whoever can find the bot is answered: the first private message of a person,
or the first @ in a group, puts them on the allow list (:meth:`Settings.admit`).
Removing one moves them to ``ignored``: nothing of theirs is taken after that
and they are not added again, until they are restored. A removed person is
answered nowhere (:meth:`Settings.is_removed`); removing a group silences only
that group. ``pending`` is what an
earlier version queued for approval; an entry goes when its chat is admitted.
``store_unmentioned`` (on unless the file says otherwise) controls whether
un-@-mentioned group messages even reach the local history.

Settings are split per app (``settings/<app_id>.json``) because open_ids are
app-specific. All reads are fail-closed: a missing, corrupt or wrongly-typed
file answers "not allowed" with a displayable reason, and a corrupt file is
never overwritten by a later write (the read must succeed first).

Cross-process safety: every mutation is a locked read-modify-write of the
whole JSON document, so two writers cannot lose each other's changes and
external edits are picked up on the next call.

The lock-file helper and the atomic write (``_lock`` / ``_write``) are
adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/auth/credentials.py``;
the rest of this module is new.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kohaku_feishu.filelock import FileLock
from kohaku_feishu.paths import settings_path

# A user-facing note attached to an allow-list id ("张三", "测试群").
MAX_LABEL_CHARS = 40
# How long reads and the atomic replace keep retrying when the other side
# of a concurrent write holds the file open on Windows (msvcrt/replace race).
_IO_RETRIES = 50
_IO_RETRY_SLEEP = 0.01


class SettingsError(Exception):
    """Base class for settings failures (carries no message content)."""


class SettingsUnavailable(SettingsError):
    """The settings file exists but cannot be used; the answer is "not allowed".

    ``reason`` is safe to show in the UI. The file is left untouched.
    """

    def __init__(self, app_id: str, reason: str) -> None:
        self.app_id = app_id
        self.reason = reason
        super().__init__(f"settings for app {app_id} are unavailable: {reason}")


def _empty() -> dict:
    return {
        "allow_users": [],
        "allow_chats": [],
        "pending": {},
        "ignored": [],
        "labels": {},
        "store_unmentioned": True,
    }


def _pending_key(kind: str, ident: str) -> str:
    return f"{kind}:{ident}"


def _normalize(data: dict, app_id: str) -> dict:
    """Validate one decoded document; raise SettingsUnavailable when unusable.

    Types are checked strictly: a string "false" is not a boolean, a list
    must be a real list, numbers must be real numbers. Anything else reads
    as "not allowed" rather than being coerced into something plausible.
    """

    def _str_list(value: Any) -> list[str]:
        if not isinstance(value, list):
            raise SettingsUnavailable(app_id, "file fields are missing or wrong types")
        for item in value:
            if not isinstance(item, str):
                raise SettingsUnavailable(app_id, "list items have the wrong type")
        return list(value)

    users = _str_list(data.get("allow_users"))
    chats = _str_list(data.get("allow_chats"))
    ignored = _str_list(data.get("ignored"))
    if not isinstance(data.get("pending"), dict):
        raise SettingsUnavailable(app_id, "pending entries have the wrong type")
    if not isinstance(data.get("store_unmentioned"), bool):
        raise SettingsUnavailable(app_id, "store_unmentioned has the wrong type")
    if not isinstance(data.get("labels", {}), dict):
        raise SettingsUnavailable(app_id, "labels have the wrong type")
    pending = data["pending"]
    store_unmentioned = data["store_unmentioned"]
    labels = data.get("labels", {})
    clean_labels: dict[str, str] = {}
    for key, label in labels.items():
        if not isinstance(key, str) or not isinstance(label, str):
            raise SettingsUnavailable(app_id, "a label has the wrong type")
        clean_labels[key] = label
    clean_pending: dict[str, dict] = {}
    for key, entry in pending.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            raise SettingsUnavailable(app_id, "a pending entry has the wrong type")
        try:
            first = entry["first"]
            last = entry["last"]
            count = entry["count"]
        except KeyError as exc:
            raise SettingsUnavailable(
                app_id, "a pending entry has missing or wrong fields"
            ) from exc
        if (
            not isinstance(first, (int, float))
            or isinstance(first, bool)
            or not isinstance(last, (int, float))
            or isinstance(last, bool)
            or not isinstance(count, int)
            or isinstance(count, bool)
            or not isinstance(entry.get("type"), str)
            or not isinstance(entry.get("id"), str)
        ):
            raise SettingsUnavailable(
                app_id, "a pending entry has missing or wrong fields"
            )
        clean_pending[key] = {
            "type": entry["type"],
            "id": entry["id"],
            "first": float(first),
            "last": float(last),
            "count": count,
        }
    return {
        "allow_users": sorted(set(users)),
        "allow_chats": sorted(set(chats)),
        "pending": clean_pending,
        "ignored": sorted(set(ignored)),
        "labels": clean_labels,
        "store_unmentioned": store_unmentioned,
    }


class Settings:
    """The allow and removed lists of one app, backed by one JSON file."""

    def __init__(self, app_id: str, path: Path | None = None):
        self.app_id = app_id
        self.path = path or settings_path(app_id)
        self.last_error: SettingsUnavailable | None = None

    # ── internals ──────────────────────────────────────────────────

    def _read_raw(self) -> str:
        """Read the file bytes, retrying through a concurrent replace.

        On Windows a reader can hit PermissionError for the instant another
        process swaps the file under it; retrying briefly instead of failing
        keeps an allowed user from being misjudged as "not allowed". A file
        that is not valid UTF-8 also reads as unavailable, not a crash.
        """
        last: OSError | None = None
        for _ in range(_IO_RETRIES):
            try:
                return self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return ""
            except UnicodeDecodeError as exc:
                raise SettingsUnavailable(self.app_id, "file is not valid UTF-8") from exc
            except (PermissionError, OSError) as exc:
                last = exc
                time.sleep(_IO_RETRY_SLEEP)
        raise SettingsUnavailable(self.app_id, "file cannot be read") from last

    def _read(self) -> dict:
        """Read and validate; a broken file raises and is never overwritten."""
        if not self.path.exists():
            return _empty()
        raw = self._read_raw()
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            raise SettingsUnavailable(self.app_id, "file is not valid JSON") from exc
        if not isinstance(data, dict):
            raise SettingsUnavailable(self.app_id, "file has an unexpected shape")
        return _normalize(data, self.app_id)

    def _lock(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(self.path.with_name(self.path.name + ".lock"))

    def _write(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        payload = json.dumps(data, indent=2, ensure_ascii=False)
        for _ in range(_IO_RETRIES):
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
                return
            except (PermissionError, OSError) as exc:
                time.sleep(_IO_RETRY_SLEEP)
                last = exc
                continue
        raise SettingsError(f"settings file for {self.app_id} cannot be written") from last

    def _update(self, mutate: Callable[[dict], bool]) -> dict:
        """Locked read-modify-write. ``mutate`` returns True to persist."""
        with self._lock():
            data = self._read()
            if mutate(data):
                self._write(data)
            return data

    # ── query ──────────────────────────────────────────────────────

    def snapshot(self) -> dict:
        """Return the current settings, or raise SettingsUnavailable."""
        return self._read()

    def is_removed(self, ident: str) -> bool:
        """Whether this person was removed: answered nowhere, groups included.

        An unreadable file also answers True (fail-closed), with the reason
        left in ``last_error``.
        """
        self.last_error = None
        try:
            data = self._read()
        except SettingsUnavailable as exc:
            self.last_error = exc
            return True
        return ident in data["ignored"]

    def is_allowed(self, record: dict) -> bool:
        """Return whether a parsed record's chat is allowed (fail-closed).

        P2P looks at the sender's open_id; group looks at the chat_id.
        A missing/corrupt/mistyped file answers False and stores a
        displayable error in ``last_error`` for the UI.
        """
        self.last_error = None
        try:
            data = self._read()
        except SettingsUnavailable as exc:
            self.last_error = exc
            return False
        chat_type = record.get("chat_type")
        if chat_type == "p2p":
            return record.get("sender_id") in data["allow_users"]
        if chat_type == "group":
            return record.get("chat_id") in data["allow_chats"]
        return False

    # ── allow list ─────────────────────────────────────────────────

    def admit(self, chat_type: str, ident: str) -> bool:
        """Put a chat that writes to the bot on the list, and say whether it
        is answered: not one that was removed. Read and written under one
        lock. Raises when the file cannot be read, locked or written.
        """
        kind = {"p2p": "user", "group": "chat"}.get(chat_type)
        if kind is None or not ident:
            return False
        listed = "allow_users" if kind == "user" else "allow_chats"
        answered = {"value": False}

        def mutate(d: dict) -> bool:
            if ident in d[listed]:
                answered["value"] = True
                return False
            if ident in d["ignored"]:
                return False
            d[listed].append(ident)
            d["pending"].pop(_pending_key(kind, ident), None)
            answered["value"] = True
            return True

        self._update(mutate)
        return answered["value"]

    def _allow(self, kind: str, listed: str, ident: str) -> None:
        """Add by hand, or restore one that was removed."""

        def mutate(d: dict) -> bool:
            if ident in d[listed] and ident not in d["ignored"]:
                return False
            if ident not in d[listed]:
                d[listed].append(ident)
            d["pending"].pop(_pending_key(kind, ident), None)
            if ident in d["ignored"]:
                d["ignored"].remove(ident)
            return True

        self._update(mutate)

    def _disallow(self, listed: str, ident: str) -> None:
        """Remove: not answered and not added again until restored. The note
        stays, so the removed one can still be told apart.
        """

        def mutate(d: dict) -> bool:
            if ident not in d[listed]:
                return False
            d[listed].remove(ident)
            if ident not in d["ignored"]:
                d["ignored"].append(ident)
            return True

        self._update(mutate)

    def allow_user(self, open_id: str) -> None:
        self._allow("user", "allow_users", open_id)

    def disallow_user(self, open_id: str) -> None:
        self._disallow("allow_users", open_id)

    def allow_chat(self, chat_id: str) -> None:
        self._allow("chat", "allow_chats", chat_id)

    def disallow_chat(self, chat_id: str) -> None:
        self._disallow("allow_chats", chat_id)

    # ── labels (user-facing notes for allow-list ids) ─────────────

    def set_label(self, ident: str, text: str) -> None:
        """Attach a short note ("张三", "测试群") to an allow-list id.

        Overwrites any previous note; an empty text removes it. Longer
        notes are refused rather than silently truncated.
        """
        if len(text) > MAX_LABEL_CHARS:
            raise SettingsError(
                f"label is longer than {MAX_LABEL_CHARS} characters"
            )

        def mutate(d: dict) -> bool:
            if text:
                if d["labels"].get(ident) == text:
                    return False
                d["labels"][ident] = text
                return True
            return d["labels"].pop(ident, None) is not None

        self._update(mutate)

    def labels(self) -> dict[str, str]:
        """Return every id → note mapping."""
        return dict(self._read()["labels"])

    # ── what was queued or removed ──────────────────────────────────────────

    def pending(self) -> list[dict]:
        """What an earlier version queued for approval, most recent first."""
        rows = list(self._read()["pending"].values())
        rows.sort(key=lambda e: e["last"], reverse=True)
        return rows

    def ignored_ids(self) -> list[str]:
        return list(self._read()["ignored"])

    # ── toggles ────────────────────────────────────────────────────

    def store_unmentioned(self) -> bool:
        """Return whether un-@-mentioned group messages are stored locally.

        Fail-closed like :meth:`is_allowed`: an unreadable file reads as
        ``False``, though the default is on, with ``last_error`` set for the UI.
        """
        try:
            return bool(self._read()["store_unmentioned"])
        except SettingsUnavailable as exc:
            self.last_error = exc
            return False

    def set_store_unmentioned(self, value: bool) -> None:
        def mutate(d: dict) -> bool:
            if d["store_unmentioned"] == bool(value):
                return False
            d["store_unmentioned"] = bool(value)
            return True

        self._update(mutate)
