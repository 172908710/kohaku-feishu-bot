"""``feishu_send`` and ``feishu_history``: the creature's voice in Feishu chats.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/tools.py`` with changes
for the Feishu rules:
- both tools only reach conversations this creature's ``feishu_feed`` has
  delivered AND that are still on the allow list at send time;
- ``to`` is mandatory once more than one conversation has been delivered;
- ``reply_to`` takes an ``m12`` tag and must resolve inside the target
  conversation (cross-conversation quotes are refused);
- outbound text is msg_type=text; every ``<at …>`` variant is neutralized
  and only ``@名字#短码`` / ``@#短码`` of participants who appeared in this
  conversation converts to a real mention (``all`` never does);
- the only pictures that can be sent are those generated in this session
  (``pictures.py``): no path, URL or attachment is accepted; they are
  verified by magic header and capped at 10 MB;
- over-length text splits into at most 3 messages (first one carries the
  quote); a mid-sequence failure reports how many went out so the AI does
  not re-send from the start;
- every NOT SENT result ends with what to do next.
"""

import asyncio
import json
import re
from typing import Any

from kohakuterrarium.modules.tool.base import (
    BaseTool,
    ExecutionMode,
    ToolConfig,
    ToolContext,
    ToolResult,
)
from kohakuterrarium.utils.logging import get_logger

from . import access, gate
from .control import cleared_key
from .errors import QUOTA_TEXT, FeishuError
from .media import sniff_image
from .outbound import (
    MAX_TEXT_PARTS,
    build_text_content,
    neutralize_at,
    resolve_mentions,
    split_text,
)
from .pictures import generated_picture
from .render import chat_title, speaker_label
from .trigger import FeishuFeedTrigger, feeds_of

logger = get_logger("kohaku_feishu.tools")

MAX_MESSAGE_CHARS = 4000
HISTORY_MAX = 100
MAX_IMAGES_PER_SEND = 4
_TAG = re.compile(r"^m?(\d+)$")

SEND_DOC = """# feishu_send

Send one text message (and optionally images) to a Feishu chat your feed
delivered.

## Arguments

| Arg | Type | Description |
|-----|------|-------------|
| message | string | The text to send. Mention people as `@名字#短码` only when
| | | they appeared in that chat. |
| to | string | Chat handle. Required whenever this feed delivered more than one
| | | still-allowed chat; omitted only when there is exactly one. |
| reply_to | string | Message tag such as `m41` to quote. Must be from that chat. Optional. |
| images | string or list | Only pictures generated in this session: `latest`
| | | (the newest) or `latest.2` (the one before); a list sends in order. Optional. |

## Behavior

- The result is `Sent as m57`, or `NOT SENT: <reason>` with the next step.
- If chat arrived in that chat since your last delivery, the first call
  returns that chat and does not send. Read it, then call again. Pictures are
  never part of that result: new chat from the first picture on arrives with
  the next delivery.
- Text over 4000 characters splits into up to 3 messages; longer is refused.
- Images: only pictures generated in this session can be sent, up to 10 MB
  each. Files and pictures posted in a chat cannot be.
- You can only reach chats your feed delivered and that are still allowed.
"""

HISTORY_DOC = """# feishu_history

Read older messages of a Feishu chat your feed delivered.

## Arguments

| Arg | Type | Description |
|-----|------|-------------|
| chat | string | Chat handle. Required whenever this feed delivered more than one
| | | still-allowed chat; omitted only when there is exactly one. |
| before | string | Message tag; returns messages older than it. Default: newest. |
| limit | integer | How many messages (1-100, default 20). |

After the person starts a 新对话 in their private chat, only what came after it
can be read.
"""
_BEFORE_NEW_CHAT = "（更早的内容在本人开始新对话之前，看不到；不等于没有聊过。）"  # noqa: RUF001


def _tags(seqs: list[str]) -> str:
    return ", ".join(seqs)


def _seq(tag: Any) -> int | None:
    if tag is None or tag == "":
        return None
    match = _TAG.match(str(tag).strip())
    return int(match.group(1)) if match else None


