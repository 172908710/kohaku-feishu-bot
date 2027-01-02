"""One Feishu connection per app: ingest, allow-list, store, send.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/hub.py`` with changes
for the Feishu protocol and this design's rules:
- one process per app is enforced with a file lock at ``lock_path(app_id)``;
- the bot's own ``open_id`` is fetched once via ``api.bot_info`` and kept in
  the store's ``state:`` rows; the long connection is only started after it
  is known (otherwise retry with backoff — startup never fails on it);
- inbound events: parse → allow-list → dedup → store →
  ACK; store failures are re-raised so the long connection NACKs and Feishu
  re-delivers (prefer reprocessing over losing a message);
- group messages that do not @ the bot never wake the AI: they are stored
  only when both on the allow-list and ``store_unmentioned`` is on;
- a private message, or a group @, from a chat not yet on the allow list puts
  it there and is handled at once, unless the chat was removed; anything else
  off the list is neither stored nor noted;
- ``send`` re-checks the allow-list immediately before sending (a user just
  removed from the list must not receive an in-flight AI reply) and records
  what the bot itself sent (``self=True`` with Feishu's message id);
- ``clear_history`` wipes the store and this app's cache folder contents
  (never following links out of it) and notifies listeners to re-read.

Logs carry types, counts and short codes only — never message text, full
open_ids or secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from kohakuterrarium.utils.logging import get_logger

from . import clouddocs, control
from .api import FeishuApi
from .credentials import (
    Credentials,
    CredentialsMissing,
    CredentialStore,
    InvalidAppId,
    valid_app_id,
)
from .errors import QUOTA_TEXT
from .filelock import FileLock
from .longconn import LongConn
from .paths import (
    cache_dir,
    data_dir,
    lock_path,
    message_seen_path,
    settings_path,
    vault_path,
)
from .records import EVENT_TYPE, _seconds, parse_event
from .settings import Settings, SettingsUnavailable
from .store import ChatStore

logger = get_logger("kohaku_feishu.hub")

__all__ = [
    "BotInUse",
    "ClearIncomplete",
    "FeishuHub",
    "SendResult",
    "acquire",
    "apply_credentials",
    "clear_app_history",
    "held_elsewhere",
    "release",
    "running_hubs",
]

# Group-name lookups: retry at most once a day after a failure.
GROUP_NAME_RETRY_S = 24 * 3600.0
# Opening the settings page asks again for the names still missing.
NAME_BACKFILL_S = 300.0
NAME_MAX_CHARS = 40
_NO_SCOPE = 99991672
# Backoff for the bot-open-id fetch loop.
BOT_ID_BACKOFF_S = 1.0
BOT_ID_BACKOFF_MAX_S = 60.0
# While bot_info does not call the app enabled, it is asked again this often
# for the first ten minutes; then each wait is twice the last, up to an hour.
# Every question counts against the tenant's monthly calls.
APP_STATUS_REFRESH_S = 60.0
APP_STATUS_FAST_S = 600.0
APP_STATUS_SLOWEST_S = 3600.0
# bot_info's activate_status: 2 is enabled; these are the other documented ones
# (waiting to be installed or turned on, turned off, licence expired, ...).
_APP_ENABLED = 2
_APP_NOT_ENABLED = (0, 1, 3, 4, 5, 6)


def next_wait(wait: float, waited: float, base: float) -> float:
    """The pause after one of ``wait``: ``base`` at first, then ever longer.

    ``waited`` is how long it has been since this began or someone looked.
    """
    if waited < APP_STATUS_FAST_S:
        return base
    return min(max(wait, base) * 2, APP_STATUS_SLOWEST_S)


def app_status_of(bot: dict) -> str:
    """Return "enabled", "disabled" or "unknown" for one bot_info answer."""
    value = bot.get("activate_status")
    if type(value) is not int:  # a bool would pass isinstance
        return "unknown"
    if value == _APP_ENABLED:
        return "enabled"
    return "disabled" if value in _APP_NOT_ENABLED else "unknown"


class ClearIncomplete(Exception):
    """History was wiped from view but some files resisted deletion.

    The store rows are gone and subscribers were notified; retry the wipe.
    """


class BotInUse(Exception):
    """Another process already holds this app's connection lock."""

    def __init__(self, app_id: str) -> None:
        super().__init__(
            f"another KohakuTerrarium instance is using app {app_id}; "
            "close it there before connecting here"
        )
        self.app_id = app_id


@dataclass(frozen=True)
class SendResult:
    """Outcome of one send: sent flag, Feishu message id, failure category.

    ``category`` is one of "" (success), "not_allowed", "unknown_chat",
    "bad_reply_target", "unbound", "change_waiting", or the API error's own category
    (rate_limited / network / no_scope / not_in_chat / recalled /
    not_available / bad_credentials / other). ``reason`` never echoes a
    server message; it is a short, display-safe sentence.
    """

    sent: bool
    message_id: str = ""
    reason: str = ""
    category: str = ""
    created: float = 0.0  # Feishu's time of the sent message, in seconds


