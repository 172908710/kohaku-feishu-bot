"""``feishu_feed`` trigger: wake the creature with new Feishu chat as updates.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/trigger.py`` with
changes for the Feishu rules:
- Feishu only pushes private chats and @-mention group messages, so there
  is no ambient/decay/cooldown wake policy: unread direct messages wake,
  and a burst composes via ``batch_delay`` capped by ``max_wait``;
- un-@-mentioned group messages stored under ``store_unmentioned`` are
  context only: they ride along with the next @-delivery and never wake
  the feed on their own;
- the allow list is re-checked right before a delivery — a conversation
  removed from the list gets neither an update nor a backfill;
- cursors advance only after the event is actually handed to the agent;
  restart delivers exactly what was not yet delivered
  (``unseen_history`` decides what of it wakes the AI);
- a ``clear`` from the hub makes the feed re-read history from scratch
  without raising and without replaying pre-clear content;
- hub references are acquired on start and released on stop, with no
  leftover tasks; BotInUse and missing credentials surface as a clear
  error message and a timed retry, never a crash of the host AI;
- an AI serves exactly one conversation: a feed whose selection is broad, has
  several entries or is unreadable claims no chat and is handed nothing (the
  router narrows the feed of each AI it builds).
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, ClassVar

from kohakuterrarium.core.events import TriggerEvent
from kohakuterrarium.modules.trigger.base import BaseTrigger
from kohakuterrarium.utils.logging import get_logger

from . import access, gate, vision
from . import hub as hub_registry
from .control import clear_due_key, cleared_key, forget
from .errors import FeishuError
from .hub import FeishuHub
from .media import ImageCache, ImageOptions, images_for
from .render import chat_attrs, chat_title, combine, render_block, render_line
from .wake import DebouncePolicy

logger = get_logger("kohaku_feishu.trigger")

IDLE_POLL_S = 1.0
# Retry cadence when the hub cannot start (lock held by another process,
# credentials missing/bad): the feed stays alive and tries again.
HUB_RETRY_S = 10.0
# What the context of a delivery carries: a seal over what the delivery says,
# made with a key that is new at every start and stays in this module. Words
# typed at a screen of KT, a message of another creature and a timer are events
# too. A value in the context alone would not tell a delivery from them: KT hands
# the context of the event that opened a turn to every trigger of the creature,
# and a message that waits for its turn can be rewritten on KT's page.
DELIVERY_KEY = "feishu_delivery"
_SEAL_KEY = secrets.token_bytes(32)
# A picture as the feed hands it over, and as KT has it once it keeps it as a file
# of the session: that file is named after the digest of the picture's bytes.
_INLINE = re.compile(r"data:image/[\w.+-]+;base64,(.*)", re.DOTALL)
_KEPT = re.compile(r"/api/sessions/[^/?#]+/artifacts/given_images/([0-9a-f]{64})/[^/?#]+")


def _picture(url: str) -> str:
    """What stands for a picture in the seal: the digest of its bytes."""
    kept = _KEPT.fullmatch(url)
    if kept:
        return kept.group(1)
    inline = _INLINE.fullmatch(url)
    if inline:
        return hashlib.sha256(base64.b64decode(inline.group(1), validate=False)).hexdigest()
    raise ValueError("not a picture of a delivery")


def _said(part: Any) -> tuple[str, str]:
    """One part of a content as (kind, words); ``ValueError`` for what no feed makes."""
    if isinstance(part, str):
        return "text", part
    get = part.get if isinstance(part, dict) else (lambda name: getattr(part, name, None))
    kind = get("type")
    if kind == "text" and isinstance(get("text"), str):
        return "text", get("text")
    if kind == "image_url":
        url = get("url")
        if url is None and isinstance(get("image_url"), dict):
            url = get("image_url").get("url")
        if isinstance(url, str):
            return "image", _picture(url)
    raise ValueError("not a part of a delivery")


def _seal(content: Any) -> str:
    """What only this program can say about ``content``: other words do not fit it."""
    mac = hmac.new(_SEAL_KEY, digestmod=hashlib.sha256)
    for part in content if isinstance(content, list) else [content]:
        kind, words = _said(part)
        # as KT keeps a text: halves of a character joined, a lone half marked
        words = words.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        raw = words.encode("utf-8")
        mac.update(f"{kind} {len(raw)}\n".encode())
        mac.update(raw)
    return mac.hexdigest()


def is_delivery(event: Any) -> bool:
    """Whether a feed of this program made ``event`` and it still says the same."""
    context = getattr(event, "context", None)
    mark = context.get(DELIVERY_KEY) if isinstance(context, dict) else None
    if not isinstance(mark, str):
        return False
    try:
        return hmac.compare_digest(mark, _seal(getattr(event, "content", None)))
    except (ValueError, TypeError):
        return False


def omitted_note(count: int) -> str:
    """Return the line that stands for messages left out of a delivery."""
    return f"({count} earlier messages not shown; use feishu_history)"


@dataclass
class _Pending:
    """Running summary of one chat's unseen messages."""

    count: int = 0
    first: float = 0.0
    newest: float = 0.0

    def add(self, message: dict) -> None:
        arrival = float(message.get("recv") or message.get("ts") or 0)
        self.first = arrival if self.count == 0 else min(self.first, arrival)
        self.count += 1
        self.newest = max(self.newest, arrival)


