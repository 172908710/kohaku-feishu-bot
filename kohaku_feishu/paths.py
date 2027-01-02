"""Locate kohaku-feishu-bot files under the KohakuTerrarium config directory.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/paths.py`` with changes:
root renamed to ``feishu-bot``, per-app settings and cache paths added, and
every path is resolved through ``config_subdir`` on each call so a changed
``KT_CONFIG_DIR`` is picked up immediately (kt-qqbot froze nothing either,
but this is now an explicit invariant, verified by tests).
"""

from __future__ import annotations

from pathlib import Path

from kohakuterrarium.utils.config_dir import config_dir, config_subdir

ROOT_NAME = "feishu-bot"


def root_dir() -> Path:
    """Return ``<config>/feishu-bot`` (credentials, data, settings, cache)."""
    return config_subdir(ROOT_NAME)


def credentials_path() -> Path:
    """Return the credential store file (plain JSON, mode 0600 where honored)."""
    return root_dir() / "credentials.json"


def data_dir() -> Path:
    """Return the folder holding per-app chat stores."""
    return config_subdir(ROOT_NAME, "data")


def vault_path(app_id: str) -> Path:
    """Return the on-disk chat store of one app."""
    return data_dir() / f"{app_id}.kvault"


def lock_path(app_id: str) -> Path:
    """Return the per-app lock file that keeps one process per app."""
    return data_dir() / f"{app_id}.lock"


def message_seen_path(app_id: str) -> Path:
    """Return the marker saying this app has been sent a message event.

    The file is empty: that it exists is all it says, nothing about the message
    or who sent it. Clearing the chat history leaves it alone. Unlike the paths
    above this creates no folder (the settings page asks while it reads its
    state), so whoever writes the file calls ``data_dir()`` first.
    """
    return config_dir() / ROOT_NAME / "data" / f"{app_id}.seen"


def settings_path(app_id: str) -> Path:
    """Return the per-app allow-list / pending / toggles file (plain JSON).

    Settings are split per app because Feishu open_ids are app-specific.
    """
    return config_subdir(ROOT_NAME, "settings") / f"{app_id}.json"


def user_tokens_dir() -> Path:
    """Return the folder of what people allowed in their own name: sealed, with its key.

    Like ``message_seen_path`` this creates no folder (the settings page asks while
    it reads its state); ``usertokens`` makes it when it first writes.
    """
    return config_dir() / ROOT_NAME / "user-tokens"


def cache_dir(app_id: str | None = None) -> Path:
    """Return the media cache folder, or one app's subfolder for clearing.

    Downloads are cached per app so "clear this app's chat data" can drop
    one folder without touching another app's files.
    """
    if app_id is None:
        return config_subdir(ROOT_NAME, "cache")
    return config_subdir(ROOT_NAME, "cache", app_id)


def work_dir(app_id: str, handle: str) -> Path:
    """Return one conversation creature's working folder.

    ``feishu-bot/work/<app_id>/<短句柄>`` — every router-spawned AI gets its
    own folder, never the cwd of the host process.
    """
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in handle)[:48]
    return root_dir() / "work" / app_id / (safe or "default")


def router_work_dir() -> Path:
    """Return the folder the settings page starts ``feishu-router`` in.

    The conversations' folders are one level further down and every App ID
    starts with ``cli_``, so this name is never one of theirs. Nothing is
    created here: ``prepare_router`` makes the folder.
    """
    return config_dir() / ROOT_NAME / "work" / "router"