def resolve_chat(
    context: ToolContext | None, handle: str | None
) -> tuple[FeishuFeedTrigger, str] | str:
    """Return ``(feed, conv)`` for a chat handle, or an error message."""
    feeds = feeds_of(getattr(context, "agent", None))
    if not feeds:
        return (
            "no running feishu_feed trigger in this creature. Chats arrive "
            "through the feed; if none is running, ask the operator to "
            "restart it."
        )
    # Candidates: chats this feed has DELIVERED, still serves (another
    # feed may have taken over since), and that are still on the allow
    # list. With more than one, `to` is mandatory — guessing by the most
    # recent delivery has already leaked a private reply into a group.
    candidates = {
        (f, c)
        for f in feeds
        for c in f.hub.store.subscribed(f.subscriber)
        if f.serves(c) and f._on_allow_list(c)
    }
    if not handle:
        if len(candidates) == 1:
            return next(iter(candidates))
        handles = sorted(
            chat_title(f.hub.store.handle(c), f.hub.store.conv_name(c))
            for f, c in candidates
        )
        if not handles:
            delivered = {
                (f, c)
                for f in feeds
                for c in f.hub.store.subscribed(f.subscriber)
            }
            if delivered:
                # Chats were delivered before but none is on the allow list
                # any more: say so instead of the misleading "never".
                titles = sorted(
                    chat_title(f.hub.store.handle(c), f.hub.store.conv_name(c))
                    for f, c in delivered
                )
                return (
                    "every chat you were shown ("
                    f"{', '.join(titles)}) is currently off the allow list. "
                    "Ask the operator to re-allow a chat before sending."
                )
            return (
                "no chat delivered yet. Wait for chat to arrive, then name it "
                "with `to`."
            )
        return (
            "say which chat with `to`; this feed has delivered "
            f"{len(handles)} chats and they are all still possible: "
            f"{', '.join(handles)}"
        )
    for feed in feeds:
        cid = feed.hub.store.resolve_handle(handle.strip())
        if cid is not None and feed.known(cid):
            if not feed.serves(cid):
                return (
                    f"chat {handle!r} is served by another bot session now; "
                    "it is not yours to write."
                )
            return feed, cid
    return (
        f"unknown chat {handle!r}; you can only use chats your feed delivered. "
        'Use the chat="…" handle from a <feishu_update> block.'
    )


def _off_list(feed: FeishuFeedTrigger, cid: str) -> ToolResult:
    """The refusal for a chat that is no longer on the allow list."""
    title = chat_title(feed.hub.store.handle(cid), feed.hub.store.conv_name(cid))
    return ToolResult(
        output=(
            f"NOT SENT: {title} is no longer on the allow list. Ask the "
            "operator to re-allow the chat (or wait for the person to be "
            "allowed again) before sending."
        ),
        exit_code=1,
    )


def _held_answer(
    feed: FeishuFeedTrigger, cid: str, held: list[dict], picture: dict | None
) -> str:
    """The text of a held send: new chat up to the first picture.

    Always plain text. A tool result with images is lost in non-native tool
    formats and rejected by some models, so pictures arrive only through the
    feed's normal delivery.
    """
    if not held:
        return (
            "NOT SENT: new chat arrived while you were thinking, starting with a "
            f"picture (m{picture['seq']}). Pictures arrive with the next update, "
            "not here. Call feishu_send again to send now, or stop and wait for "
            "the update."
        )
    lines = [
        "NOT SENT: new chat arrived while you were thinking.",
        feed.render_held(cid, held),
    ]
    if picture is not None:
        lines.append(
            f"More new chat follows, starting with a picture (m{picture['seq']}). "
            "Pictures arrive with the next update, not here."
        )
    lines.append(
        "Call feishu_send again to send (as is or revised), or stop if it no "
        "longer fits."
    )
    return "\n".join(lines)


