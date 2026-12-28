"""``feishu_router`` plugin: give each Feishu conversation its own creature.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/plugins/router.py`` with changes:
- only allow-listed conversations get a creature (checked again right before
  it is created), and one that another feed already serves is left to it;
- creature ids hash the conversation key, and log lines carry short handles
  instead of raw ids;
- every creature works in its own folder (the ``pwd`` option is gone), and
  stopping the router stops the creatures it made (their sessions stay);
- hub and spawn failures are retried on a timer;
- the feed's ``unseen_history`` is a router option (default ``recent:10``)
  instead of a fixed ``new``, and unknown ``conversations`` values raise.

This is the recommended mode: every allowed conversation gets a
creature built from ``template``; its ``feishu_feed`` trigger is narrowed to
that one conversation, so contexts never mix.

Rules implemented here:

- only ALLOWED conversations get a creature — both for stored ones at start
  and for newly allowed ones later (they wait for their next message);
- the message that triggered the creation is delivered as NEW although the
  feed is younger than it: ``unseen_history="recent:10"`` counts what arrived
  up to 10 minutes before the feed started as news;
- a chat with only old history never wakes the creature;
- a hub failure (no credentials, BotInUse) or a spawn failure never breaks
  the router: the reason is recorded and retried on a timer, and the
  message is not lost (it stays unread for the future creature);
- stop() also stops the creatures this router spawned (their session files
  survive); a restart adopts the sessions and does not spawn duplicates;
- while KT's own boot restore has yet to finish with a saved chat, the router
  leaves that chat alone: opening it too broke the AI;
- every creature works in ``feishu-bot/work/<app_id>/<短句柄>``, never cwd;
- a conversation already served by another feed (user also runs feishu-chat)
  is left to that feed: no second creature, no double replies;
- logs carry short handles, never open_id or chat_id.
"""

from __future__ import annotations

import asyncio
import hashlib
import weakref
from pathlib import Path
from typing import Any

from kohakuterrarium.core.config.load import load_agent_config
from kohakuterrarium.modules.plugin.base import BasePlugin, PluginContext
from kohakuterrarium.terrarium.channels.channels import TERRARIUM_ENGINE_KEY
from kohakuterrarium.terrarium.session.autosession import default_session_dir
from kohakuterrarium.utils.logging import get_logger

from kohaku_feishu import access
from kohaku_feishu import hub as hub_registry
from kohaku_feishu.hub import BotInUse, FeishuHub
from kohaku_feishu.paths import work_dir

logger = get_logger("kohaku_feishu.router")

FEED_TRIGGER_NAMES = {"feishu_feed", "FeishuFeedTrigger"}
# How long a hub failure is remembered before the router retries.
HUB_RETRY_S = 10.0


def creature_id_for(app_id: str, cid: str) -> str:
    """Return the stable creature id of one conversation.

    ``feishu-<app_id>-<kind>-<sha12>`` — the hash hides open_id / chat_id
    from KT's own logs and session file names while staying stable, so a
    restart re-adopts the same creature.
    """
    kind = cid.partition(":")[0]
    digest = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:12]
    return f"feishu-{app_id}-{kind}-{digest}"


def _is_feed(trigger_config: Any) -> bool:
    return (
        trigger_config.type in FEED_TRIGGER_NAMES
        or trigger_config.class_name in FEED_TRIGGER_NAMES
    )


def _kt_will_restore(creature_id: str) -> bool:
    """Whether KT's boot restore is still to finish with this chat's session.

    A KT server resumes, in its own time, every session on its live list. A
    chat opened here meanwhile is closed under its AI by that restore, or has
    its AI started before KT has given it its memory. No time limit: however
    slow, the restore still comes, and once its task is over nothing does.
    """
    tasks = asyncio.all_tasks()
    if not any(
        getattr(t.get_coro(), "__name__", "") == "restore_on_boot" for t in tasks
    ):
        return False
    try:
        from kohakuterrarium.session import run_state
        from kohakuterrarium.studio.sessions.live import live_sessions

        # by name: a migrated session is listed as ``<id>.kohakutr.vN``
        return any(
            Path(row["path"]).name.split(".")[0] == creature_id
            and row.get("boot_id") != run_state.BOOT_ID  # not listed again yet
            for row in live_sessions().rows()
        )
    except Exception as exc:  # a list we cannot read
        logger.warning("live session list unread", error=type(exc).__name__)
        return False


