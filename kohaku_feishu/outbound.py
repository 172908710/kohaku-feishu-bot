"""Prepare outbound text for ``feishu_send``: escaping, mentions, splitting.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/outbound.py`` with
changes for the Feishu text message format (create_json.md):
- Feishu has no per-media send types here — images are uploaded separately
  and sent as their own messages, so this module only handles text;
- ``<at …>`` / ``</at>`` in every casing/space variant is neutralized so an
  AI (or a prompt-injecting chat peer) can never forge a mention; the same
  for the markdown form ``![…](img_…)`` — an outbound text message carries
  no images;
- the only real mentions are ``@名字#短码`` / ``@#短码`` where the short code
  belongs to a sender who has actually appeared in this conversation
  (``all`` and ``所有人`` never convert);
- over-length text splits at paragraph / line / sentence boundaries into up
  to three messages.
"""

import re
from dataclasses import dataclass

# Anything that looks like an at-tag in any case, with optional inner
# whitespace variants: <at user_id="...">, </at>, < AT USER_ID = 'x' >.
MAX_TEXT_CHARS = 4000
MAX_TEXT_PARTS = 3
_BREAKS = ("\n\n", "\n")
_SENTENCE_END = re.compile(
    "[\u3002\uff01\uff1f!?\uff1b;\u2026]+"
    "[\u300d\u300f\u201d\u2019\"')\uff09]*"
    "|[.](?=\\s)"
)
_AT_TAG = re.compile(r"<\s*/?\s*at\b[^>]*>", re.IGNORECASE)
_AT_SHORT = re.compile(r"@([^#@\s]+)?#([0-9a-z]+)", re.IGNORECASE)
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")

# A7-#5: an unterminated "<at user_id=..." must not survive either — if the
# "<" (optionally spaced/slashed) is followed by "at", the "<" goes, closed
# or not. The tag body stays as harmless text.
_AT_OPEN = re.compile(r"<\s*/?\s*at\b", re.IGNORECASE)


def neutralize_at(text: str) -> str:
    """Turn every ``<at …>`` / ``</at>`` variant into plain angle-bracket text.

    Both closed tags and dangling openers (no ``>`` at all) are neutralized:
    any ``<`` whose next meaningful characters spell ``at`` becomes ``⟨``.
    """
    out = _AT_TAG.sub(lambda m: m.group(0).replace("<", "\u27e8", 1), text)
    out = _AT_OPEN.sub(lambda m: m.group(0).replace("<", "\u27e8", 1), out)
    out = _MD_IMAGE.sub("\u27e8image\u27e9", out)
    return out


@dataclass(frozen=True)
class Mention:
    """One real mention resolved to an open_id."""

    open_id: str
    label: str