class FeishuFeedTrigger(BaseTrigger):
    """Deliver new chat from one Feishu conversation."""

    resumable = True
    universal = True
    setup_tool_name = "feishu_watch"
    setup_description = "Start receiving the chat of one Feishu conversation."
    setup_param_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "conversations": {
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "description": (
                    "Exactly one chat: its handle (u_\u2026 or g_\u2026). Anything "
                    "broader is handed nothing."
                ),
            },
            "backfill": {
                "type": "integer",
                "description": "How many earlier messages a new chat carries.",
            },
        },
    }

    def __init__(
        self,
        prompt: str | None = None,
        *,
        app: str | None = None,
        conversations: str | list[str] = "all",
        batch_delay: float = 1.5,
        max_wait: float = 8.0,
        backfill: int = 20,
        max_delivery: int = 100,
        images: bool = True,
        image_detail: str = "auto",
        max_images: int = 20,
        image_timeout: float = 10.0,
        hold: bool = True,
        mid_turn: bool = True,
        subscriber: str | None = None,
        unseen_history: str = "recent:10",
        **options: Any,
    ):
        super().__init__(
            prompt=prompt,
            app=app,
            conversations=conversations,
            batch_delay=batch_delay,
            max_wait=max_wait,
            backfill=backfill,
            max_delivery=max_delivery,
            images=images,
            image_detail=image_detail,
            max_images=max_images,
            image_timeout=image_timeout,
            hold=hold,
            mid_turn=mid_turn,
            subscriber=subscriber,
            **options,
        )
        self.bot = app
        self.conversations = conversations
        self.policy = DebouncePolicy(
            batch_delay=float(batch_delay), max_wait=float(max_wait)
        )
        self.backfill = int(backfill)
        self.hold = bool(hold)
        self.mid_turn = bool(mid_turn)
        self.image_options = ImageOptions(
            enabled=bool(images),
            detail=image_detail,  # type: ignore[arg-type]
            max_per_delivery=int(max_images),
            timeout=float(image_timeout),
        )
        self.subscriber = subscriber
        self._explicit_subscriber = bool(subscriber)
        self.max_delivery = max(int(max_delivery), 1)
        self.hub: FeishuHub | None = None
        self.last_delivered: list[str] = []
        self.hold_bypass: set[str] = set()
        self._summaries: dict[str, _Pending] = {}
        self._wakeup = asyncio.Event()
        self._fold_wakeup = asyncio.Event()
        self._fold_task: asyncio.Task[None] | None = None
        self._cache: ImageCache | None = None
        self._owns_hub = False
        # conversations already logged as "owned by another feed"
        self._foreign_noted: set[str] = set()
        self._started = time.time()
        self._hub_error = ""
        self._retry_at = 0.0
        self._clear_generation = 0
        # Which unseen messages are news when the feed starts; the older
        # ones never wake it (see _is_history):
        # "recent:<minutes>" — received at most that long before the current
        #     start of the feed, or after it (default: 10);
        # "backfill" — received since the current start of the feed;
        # "new" — all of them.
        if unseen_history not in ("backfill", "new") and not unseen_history.startswith(
            "recent:"
        ):
            raise ValueError(
                "unseen_history must be 'backfill', 'new' or 'recent:<minutes>'"
            )
        self.unseen_history = unseen_history
        if options:
            # A typo'd option name would otherwise vanish silently and the
            # configured behavior would quietly not apply.
            logger.warning(
                "feishu_feed ignores unknown options",
                unknown=", ".join(sorted(options)),
            )
        try:
            self._recent_window = (
                float(unseen_history.split(":", 1)[1]) * 60.0
                if unseen_history.startswith("recent:")
                else 0.0
            )
        except ValueError as exc:
            raise ValueError(
                "unseen_history 'recent:<minutes>' needs a number of minutes"
            ) from exc
        # One delivery at a time: wait_for_trigger and the fold loop can
        # both try to compose, and a second compose while the first is still
        # downloading images would double-drain or interleave blocks.
        self._compose_lock = asyncio.Lock()
        # why the host AI was handed nothing at the last look, or "" (see _gate)
        self._closed = ""

    @classmethod
    def post_setup(cls, trigger: "FeishuFeedTrigger", context: Any) -> None:
        """Key the cursor of a tool-installed feed by the installing creature."""
        ident = getattr(context, "creature_id", "") or getattr(
            context, "agent_name", ""
        )
        if ident:
            trigger.bind_host(
                ident,
                getattr(context, "agent_name", ""),
                getattr(context, "agent", None),
            )
            if not trigger._explicit_subscriber:
                trigger.options["subscriber"] = trigger.subscriber
                trigger._explicit_subscriber = True

    def bind_host(self, creature_id: str, agent_name: str, agent: Any) -> None:
        """Record the hosting creature; the default cursor key becomes its id."""
        super().bind_host(creature_id, agent_name, agent)
        if not self._explicit_subscriber and self.host_creature_id:
            key = f"creature:{self.host_creature_id}"
            if key != self.subscriber:
                self.subscriber = key

    def _history_horizon(self) -> float:
        """Messages received before this timestamp are history, not news.

        - ``recent:<minutes>`` (the default, 10): that long before the
          current start of this feed. The window does not slide: whatever
          arrives while the feed runs stays news, however long it waits to
          be composed. The same whether only the AI was stopped and started
          or all of KohakuTerrarium was restarted; it also covers the
          message that made the router build a new AI.
        - ``backfill``: the current start of this feed.
        - ``new``: nothing is history.
        """
        match self.unseen_history:
            case "new":
                return 0.0
            case "backfill":
                return self._started
        if self._recent_window:
            return self._started - self._recent_window
        return self._started

    def _default_subscriber(self) -> str:
        if self.host_creature_id:
            return f"creature:{self.host_creature_id}"
        app = self.bot or ""
        return f"feed:{app}:{self._filter_key()}"

    # ── lifecycle ──────────────────────────────────────────────────

    async def attach(self, hub: FeishuHub) -> None:
        """Bind to an already-acquired hub (used by tests and the router)."""
        self.hub = hub
        self._prepare()

    def _prepare(self) -> None:
        hub = self.hub
        assert hub is not None
        if not self.subscriber:
            self.subscriber = self._default_subscriber()
        hub.subscribe(self._wakeup, self.serves)
        hub.subscribe(self._fold_wakeup, self.serves)
        hub.add_listener(self._on_hub_change)
        hub.attach_feed(self)
        self._cache = ImageCache(hub.app_id)
        if not self._scope_ok():
            self._close_gate(gate.SCOPE)
        self._scan()

    def _scan(self) -> None:
        """Rebuild the pending summaries from the store (once per bind).

        Only direct chat counts as unread: a private message always wakes,
        while a stored un-mentioned group message is context that rides
        along with the next @-delivery and must never wake the feed by
        itself — including after a restart.
        """
        hub = self.hub
        assert hub is not None
        self._summaries = {}
        for cid in hub.store.conversations():
            if self.matches(cid) and not self.serves(cid):
                self._foreign_noted.add(cid)
            if not self.serves(cid):
                continue
            summary = _Pending()
            for message in self.pending(cid):
                if self._is_direct(message):
                    summary.add(message)
            # B-#3: only NEW messages wake. Those before the horizon ride
            # along with the next delivery but never wake the feed (an
            # old-only backlog is silent).
            # B-#4: a conversation without a cursor also counts everything
            # at or below the bot's own last reply as history — the same
            # rule _compose_locked splits with (all-history: silent).
            horizon = self._history_horizon()
            cutoff = self._history_cutoff(cid, first_time=not self.known(cid))
            summary.count = sum(
                1
                for m in self.pending(cid)
                if self._is_direct(m) and not self._is_history(m, horizon, cutoff)
            )
            self._summaries[cid] = summary
            # The full range (with context) is cached for compose. It
            # must reach at least the last direct message: the context
            # after the last direct message rides along on THAT
            # delivery, not a later one.
        self._wakeup.set()

    def _on_hub_change(self, kind: str, cid: str) -> None:
        hub = self.hub
        if hub is None:
            return
        if kind == "clear":
            # History wiped: re-read from the new (empty) state. Never raise,
            # never replay pre-clear content: cursors stay where they are, and
            # the next delivery only carries post-clear messages.
            self._clear_generation += 1
            self._summaries = {}
            if self._cache is not None:
                self._cache.invalidate()
            self._wakeup.set()
            return
        if not cid or not self.matches(cid):
            return
        if kind not in ("message", "sent"):
            return
        if reason := self.blocked_reason():
            self._close_gate(reason)  # even if it has passed before anyone polls
        if not self.serves(cid):
            if self.matches(cid):
                self._foreign_chat_notice(cid)
            # Not ours (another feed owns the chat): same path as an
            # allow-list miss — no unread count, and the skip cursor moves
            # past this message so it is never delivered later either.
            # Not when the owner is this AI's other feed: the two share one
            # cursor, and the owner has yet to read the message.
            if getattr(hub.owner_feed(cid), "subscriber", "") != self.subscriber:
                self._skip_upto(cid, hub)
            return
        if kind == "sent":
            # Our own send brings nothing to read. Its record can be missing
            # (a full disk, no message_id), so the newest one may be a message
            # that was delivered long ago.
            return
        summary = self._summaries.setdefault(cid, _Pending())
        head = hub.store.head(cid)
        record = hub.store.get(cid, head)
        if (
            record is not None
            and not record.get("self")
            and self._is_direct(record)
            and head > self._floor(hub, cid)  # not delivered or skipped yet
        ):
            summary.add(record)

    def _skip_upto(self, cid: str, hub: FeishuHub) -> None:
        """Advance the skip cursor so a foreign chat never delivers."""
        head = hub.store.head(cid)
        if head <= 0:
            return
        try:
            hub.store.set_skip_cursor(self.subscriber, cid, head)
        except Exception as exc:
            logger.warning(
                "feishu_feed could not skip a foreign chat",
                error=type(exc).__name__,
            )

    async def _on_start(self) -> None:
        access.check(self)
        # before the hub: binding to it scans the store against this start
        self._started = time.time()
        if self.hub is None:
            await self._acquire_hub()
        if self.mid_turn:
            self._fold_task = asyncio.create_task(self._fold_loop())

    async def _acquire_hub(self) -> None:
        """Acquire the hub, or record a clear error and schedule a retry.

        BotInUse (another KohakuTerrarium owns this app) and missing or
        invalid credentials must not crash the host AI: the feed reports
        the reason and retries on a timer.
        """
        try:
            self.hub = await hub_registry.acquire(self.bot)
            self._owns_hub = True
            self._hub_error = ""
            self._prepare()
        except Exception as exc:  # BotInUse, CredentialsMissing, IO, …
            self.hub = None
            self._owns_hub = False
            reason = (
                "another KohakuTerrarium instance is using this app; "
                "close it there to let this one connect"
                if type(exc).__name__ == "BotInUse"
                else f"feishu hub unavailable: {type(exc).__name__}"
            )
            self._hub_error = reason
            self._retry_at = time.monotonic() + HUB_RETRY_S
            logger.warning("hub acquire failed", reason=reason)

    async def _maybe_retry_hub(self) -> None:
        if self.hub is None and time.monotonic() >= self._retry_at:
            await self._acquire_hub()

    async def _fold_loop(self) -> None:
        """While the host agent is in a turn, fold newly arrived chat into it.

        One failure never exits the loop: the next arrival must still fold.
        """
        while True:
            try:
                await self._fold_wakeup.wait()
                self._fold_wakeup.clear()
                agent = self.host_agent
                if self.hub is None or agent is None or not agent.is_processing:
                    continue
                if not any(summary.count for summary in self._summaries.values()):
                    continue
                if not await self._gate():
                    continue
                cids = [cid for cid, summary in self._summaries.items() if summary.count]
                event = await self.compose(cids)
                if event is not None:
                    await agent.inject_event(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "fold loop iteration failed", error=type(exc).__name__
                )

    async def _on_stop(self) -> None:
        fold, self._fold_task = self._fold_task, None
        hub, self.hub = self.hub, None
        if fold is not None:
            fold.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await fold
        if hub is not None:
            hub.unsubscribe(self._wakeup)
            hub.unsubscribe(self._fold_wakeup)
            hub.remove_listener(self._on_hub_change)
            hub.detach_feed(self)
            if self._owns_hub:
                await hub_registry.release(hub)
                self._owns_hub = False
        self._cache = None
        self._summaries = {}

    # ── selection ──────────────────────────────────────────────────

    def _filter_key(self) -> str:
        if isinstance(self.conversations, str):
            return self.conversations
        return ",".join(sorted(self.conversations))

    def _selection(self) -> str:
        """One explicit key or handle, never a broad/malformed selection."""
        spec = self.conversations
        if isinstance(spec, list) and len(spec) == 1:
            spec = spec[0]
        if not isinstance(spec, str) or not spec or spec != spec.strip():
            return ""
        kind, sep, ident = spec.partition(":")
        if sep:
            return spec if kind in ("p2p", "group") and ident else ""
        return spec if spec.startswith(("u_", "g_")) and len(spec) > 2 else ""

    def _scope_ok(self) -> bool:
        """All feeds on this AI must select the same single conversation."""
        selected = self._selection()
        if not selected:
            return False

        def key(feed: "FeishuFeedTrigger") -> tuple[str | None, str]:
            one = feed._selection()
            if one and ":" not in one and feed.hub is not None:
                one = feed.hub.store.resolve_handle(one) or one
            return (feed.hub.app_id if feed.hub else feed.bot, one)

        ours = key(self)
        return all(feed._selection() and key(feed) == ours for feed in feeds_of(self.host_agent))

    def matches(self, cid: str) -> bool:
        """Only a single-scoped feed may claim a conversation from the hub."""
        if not self._scope_ok():
            return False
        selected = self._selection()
        if ":" in selected:
            return cid == selected
        return self.hub is not None and self.hub.store.handle(cid) == selected

    def serves(self, cid: str) -> bool:
        """Whether this feed currently owns ``cid``.

        Two things must hold: the conversation is on this feed's list, AND
        this feed is the first-attached one that claims it on the hub (the
        duplicate-feed rule — one owner per conversation, the
        first attached wins, the next one takes over only after the owner
        stops). Feeds that do not serve a conversation treat it like an
        allow-list miss: no delivery, no unread count, tools refuse.
        """
        if not self.matches(cid):
            return False
        hub = self.hub
        if hub is None:
            return True
        owner = hub.owner_feed(cid)
        return owner is None or owner is self

    def _foreign_chat_notice(self, cid: str) -> None:
        """Log (once per conversation) that another feed owns it."""
        if cid in self._foreign_noted:
            return
        self._foreign_noted.add(cid)
        handle = "?"
        if self.hub is not None:
            try:
                handle = self.hub.store.handle(cid)
            except Exception:
                handle = cid.partition(":")[0] + ":?"
        logger.warning(
            "feishu_feed: another feed owns this chat; ignoring it",
            handle=handle,
        )

    def known(self, cid: str) -> bool:
        """Return whether this feed has shown chat from ``cid``."""
        hub = self.hub
        return bool(
            hub is not None
            and self.subscriber
            and hub.store.cursor(self.subscriber, cid) is not None
        )

    def _history_cutoff(self, cid: str, first_time: bool) -> int:
        """Seq below which a first-time conversation's messages are history.

        B-#4: a feed meeting a conversation for the first time (no cursor)
        must treat the bot's own last reply and everything before it as
        history — those messages were answered by whichever AI owned the
        chat before — regardless of the ``unseen_history`` mode. A
        conversation that already has a cursor keeps its behavior: 0 (the
        cutoff never applies).
        """
        hub = self.hub
        if not first_time or hub is None:
            return 0
        return hub.store.last_self_seq(cid)

    def _is_history(self, message: dict, horizon: float, cutoff: int) -> bool:
        """Whether a message is history rather than news: received before
        the horizon, or at/below the bot's own last reply (``cutoff``).

        ``_scan`` asks this of every chat: history never wakes the feed.
        ``_compose_locked`` asks it only of a chat met for the first time,
        to split backfill from update. So in a chat with a cursor, unseen
        messages older than the horizon wake nobody, yet the next delivery
        carries them in its update: the AI has not seen them.
        """
        if cutoff and int(message.get("seq") or 0) <= cutoff:
            return True
        return (message.get("recv") or 0) < horizon

    def _on_allow_list(self, cid: str) -> bool:
        """Re-check the allow list right before delivery (fail-open only on
        settings errors is NOT acceptable here: fail closed)."""
        hub = self.hub
        if hub is None:
            return False
        kind, _, ident = cid.partition(":")
        probe = (
            {"chat_type": "p2p", "sender_id": ident}
            if kind == "p2p"
            else {"chat_type": "group", "chat_id": ident}
        )
        return hub.settings.is_allowed(probe)

    # ── the guard ──────────────────────────────────────────────────

    def blocked_reason(self) -> str:
        """Why the host AI gets nothing from Feishu, or ``""`` (see :mod:`.gate`).

        A guard or a sandbox that is only missing is no reason: :meth:`_gate`
        puts it on. One that could not be put on is, until it is there.
        """
        if not self._scope_ok():
            return gate.SCOPE
        agent = self.host_agent
        reason = gate.barred(agent)
        if reason:
            return reason
        if self._closed == gate.NO_GUARD and not gate.guard_in_place(agent):
            return gate.NO_GUARD
        if self._closed == gate.NO_SANDBOX and not gate.sandbox_in_place(agent):
            return gate.NO_SANDBOX
        return ""

    @property
    def ai_name(self) -> str:
        """The host AI's name now (renaming it does not rebind its triggers)."""
        config = getattr(self.host_agent, "config", None)
        return str(getattr(config, "name", "") or self.host_agent_name or "?")

    def _close_gate(self, reason: str) -> None:
        """Note, once per reason, that nothing may be handed to the AI."""
        if reason != self._closed:
            self._closed = reason
            logger.warning(
                f"feishu_feed: not delivering to {self.ai_name}: {gate.WHY[reason]}"
            )

    async def _ensure_guard(self) -> bool:
        """Have this package's guard on the host AI, putting it on if need be.

        KT runs an AI without it without complaint: left out of its config,
        failed to load, or with another plugin under its name.
        """
        agent = self.host_agent
        if gate.guard_in_place(agent):
            return True
        try:
            await gate.install_guard(agent)
        except Exception as exc:
            if self._closed != gate.NO_GUARD:  # once, not at every poll
                logger.warning(
                    "feishu_feed could not load the guard", error=type(exc).__name__
                )
        return gate.guard_in_place(agent)

    async def _ensure_sandbox(self) -> bool:
        """The same for the sandbox, which KT gives every AI switched off."""
        agent = self.host_agent
        if gate.sandbox_in_place(agent):
            return True
        try:
            await gate.install_sandbox(agent)
        except Exception as exc:
            if self._closed != gate.NO_SANDBOX:  # once, not at every poll
                logger.warning(
                    "feishu_feed could not load the sandbox", error=type(exc).__name__
                )
        return gate.sandbox_in_place(agent)

    async def _gate(self) -> bool:
        """Ask before anything from Feishu is handed to the AI.

        Getting through again after a refusal counts as a start of this feed:
        what arrived in the last minutes wakes the AI, anything older waits
        for the next new message of its chat.
        """
        reason = gate.SCOPE if not self._scope_ok() else gate.barred(self.host_agent)
        if not reason and not await self._ensure_guard():
            reason = gate.NO_GUARD
        if not reason and not await self._ensure_sandbox():
            reason = gate.NO_SANDBOX
        if reason:
            self._close_gate(reason)
            return False
        if self._closed:
            self._closed = ""
            logger.info(f"feishu_feed: delivering to {self.ai_name} again")
            self._started = time.time()
            self._scan()
        return True

    def pending(self, cid: str) -> list[dict]:
        """Return unseen direct messages of ``cid``, excluding own sends.

        Un-mentioned group messages stored under ``store_unmentioned`` are
        context, not unread: they never count toward waking and only ride
        along when an @-message (or a private message) is delivered.
        """
        hub = self.hub
        if hub is None or not self.subscriber:
            return []
        floor = self._floor(hub, cid)
        # Everything after the floor, in order. Callers that only want
        # wake-relevant messages filter with ``_is_direct`` themselves; the
        # un-mentioned tail is context that rides along with the next
        # direct delivery. A 停 or 新对话 is the program's, not a new message.
        return [
            m
            for m in hub.store.range(cid, floor)
            if not m.get("self") and not m.get("consumed")
        ]

    def _floor(self, hub: FeishuHub, cid: str) -> int:
        """The last seq of ``cid`` that is already delivered or skipped, or
        that a 新对话 left behind.
        """
        cursor = hub.store.cursor(self.subscriber, cid) or 0
        skipped = hub.store.skip_cursor(self.subscriber, cid) or 0
        cleared = hub.store.get_state(cleared_key(cid), 0)
        return max(cursor, skipped, int(cleared or 0))

    def start_over(self, cid: str) -> None:
        """Count ``cid`` afresh after a 新对话."""
        self._clear_generation += 1  # a delivery being composed is from before
        if self.hub is not None:
            self._recount(cid)
            self.last_delivered = []

    async def _forget_if_due(self, cids: list[str]) -> None:
        """A 新对话 said while this AI was not running is carried out now,
        before anything new is handed to it.
        """
        hub = self.hub
        for cid in cids:
            if hub is not None and hub.store.get_state(clear_due_key(cid)):
                await forget(self.host_agent)
                hub.store.set_state(clear_due_key(cid), False)

    @staticmethod
    def _is_direct(message: dict) -> bool:
        """A message is direct when it is private or mentions this bot.

        ``direct`` is what the hub already computed at ingest time (the
        mention decision does not survive into the stored record, but the
        flag does), so restarts classify the same way live traffic does.
        """
        if message.get("direct") is not None:
            return bool(message.get("direct"))
        kind = str(message.get("kind") or "") or str(
            (message.get("conv") or ":").partition(":")[0]
        )
        return kind == "p2p" or bool(message.get("mentioned_me"))

    def unread(self, cid: str) -> int:
        summary = self._summaries.get(cid)
        return summary.count if summary is not None else 0

    def take(self, cid: str) -> list[dict]:
        """Return the unseen messages of ``cid``; the caller advances cursors."""
        return self.pending(cid)

    def _recount(self, cid: str) -> _Pending:
        """Rebuild the unread summary of ``cid`` from its delivery cursor."""
        summary = _Pending()
        for message in self.pending(cid):
            if self._is_direct(message):
                summary.add(message)
        self._summaries[cid] = summary
        return summary

    async def take_for_hold(self, cid: str) -> tuple[list[dict], dict | None]:
        """Claim the unseen text of ``cid`` for a held ``feishu_send``.

        Returns ``(held, picture)``: the unseen messages up to the first one
        that carries a picture, whose delivery cursor advances here, and that
        picture message. It and everything after it stay untouched for the
        normal delivery, the only path that hands pictures to the model.

        ``picture`` is None when there is none, and also when nothing from it
        on is direct: the feed wakes only for direct messages, so no update is
        coming and the send must not wait for one. Those messages ride along
        with the next direct one.

        ``pending`` is read under the compose lock, so a delivery already in
        progress commits first and no message is shown twice.
        """
        async with self._compose_lock:
            # The wait may have outlasted the feed or the allow-list entry.
            hub = self.hub
            if hub is None or not self.subscriber or not self._on_allow_list(cid):
                return [], None
            if not await self._gate():
                return [], None
            held: list[dict] = []
            picture = None
            unseen = self.pending(cid)
            for index, message in enumerate(unseen):
                if message.get("images"):
                    if any(self._is_direct(m) for m in unseen[index:]):
                        picture = message
                    break
                held.append(message)
            if held:
                top = max(int(m["seq"]) for m in held)
                hub.store.set_cursor(self.subscriber, cid, top)
                self._recount(cid)
            return held, picture

    # ── delivery ───────────────────────────────────────────────────

    def _ready(self, now: float) -> tuple[list[str], float]:
        ready: list[str] = []
        soonest = IDLE_POLL_S
        for cid, summary in self._summaries.items():
            if summary.count == 0:
                continue
            decision = self.policy.decide_summary(
                summary.count, summary.first, summary.newest, now
            )
            match decision.action:
                case "wake":
                    ready.append(cid)
                case "wait":
                    soonest = min(soonest, max(decision.delay, 0.05))
        return ready, soonest

    async def wait_for_trigger(self) -> TriggerEvent | None:
        """Return the next delivery, or None after an idle poll.

        The quiet period already runs inside ``_ready`` (the pending
        summary ages while we wait), so composing happens immediately once
        the policy says wake — no second ``batch_delay`` sleep here, which
        would double the delay and push every burst past ``max_wait``.
        """
        if not self._running:
            await asyncio.sleep(IDLE_POLL_S)
            return None
        if self.hub is None:
            await self._maybe_retry_hub()
            await asyncio.sleep(IDLE_POLL_S)
            return None
        if not self._scope_ok():
            self._close_gate(gate.SCOPE)
            await asyncio.sleep(IDLE_POLL_S)
            return None
        self._wakeup.clear()
        ready, soonest = self._ready(time.time())
        if not ready:
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=soonest)
            except asyncio.TimeoutError:
                pass
            ready, _ = self._ready(time.time())
            if not ready:
                return None
        async with self._compose_lock:
            if await self._gate():
                ready, _ = self._ready(time.time())
                return await self._compose_locked(ready) if ready else None
        # nothing signals that it may deliver again; what is pending must not spin
        await asyncio.sleep(IDLE_POLL_S)
        return None

    async def compose(self, cids: list[str]) -> TriggerEvent | None:
        """Drain ``cids`` into one event; only still-allowed chats deliver.

        Cursor discipline (no message can be lost to a crash mid-compose):
        the messages are snapshotted first, the images download, then the
        allow list and clear generation are re-checked, and only then —
        with no ``await`` between — the delivery cursor jumps to the
        snapshot's highest seq and the event is returned. A stop in the
        middle of the download therefore loses nothing: the messages stay
        unseen and the next start re-delivers them.
        """
        async with self._compose_lock:
            return await self._compose_locked(cids)

    async def _compose_locked(self, cids: list[str]) -> TriggerEvent | None:
        hub = self.hub
        assert hub is not None and self.subscriber
        if not await self._gate():
            return None
        await self._forget_if_due(cids)
        if cids:  # one chat per AI: a picture it cannot see is taken out again
            vision.watch(self.host_agent, hub, cids[0])
        cleared_at_start = self._clear_generation
        blocks: list[str] = []
        shown: list[dict] = []
        delivered: list[str] = []
        snapshot: list[tuple[str, list[dict]]] = []
        for cid in cids:
            messages = self.take(cid)
            snapshot.append((cid, messages))
        # ── everything below may await; nothing has been consumed yet ──
        for cid, messages in snapshot:
            if not messages:
                # Counted, but nothing to take: a count left behind would bring
                # wait_for_trigger straight back here without ever waiting,
                # and nothing else in the process would run again. Done before
                # any await, so it cannot drop a message that arrives later.
                self._summaries[cid] = _Pending()
                continue
            if not self._on_allow_list(cid):
                # Removed from the allow list since the message arrived:
                # neither an update nor a backfill, and — critically — no
                # delivery cursor either, so the conversation never becomes
                # known() to the tools. The skip cursor keeps the backlog
                # from flooding back if the chat is re-allowed.
                hub.store.set_skip_cursor(
                    self.subscriber, cid, max(int(m["seq"]) for m in messages)
                )
                self._summaries[cid] = _Pending()
                continue
            first_time = not self.known(cid)
            meta = hub.store.conv_meta(cid) or {}
            attrs = chat_attrs(
                meta.get("handle", cid), meta.get("kind", ""), meta.get("name", "")
            )
            old: list[dict] = []
            if first_time:
                horizon = self._history_horizon()
                cutoff = self._history_cutoff(cid, first_time=True)
                old = [
                    m for m in messages if self._is_history(m, horizon, cutoff)
                ]
                messages = [
                    m for m in messages if not self._is_history(m, horizon, cutoff)
                ]
            new_lines = self._capped(messages, self.max_delivery)
            room = self.max_delivery - min(len(messages), self.max_delivery)
            if old:
                old_lines = self._capped(old, min(self.backfill, room))
                if old_lines:
                    note = {**attrs, "note": "earlier history, already happened"}
                    blocks.append(render_block("feishu_backfill", note, old_lines))
            if new_lines:
                blocks.append(render_block("feishu_update", attrs, new_lines))
            shown.extend(
                m
                for m in messages[-self.max_delivery :]
                if not m.get("self")
            )
            delivered.append(cid)
            self.hold_bypass.discard(cid)
        if not blocks:
            return None
        images, markers = await images_for(
            hub.api, shown, self.image_options, cache=self._cache
        )
        # Re-check after the awaits: the guard, the allow list and a clear can
        # all have changed while the images were downloading. The gate first:
        # nothing may be awaited between the other two and the commit.
        if not await self._gate():
            return None
        stale = [
            cid
            for cid in delivered
            if not self._on_allow_list(cid)
            or self._clear_generation != cleared_at_start
        ]
        if stale:
            return None
        self.last_delivered = delivered
        text = "\n\n".join(blocks)
        if markers:
            text += "\n" + "\n".join(markers)
        content = combine(text, images)
        context = {
            "source": "feishu",
            "chats": [hub.store.handle(c) for c in delivered],
            "message_count": len(shown),
            "image_count": len(images),
        }
        # what cannot be sealed is delivered all the same, and opens no document
        with contextlib.suppress(ValueError, TypeError):
            context[DELIVERY_KEY] = _seal(content)
        event = TriggerEvent(type="user_input", content=content, context=context, stackable=True)
        # ── commit: no await from here to the return ──
        woken = False
        for cid, messages in snapshot:
            if messages and cid in delivered:
                top = max(int(m["seq"]) for m in messages)
                hub.store.set_cursor(self.subscriber, cid, top)
                # Messages that arrived DURING the download (after the
                # snapshot) must stay unread: reset the summary from the
                # new cursor, not to empty. (Otherwise the chat looks
                # drained and the message waits for the NEXT arrival.)
                if self._recount(cid).count:
                    woken = True
        if woken:
            # New messages arrived mid-compose: wake both loops so the
            # next delivery happens immediately, not on the next arrival.
            self._wakeup.set()
            self._fold_wakeup.set()
        return event

    def _capped(self, messages: list[dict], limit: int) -> list[str]:
        """Render the newest ``limit`` messages, noting how many were left out."""
        if limit <= 0:
            return [omitted_note(len(messages))] if messages else []
        shown = messages[-limit:]
        lines = [self._line(m) for m in shown]
        if len(messages) > len(shown):
            lines.insert(0, omitted_note(len(messages) - len(shown)))
        return lines

    def _line(self, message: dict) -> str:
        hub = self.hub
        assert hub is not None
        quoted = None
        parent = message.get("parent_id")
        if parent:
            found = hub.store.find(str(parent))
            if found is not None and found[0] == message["conv"]:
                quoted = hub.store.get(found[0], found[1])
                if quoted is not None:
                    cleared = hub.store.get_state(cleared_key(found[0]), 0)
                    quoted = dict(
                        quoted,
                        display=hub.store.display(found[0], str(quoted.get("author"))),
                        # from before a 新对话: the AI has forgotten it and
                        # they brought it up themselves, so all of it
                        whole=found[1] <= int(cleared or 0),
                    )
        return render_line(message, label=self._label(message), quoted=quoted)

    def _label(self, message: dict) -> str:
        hub = self.hub
        assert hub is not None
        if message.get("self"):
            return "[you]"
        return hub.store.display(message["conv"], str(message.get("author") or ""))

    def render_held(
        self, cid: str, messages: list[dict], name: str = "feishu_update"
    ) -> str:
        """Render messages outside a delivery (held sends, history) as one block."""
        hub = self.hub
        meta = (hub.store.conv_meta(cid) if hub else None) or {}
        attrs = chat_attrs(
            meta.get("handle", cid), meta.get("kind", ""), meta.get("name", "")
        )
        return render_block(name, attrs, self._capped(messages, self.max_delivery))

    def chat_titles(self) -> list[str]:
        """Return the delivered chats as display titles (for tool errors)."""
        hub = self.hub
        if hub is None:
            return []
        return sorted(
            chat_title(hub.store.handle(c), hub.store.conv_name(c))
            for c in self.last_delivered
        )

    def resolve_chat(self, handle: str) -> str | None:
        """Return the conversation key for one handle, when delivered."""
        hub = self.hub
        if hub is None:
            return None
        cid = hub.store.resolve_handle(handle.strip())
        if cid is not None and self.known(cid):
            return cid
        return None


def feeds_of(agent: Any) -> list[FeishuFeedTrigger]:
    """Return the running ``feishu_feed`` triggers of an agent."""
    manager = getattr(agent, "trigger_manager", None)
    if manager is None:
        return []
    triggers = (manager.get_trigger(info.trigger_id) for info in manager.list())
    return [t for t in triggers if isinstance(t, FeishuFeedTrigger) and t.hub is not None]


__all__ = ["FeishuError", "FeishuFeedTrigger", "feeds_of", "is_delivery", "omitted_note"]
