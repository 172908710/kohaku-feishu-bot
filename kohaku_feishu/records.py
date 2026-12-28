"""Turn ``im.message.receive_v1`` event payloads into plain message records.

Event field shapes follow the official docs (open.feishu.cn/document):
- ``recv.md`` (event header/sender/message fields, mentions array)
- ``message_content.md`` (per-msg_type content JSON, rich-text post tags)

Parsing is defensive: a payload that is not the receive event, or whose
sender is not a user, returns None; a content blob that is not valid JSON or
misses fields yields a short marker instead of an exception. The parser
never sees credentials and never raises on malformed input — only on a
missing ``bot_open_id``, where guessing would silently mis-detect mentions.
"""

from __future__ import annotations

import json
import re
from typing import Any

EVENT_TYPE = "im.message.receive_v1"

# Keys of the returned record (frozen surface for store/render/trigger):
# message_id, chat_id, chat_type (p2p|group), sender_id (open_id),
# sender_type, ts (seconds, float), type, text, mentions
# ([{open_id, name, me}]), mentioned_me, parent_id, root_id, thread_id,
# images ([image_key] in order of appearance), files ([file_name]).

_MISSING = "[无法解析的消息]"
_PLACEHOLDER = re.compile(r"@_user_(\d+)")
# msg_type values seen in message_content.md.
_TEXTUAL = {"text"}
_UNSUPPORTED_PREFIX = "[不支持的消息："  # noqa: RUF001 — Chinese marker text


class MissingBotId(ValueError):
    """``parse_event`` needs the bot's open_id to detect mentions."""


def parse_event(payload: dict, bot_open_id: str) -> dict | None:
    """Parse one event payload into a message record, or return None.

    Returns None when this is not ``im.message.receive_v1``, or when the
    sender is a bot (prevents bot-to-bot loops). Raises MissingBotId when
    ``bot_open_id`` is empty — the caller must supply it, not guess.
    """
    if not bot_open_id:
        raise MissingBotId("bot_open_id is required to detect mentions")
    if not isinstance(payload, dict):
        return None
    header = payload.get("header") or {}
    if not isinstance(header, dict) or header.get("event_type") != EVENT_TYPE:
        return None
    event = payload.get("event") or {}
    if not isinstance(event, dict):
        return None
    sender = event.get("sender") or {}
    if not isinstance(sender, dict) or sender.get("sender_type") != "user":
        return None
    message = event.get("message") or {}
    if not isinstance(message, dict):
        return None
    sender_id = _sender_open_id(sender)
    message_id = str(message.get("message_id") or "")
    chat_id = str(message.get("chat_id") or "")
    if not message_id or not chat_id or not sender_id:
        return None
    chat_type = str(message.get("chat_type") or "")
    if chat_type not in ("p2p", "group"):
        return None

    mentions, mention_map = _mentions(message, bot_open_id)
    mentioned_me = chat_type == "p2p" or any(m["me"] for m in mentions)
    content_raw = message.get("content")
    msg_type = str(message.get("message_type") or "")
    text, images, files = _content(msg_type, content_raw, mention_map)

    return {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "sender_id": sender_id,
        "sender_type": "user",
        "ts": _seconds(message.get("create_time")),
        "type": msg_type,
        "text": text,
        "mentions": mentions,
        "mentioned_me": mentioned_me,
        "parent_id": str(message.get("parent_id") or ""),
        "root_id": str(message.get("root_id") or ""),
        "thread_id": str(message.get("thread_id") or ""),
        "images": images,
        "files": files,
    }


# ── helpers ────────────────────────────────────────────────────────


def _sender_open_id(sender: dict) -> str:
    ids = sender.get("sender_id") or {}
    if not isinstance(ids, dict):
        return ""
    return str(ids.get("open_id") or "")


def _seconds(stamp: Any) -> float:
    """Feishu create_time is a millisecond string; other shapes degrade to 0.0."""
    try:
        return float(stamp) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def _mentions(message: dict, bot_open_id: str) -> tuple[list[dict], dict[str, str]]:
    """Return the mention list and a ``@_user_N -> @Name`` replacement map.

    ``@所有人`` arrives as a mention of a special id or is simply absent; a
    mention whose open_id is empty never counts as "me" — only an exact
    match with ``bot_open_id`` does.
    """
    mentions: list[dict] = []
    mapping: dict[str, str] = {}
    for entry in message.get("mentions") or []:
        if not isinstance(entry, dict):
            continue
        ids = entry.get("id") or {}
        if not isinstance(ids, dict):
            continue
        open_id = str(ids.get("open_id") or "")
        key = str(entry.get("key") or "")
        name = str(entry.get("name") or "")
        me = bool(open_id) and open_id == bot_open_id
        mentions.append({"open_id": open_id, "name": name, "me": me})
        if key and name:
            mapping[key] = f"@{name}"
    return mentions, mapping