def resolve_mentions(
    text: str,
    known: dict[str, str],
    name_of: dict[str, str] | None = None,
) -> tuple[str, list[Mention]]:
    """Resolve mention patterns against this conversation's participants.

    ``known`` maps short code → open_id for people who actually appeared in
    this conversation; ``name_of`` maps open_id → display name. A mention is
    ``@`` + that person's display name (optional; names often contain
    spaces or ``#``) + ``#短码``, or ``@#短码`` with the name left out. The
    person is always identified by the short code that ends the pattern —
    a letter or digit directly after the code disqualifies the match, so
    ``@#a3f9abc`` does not resolve as ``a3f9``. Unresolvable codes, ``all``
    and ``所有人`` stay plain text — never a real mention.

    Matches are replaced strictly left to right (earliest first, longest
    first on ties), so mentions come back in text order and the
    placeholders map 1:1 onto them. A literal NUL character in the AI's
    text is stripped first: it is the mention placeholder.
    """
    name_of = name_of or {}
    mentions: list[Mention] = []
    text = text.replace("\x00", "")

    # One candidate pattern per known person: with name (longest names
    # first so "Tom Lee" wins over "Tom") and without.
    patterns: list[tuple[re.Pattern[str], str]] = []
    for code in sorted(known, key=len, reverse=True):
        patterns.append((re.compile("@" + re.escape(code) + "(?![0-9a-zA-Z])"), code))
    for code in sorted(known, key=len, reverse=True):
        open_id = known.get(code)
        name = name_of.get(open_id) if open_id else None
        if name:
            patterns.append(
                (
                    re.compile(
                        "@"
                        + re.escape(name)
                        + "#"
                        + re.escape(code)
                        + "(?![0-9a-zA-Z])"
                    ),
                    code,
                )
            )
    # Generic form: @written#code (written is one word, e.g. a wrong name).
    patterns.append((_AT_SHORT, ""))

    def _replace_one(match: re.Match[str], code: str) -> str:
        if not code:
            # generic pattern: the code is the last #… segment of the match
            code = match.group(2) or match.group(0).rsplit("#", 1)[-1]
            written = (match.group(1) or "") if match.groups() else ""
        else:
            written = match.group(0)[1:].rsplit("#", 1)[0]
        real = known.get(code)
        if real is None or code.lower() in ("all", "所有人", "everyone"):
            return match.group(0)  # never @everyone; unknown stays plain
        name = name_of.get(real)
        label = name or (f"@{written}#{code}" if written else f"@#{code}")
        mentions.append(Mention(real, label))
        return "\x00"

    # Left-to-right scan: at each step take the EARLIEST match among all
    # patterns (longest on ties), replace it, continue after it.
    staged = text
    cursor = 0
    pieces: list[str] = []
    while True:
        best: tuple[int, re.Match[str], str] | None = None
        for pattern, code in patterns:
            m = pattern.search(staged, cursor)
            if m is None:
                continue
            if best is None or m.start() < best[1].start() or (
                m.start() == best[1].start()
                and (m.end() - m.start()) > (best[1].end() - best[1].start())
            ):
                best = (0, m, code)
        if best is None:
            pieces.append(staged[cursor:])
            break
        _rank, m, code = best
        pieces.append(staged[cursor : m.start()])
        pieces.append(_replace_one(m, code))
        cursor = m.end()
    return "".join(pieces), mentions


def build_text_content(
    text: str, mentions: list[Mention]
) -> str:
    """Assemble the Feishu text JSON with real ``<at>`` tags.

    ``text`` carries ``\\x00`` placeholders where mentions were resolved;
    each is replaced by ``<at user_id="…"></at>``. The name is not carried
    in the tag body (Feishu renders the mention itself).
    """
    parts: list[str] = []
    cursor = 0
    queue = list(mentions)
    while True:
        at = text.find("\x00", cursor)
        if at < 0:
            parts.append(text[cursor:])
            break
        parts.append(text[cursor:at])
        mention = queue.pop(0) if queue else None
        if mention is not None:
            parts.append(f'<at user_id="{mention.open_id}"></at>')
        cursor = at + 1
    return "".join(parts)


def split_text(text: str, limit: int = MAX_TEXT_CHARS) -> list[str]:
    """Split text longer than ``limit`` at paragraph/line/sentence boundaries.

    A piece is cut at the last boundary in its window that leaves it at
    least a third full; a text without one is cut hard at ``limit``.
    """
    limit = max(int(limit), 1)
    pieces: list[str] = []
    rest = text.strip()
    while len(rest) > limit:
        cut = _cut_point(rest[: limit + 1], limit)
        piece = rest[:cut].rstrip()
        if piece:
            pieces.append(piece)
        rest = rest[cut:].lstrip()
    if rest:
        pieces.append(rest)
    return pieces


def _cut_point(window: str, limit: int) -> int:
    floor = max(limit // 3, 1)
    for mark in _BREAKS:
        at = window.rfind(mark, floor, limit)
        if at >= floor:
            return at + len(mark)
    ends = [
        m.end() for m in _SENTENCE_END.finditer(window, 0, limit) if m.end() >= floor
    ]
    if ends:
        return ends[-1]
    at = window.rfind(" ", floor, limit)
    return at + 1 if at >= floor else limit
