"""Render stored Feishu messages as the chat-log text a creature reads.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/render.py`` with changes
for the Feishu event block names and store record shape:
- blocks are ``<feishu_update chat name type>`` / ``<feishu_backfill>``;
- the body text field is ``text`` (round 3, finding 10) and file names come
  from the record's ``files`` list; image markers carry the ``m12.1`` handle
  the AI can send back;
- senders display as ``名字#短码`` via :meth:`ChatStore.display` — never a
  raw open_id;
- every externally-sourced string (text, names, file names) is neutralized
  so it can neither open nor close a block, and names are length-capped.
"""

import re
from datetime import datetime

from kohakuterrarium.llm.message import ContentPart, ImagePart, TextPart

QUOTE_PREVIEW_CHARS = 40
# a quoted message from before a 新对话 is the only sight the AI has of it
QUOTE_WHOLE_CHARS = 4000
NAME_CHARS = 32
CONTINUATION = "\n    "
CHAT_TYPES = {"p2p": "private", "group": "group"}
# A line must look like a plain log row; a name may not fake its own time
# tag or handle.
_LINE_NOISE = re.compile(r"[\[\]]")

_FEED_TAG = re.compile(r"<(\s*/?\s*)(feishu_|qq_)", re.IGNORECASE)
_SPACES = re.compile(r"\s+")


def neutralize(text: str) -> str:
    """Turn every ``<feishu_…`` / ``<qq_…`` opening into ``⟨feishu_…``.

    Neutralizing both prefixes keeps a QQ-era prompt from opening a Feishu
    block and vice versa.
    """
    return _FEED_TAG.sub(lambda m: "⟨" + m.group(1).strip() + m.group(2), str(text))


# Every Unicode line separator counts as a newline here: a message body
# containing U+2028/U+2029/U+0085 must not smuggle an unindented row into
# the log, and a display name containing one must not break its row.
_LINE_BREAKS = str.maketrans({
    "\r": "\n",
    "\x85": "\n",
    "\u2028": "\n",
    "\u2029": "\n",
})
# Characters a display name may never carry: they would let a hostile name
# imitate a log row ("m99 Boss: ..."), forge a quote arrow, or look like a
# mention. Colons become fullwidth, # and arrows drop, quotes fold to
# apostrophes, line breaks fold to spaces.
_NAME_FORBIDDEN = str.maketrans({
    ":": " ",    # colons vanish, not fullwidth (A-#4)
    "#": "",
    '"': "'",
    "\n": " ",
    "\r": " ",
    "\x85": " ",
    "\u2028": " ",
    "\u2029": " ",
    "\u2199": " ",
})


def safe_text(text: str) -> str:
    """Message body: tags neutralized, continuation lines indented.

    Unicode line separators (U+2028, U+2029, U+0085) count as newlines.
    """
    body = neutralize(text).replace("\r\n", "\n")
    body = body.translate(_LINE_BREAKS)
    return body.replace("\n", CONTINUATION)
    return body.replace("\n", CONTINUATION)


def safe_name(text: str, limit: int = NAME_CHARS) -> str:
    """One-line label that cannot imitate a log row, quote, or mention.

    Only the name part is length-capped; callers appending a ``#code``
    keep the code intact because the code is added after this runs.
    """
    label = neutralize(text).replace("[", "").replace("]", "")
    label = label.translate(_NAME_FORBIDDEN)
    label = _SPACES.sub(" ", label).strip()
    label = label.replace("@", "(" + "at" + ")")  # cannot read as a mention
    return _clip(label, limit) if label else "?"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _clock(ts: float | None) -> str:
    """Line timestamp: ``[14:13]`` today, ``[12-20 14:13]`` on other days.

    A creature restarted after days of silence must still be able to tell
    which day a line belongs to.
    """
    if not ts:
        return "--:--"
    moment = datetime.fromtimestamp(float(ts))
    if moment.date() == datetime.now().date():
        return moment.strftime("%H:%M")
    return moment.strftime("%m-%d %H:%M")