class FeishuSendTool(BaseTool):
    """Send a message to a Feishu chat through the shared bot hub."""

    needs_context = True
    is_concurrency_safe = False
    changes_nothing = True  # it talks; nobody sits at KT to approve an answer

    def __init__(self, config: ToolConfig | None = None, **options: Any):
        super().__init__(config)
        self.max_chars = max(int(options.get("max_chars", MAX_MESSAGE_CHARS)), 1)

    @property
    def tool_name(self) -> str:
        return "feishu_send"

    @property
    def description(self) -> str:
        return (
            "Send a chat message and/or images to a Feishu chat your feed "
            "delivered. Not for answering the operator console."
        )

    @property
    def execution_mode(self) -> ExecutionMode:
        return ExecutionMode.DIRECT

    def get_parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "One chat message."},
                "to": {
                    "type": "string",
                    "description": "Chat handle; optional if only one chat is active.",
                },
                "reply_to": {
                    "type": "string",
                    "description": "Message tag to quote, e.g. m41.",
                },
                "images": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": (
                        "Only pictures generated in this session can be sent: "
                        "latest, or latest.2 for the one before it."
                    ),
                },
            },
        }

    def get_full_documentation(self, tool_format: str = "native") -> str:
        return SEND_DOC

    async def _execute(
        self, args: dict[str, Any], context: ToolContext | None = None, **kwargs: Any
    ) -> ToolResult:
        """Send, or return chat that arrived since the last delivery."""
        if not access.allowed(context):
            return ToolResult(
                error=f"{access.ADMIN_ONLY}. This creature cannot reach Feishu; "
                "answer without feishu_send."
            )
        message = str(args.get("message") or "").strip()
        images_arg = args.get("images")
        specs = self._parse_images(images_arg)
        if isinstance(specs, str):
            return ToolResult(error=f"NOT SENT: {specs}")
        if not message and not specs:
            return ToolResult(
                error="NOT SENT: empty message. Give message text, images, or both."
            )
        parts = split_text(message, self.max_chars)
        if len(parts) > MAX_TEXT_PARTS:
            return ToolResult(
                error=f"NOT SENT: message is {len(message)} characters, longer than "
                f"{MAX_TEXT_PARTS} messages of {self.max_chars}. Shorten it to a "
                "few short messages."
            )
        resolved = resolve_chat(context, args.get("to"))
        if isinstance(resolved, str):
            return ToolResult(error=f"NOT SENT: {resolved}")
        feed, cid = resolved

        # The allow list is re-checked at send time: a conversation removed
        # since its delivery is out of reach for this tool too.
        if not feed._on_allow_list(cid):
            return _off_list(feed, cid)

        # Hold (kt-qqbot semantics): chat arrived while thinking → return it
        # once instead of sending; the retry sends.
        if feed.hold and cid not in feed.hold_bypass:
            held, picture = await feed.take_for_hold(cid)
            # The wait for a running delivery can take as long as its
            # downloads: the feed may have stopped or the chat may have left
            # the allow list since the checks above.
            if feed.hub is None:
                return ToolResult(
                    error="NOT SENT: the feishu_feed trigger stopped. Ask the "
                    "operator to restart it."
                )
            if not feed._on_allow_list(cid):
                return _off_list(feed, cid)
            if held or picture is not None:
                feed.hold_bypass.add(cid)
                return ToolResult(
                    output=_held_answer(feed, cid, held, picture), exit_code=0
                )
        feed.hold_bypass.discard(cid)

        reply_seq = _seq(args.get("reply_to"))
        if args.get("reply_to") and reply_seq is None:
            return ToolResult(
                error=f"NOT SENT: bad reply_to {args.get('reply_to')!r}. Use a tag "
                "like m41, or leave reply_to out."
            )
        try:
            prepared = await self._prepare_images(specs, context)
        except FeishuError as exc:
            return ToolResult(error=f"NOT SENT: {exc}")
        reply_mid = self._reply_message_id(feed, cid, reply_seq)
        if reply_seq is not None and not reply_mid:
            return ToolResult(
                error=(
                    f"NOT SENT: m{reply_seq} is no longer kept in that chat. Quote a "
                    "message the feed showed, or leave reply_to out."
                )
            )
        result = await self._send_text(feed, cid, parts, reply_mid)
        if not result.sent_ok:
            return result.result
        # ── images only after all text parts went out ──
        sent_items: list[str] = []
        failed_images: list[str] = []
        if result.had_failure:
            # A mid-way text failure means the images were never attempted:
            # say so instead of half-sending and move on.
            for _data, name in prepared:
                failed_images.append(f"{name} (not tried)")
            return ToolResult(
                output=(
                    f"PARTLY SENT ({result.sent_count} of {result.total} text "
                    f"parts); NOT SENT the rest: {result.reason} Continue from "
                    f"part {result.sent_count + 1} only — do not re-send the "
                    f"first {result.sent_count} parts. The images were not sent "
                    "either; send them with the rest."
                ),
                exit_code=1,
            )
        # m-tag for the first text part (or the sole image when textless)
        text_tags = self._store_tags(feed, cid, result.sent_ids)
        for index, (data, name) in enumerate(prepared):
            # Only the first image carries the quote when there is no text.
            image_reply = reply_mid if (not message and index == 0) else None
            image_mid = await self._send_image(feed, cid, data, name, reply_to=image_reply)
            if image_mid is None:
                failed_images.append(name)
            else:
                tag = self._store_tags(feed, cid, [image_mid])[0]
                sent_items.append(tag)
        for tag in list(feed.hold_bypass):
            feed.hold_bypass.discard(tag)
        all_ok = not failed_images
        bits: list[str] = []
        text_bits = text_tags if parts else []
        if text_bits:
            bits.append(f"{len(text_bits)} text as {', '.join(text_bits)}")
        image_bits = [t for t in sent_items if t]
        # with the month's calls used up, sending again cannot help
        used_up = bool(failed_images) and feed.hub.quota_exhausted
        if image_bits:
            bits.append(f"{len(image_bits)} image(s) as {', '.join(image_bits)}")
        if failed_images:
            advice = (
                "Re-send them separately once the upload works, or describe "
                "them in words."
            )
            bits.append(
                f"{len(failed_images)} image(s) NOT uploaded "
                f"({', '.join(failed_images)}). {QUOTA_TEXT if used_up else advice}"
            )
        if not text_bits and not image_bits:
            # Nothing went out at all.
            if used_up:
                return ToolResult(output=f"NOT SENT: {QUOTA_TEXT}", exit_code=1)
            return ToolResult(
                output=(
                    f"NOT SENT: every upload failed ({', '.join(failed_images)}). "
                    "Re-send the images one by one, or describe them in words."
                ),
                exit_code=1,
            )
        summary = "; ".join(bits)
        prefix = "Sent " if all_ok else "PARTLY SENT: "
        return ToolResult(
            output=f"{prefix}{summary}.",
            exit_code=0 if all_ok else 1,
        )

    def _store_tags(
        self, feed: FeishuFeedTrigger, cid: str, message_ids: list[str]
    ) -> list[str]:
        """Convert outbound message ids to the AI's ``m57`` numbering.

        ``store.find`` translates a Feishu message id into this creature's
        per-conversation sequence. When the local record is missing the id
        stays a no-number note — the send did happen, only the
        numbering is unavailable.
        """
        hub = feed.hub
        assert hub is not None
        tags: list[str] = []
        for mid in message_ids:
            found = hub.store.find(mid)
            if found is not None and found[0] == cid:
                tags.append(f"m{found[1]}")
            else:
                tags.append("sent, no number kept")
        return tags

    # ── text ───────────────────────────────────────────────────────

    async def _send_text(
        self, feed: FeishuFeedTrigger, cid: str, parts: list[str], reply_mid: str | None
    ) -> "_TextOutcome":
        hub = feed.hub
        assert hub is not None
        store = hub.store
        # Participants of this conversation: the people whose short codes the
        # AI may mention.
        known: dict[str, str] = {}
        name_of: dict[str, str] = {}
        for m in store.range(cid, 0):
            author = str(m.get("author") or "")
            if author and not m.get("self"):
                alias = store.alias(cid, author)
                if alias:
                    known[alias.lstrip("#")] = author
                display_name = store.display(cid, author)
                if display_name and not display_name.startswith("#"):
                    # The @-match uses the name exactly as the AI sees it in
                    # the log rows (speaker_label's cleaned form), so an @
                    # copied from a rendered row resolves (A-#4).
                    name_of[author] = speaker_label(display_name).rsplit("#", 1)[0]
        sent_ids: list[str] = []
        sent_count = 0
        for index, part in enumerate(parts):
            safe = neutralize_at(part)
            staged, mentions = resolve_mentions(safe, known, name_of)
            content = build_text_content(staged, mentions)
            # msg_type=text: the payload is a JSON text object whose text
            # field carries real <at> tags as plain characters.
            payload = json.dumps({"text": content}, ensure_ascii=False)
            reply = reply_mid if index == 0 else None
            outcome = await hub.send(
                cid, "text", payload, reply_to=reply, display=part
            )
            if outcome.sent:
                sent_count += 1
                if outcome.message_id:
                    sent_ids.append(outcome.message_id)
                continue
            reason = outcome.reason or outcome.category or "send failed"
            if sent_count == 0:
                return _TextOutcome(
                    False, 0, len(parts),
                    ToolResult(output=f"NOT SENT: {reason}", exit_code=1),
                    [],
                )
            return _TextOutcome(
                True, sent_count, len(parts),
                ToolResult(
                    output=(
                        f"PARTLY SENT: {sent_count} of {len(parts)} text messages "
                        f"went out; NOT SENT the rest: {reason} Continue from "
                        f"part {sent_count + 1} only — do not re-send the first "
                        f"{sent_count} parts."
                    ),
                    exit_code=1,
                ),
                list(sent_ids),
                reason=reason,
            )
        return _TextOutcome(True, sent_count, len(parts), None, list(sent_ids))

    def _reply_message_id(
        self, feed: FeishuFeedTrigger, cid: str, reply_seq: int | None
    ) -> str | None:
        if reply_seq is None:
            return None
        hub = feed.hub
        assert hub is not None
        record = hub.store.get(cid, reply_seq)
        if record is None:
            return ""
        return str(record.get("message_id") or "")

    # ── images ─────────────────────────────────────────────────────

    def _parse_images(self, value: Any) -> "list[tuple[bytes, str]] | str":
        if value is None or value == "":
            return []
        items = value if isinstance(value, (list, tuple)) else [value]
        specs: list[str] = []
        for v in items:
            text = str(v or "").strip()
            if text:
                specs.append(text)
        if not specs:
            return []
        if len(specs) > MAX_IMAGES_PER_SEND:
            return (
                f"too many images ({len(specs)}); at most {MAX_IMAGES_PER_SEND} per "
                "message. Send fewer."
            )
        return specs  # resolved later with feed context

    async def _prepare_images(
        self, specs: list[str], context: ToolContext | None
    ) -> list[tuple[bytes, str]]:
        """Resolve image specs into ``(data, name)`` pairs, strictly."""
        store = getattr(getattr(context, "agent", None), "session_store", None)
        out: list[tuple[bytes, str]] = []
        for spec in specs:
            # the file checks and reads block, so they run off the loop
            data = await asyncio.to_thread(generated_picture, store, spec)
            self._verify_image(data, spec)
            out.append((data, spec))
        return out

    @staticmethod
    def _verify_image(data: bytes, name: str) -> None:
        if sniff_image(data) is None:
            raise FeishuError(
                f"{name} is not a recognized image (png/jpg/gif/webp/bmp). Send the "
                "text without images."
            )

    async def _send_image(
        self,
        feed: FeishuFeedTrigger,
        cid: str,
        data: bytes,
        name: str,
        reply_to: str | None = None,
    ) -> "str | None":
        """Upload one image and send it; returns its message id or None.

        ``reply_to`` is only used for the first image of a text-less send,
        where the quote has nowhere else to live.
        """
        hub = feed.hub
        assert hub is not None
        upload = getattr(hub.api, "upload_image", None)
        if upload is None:
            return None
        try:
            image_key = await upload(data)
        except Exception as exc:
            hub.note_api_error(exc)
            logger.info(
                "image upload failed", error=type(exc).__name__, image=name
            )
            return None
        content = '{"image_key":"' + str(image_key) + '"}'
        outcome = await hub.send(
            cid, "image", content, reply_to=reply_to, display=f"[图片 {name}]"
        )
        return outcome.message_id if outcome.sent else None