# The chat template the package ships. Not under creatures/: KT offers whatever
# is there to be started by hand, manifest or not (serving/web.py).
TEMPLATE = "@kohaku-feishu-bot/templates/feishu-chat"
# where it was up to 0.2.0; router configs and saved router sessions name it
_TEMPLATE_WAS = "@kohaku-feishu-bot/creatures/feishu-chat"


def _where_now(template: str) -> str:
    named = template.rstrip("/").removesuffix("/config.yaml")
    return TEMPLATE if named == _TEMPLATE_WAS else template


# what the ``conversations`` option may say
CONVERSATION_CHOICES = ("all", "p2p", "private", "groups", "group")

# Added to what the AI of each private chat is told: what the program does there.
COMMANDS_NOTE = """## 对方可以直接对程序说的两句话

在这个私聊里，对方单独发「停」或「停止」，程序会让你停下手上这一轮；单独发「新对话」，程序会让你忘掉之前聊的。这两句话由程序处理，你收不到；被问到时照这样告诉对方。
"""  # noqa: RUF001


class FeishuRouterPlugin(BasePlugin):
    """Spawn one creature per Feishu conversation from a template creature."""

    name = "feishu_router"
    priority = 50
    description = "Add one creature per Feishu chat to the running engine."

    def __init__(
        self,
        template: str = TEMPLATE,
        app: str | None = None,
        conversations: str = "all",
        unseen_history: str = "recent:10",
    ):
        super().__init__()
        # refuse the rest: a list or a typo used to mean every conversation
        if conversations not in CONVERSATION_CHOICES:
            choices = ", ".join(repr(c) for c in CONVERSATION_CHOICES)
            raise ValueError(f"feishu_router: conversations must be one of {choices}")
        self.template = _where_now(template)
        self.app = app
        self.conversations = conversations
        self.unseen_history = unseen_history
        self.spawned: dict[str, str] = {}
        self._ctx: PluginContext | None = None
        self._hub: FeishuHub | None = None
        self._owned = False
        self._spawning: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._listener = None
        self._hub_error = ""
        self._retry_task: asyncio.Task | None = None
        # spawn failures to retry on the hub-retry timer (B-#2)
        self._pending: set[str] = set()
        # chats left to KT's boot restore, so that is logged once
        self._left_to_kt: set[str] = set()

    async def on_load(self, context: PluginContext) -> None:
        self._ctx = context

    def _engine(self) -> Any:
        agent = self._ctx.host_agent if self._ctx is not None else None
        env = getattr(agent, "environment", None)
        ref = env.get(TERRARIUM_ENGINE_KEY) if env is not None else None
        return ref() if isinstance(ref, weakref.ref) else ref

    def wants(self, cid: str) -> bool:
        """Return whether this router handles conversation ``cid``."""
        kind = cid.partition(":")[0]
        match self.conversations:
            case "all":
                return True
            case "p2p" | "private":
                return kind == "p2p"
            case "groups" | "group":
                return kind == "group"
        return False

    def _allow_listed(self, cid: str) -> bool:
        """Whether the conversation is on the allow list right now."""
        hub = self._hub
        if hub is None:
            return False
        kind, _, ident = cid.partition(":")
        record = {
            "chat_type": "p2p" if kind == "p2p" else "group",
            "chat_id": ident,
            "sender_id": ident,
            "mentioned_me": True,
        }
        try:
            return hub.settings.is_allowed(record)
        except Exception:  # fail closed on a broken settings file
            return False

    async def on_agent_start(self) -> None:
        if not access.allowed(self._ctx):
            logger.error("feishu_router not started", reason=access.ADMIN_ONLY)
            return
        if self._engine() is None:
            logger.error(
                "feishu_router needs a creature running inside a Terrarium engine"
            )
            return
        try:
            hub = await hub_registry.acquire(self.app)
        except Exception as exc:  # B-#4: no credentials / BotInUse: retry later
            self._remember_hub_error(exc)
            self._schedule_hub_retry()
            return
        await self.attach(hub, owned=True)

    def _remember_hub_error(self, exc: Exception) -> None:
        if isinstance(exc, BotInUse):
            self._hub_error = "the bot is used by another process"
        elif isinstance(exc, FileNotFoundError) or (
            "credentials" in str(exc).lower()
        ):
            self._hub_error = "no Feishu credentials; run the login flow"
        else:
            self._hub_error = f"hub unavailable: {type(exc).__name__}"
        logger.error("feishu_router could not acquire the hub", reason=self._hub_error)

    def _schedule_hub_retry(self) -> None:
        if self._retry_task is None or self._retry_task.done():
            self._retry_task = asyncio.create_task(self._retry_loop())

    async def _retry_loop(self) -> None:
        """Retry hub acquisition and failed spawns on the same timer."""
        while True:
            await asyncio.sleep(HUB_RETRY_S)
            if self._hub is None:
                try:
                    hub = await hub_registry.acquire(self.app)
                except Exception as exc:
                    self._remember_hub_error(exc)
                    continue
                self._hub_error = ""
                logger.info("feishu_router acquired the hub after retry")
                await self.attach(hub, owned=True)
                continue
            # B-#2: retry failed spawns; drop ones removed from the allow
            # list meanwhile — their next message, if any, re-queues them.
            for cid in list(self._pending):
                if not self._allow_listed(cid):
                    self._pending.discard(cid)
            for cid in list(self._pending):
                self._on_conversation("retry", cid)

    async def attach(self, hub: FeishuHub, *, owned: bool = False) -> None:
        """Bind to a hub; spawn creatures for allowed chats in the background."""
        self._hub = hub
        self._owned = owned
        self._listener = self._on_conversation
        hub.add_listener(self._listener)
        # Startup scan: stored conversations too — but only allowed ones.
        for cid in hub.store.conversations():
            self._on_conversation("scan", cid)

    async def on_agent_stop(self) -> None:
        hub, self._hub = self._hub, None
        retry, self._retry_task = self._retry_task, None
        if retry is not None:
            retry.cancel()
        # B-#7 (stop ordering): let every in-flight spawn finish before
        # stopping the creatures, or a late task could re-add one after.
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        if hub is None:
            return
        if self._listener is not None:
            hub.remove_listener(self._listener)
            self._listener = None
        engine = self._engine()
        if engine is not None:
            for cid, creature_id in list(self.spawned.items()):
                # The router's creatures stop with it; their sessions stay.
                try:
                    await engine.stop(creature_id)
                except Exception as exc:
                    logger.warning(
                        "feishu_router could not stop a creature",
                        handle=self._handle_of(hub, cid),
                        error=type(exc).__name__,
                    )
        self.spawned = {}
        self._pending = set()
        if self._owned:
            self._owned = False
            await hub_registry.release(hub)

    async def wait_idle(self) -> None:
        """Return once every background spawn started so far has finished."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _handle_of(self, hub: FeishuHub, cid: str) -> str:
        """Short log handle of a conversation; never the raw cid."""
        try:
            return hub.store.handle(cid)
        except Exception:
            kind = cid.partition(":")[0]
            digest = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:8]
            return f"{kind}:{digest}"

    def _on_conversation(self, kind: str, cid: str) -> None:
        # Re-check the allow list at spawn time: a newly allowed chat is
        # spawned on its next arrival; a removed one is left alone.
        if not self.wants(cid) or not self._allow_listed(cid):
            self._pending.discard(cid)
            return
        task = asyncio.create_task(self.spawn(cid))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def build_config(self, cid: str, creature_id: str) -> Any:
        """Load the template and narrow its feed to one conversation."""
        config = load_agent_config(self.template)
        feeds = [t for t in config.triggers if _is_feed(t)]
        if not feeds:
            raise ValueError(f"template {self.template!r} has no feishu_feed trigger")
        for trigger in feeds:
            trigger.options["conversations"] = [cid]
            trigger.options["subscriber"] = creature_id
            # B-#2: this creature is created AFTER the trigger message, so
            # the feed must treat recent messages as new, not history.
            trigger.options["unseen_history"] = self.unseen_history
            if self.app:
                trigger.options["app"] = self.app
        if cid.startswith("p2p:"):
            config.system_prompt = f"{config.system_prompt}\n\n{COMMANDS_NOTE}"
        hub = self._hub
        handle = self._handle_of(hub, cid) if hub is not None else cid
        config.name = f"feishu-{handle}"
        return config

    def _working_dir(self, hub: FeishuHub, cid: str) -> Path:
        return work_dir(hub.app_id, self._handle_of(hub, cid))

    def _already_served_elsewhere(self, hub: FeishuHub, cid: str) -> bool:
        """B-#3: another live feed already owns this conversation.

        The hub keeps feeds in attach order and resolves the first match
        as the owner; anything other than this router's conversation feed
        (identified by subscriber == the conversation's own creature id)
        means the shared mode (or another router) is already answering
        there, so this router stands back — no second creature.
        """
        own_id = creature_id_for(hub.app_id, cid)
        owner = hub.owner_feed(cid)
        if owner is None:
            return False
        return getattr(owner, "subscriber", own_id) != own_id

    async def spawn(self, cid: str) -> str | None:
        """Add the creature of ``cid``; return its id.

        Restarts it when it is in the engine but stopped (router restarted
        in the same engine), adopts a saved session across engine restarts,
        and creates it fresh otherwise. A failure is recorded and retried
        on the timer; the triggering message stays unread until then.
        """
        engine = self._engine()
        hub = self._hub
        if engine is None or hub is None or not self.wants(cid):
            return None
        agent = self._ctx.host_agent if self._ctx is not None else None
        if not access.allowed(agent):
            logger.error(
                "feishu_router refused to spawn",
                handle=self._handle_of(hub, cid),
                reason=access.ADMIN_ONLY,
            )
            return None
        if not self._allow_listed(cid):
            self._pending.discard(cid)
            return None  # removed from the list between arrival and spawn
        if self._already_served_elsewhere(hub, cid):
            logger.warning(
                "feishu_router skipped a chat: another feed already serves it",
                handle=self._handle_of(hub, cid),
            )
            return None
        creature_id = creature_id_for(hub.app_id, cid)
        if creature_id in self._spawning:
            return creature_id
        if _kt_will_restore(creature_id):
            if cid not in self._left_to_kt:
                self._left_to_kt.add(cid)
                logger.info(
                    "feishu_router waits for KT to restore a chat",
                    handle=self._handle_of(hub, cid),
                )
            self._pending.add(cid)  # looked at again on the retry timer
            self._schedule_hub_retry()
            return None
        self._spawning.add(creature_id)
        try:
            if creature_id in engine:
                # B-#1: stopped earlier in this engine (router stop) but the
                # record survived — start it again instead of returning.
                running = await self._is_running(engine, creature_id)
                if not running:
                    await engine.start(creature_id)
                    logger.info(
                        "feishu_router resumed creature",
                        handle=self._handle_of(hub, cid),
                    )
                self.spawned[cid] = creature_id
                self._pending.discard(cid)
                return creature_id
            saved = default_session_dir(engine) / f"{creature_id}.kohakutr"
            workdir = self._working_dir(hub, cid)
            workdir.mkdir(parents=True, exist_ok=True)
            if saved.exists():
                # A previous run left a session: adopt it (same id, same
                # memory) instead of creating a sibling creature.
                await engine.adopt_session(str(saved), pwd=str(workdir))
            else:
                config = self.build_config(cid, creature_id)
                await engine.add_creature(
                    config,
                    creature_id=creature_id,
                    pwd=str(workdir),
                )
        except Exception as exc:  # B-#2: never break the router; retry later
            logger.error(
                "feishu_router could not add creature",
                handle=self._handle_of(hub, cid),
                error=type(exc).__name__,
            )
            self._pending.add(cid)
            self._schedule_hub_retry()
            return None
        finally:
            self._spawning.discard(creature_id)
        self.spawned[cid] = creature_id
        self._pending.discard(cid)
        logger.info(
            "feishu_router added creature",
            handle=self._handle_of(hub, cid),
        )
        return creature_id

    async def _is_running(self, engine: Any, creature_id: str) -> bool:
        """Whether a hosted creature is currently running (never raising)."""
        try:
            creature = engine.get_creature(creature_id)
        except Exception:
            return True
        running = getattr(creature, "is_running", None)
        if running is None:
            return True
        return bool(running)


__all__ = ["FeishuRouterPlugin", "creature_id_for"]