def _media(message: dict) -> str:
    """Attachment markers: ``[image m12.1]`` / ``[file name m12.2]``."""
    marks: list[str] = []
    seq = message.get("seq")
    for index, _key in enumerate(message.get("images") or [], start=1):
        marks.append(f"[image m{seq}.{index}]")
    offset = len(message.get("images") or [])
    for index, name in enumerate(message.get("files") or [], start=offset + 1):
        marks.append(f"[file {safe_name(str(name))} m{seq}.{index}]")
    return (" " + " ".join(marks)) if marks else ""


def _preview(text: str, limit: int = QUOTE_PREVIEW_CHARS) -> str:
    return _clip(_SPACES.sub(" ", neutralize(text)).strip(), limit)


_CODE_OK = re.compile(r"[0-9a-z]{1,8}")


def speaker_label(label: str) -> str:
    """Sanitize a ``名字#短码`` display label.

    The name is length-capped and stripped of row-forging characters; the
    short code after the last ``#`` always survives whole, so an AI can
    still mention the person by it.
    """
    text = str(label or "?")
    name, sep, code = text.rpartition("#")
    if sep and code and _CODE_OK.fullmatch(code):
        return f"{safe_name(name)}#{code}"
    return safe_name(text)


def render_line(message: dict, label: str = "", quoted: dict | None = None) -> str:
    """Render one message as ``[HH:MM] m<seq> <sender>[ ↩m…]: text``.

    ``label`` is the ``名字#短码`` display of the sender (or ``[you]`` for
    the bot itself). ``quoted`` is the stored message it replies to. What
    this package itself sent is ``[program]``: not the AI's words.
    """
    tag = f"m{message.get('seq')}"
    if message.get("self"):
        sender = "[program]" if message.get("program") else "[you]"
    else:
        sender = speaker_label(label)
    quote = ""
    if quoted is not None:
        if quoted.get("program"):
            who = "[program]"
        elif quoted.get("self"):
            who = "[you]"
        else:
            who = speaker_label(str(quoted.get("display") or quoted.get("author") or "?"))
        limit = QUOTE_WHOLE_CHARS if quoted.get("whole") else QUOTE_PREVIEW_CHARS
        preview = _preview(str(quoted.get("text") or ""), limit)
        quote = f' ↩m{quoted.get("seq")} {who} "{preview}"'
    text = safe_text(str(message.get("text") or ""))
    return f"[{_clock(message.get('ts'))}] {tag} {sender}{quote}: {text}{_media(message)}"


def render_block(name: str, attrs: dict[str, str], lines: list[str]) -> str:
    """Wrap lines in ``<name attr="…">…</name>``."""
    rendered = " ".join(f'{k}="{v}"' for k, v in attrs.items() if v)
    head = f"<{name} {rendered}>" if rendered else f"<{name}>"
    return "\n".join([head, *lines, f"</{name}>"])


def chat_label(name: str) -> str:
    """Return a chat name safe inside a block attribute, or ``""``."""
    if not str(name or "").strip():
        return ""
    return safe_name(str(name)).replace('"', "'").replace("<", "⟨").replace(">", "⟩")


def chat_attrs(handle: str, kind: str, name: str = "") -> dict[str, str]:
    """Return the attributes that identify a chat block (``name`` when known)."""
    return {
        "chat": handle,
        "name": chat_label(name),
        "type": CHAT_TYPES.get(kind, kind),
    }


def chat_title(handle: str, name: str = "") -> str:
    """Return ``handle (name)`` for lists of chats, or the handle alone."""
    label = chat_label(name)
    return f"{handle} ({label})" if label else handle


def combine(text: str, images: list[ImagePart]) -> "str | list[ContentPart]":
    """Return plain text, or text plus images as multimodal content.

    Each image is PRECEDED by a ``[image m12.1]`` text part naming it: the
    model reads the caption in the content stream, next to the image it
    belongs to. (``source_name`` is for the UI; it is not sent to the
    model.)
    """
    if not images:
        return text
    parts: list[ContentPart] = [TextPart(text=text)]
    for image in images:
        tag = getattr(image, "source_name", "") or "image"
        parts.append(TextPart(text=f"[image {tag}]"))
        parts.append(image)
    return parts