def _replace_mentions(text: str, mapping: dict[str, str]) -> str:
    """Swap ``@_user_N`` placeholders for ``@Name``, longest key first.

    ``@_user_1`` must not eat the digits of ``@_user_10``; the regex token
    is exactly ``@_user_<digits>`` so a following digit cannot extend it
    (regex alternation prefers the full match), and unmatched placeholders
    stay as-is.
    """
    if not mapping:
        return text
    return _PLACEHOLDER.sub(
        lambda m: mapping.get(m.group(0), m.group(0)), text
    )


def _decode_json(content: Any) -> Any:
    if isinstance(content, (dict, list)):
        return content
    if not isinstance(content, str) or not content:
        return None
    try:
        return json.loads(content)
    except (json.JSONDecodeError, RecursionError):
        return None


def _content(
    msg_type: str, content_raw: Any, mention_map: dict[str, str]
) -> tuple[str, list[str], list[str]]:
    """Extract ``(text, image_keys, file_names)`` from one content blob."""
    data = _decode_json(content_raw)
    if data is None:
        return _MISSING, [], []
    if msg_type in _TEXTUAL:
        return _text_content(data, mention_map), [], []
    if msg_type == "post":
        return _post_content(data, mention_map)
    if msg_type == "image":
        return "[图片]", _keys(data, "image_key"), []
    if msg_type == "file":
        return _file_label(data), [], _file_names(data)
    if msg_type == "audio":
        return "[语音]", [], []
    if msg_type == "media":
        return "[视频]", _keys(data, "image_key"), []
    if msg_type == "sticker":
        return "[表情包]", [], []
    if msg_type == "interactive":
        return "[卡片消息]", [], []
    if msg_type == "share_chat":
        return "[分享的群名片]", [], []
    if msg_type == "share_user":
        return "[分享的个人名片]", [], []
    if msg_type == "merge_forward":
        return "[合并转发消息]", [], []
    return _UNSUPPORTED_PREFIX + (msg_type or "未知") + "]", [], []


def _text_content(data: Any, mention_map: dict[str, str]) -> str:
    if isinstance(data, dict):
        text = data.get("text")
        if isinstance(text, str):
            return _replace_mentions(text, mention_map)
    return _MISSING


def _post_content(
    data: Any, mention_map: dict[str, str]
) -> tuple[str, list[str], list[str]]:
    """Flatten a rich-text post: paragraphs joined by newlines, imgs collected."""
    if not isinstance(data, dict):
        return _MISSING, [], []
    lines: list[str] = []
    images: list[str] = []
    title = data.get("title")
    if isinstance(title, str) and title:
        lines.append(title)
    blocks = data.get("content")
    if not isinstance(blocks, list):
        return "\n".join(lines) if lines else _MISSING, images, []
    for block in blocks:
        if not isinstance(block, list):
            continue
        parts: list[str] = []
        for element in block:
            if not isinstance(element, dict):
                continue
            tag = str(element.get("tag") or "")
            if tag == "text":
                text = element.get("text")
                if isinstance(text, str) and text:
                    parts.append(_replace_mentions(text, mention_map))
            elif tag == "a":
                # Show both the label and the target; one copy when equal.
                text = element.get("text")
                href = str(element.get("href") or "")
                if isinstance(text, str) and text and href and text != href:
                    parts.append(f"{text} ({href})")
                else:
                    shown = text if isinstance(text, str) and text else href
                    parts.append(shown)
            elif tag == "at":
                key = str(element.get("user_id") or "")
                user_name = str(element.get("user_name") or "")
                if key == "all":
                    # @所有人 (create_json.md:77 — user_id "all").
                    parts.append("@所有人")
                elif user_name:
                    parts.append(f"@{user_name}")
                elif key in mention_map:
                    parts.append(mention_map[key])
                elif key:
                    parts.append(key)
            elif tag == "img":
                image_key = str(element.get("image_key") or "")
                if image_key:
                    images.append(image_key)
                    parts.append("[图片]")
            elif tag == "media":
                parts.append("[视频]")
                image_key = str(element.get("image_key") or "")
                if image_key:
                    images.append(image_key)
            elif tag == "emotion":
                parts.append("[表情]")
            elif tag == "code_block":
                code = element.get("text")
                parts.append(code if isinstance(code, str) else "[代码块]")
            elif tag == "hr":
                parts.append("---")
            elif tag == "md":
                text = element.get("text")
                parts.append(text if isinstance(text, str) and text else "")
            else:
                parts.append(_UNSUPPORTED_PREFIX + (tag or "元素") + "]")
        lines.append("".join(parts))
    text = "\n".join(line for line in lines if line != "")
    return (text or _MISSING), images, []


def _keys(data: Any, field: str) -> list[str]:
    if isinstance(data, dict):
        value = data.get(field)
        if isinstance(value, str) and value:
            return [value]
    return []


def _file_names(data: Any) -> list[str]:
    if isinstance(data, dict):
        name = data.get("file_name")
        if isinstance(name, str) and name:
            return [name]
    return []


def _file_label(data: Any) -> str:
    if isinstance(data, dict):
        name = data.get("file_name")
        if isinstance(name, str) and name:
            return f"[文件：{name}]"  # noqa: RUF001
    return "[文件]"
