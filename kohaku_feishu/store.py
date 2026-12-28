"""On-disk chat log and delivery cursors for one app, backed by KohakuVault.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/store.py`` with changes:
- conversations keyed ``p2p:<open_id>`` / ``group:<chat_id>`` (Feishu ids);
- message ids kept in a capped dedup ledger that survives trimming and
  restarts (a trimmed-away message must still be recognized as a duplicate
  when Feishu re-pushes it; the write order below prefers double-processing
  a message over losing one);
- sender aliases are ``#`` + short open_id code, lengthened on collision,
  stable across restarts (stored per conversation);
- ``clear_all()`` wipes logs, cursors and names but keeps the dedup ledger
  and routing rows (kind/handle/head; numbering continues so a stale
  subscriber cursor cannot hide future messages), deletes by prefix (an
  interrupted wipe never destroys the ledger), then vacuums and truncates
  the WAL in place — KVault's own checkpoint does not truncate — so old
  message text leaves the disk files even while the store stays open.

Dedup/write ordering (design decision 8): the dedup marker is written in the
same batch as the message itself, and the ledger is capped after the write.
A crash can therefore replay a message (acceptable: dedup then stops it) but
never drop one whose marker was already committed.

Calls are blocking but short SQLite operations; a threading lock guards
in-process access and the vault handles concurrent readers.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from kohakuvault import KVault

DEFAULT_RETENTION = 2000
DEFAULT_MAX_ALIASES = 1000
DEFAULT_DEDUP_LEDGER = 5000
ID_CODE_CHARS = 4
CODE_STEP = 2
HANDLE_PREFIX = {"p2p": "u_", "group": "g_"}
# The dedup sweep runs only once the ledger exceeds its budget by this
# margin, and then removes down to the budget (amortized batch delete).
_SWEEP_MARGIN = 256
# clear_all retries the WAL truncate while a reader blocks it; give up and
# raise a clear "not fully cleared, retry" error after this many tries.
_WAL_TRUNCATE_RETRIES = 30
_WAL_TRUNCATE_SLEEP = 0.05


class ClearNotCompleteError(Exception):
    """The wipe removed the rows but the WAL could not be truncated.

    A concurrent reader held a read transaction through every retry. The
    user should retry the wipe; the data is already invisible to queries
    but remains on disk until a later checkpoint succeeds.
    """


def _seq_key(cid: str, seq: int) -> str:
    return f"log:{cid}:{seq:012d}"


def _cursor_prefix(subscriber: str) -> str:
    return f"cursor:{len(subscriber)}:{subscriber}:"


def _skip_prefix(subscriber: str) -> str:
    return f"skip:{len(subscriber)}:{subscriber}:"


def _dedup_key(message_id: str) -> str:
    return f"seen:{message_id}"


def _global_key() -> str:
    return "state:global_seq"


class ChatStore:
    """Message log, conversation index, aliases and cursors of one app."""

    def __init__(
        self,
        path: Path | str,
        *,
        retention: int = DEFAULT_RETENTION,
        max_aliases: int = DEFAULT_MAX_ALIASES,
        dedup_ledger: int = DEFAULT_DEDUP_LEDGER,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.retention = max(int(retention), 1)
        self.max_aliases = max(int(max_aliases), 1)
        self.dedup_ledger = max(int(dedup_ledger), 1)
        self._vault = KVault(str(self.path))
        self._vault.enable_auto_pack()
        self._lock = threading.RLock()

    def close(self) -> None:
        """Flush and close the vault."""
        with self._lock:
            self._vault.close()

    # ── conversations ──────────────────────────────────────────────

    def _global_seq(self) -> int:
        """Return the next never-used global sequence number.

        One monotonic counter across all conversations orders the dedup
        ledger by recency (a per-conversation seq would let a busy chat
        evict a quiet chat's fresh message) and lets clear_all keep seq
        continuity without restarting numbering.
        """
        current = self._vault.get(_global_key())
        nxt = int(current or 0) + 1
        self._vault.put(_global_key(), nxt)
        return nxt

    def _ensure_conv(self, cid: str, kind: str) -> dict:
        meta = self._vault.get(f"conv:{cid}")
        if meta is not None:
            return meta
        openid = cid.partition(":")[2]
        handle = self._new_handle(kind, openid, cid)
        meta = {
            "conv": cid,
            "kind": kind,
            "handle": handle,
            "first_seen": time.time(),
            "last_seen": time.time(),
            "head": 0,
            "low": 1,
            "alias_count": 0,
        }
        self._vault.put_many(
            [(f"conv:{cid}", meta), (f"handle:{handle}", cid)]
        )
        return meta

    def _new_handle(self, kind: str, openid: str, cid: str) -> str:
        prefix = HANDLE_PREFIX.get(kind, "x_")
        clean = self._clean(openid)
        size = 6
        while True:
            handle = prefix + clean[:size]
            owner = self._vault.get(f"handle:{handle}")
            if owner is None or owner == cid:
                return handle
            if size >= len(clean):
                break
            size += 4
        # Counter fallback: deterministic, terminates, and unique enough
        # because every loop pass takes a fresh count.
        base = prefix + clean
        count = len(self.conversations())
        while True:
            handle = f"{base}{count}"
            if self._vault.get(f"handle:{handle}") is None:
                return handle
            count += 1

    def conv_meta(self, cid: str) -> dict | None:
        """Return a conversation's metadata, or None if unseen."""
        return self._vault.get(f"conv:{cid}")

    def update_conv(self, cid: str, **fields: Any) -> None:
        """Merge ``fields`` into a known conversation's metadata."""
        with self._lock:
            meta = self.conv_meta(cid)
            if meta is not None:
                self._vault.put(f"conv:{cid}", dict(meta, **fields))

    def conv_name(self, cid: str) -> str:
        """Return the group name of a conversation, or ``""``."""
        meta = self.conv_meta(cid) or {}
        return str(meta.get("name") or "")

    def set_conv_name(self, cid: str, name: str) -> None:
        """Remember the group name shown in the UI."""
        with self._lock:
            if self.conv_meta(cid) is not None:
                self.update_conv(cid, name=str(name))

    def conversations(self) -> list[str]:
        """Return every known conversation key."""
        return [
            key.decode()[len("conv:") :] for key in self._vault.keys(prefix="conv:")
        ]

    def handle(self, cid: str) -> str:
        """Return the short handle the model uses for a conversation."""
        meta = self.conv_meta(cid)
        return meta["handle"] if meta else cid

    def resolve_handle(self, handle: str) -> str | None:
        """Return the conversation key behind a handle (or a full key)."""
        found = self._vault.get(f"handle:{handle}")
        if found is not None:
            return found
        return handle if self.conv_meta(handle) is not None else None

    # ── messages ───────────────────────────────────────────────────

    def append(self, record: dict) -> int | None:
        """Store a message and return its sequence number; None for a duplicate.

        The dedup marker, the message and the new head are written in one
        batch: a crash mid-way either leaves none of them (Feishu re-pushes)
        or all of them (the replay is deduped) — never a stored message
        without its marker. The ledger entry carries the global sequence,
        which is monotonic across conversations.
        """
        with self._lock:
            msg_id = record.get("message_id") or ""
            if msg_id and self._vault.get(_dedup_key(msg_id)) is not None:
                return None
            cid = record["conv"]
            meta = self._ensure_conv(cid, record.get("kind", "p2p"))
            seq = int(meta["head"]) + 1
            stored = dict(record, seq=seq)
            if not record.get("self") and record.get("author"):
                stored["alias"] = self.alias(cid, record["author"])
            meta = dict(self.conv_meta(cid) or meta, head=seq, last_seen=time.time())
            batch: list[tuple[str, Any]] = [(_seq_key(cid, seq), stored)]
            if msg_id:
                batch.append(
                    (_dedup_key(msg_id), [cid, seq, self._global_seq()])
                )
            batch.append((f"conv:{cid}", meta))
            self._vault.put_many(batch)
            self._prune(cid, meta)
            self._cap_ledger()
            return seq

    def seen(self, message_id: str) -> bool:
        """Return whether this message id was ever stored (ledger-capped)."""
        return self._vault.get(_dedup_key(message_id)) is not None

    def _prune(self, cid: str, meta: dict) -> None:
        """Drop the oldest messages past ``retention`` (the dedup id stays)."""
        low = int(meta["low"])
        while meta["head"] - low + 1 > self.retention:
            old = self._vault.get(_seq_key(cid, low))
            if old is not None:
                self._vault.delete(_seq_key(cid, low))
            low += 1
        if low != meta["low"]:
            self._vault.put(f"conv:{cid}", dict(meta, low=low))

    def _cap_ledger(self) -> None:
        """Sweep the dedup ledger when it outgrows its budget by a margin.

        Sweeping on every write would rescan the whole ledger each time;
        instead the sweep fires only above budget + margin and deletes down
        to the budget in one pass.
        """
        keys = list(self._vault.keys(prefix="seen:"))
        if len(keys) <= self.dedup_ledger + _SWEEP_MARGIN:
            return
        self._sweep_ledger()

    def _sweep_ledger(self) -> int:
        """Delete the oldest ledger entries down to the budget; return count."""
        entries: list[tuple[int, str]] = []
        for key in self._vault.keys(prefix="seen:"):
            value = self._vault.get(key)
            if isinstance(value, (list, tuple)) and len(value) >= 3:
                entries.append((int(value[2]), key.decode()))
            else:
                entries.append((0, key.decode()))  # legacy shape: oldest
        entries.sort(reverse=True)
        removed = 0
        for _, key in entries[self.dedup_ledger :]:
            self._vault.delete(key)
            removed += 1
        return removed

    def seen_keys(self) -> list[str]:
        """Return every dedup-ledger key (test/diagnostics surface)."""
        return [key.decode() for key in self._vault.keys(prefix="seen:")]

    def head(self, cid: str) -> int:
        """Return the newest sequence number of a conversation (0 if empty)."""
        meta = self.conv_meta(cid)
        return int(meta["head"]) if meta else 0

    def low(self, cid: str) -> int:
        """Return the oldest retained sequence number of a conversation."""
        meta = self.conv_meta(cid)
        return int(meta["low"]) if meta else 1

    def get(self, cid: str, seq: int) -> dict | None:
        """Return one stored message."""
        return self._vault.get(_seq_key(cid, seq))

    def range(self, cid: str, after: int, upto: int | None = None) -> list[dict]:
        """Return messages with ``after < seq <= upto`` that are still retained."""
        meta = self.conv_meta(cid)
        if meta is None:
            return []
        top = meta["head"] if upto is None else min(upto, meta["head"])
        start = max(after + 1, meta["low"])
        if start > top:
            return []
        keys = [_seq_key(cid, s) for s in range(start, top + 1)]
        return [m for m in self._vault.get_many(keys) if m is not None]

    def recent(self, cid: str, limit: int, before: int | None = None) -> list[dict]:
        """Return up to ``limit`` messages older than ``before`` (newest first)."""
        meta = self.conv_meta(cid)
        if meta is None or limit <= 0:
            return []
        top = meta["head"] if before is None else before - 1
        found = self.range(cid, max(top - limit, meta["low"] - 1), top)
        return sorted(found, key=lambda m: int(m["seq"]), reverse=True)

    def find(self, message_id: str) -> tuple[str, int] | None:
        """Return ``(conv, seq)`` of a still-retained stored message, or None.

        The dedup ledger (:meth:`seen`) keeps recognizing trimmed ids; this
        method only locates messages whose log rows still exist.
        """
        found = self._vault.get(_dedup_key(message_id))
        if not found:
            return None
        cid, seq = found[0], int(found[1])
        meta = self.conv_meta(cid)
        if meta is None or seq < int(meta["low"]) or seq > int(meta["head"]):
            return None
        return cid, seq

    def last_self_seq(self, cid: str) -> int:
        """Return the seq of the newest bot-own (``self``) message in ``cid``.

        0 when the bot never replied in this conversation. The cutoff for a
        fresh feed's first delivery (B-#4): everything at or below this seq
        was already answered, so it is history, not news. Walks back from the
        head in bounded batches — the bot's own reply is usually near the
        tail, so the first batch typically settles it.
        """
        meta = self.conv_meta(cid)
        if meta is None:
            return 0
        head = int(meta["head"])
        low = int(meta["low"])
        top = head
        step = 64
        while top >= low:
            start = max(top - step + 1, low)
            keys = [_seq_key(cid, s) for s in range(start, top + 1)]
            for record in reversed(self._vault.get_many(keys)):
                if record is not None and record.get("self"):
                    return int(record["seq"])
            top = start - 1
        return 0

    # ── aliases and display names ──────────────────────────────────

    def alias(self, cid: str, author: str) -> str:
        """Return the stable short-code alias of one sender in one chat.

        The code is ``#`` + the shortest cleaned-id prefix not already
        taken in this conversation (e.g. ``#a3f9``) and never changes,
        regardless of any real name learned later.
        """
        key = f"alias:{cid}:{author}"
        current = self._vault.get(key)
        if current is not None:
            return current
        clean = self._clean(author)
        taken = {v for _, v in self._vault.items(prefix=f"alias:{cid}:")}
        size = ID_CODE_CHARS
        alias = "#" + clean[:size]
        while alias in taken and size < len(clean):
            size += CODE_STEP
            alias = "#" + clean[:size]
        if alias in taken:
            alias = "#" + clean  # full id as a last resort
        if self._alias_room(cid):
            self._store_alias(cid, key, alias, new=True)
        return alias

    def set_name(self, cid: str, author: str, name: str) -> None:
        """Remember the real display name of one sender in one chat.

        A later call overwrites an earlier name; an empty name removes it.
        """
        key = f"name:{cid}:{author}"
        if name:
            self._vault.put(key, str(name))
        else:
            self._vault.delete(key)

    def display(self, cid: str, author: str) -> str:
        """Return ``张三#a3f9`` (name + code), or just ``#a3f9`` without a name."""
        name = self._vault.get(f"name:{cid}:{author}")
        code = self.alias(cid, author)
        if isinstance(name, str) and name:
            return f"{name}{code}"
        return code

    def alias_of(self, cid: str, author: str) -> str | None:
        """Return the stored alias of one sender, without creating one."""
        return self._vault.get(f"alias:{cid}:{author}") if author else None

    # Names looked up for the settings page, kept apart from the sender names
    # above: those are shown to the AI, these are not.

    def page_name(self, ident: str) -> tuple[str, float | None]:
        """``(name, when it was last asked for)`` of a person or chat id."""
        kept = self._vault.get(f"page_name:{ident}") or {}
        return str(kept.get("name") or ""), kept.get("checked_at")

    def set_page_name(self, ident: str, **fields: Any) -> None:
        """Merge ``name`` and/or ``checked_at`` into what is kept for an id."""
        with self._lock:
            key = f"page_name:{ident}"
            self._vault.put(key, dict(self._vault.get(key) or {}, **fields))

    def sender_names(self) -> dict[str, str]:
        """Return open_id -> real name, over every chat; writes nothing."""
        names: dict[str, str] = {}
        for key in self._vault.keys(prefix="name:"):
            name = self._vault.get(key.decode())
            if isinstance(name, str) and name:
                names[key.decode().rsplit(":", 1)[1]] = name
        return names

    @staticmethod
    def short_code(ident: str) -> str:
        """The ``#a3f9`` style code of a person or chat id, for display."""
        return "#" + ChatStore._clean(ident)[:ID_CODE_CHARS]

    _ID_PREFIXES = ("ou_", "on_", "oc_", "om_", "cli_")

    @staticmethod
    def _clean(author: str) -> str:
        # Feishu ids carry a boring prefix (ou_/on_/oc_/cli_…); dropping it
        # makes the short code start on meaningful characters (#a3f9, not
        # #oua3).
        cleaned = author
        for prefix in ChatStore._ID_PREFIXES:
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
                break
        return "".join(ch for ch in cleaned.lower() if ch.isalnum()) or "0"

    def _alias_room(self, cid: str) -> bool:
        meta = self.conv_meta(cid)
        return meta is None or int(meta.get("alias_count", 0)) < self.max_aliases

    def _store_alias(self, cid: str, key: str, alias: str, *, new: bool) -> None:
        self._vault.put(key, alias)
        meta = self.conv_meta(cid)
        if new and meta is not None:
            meta["alias_count"] = int(meta.get("alias_count", 0)) + 1
            self._vault.put(f"conv:{cid}", meta)

    # ── bot-wide state ─────────────────────────────────────────────

    def get_state(self, name: str, default: Any = None) -> Any:
        """Return one bot-wide value (bot identity, session state …)."""
        value = self._vault.get(f"state:{name}")
        return default if value is None else value

    def set_state(self, name: str, value: Any) -> None:
        """Store one bot-wide value."""
        self._vault.put(f"state:{name}", value)

    # ── cursors ────────────────────────────────────────────────────

    def cursor(self, subscriber: str, cid: str) -> int | None:
        """Return the last sequence delivered to ``subscriber`` (None if never).

        A cursor is only written after a real delivery, so a set cursor
        means the conversation was actually shown to this subscriber —
        across restarts and even after off-list skips (those go to the
        separate skip cursor).
        """
        value = self._vault.get(_cursor_prefix(subscriber) + cid)
        return int(value) if value is not None else None

    def set_cursor(self, subscriber: str, cid: str, seq: int) -> None:
        """Advance a delivery cursor; it never moves backwards."""
        current = self.cursor(subscriber, cid)
        if current is None or seq > current:
            self._vault.put(_cursor_prefix(subscriber) + cid, int(seq))

    def subscribed(self, subscriber: str) -> list[str]:
        """Return the conversations ``subscriber`` has been shown."""
        prefix = _cursor_prefix(subscriber)
        return [key.decode()[len(prefix) :] for key in self._vault.keys(prefix=prefix)]

    def skip_cursor(self, subscriber: str, cid: str) -> int | None:
        """Return the last sequence skipped without delivery (None if never)."""
        value = self._vault.get(_skip_prefix(subscriber) + cid)
        return int(value) if value is not None else None

    def set_skip_cursor(self, subscriber: str, cid: str, seq: int) -> None:
        """Record that messages up to ``seq`` were seen but not delivered."""
        current = self.skip_cursor(subscriber, cid)
        if current is None or seq > current:
            self._vault.put(_skip_prefix(subscriber) + cid, int(seq))

    # ── clearing ───────────────────────────────────────────────────

    def clear_all(self) -> None:
        """Erase message bodies, cursors, names and sender names.

        Kept: the dedup ledger (so a re-pushed old message does not come
        back), bot-wide ``state:`` values (routing/identity), and each
        conversation's ``kind``/``handle``/``head`` with ``low = head + 1``
        — sequence numbering continues, so a subscriber's stale cursor
        cannot hide future messages.

        Deletion is per-prefix (not clear-then-rewrite) so a crash mid-wipe
        can never destroy the dedup ledger. After the deletes the database
        is checkpointed and vacuumed so old text leaves the file and WAL.
        """
        with self._lock:
            # Preserve routing metadata per conversation, then drop content.
            for cid in self.conversations():
                meta = self.conv_meta(cid)
                if meta is None:
                    continue
                head = int(meta.get("head", 0))
                kept = {
                    "conv": cid,
                    "kind": meta.get("kind", "group"),
                    "handle": meta.get("handle", ""),
                    "first_seen": time.time(),
                    "last_seen": time.time(),
                    "head": head,
                    "low": head + 1,
                    "alias_count": 0,
                }
                self._vault.put(f"conv:{cid}", kept)
            for prefix in (
                "log:",
                "cursor:",
                "skip:",
                "alias:",
                "name:",
                "page_name:",
            ):
                for key in list(self._vault.keys(prefix=prefix)):
                    self._vault.delete(key)
            # Group names are stored inside conv meta; already reset above.
            self._vault.checkpoint()
            self._vault.optimize()
            self._vault.checkpoint()
            self._truncate_wal()

    def _truncate_wal(self) -> None:
        """Truncate the WAL in place; retry while a reader blocks it.

        KVault's ``checkpoint`` merges the WAL into the main file but never
        truncates it: after ``optimize`` the old message text still sits in
        ``-wal`` on disk for as long as the process runs. A plain
        ``sqlite3`` connection running ``PRAGMA wal_checkpoint(TRUNCATE)``
        resets the WAL to zero bytes without disturbing KVault. A busy
        reader can block the truncate (result 1); a short retry loop
        resolves it, and persistent readers raise
        :class:`ClearNotCompleteError` so the UI can say "retry" instead of
        reporting success with data still on disk.
        """
        wal = self.path.with_name(self.path.name + "-wal")
        if not wal.exists():
            return
        last: tuple[int, int, int] | None = None
        for _ in range(_WAL_TRUNCATE_RETRIES):
            conn = sqlite3.connect(self.path, timeout=2.0)
            try:
                last = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            finally:
                conn.close()
            if last is not None and last[0] == 0:
                return
            time.sleep(_WAL_TRUNCATE_SLEEP)
        raise ClearNotCompleteError(
            "cleared rows remain in the write-ahead log; a reader is active, "
            "please retry clear"
        )