class HubLock:
    """The per-app process lock; a second process gets :class:`BotInUse`."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = FileLock(self.path)

    def acquire(self) -> None:
        if not self._lock.acquire(blocking=False):
            raise BotInUse(self.path.stem)

    def release(self) -> None:
        self._lock.release()


def clean_name(value: Any) -> str:
    """A name from outside, made safe to show: one line, no control or
    direction characters, cut to ``NAME_MAX_CHARS``.
    """
    text = "".join(
        " " if ch.isspace() else ch
        for ch in str(value or "")
        if ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    return " ".join(text.split())[:NAME_MAX_CHARS]


class FeishuHub:
    """One app's long connection, chat store, allow-list and sender."""

    def __init__(
        self,
        creds: Credentials,
        *,
        api: FeishuApi | None = None,
        store: ChatStore | None = None,
        settings: Settings | None = None,
        conn_factory: Callable[..., LongConn] | None = None,
        api_factory: Callable[..., FeishuApi] | None = None,
        lock: HubLock | None = None,
    ):
        self.creds = creds
        self.app_id = creds.app_id
        self.lock = lock
        self.unbound = False
        self.api = api or (
            api_factory(creds) if api_factory else FeishuApi(creds.app_id, creds.app_secret)
        )
        self.store = store or ChatStore(vault_path(creds.app_id))
        self.settings = settings or Settings(creds.app_id, settings_path(creds.app_id))
        self._conn_factory = conn_factory
        self._api_factory = api_factory
        self.conn: LongConn | None = None
        self._task: asyncio.Task[None] | None = None
        self._bot_id_task: asyncio.Task[None] | None = None
        self._name_jobs: dict[str, asyncio.Task[None]] = {}
        # which name lookups Feishu refused for want of a permission
        self._names_missing: set[str] = set()
        self._backfill_at: float | None = None
        self._wakeups: dict[asyncio.Event, Callable[[str], bool] | None] = {}
        self._listeners: list[Callable[[str, str], None]] = []
        # chat feeds in attach order; the first that matches a conversation
        # owns it (see attach_feed)
        self._feeds: list[Any] = []
        self._refs = 0
        self._closed = False
        self._bot_id_error = ""
        self._bot_id_fatal = False
        self._app_status = "unknown"
        self._app_status_absent = False  # a bot's answer came without the field
        self._app_status_task: asyncio.Task[None] | None = None
        self._quota_exhausted = False  # 99991403, and no send since
        # the pace of asking about the app (see look_again)
        self._fast_since = self._asked_at = 0.0
        self._due: float | None = None  # when the running pause ends
        self._looked = asyncio.Event()
        self._message_seen = message_seen_path(creds.app_id).exists()
        self._last_error = ""
        self._sent_count = 0
        self._stored_count = 0
        self._dropped_count = 0
        self._admit_error = ""  # why someone new could not be put on the list
        self._commands: set[asyncio.Task] = set()  # 停 and 新对话 being carried out
        # people's own access to their documents: asked for, renewed, taken back
        self.docs = clouddocs.Desk(self)
        self._send_gates: dict[str, asyncio.Lock] = {}  # see send_gate

    # ── identity ────────────────────────────────────────────────────

    @property
    def bot_open_id(self) -> str:
        """The bot's own open_id, from the store (filled after bot_info)."""
        return str(self.store.get_state("bot_open_id") or "")

    @property
    def bot_name(self) -> str:
        return str(self.store.get_state("bot_name") or "")

    @property
    def app_status(self) -> str:
        """Whether Feishu has the app: "enabled", "disabled" or "unknown"."""
        return self._app_status

    def note_bot_info(self, bot: dict) -> None:
        """Take the app's state from a bot_info answer (ours or the page's)."""
        self._asked_at = time.monotonic()
        status = app_status_of(bot)
        # only a real bot's answer shows that there is no such field to wait for
        self._app_status_absent = "activate_status" not in bot and bool(
            bot.get("open_id")
        )
        if status != self._app_status:
            self._app_status = status
            self._notify("gateway", "")
        self._ensure_app_status_task(APP_STATUS_REFRESH_S)

    def _ensure_app_status_task(self, wait: float) -> None:
        """Keep asking while the app is not enabled, first after ``wait``.

        Until the bot's id is known the identity loop does the asking.
        """
        if self._closed or self.conn is None or not self.bot_open_id:
            return
        if self._app_status == "enabled" or self._app_status_absent:
            return
        if self._app_status_task is None or self._app_status_task.done():
            self._fast_since = time.monotonic()
            self._app_status_task = asyncio.get_event_loop().create_task(
                self._app_status_loop(wait), name=f"feishu-appstatus-{self.app_id}"
            )

    async def _app_status_loop(self, wait: float) -> None:
        """Ask bot_info again until it calls the app enabled.

        A failed call changes nothing: not the state last read, and neither the
        identity nor the connection.
        """
        while True:
            await self._pause(wait)
            if self._app_status == "enabled" or self._app_status_absent:
                return
            category = ""
            self._asked_at = time.monotonic()
            try:
                bot = await self.api.bot_info()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                category = str(getattr(exc, "category", "") or "other")
                self.note_api_error(exc)
                logger.info(
                    "app state not read", app_id=self.app_id, category=category
                )
                if category == "bad_credentials":
                    return  # the same pair cannot answer differently
            else:
                self.note_bot_info(bot)
            if category == "quota":
                wait = APP_STATUS_SLOWEST_S
            else:
                waited = time.monotonic() - self._fast_since
                wait = next_wait(wait, waited, APP_STATUS_REFRESH_S)

    async def _pause(self, delay: float, *, looked: bool = False) -> None:
        """Sleep ``delay``, or less when someone looks meanwhile.

        ``looked``: someone already did, while the last question was out.
        """
        self._due = time.monotonic() + delay
        if looked:
            self._due = min(self._due, self._asked_at + APP_STATUS_REFRESH_S)
        while (left := self._due - time.monotonic()) > 0:
            self._looked.clear()
            # not wait_for: before 3.12 it can swallow a cancel, and close()
            # would then wait for this loop for ever
            looked = asyncio.ensure_future(self._looked.wait())
            try:
                done, _ = await asyncio.wait({looked}, timeout=left)
            finally:
                looked.cancel()
            if not done:
                break
        self._due = None

    def look_again(self, *, asked: bool = False) -> None:
        """Someone is looking at the settings page: ask soon, and often again.

        At once when the last question is a minute old, else when it is.
        ``asked``: the page has just asked for itself.
        """
        self._fast_since = now = time.monotonic()
        if asked:
            self._asked_at = now
        if self._due is not None:
            self._due = min(self._due, self._asked_at + APP_STATUS_REFRESH_S)
            self._looked.set()

    @property
    def quota_exhausted(self) -> bool:
        """Feishu refused a call for the month's quota, and no send got through."""
        return self._quota_exhausted

    def note_api_error(self, exc: BaseException) -> None:
        """Take what a failed call says about the app as a whole."""
        if getattr(exc, "category", "") == "quota":
            self._set_quota(True)

    def _set_quota(self, exhausted: bool) -> None:
        if exhausted == self._quota_exhausted:
            return
        self._quota_exhausted = exhausted
        if exhausted:
            logger.warning(
                "monthly Feishu API calls used up (99991403)", app_id=self.app_id
            )
        self._notify("gateway", "")

    def _ensure_bot_id_task(self) -> None:
        """Start the background identity fetch when it is not running.

        Never raises: the background task keeps retrying ``bot_info`` with
        backoff (offline at startup must not fail the whole hub), and until
        it succeeds ``on_event`` refuses every event.
        """
        if self._bot_id_task is None or self._bot_id_task.done():
            self._bot_id_task = asyncio.get_event_loop().create_task(
                self._fetch_bot_id_loop(), name=f"feishu-botid-{self.app_id}"
            )

    async def _fetch_bot_id_loop(self) -> None:
        delay = BOT_ID_BACKOFF_S
        while not self._closed and not self.bot_open_id:
            category = ""
            looked_at = self._fast_since  # moves when someone looks
            self._asked_at = time.monotonic()
            try:
                bot = await self.api.bot_info()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                category = str(getattr(exc, "category", "") or "other")
                self.note_api_error(exc)
                if category == "bad_credentials":
                    # Wrong App Secret: retrying the same pair cannot help.
                    # Fatal, no further attempts, with a displayable reason.
                    self._bot_id_error = "App ID 或 App Secret 不正确"
                    self._bot_id_fatal = True
                    self._notify("gateway", "")
                    logger.warning("bot_info rejected credentials", app_id=self.app_id)
                    return
                self._bot_id_error = category
                self._notify("gateway", "")
                logger.info(
                    "bot_info unavailable, retrying",
                    app_id=self.app_id,
                    category=category,
                )
            else:
                open_id = str(bot.get("open_id") or "")
                if open_id:
                    # bot_info.md line 31: the bot name field is app_name.
                    self.store.set_state("bot_open_id", open_id)
                    self.store.set_state("bot_name", str(bot.get("app_name") or ""))
                    self._bot_id_error = ""
                    self._bot_id_fatal = False
                    self.note_bot_info(bot)  # after the id: it may keep asking
                    self._notify("gateway", "")
                    logger.info("bot identity fetched", app_id=self.app_id)
                    return  # start() already opened the connection
                self.note_bot_info(bot)
                self._bot_id_error = "接口成功但未返回 open_id，应用可能未开启机器人能力"  # noqa: RUF001
                self._notify("gateway", "")
                logger.info("bot_info without open_id, retrying", app_id=self.app_id)
            await self._pause(
                APP_STATUS_SLOWEST_S if category == "quota" else delay,
                looked=self._fast_since != looked_at,
            )
            # An app never published answers nothing for as long as it stays
            # so: slower after ten minutes. A network failure costs no calls,
            # and nothing is received until this succeeds.
            waited = time.monotonic() - self._fast_since
            slow = category != "network" and waited >= APP_STATUS_FAST_S
            delay = min(delay * 2, APP_STATUS_SLOWEST_S if slow else BOT_ID_BACKOFF_MAX_S)

    # ── lifecycle ───────────────────────────────────────────────────

    def start(self) -> None:
        """Open the long connection; learn the bot's id too if unknown.

        The connection does not wait for ``bot_info``: that call answers
        only once the app is published, while Feishu's console saves the
        long-connection setting only with a client online.
        """
        if self._closed or self.unbound:
            return
        self._count_earlier_messages()
        self._start_conn()
        self._fast_since = time.monotonic()
        if not self.bot_open_id:
            self._ensure_bot_id_task()
        else:
            self._ensure_app_status_task(0)  # a remembered bot: state unknown yet

    def _start_conn(self) -> None:
        if self._closed or self.conn is not None or self.unbound:
            return
        factory = self._conn_factory or LongConn
        self.conn = factory(
            self.creds.app_id,
            self.creds.app_secret,
            self.on_event,
            on_state=self._on_conn_state,
        )
        self._task = self.conn.start()

    def _on_conn_state(self, state: str) -> None:
        self._notify("gateway", "")

    async def close(self) -> None:
        """Stop the connection and background jobs, close the store, unlock.

        The connection is stopped (``conn.stop()``) before its run task is
        cancelled, so an event handler that is mid-write into the store
        finishes cleanly instead of being killed half-way.
        """
        self._closed = True
        # conn.stop() first: it asks the run loop to stop and waits for it,
        # letting an in-flight on_event (a store write) complete.
        if self.conn is not None:
            with contextlib.suppress(Exception):
                await self.conn.stop()
            self.conn = None
        tasks = (self._bot_id_task, self._app_status_task, self._task)
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        for task in tasks:
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        jobs, self._name_jobs = list(self._name_jobs.values()), {}
        jobs += self._commands
        for job in jobs:
            job.cancel()
        for job in jobs:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job
        with contextlib.suppress(Exception):
            await self.docs.close()  # before the store: it may be telling somebody
        self.store.close()
        if self.lock is not None:
            self.lock.release()
            self.lock = None
        with contextlib.suppress(Exception):
            await self.api.aclose()
        self._notify("gateway", "")

    @property
    def status(self) -> dict[str, Any]:
        """Connection status for the settings page."""
        if self._closed:
            conn_state = "stopped"
        elif self.unbound:
            conn_state = "unbound"
        elif self._bot_id_fatal:
            # before the connection: it may well be up, but nothing is ever
            # accepted from it while who we are stays unknown
            conn_state = "fatal"
        elif self.conn is not None:
            conn_state = self.conn.state
        else:
            conn_state = "connecting" if self._bot_id_task is not None else "idle"
        try:
            bot_name = self.bot_name
        except Exception:
            bot_name = ""  # store already closed
        settings_error = self._admit_error
        if self.settings.last_error is not None:
            settings_error = str(self.settings.last_error.reason)
        last_error = self._last_error or self._bot_id_error
        if self._bot_id_fatal:
            last_error = self._bot_id_error
        elif self.conn is not None and self.conn.last_error:
            last_error = self.conn.last_error
        return {
            "state": conn_state,
            "last_error": last_error,
            "bot_name": bot_name,
            "settings_error": settings_error,
            "app_id": self.app_id,
            "unguarded": self.unguarded,
        }

    @property
    def admit_error(self) -> str:
        """Why someone new could not be put on the list, "" when all is well."""
        return self._admit_error

    @property
    def unguarded(self) -> list[dict[str, str]]:
        """The AIs that get nothing from Feishu, each with why (see :mod:`.gate`)."""
        held = {
            (feed.ai_name, reason)
            for feed in self._feeds
            if (reason := feed.blocked_reason())
        }
        return [{"name": name, "reason": reason} for name, reason in sorted(held)]

    # ── listeners ───────────────────────────────────────────────────

    def add_listener(self, callback: Callable[[str, str], None]) -> None:
        """Call ``callback(kind, conv)`` on message/sent/clear/gateway changes."""
        self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[str, str], None]) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    @property
    def listeners(self) -> list[Callable[[str, str], None]]:
        """The registered change listeners (a copy)."""
        return list(self._listeners)

    def _notify(self, kind: str, cid: str) -> None:
        for callback in list(self._listeners):
            try:
                callback(kind, cid)
            except Exception as exc:
                logger.warning(
                    "hub listener failed", error=type(exc).__name__
                )

    # ── feed ownership ─────────────────────────────────────

    def attach_feed(self, feed: Any) -> None:
        """Register a chat feed in attach order (first match owns a chat).

        Only ``feed.matches(cid)`` is ever called; the hub stays ignorant of
        the feed class. The registry drives ``owner_feed``: the first
        attached feed whose conversations cover a chat serves it, and every
        other feed treats the chat as "not mine" (no delivery, no unread
        count, and tools refuse to send there).
        """
        if feed not in self._feeds:
            self._feeds.append(feed)

    def detach_feed(self, feed: Any) -> None:
        """Unregister a feed; chats it owned become free for the next one."""
        if feed in self._feeds:
            self._feeds.remove(feed)

    @property
    def feeds(self) -> list[Any]:
        """The attached chat feeds, in attach order (a copy)."""
        return list(self._feeds)

    def owner_feed(self, cid: str) -> Any | None:
        """The feed that owns ``cid`` (first attached match), or None."""
        for feed in self._feeds:
            try:
                if feed.matches(cid):
                    return feed
            except Exception as exc:
                # a broken feed must not hide the owner from the others
                logger.warning(
                    "feed ownership probe failed", error=type(exc).__name__
                )
        return None

    def subscribe(
        self, wakeup: asyncio.Event, wants: Callable[[str], bool] | None = None
    ) -> None:
        """Set ``wakeup`` when a message is stored or a held chat is let go.

        With ``wants``, only for the conversations it answers True to: one
        message must not wake every session's feed.
        """
        self._wakeups[wakeup] = wants

    def unsubscribe(self, wakeup: asyncio.Event) -> None:
        self._wakeups.pop(wakeup, None)

    def _wake_feeds(self, cid: str) -> None:
        """Wake who covers ``cid``: news arrived, or a hold on it ended."""
        for wakeup, wants in list(self._wakeups.items()):
            try:
                if wants is not None and not wants(cid):
                    continue
            except Exception as exc:
                # waking one too many is harmless; failing the event is not
                logger.warning("feed filter failed", error=type(exc).__name__)
            wakeup.set()

    # ── inbound ─────────────────────────────────────────────────────

    async def on_event(self, payload: dict) -> None:
        """Handle one long-connection event; store failures propagate.

        The ordering is: parse → allow-list → dedup → store →
        ACK. Raising here makes the long connection answer 500 so Feishu
        re-delivers; anything swallowed (off-list, duplicate, unparsed)
        answers 200.
        """
        header = payload.get("header") if isinstance(payload, dict) else None
        if isinstance(header, dict) and header.get("event_type") == EVENT_TYPE:
            self._mark_message_seen()  # whatever becomes of the message
        bot_id = self.bot_open_id
        if not bot_id:
            # No identity yet: NACK so Feishu re-delivers once we know it.
            raise RuntimeError("bot identity not yet known")
        try:
            record = parse_event(payload, bot_id)
        except Exception as exc:
            logger.warning("event parse failed", error=type(exc).__name__)
            return  # 200: a malformed payload will not get better retried
        if record is None:
            return  # 200: other event types / bot senders are ignored
        await self._ingest(record)

    def _mark_message_seen(self) -> None:
        """Note, once, that Feishu does deliver message events to this app."""
        if self._message_seen:
            return
        try:
            data_dir()  # asking for the marker's path does not make its folder
            message_seen_path(self.app_id).touch()
        except OSError as exc:  # never a reason to refuse the message
            logger.warning(
                "message not noted", app_id=self.app_id, error=type(exc).__name__
            )
            return
        self._message_seen = True

    def _count_earlier_messages(self) -> None:
        """Count what arrived before the marker was kept (an updated install)."""
        if self._message_seen:
            return
        try:
            earlier = bool(self.store.conversations() or self.settings.pending())
        except Exception as exc:
            logger.warning("history not looked at", error=type(exc).__name__)
            return
        if earlier:
            self._mark_message_seen()

    async def _ingest(self, record: dict) -> None:
        # Asked about the sender before anything else: someone removed is
        # answered nowhere, nothing of theirs is kept, and their @ brings no
        # group onto the list.
        if self.settings.is_removed(record["sender_id"]):
            if self.settings.last_error is not None:
                self._notify("settings", "")  # unreadable: nobody gets through
            self._dropped_count += 1
            self._wrote_unheard(record)
            return
        cid = self._conv_id(record)
        # Mention check BEFORE the allow list (controller round 3, finding 3):
        # an off-list group message that does not even @ the bot is noise —
        # not stored, not pending, not woken.
        if record["chat_type"] == "group" and not record.get("mentioned_me"):
            allowed = self._is_allowed(record)
            if self.settings.last_error is not None:
                self._notify("settings", "")
            if not allowed:
                self._dropped_count += 1
                return  # off-list AND un-@-mentioned: not even pending
            if not self.settings.store_unmentioned():
                self._dropped_count += 1
                return
            store_record = self._to_store_record(record, cid, direct=False)
            self._remember_mention_names(cid, record)
            seq = self.store.append(store_record)
            if seq is None:
                return
            self._stored_count += 1
            self._ask_names(record, cid)
            return  # stored, but no AI wake-up (§2.6)
        allowed = self._is_allowed(record)  # sets settings.last_error
        if self.settings.last_error is not None:
            # Corrupt/unreadable settings read as "not allowed" (fail closed)
            # but the error is surfaced, not raised: Feishu would otherwise
            # re-push the same message forever.
            self._notify("settings", "")
        elif not allowed:
            allowed = self._admit(record)  # their first message, unless removed
        if not allowed:
            self._dropped_count += 1
            self._wrote_unheard(record)
            return
        # 停 and 新对话 are for the program, whatever is going on; so is what a
        # person says about access to their documents
        word = ""
        if record["chat_type"] == "p2p":
            word = control.command_of(record) or self.docs.word_of(record)
        # a yes to a change is the next thing a person writes, or it is none
        other = record["chat_type"] == "p2p" and word not in (clouddocs.CONFIRM, clouddocs.CANCEL)
        try:
            store_record = self._to_store_record(record, cid, direct=not word)
            if word:
                store_record["consumed"] = True  # for the program, not a message to the AI
            self._remember_mention_names(cid, record)
            seq = self.store.append(store_record)
        except Exception:
            if other:
                self.docs.said_else(cid)  # written all the same, kept or not
            raise
        if seq is None:
            return  # duplicate: 200, no notification
        if other:
            self.docs.said_else(cid)
        if word:
            written = float(store_record.get("ts") or 0.0)
            self._obey(cid, word, seq, written, clouddocs.quoted_by(record))
        self._stored_count += 1
        self._wake_feeds(cid)
        self._notify("message", cid)
        self._ask_names(record, cid)

    def _wrote_unheard(self, record: dict) -> None:
        """A private message that is not taken in was written all the same: a change
        that waited for this person's yes is off. Nobody tells them now, as nobody
        answers them: they are told when next they are heard. Never raises."""
        if record["chat_type"] == "p2p":
            self.docs.said_else(self._conv_id(record), told=False)

    def _ask_names(self, record: dict, cid: str) -> None:
        """Have the sender's or the group's name looked up. Never raises: the
        message is stored by now, so a redelivery would be taken for a
        duplicate and nobody would answer it.
        """
        try:
            if record["chat_type"] == "p2p":
                self._schedule_person_name(record["sender_id"])
            else:
                self._schedule_group_name(cid)
        except Exception as exc:  # no name or id in the log, only the kind
            logger.warning("name lookup not started", error=type(exc).__name__)

    def _obey(
        self, cid: str, word: str, seq: int, written: float = 0.0, quoted: str = ""
    ) -> None:
        """Their 停 or 新对话, carried out in a task of its own. ``written`` is
        Feishu's time of the message, ``quoted`` the message it is a reply to."""
        if word in clouddocs.WORDS.values():
            # the desk keeps its own tasks
            self.docs.obey(cid, word, written=written, quoted=quoted)
            return
        task = asyncio.create_task(control.obey(self, cid, word, seq))
        self._commands.add(task)
        task.add_done_callback(self._commands.discard)

    def _remember_mention_names(self, cid: str, record: dict) -> None:
        """Store real names carried by the mentions for later display."""
        for mention in record.get("mentions") or []:
            name = str(mention.get("name") or "")
            open_id = str(mention.get("open_id") or "")
            if name and open_id and not mention.get("me"):
                self.store.set_name(cid, open_id, name)

    def _admit(self, record: dict) -> bool:
        """Whether a chat not on the list is answered: it is put there now,
        unless it was removed. Any failure means no, and the page says why.
        """
        ident = record["sender_id"] if record["chat_type"] == "p2p" else record["chat_id"]
        try:
            admitted = self.settings.admit(record["chat_type"], ident)
        except Exception as exc:  # unreadable, locked or unwritable: never let in
            # not raised: Feishu would otherwise re-push the message forever
            name = type(exc).__name__
            logger.warning("not added to the list", app_id=self.app_id, error=name)
            self._admit_error = (
                f"新来的人或群没能记进名单（{name}），他们的消息没有处理。"  # noqa: RUF001
                f"请检查这个文件能不能写入：{self.settings.path}"  # noqa: RUF001
            )
            self._notify("settings", "")
            return False
        if admitted and self._admit_error:
            self._admit_error = ""
            self._notify("settings", "")
        return admitted

    @staticmethod
    def _conv_id(record: dict) -> str:
        if record["chat_type"] == "group":
            return f"group:{record['chat_id']}"
        return f"p2p:{record['sender_id']}"

    def _is_allowed(self, record: dict) -> bool:
        try:
            return self.settings.is_allowed(record)
        except Exception as exc:  # lock contention, IO: treat as not allowed
            logger.warning("allow-list read failed", error=type(exc).__name__)
            self.settings.last_error = SettingsUnavailable(self.app_id, str(exc))
            return False

    def _to_store_record(self, record: dict, cid: str, *, direct: bool = True) -> dict:
        return {
            "conv": cid,
            "kind": record["chat_type"],
            "message_id": record["message_id"],
            "author": record["sender_id"],
            "text": record["text"],
            "ts": float(record.get("ts") or 0.0),
            "recv": time.time(),
            "images": list(record.get("images") or []),
            "files": list(record.get("files") or []),
            "self": False,
            "direct": direct,
            "parent_id": str(record.get("parent_id") or ""),
            "root_id": str(record.get("root_id") or ""),
            "thread_id": str(record.get("thread_id") or ""),
        }

    # ── group names ─────────────────────────────────────────────────

    def _schedule_group_name(self, cid: str) -> None:
        if not cid.startswith("group:") or cid in self._name_jobs:
            return
        meta = self.store.conv_meta(cid) or {}
        checked = meta.get("name_checked_at")
        if checked is not None and time.time() - float(checked) < GROUP_NAME_RETRY_S:
            return
        self.store.update_conv(cid, name_checked_at=time.time())
        self._start_name_job(cid, self._refresh_group_name(cid))

    def _start_name_job(self, key: str, work: Any) -> None:
        job = asyncio.create_task(work)
        self._name_jobs[key] = job

        def _done(_: asyncio.Task[None]) -> None:
            if self._name_jobs.get(key) is job:
                del self._name_jobs[key]

        job.add_done_callback(_done)

    async def _refresh_group_name(self, cid: str) -> str:
        chat_id = cid.partition(":")[2]
        try:
            info = await self.api.chat_info(chat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # No-scope or failure: do not retry for a day (§hub-5).
            logger.info(
                "chat_info failed; backing off a day",
                chat=cid[:6],
                error=type(exc).__name__,
            )
            self.store.update_conv(cid, name_checked_at=time.time())
            if getattr(exc, "code", None) == _NO_SCOPE:
                self._lacks("chat", True)
            return ""
        self._lacks("chat", False)
        name = str(info.get("name") or "")
        if name:
            self.store.set_conv_name(cid, name)
            # a chat added by hand has no conversation to keep it in
            self.store.set_page_name(chat_id, name=name)
            self._notify("names", "")
        return name

    # ── names for the settings page ─────────────────────────────────

    @property
    def names_missing(self) -> frozenset[str]:
        """Of ``contact``, ``user_name``, ``chat``: refused at the last try."""
        return frozenset(self._names_missing)

    def _lacks(self, what: str, missing: bool) -> None:
        if (what in self._names_missing) != missing:
            self._names_missing ^= {what}
            self._notify("names", "")

    def _schedule_person_name(self, open_id: str) -> None:
        key = f"p2p:{open_id}"
        if key in self._name_jobs:
            return
        checked = self.store.page_name(open_id)[1]
        if checked is not None and time.time() - checked < GROUP_NAME_RETRY_S:
            return
        self.store.set_page_name(open_id, checked_at=time.time())
        self._start_name_job(key, self._refresh_person_name(open_id))

    async def _refresh_person_name(self, open_id: str) -> bool:
        """Look one name up. False when no name can be asked for at all."""
        try:
            name = clean_name(await self.api.user_name(open_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the code stays as it is shown
            logger.info(
                "name lookup failed",
                user=open_id[:6],
                error=type(exc).__name__,
                code=getattr(exc, "code", None),
            )
            if getattr(exc, "code", None) != _NO_SCOPE:
                return True
            self._lacks("contact", True)
            return False
        self._lacks("contact", False)
        self._lacks("user_name", not name)
        if name:
            self.store.set_page_name(open_id, name=name)
            self._notify("names", "")
        return True

    def refresh_names(self) -> None:
        """The settings page was opened: look the listed chats up again where a
        name is missing or a day old, at most every ``NAME_BACKFILL_S``.
        """
        now = time.monotonic()
        if self.unbound or "backfill" in self._name_jobs:
            return
        if self._backfill_at is not None and now - self._backfill_at < NAME_BACKFILL_S:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._backfill_at = now
        self._start_name_job("backfill", self._backfill_names())

    async def _backfill_names(self) -> None:
        try:
            data = self.settings.snapshot()
        except SettingsUnavailable:
            return
        removed = data["ignored"]
        people = data["allow_users"] + [i for i in removed if not i.startswith("oc_")]
        chats = data["allow_chats"] + [i for i in removed if i.startswith("oc_")]

        def due(name: str, ident: str) -> bool:
            checked = self.store.page_name(ident)[1]
            return not name or checked is None or time.time() - checked >= GROUP_NAME_RETRY_S

        for ident in people:
            if due(self.store.page_name(ident)[0], ident):
                self.store.set_page_name(ident, checked_at=time.time())
                if not await self._refresh_person_name(ident):
                    break  # the same answer for everyone else
        for ident in chats:
            cid = f"group:{ident}"
            if due(self.store.conv_name(cid) or self.store.page_name(ident)[0], ident):
                self.store.set_page_name(ident, checked_at=time.time())
                await self._refresh_group_name(cid)
                if "chat" in self._names_missing:
                    break

    # ── outbound ────────────────────────────────────────────────────

    async def send(
        self,
        cid: str,
        msg_type: str,
        content: str,
        *,
        reply_to: str | None = None,
        display: str | None = None,
        program: bool = False,
    ) -> SendResult:
        """Send one message; re-checks the allow-list immediately first.

        Refuses conversations that are off the list now or were never seen,
        so an in-flight AI reply cannot reach a just-removed user, and never
        sends into a chat the bot has no record of. ``reply_to`` must be a
        stored message of this same conversation (a foreign message id
        would deliver into someone else's chat); a recalled target falls
        back to one plain, unquoted send. ``display`` is the human-readable
        text recorded locally (defaults to ``content``). ``program`` marks a
        message of this package itself, which is not the AI's words.

        While a change to a person's documents waits for their yes, nothing
        that is not the program's goes into their chat: see ``send_gate``.
        """
        if program:
            return await self._send(cid, msg_type, content, reply_to, display, True)
        held = SendResult(False, reason=clouddocs.HELD, category="change_waiting")
        if self.docs.holds(cid):
            return held
        async with self.send_gate(cid):
            if self.docs.holds(cid):  # a notice went out while this one stood in line
                return held
            return await self._send(cid, msg_type, content, reply_to, display, False)

    def send_gate(self, cid: str) -> asyncio.Lock:
        """Held while something of an AI goes out to this chat.

        The notice of a change is sent with it held too, after the desk has shut
        the chat to AIs. So whatever an AI was sending is out before the notice,
        and nothing of an AI's comes between the notice and the person's answer.
        """
        gate = self._send_gates.get(cid)
        if gate is None:
            gate = self._send_gates[cid] = asyncio.Lock()
        return gate

    async def _send(
        self,
        cid: str,
        msg_type: str,
        content: str,
        reply_to: str | None,
        display: str | None,
        program: bool,
    ) -> SendResult:
        if self.unbound:
            return SendResult(False, reason="hub is unbound", category="unbound")
        target = self._lookup_send_target(cid)
        if target is None:
            return SendResult(
                False,
                reason="conversation is not on the allow list",
                category="not_allowed",
            )
        kind, target_id = target
        # Re-check the allow list at the last moment (§hub-4).
        probe = (
            {"chat_type": "p2p", "sender_id": target_id}
            if kind == "p2p"
            else {"chat_type": "group", "chat_id": target_id}
        )
        if not self._is_allowed(probe):
            return SendResult(
                False,
                reason="conversation is not on the allow list",
                category="not_allowed",
            )
        quote: str | None = None
        if reply_to:
            found = self.store.find(reply_to)
            if found is None or found[0] != cid:
                # A message id from another conversation would deliver into
                # that conversation — refuse it outright.
                return SendResult(
                    False,
                    reason="reply target is not a message of this conversation",
                    category="bad_reply_target",
                )
            quote = reply_to
        self._sent_count += 1
        body = None
        try:
            if quote is not None:
                try:
                    body = await self.api.reply(
                        quote, msg_type, content, pace_key=cid, uuid=str(uuid4())
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if str(getattr(exc, "category", "")) == "recalled":
                        # The quoted message was recalled: send once without
                        # the quote instead of failing the whole reply.
                        logger.info(
                            "reply target recalled; sending without quote",
                            conv=self._conv_handle(cid),
                        )
                        body = None
                    else:
                        raise
            if body is None:
                if kind == "p2p":
                    body = await self.api.send(
                        "open_id", target_id, msg_type, content, pace_key=cid, uuid=str(uuid4())
                    )
                else:
                    body = await self.api.send(
                        "chat_id", target_id, msg_type, content, pace_key=cid, uuid=str(uuid4())
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            category = str(getattr(exc, "category", "") or "other")
            self.note_api_error(exc)
            logger.info(
                "send failed",
                conv=self._conv_handle(cid),
                category=category,
                error=type(exc).__name__,
            )
            # Never echo a server message: the reason is our own sentence.
            reason = f"发送失败（{category}）"  # noqa: RUF001
            if category == "quota":
                reason = QUOTA_TEXT
            return SendResult(False, reason=reason, category=category)
        self._set_quota(False)
        message_id = str(body.get("message_id") or "")
        created = _seconds(body.get("create_time"))
        shown = display if display is not None else content
        try:
            self._record_self(cid, kind, message_id, msg_type, shown, quote, program)
        except Exception as exc:
            # The message DID go out; a local record failure must not make
            # the caller believe it failed and send it again.
            self._last_error = f"本机记录失败：{type(exc).__name__}"  # noqa: RUF001
            logger.warning(
                "recording sent message failed",
                conv=self._conv_handle(cid),
                error=type(exc).__name__,
            )
        self._notify("sent", cid)
        return SendResult(True, message_id=message_id, created=created)

    def _conv_handle(self, cid: str) -> str:
        """Short, log-safe handle for one conversation."""
        try:
            return self.store.handle(cid)
        except Exception:
            return "?"

    def _lookup_send_target(self, cid: str) -> tuple[str, str] | None:
        """Map a conv id to (kind, feishu target id) when it is known."""
        kind, _, ident = cid.partition(":")
        if kind not in ("p2p", "group") or not ident:
            return None
        meta = self.store.conv_meta(cid)
        if meta is None:
            # A conversation the store never saw cannot be on the list
            # usefully; refuse it (never send blind).
            return None
        return kind, ident

    def _record_self(
        self,
        cid: str,
        kind: str,
        message_id: str,
        msg_type: str,
        text: str,
        reply_to: str | None,
        program: bool = False,
    ) -> None:
        if not message_id:
            return
        self.store.append(
            {
                **({"program": True} if program else {}),
                "conv": cid,
                "kind": kind,
                "message_id": message_id,
                "author": "",
                "text": text,
                "ts": time.time(),
                "recv": time.time(),
                "images": [],
                "files": [],
                "self": True,
                "direct": True,
                "parent_id": str(reply_to or ""),
            }
        )

    # ── clearing ────────────────────────────────────────────────────

    def clear_history(self) -> None:
        """Erase chat history: store rows plus this app's cached downloads.

        The cache holds only flat files this package wrote, so exactly those
        are deleted: plain files directly in the app's cache folder — never
        subdirectories, symlinks or Windows junctions (``is_symlink`` cannot
        recognize a junction, and a recursive walk would follow it out of
        the cache). Store wipe, cache wipe and the subscriber notification
        all run even when one of them fails; the first failure is raised at
        the end so the UI can report "not fully cleared, retry".
        """
        for job in list(self._name_jobs.values()):
            job.cancel()  # or it writes a name back after the wipe
        self._backfill_at = None
        store_error: Exception | None = None
        try:
            self.store.clear_all()
        except Exception as exc:
            store_error = exc
        cache_error: Exception | None = None
        folder = cache_dir(self.app_id)
        folder.mkdir(parents=True, exist_ok=True)
        cleared = 0
        for child in _safe_iterdir(folder):
            # Only plain files of this folder: no dirs, no links/junctions.
            try:
                if child.is_dir() or child.is_symlink():
                    continue  # never touched, never followed
                child.unlink()
                cleared += 1
            except OSError as exc:
                cache_error = cache_error or exc
        logger.info("history cleared", app_id=self.app_id, cache_files=cleared)
        # Notify subscribers to re-read even when a wipe step failed: the
        # visible state did change.
        self._notify("clear", "")
        if store_error is not None:
            raise store_error
        if cache_error is not None:
            raise ClearIncomplete(
                f"缓存文件删除失败：{type(cache_error).__name__}，请重试清空"  # noqa: RUF001
            ) from cache_error

    # ── credentials ─────────────────────────────────────────────────

    async def update_credentials(self, creds: Credentials | None) -> None:
        """Switch to new credentials, or stop entirely when ``None``."""
        await self._stop_conn()
        if creds is None:
            self.unbound = True
            self._notify("gateway", "")
            return
        self.unbound = False
        self.creds = creds
        self._app_status, self._app_status_absent = "unknown", False
        self._quota_exhausted = False
        # A new secret means the old bot identity may be wrong: refetch.
        self.store.set_state("bot_open_id", "")
        self.store.set_state("bot_name", "")
        with contextlib.suppress(Exception):
            await self.api.aclose()
        if self._api_factory is not None:
            self.api = self._api_factory(creds)
        elif isinstance(self.api, FeishuApi):
            self.api = FeishuApi(creds.app_id, creds.app_secret)
        # else: keep the injected test double for the new credentials
        self.start()
        self._notify("gateway", "")

    async def restart(self) -> None:
        """Connect again now with the current credentials.

        ``update_credentials`` keeps the remembered "credentials rejected"
        flag, so it is dropped here first: the hub then reads as connecting
        while the new attempt runs, not as still refused.
        """
        if self._closed or self.unbound:
            return
        self._bot_id_fatal = False
        self._bot_id_error = ""
        await self.update_credentials(self.creds)

    async def _stop_conn(self) -> None:
        task, self._task = self._task, None
        if self.conn is not None:
            with contextlib.suppress(Exception):
                await self.conn.stop()
            self.conn = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        asking = (self._bot_id_task, self._app_status_task)
        self._bot_id_task = self._app_status_task = None
        for job in asking:
            if job is not None and not job.done():
                job.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job


def _safe_iterdir(folder: Path):
    """Yield direct children, never following links out of the folder."""
    with contextlib.suppress(OSError):
        yield from folder.iterdir()


# ── process registry ────────────────────────────────────────────────

_HUBS: dict[str, FeishuHub] = {}
# One asyncio lock per app: acquire/release/close of the same app queue up
# so a release in progress never lets a concurrent acquire see a half-closed
# hub (or the still-held process lock) and report BotInUse.
_REGISTRY_LOCKS: dict[str, asyncio.Lock] = {}


def _registry_lock(app_id: str) -> asyncio.Lock:
    lock = _REGISTRY_LOCKS.get(app_id)
    if lock is None:
        lock = asyncio.Lock()
        _REGISTRY_LOCKS[app_id] = lock
    return lock


def default_factory(creds: Credentials) -> FeishuHub:
    """Build a hub and take the per-app process lock (or raise BotInUse)."""
    lock = HubLock(lock_path(creds.app_id))
    lock.acquire()  # raises BotInUse when another process holds it
    try:
        hub = FeishuHub(creds, lock=lock)
    except BaseException:
        lock.release()
        raise
    return hub


HUB_FACTORY: Callable[[Credentials], FeishuHub] = default_factory


async def acquire(app_id: str | None = None) -> FeishuHub:
    """Return the hub of one app (the default app when ``app_id`` is None).

    When ``hub.start()`` raises, the registry entry, the reference count and
    the process lock are all rolled back: the exception propagates and a
    later acquire can try again from scratch.
    """
    creds = CredentialStore().load(app_id)
    async with _registry_lock(creds.app_id):
        hub = _HUBS.get(creds.app_id)
        if hub is None or hub._closed:
            hub = HUB_FACTORY(creds)
            _HUBS[creds.app_id] = hub
            try:
                hub.start()
            except BaseException:
                # Never leave a half-open hub behind: a later acquire must
                # not hand out this never-started instance.
                if _HUBS.get(creds.app_id) is hub:
                    del _HUBS[creds.app_id]
                hub._refs = 0
                with contextlib.suppress(Exception):
                    await hub.close()
                raise
            logger.info("feishu hub opened", app_id=creds.app_id)
        hub._refs += 1
        return hub


async def release(hub: FeishuHub) -> None:
    """Drop one reference; close the hub when the last user leaves."""
    async with _registry_lock(hub.app_id):
        if hub._refs > 0:
            hub._refs -= 1
        if hub._refs > 0:
            return
        if _HUBS.get(hub.app_id) is hub:
            del _HUBS[hub.app_id]
        await hub.close()
    logger.info("feishu hub closed", app_id=hub.app_id)


async def apply_credentials(app_id: str) -> None:
    """Make a running hub use the stored credentials (or unbind it)."""
    async with _registry_lock(app_id):
        hub = _HUBS.get(app_id)
        if hub is None:
            return
        try:
            creds = CredentialStore().load(app_id)
        except CredentialsMissing:
            creds = None
        if creds is not None and creds == hub.creds and not hub.unbound:
            return
        await hub.update_credentials(creds)


def running_hubs() -> dict[str, FeishuHub]:
    """Return the hubs open in this process."""
    return dict(_HUBS)


def held_elsewhere(app_id: str) -> bool:
    """Whether another process holds this app's connection lock.

    Never waits. While this process has the hub, or is opening or closing
    it, the answer is False.
    """
    registry_lock = _REGISTRY_LOCKS.get(app_id)
    if app_id in _HUBS or (registry_lock is not None and registry_lock.locked()):
        return False
    lock = HubLock(lock_path(app_id))
    try:
        lock.acquire()
    except BotInUse:
        return True
    lock.release()
    return False


class _NoApi:
    """Stands in for the REST client of a hub that only wipes local data."""

    async def aclose(self) -> None:
        return None


async def clear_app_history(app_id: str) -> None:
    """Erase one app's local chat history, connected or not.

    With a running hub this is its ``clear_history``. Otherwise the app's
    process lock is held for the duration (:class:`BotInUse` when another
    process has the bot), so nothing is wiped under a live connection.
    Raises what ``clear_history`` raises when the wipe is incomplete.
    """
    if not valid_app_id(app_id):
        raise InvalidAppId()
    async with _registry_lock(app_id):
        hub = _HUBS.get(app_id)
        if hub is not None and not hub._closed:
            hub.clear_history()
            return
        lock = HubLock(lock_path(app_id))
        lock.acquire()
        try:
            offline = FeishuHub(Credentials(app_id, ""), api=_NoApi(), lock=lock)
        except BaseException:
            lock.release()
            raise
        try:
            offline.clear_history()
        finally:
            await offline.close()