class _TextOutcome:
    def __init__(
        self,
        sent_ok: bool,
        sent_count: int,
        total: int,
        result: "ToolResult | None",
        sent_ids: list[str],
        reason: str = "",
    ):
        self.sent_ok = sent_ok
        self.sent_count = sent_count
        self.total = total
        self.result = result
        self.sent_ids = sent_ids
        self.first_message_id = sent_ids[0] if sent_ids else ""
        self.reason = reason
        self.had_failure = result is not None


class FeishuHistoryTool(BaseTool):
    """Read older messages of a delivered Feishu chat from the on-disk log."""

    needs_context = True
    changes_nothing = True

    def __init__(self, config: ToolConfig | None = None, **options: Any):
        super().__init__(config)

    @property
    def tool_name(self) -> str:
        return "feishu_history"

    @property
    def description(self) -> str:
        return (
            "Read older messages of a Feishu chat your feed delivered. "
            "Not for new messages, which arrive in your feed."
        )

    @property
    def execution_mode(self) -> ExecutionMode:
        return ExecutionMode.DIRECT

    def get_parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Chat handle."},
                "before": {
                    "type": "string",
                    "description": "Message tag; read messages older than it.",
                },
                "limit": {"type": "integer", "description": "1-100, default 20."},
            },
        }

    def get_full_documentation(self, tool_format: str = "native") -> str:
        return HISTORY_DOC

    async def _execute(
        self, args: dict[str, Any], context: ToolContext | None = None, **kwargs: Any
    ) -> ToolResult:
        """Return rendered older messages."""
        if not access.allowed(context):
            return ToolResult(error=access.ADMIN_ONLY)
        resolved = resolve_chat(context, args.get("chat"))
        if isinstance(resolved, str):
            return ToolResult(error=resolved)
        feed, cid = resolved
        # The allow list is re-checked here too: a conversation removed from
        # it is out of reach for reads as well as sends.
        if not feed._on_allow_list(cid):
            title = chat_title(
                feed.hub.store.handle(cid), feed.hub.store.conv_name(cid)
            )
            return ToolResult(
                error=(
                    f"NOT READ: {title} is no longer on the allow list. Ask "
                    "the operator to re-allow the chat, or answer from what "
                    "you already have."
                ),
                exit_code=1,
            )
        # history is Feishu content like any delivery, and asks the same
        if not await feed._gate():
            return ToolResult(
                error=(
                    "NOT READ: this AI is handed nothing from Feishu right now "
                    f"({gate.WHY[feed._closed]}). Tell the operator."
                ),
                exit_code=1,
            )
        try:
            limit = max(1, min(int(args.get("limit") or 20), HISTORY_MAX))
        except (TypeError, ValueError):
            return ToolResult(error=f"bad limit {args.get('limit')!r}")
        before = _seq(args.get("before"))
        if args.get("before") and before is None:
            return ToolResult(error=f"bad before {args.get('before')!r}")
        store = feed.hub.store
        # nothing from before their last 新对话 can be read, whatever is asked
        floor = int(store.get_state(cleared_key(cid), 0) or 0)
        upto = store.cursor(feed.subscriber, cid) or 0
        if before is None or before > upto + 1:
            before = upto + 1
        recent = store.recent(cid, limit, before=before)
        messages = [m for m in recent if int(m["seq"]) > floor]
        oldest = min((int(m["seq"]) for m in messages), default=before)
        # say so when nothing further back is theirs to read, so that the AI
        # does not take it that nothing was said
        at_the_line = floor and not store.range(cid, floor, oldest - 1)
        note = _BEFORE_NEW_CHAT if at_the_line else ""
        if not messages:
            return ToolResult(output=note or "(no older messages kept)", exit_code=0)
        shown = feed.render_held(cid, messages, name="feishu_history")
        return ToolResult(output=f"{shown}\n{note}".rstrip("\n"), exit_code=0)
