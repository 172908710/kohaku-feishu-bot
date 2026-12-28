"""Decide when pending chat in one conversation should wake the creature.

Feishu only delivers private chats and @-mention group messages to the bot,
so there is no QQ-style ambient / decay / cooldown: a pending unread message
is always a direct message and wakes immediately. The only debouncing is
composing a burst: after the newest message wait ``batch_delay`` seconds, but
never longer than ``max_wait`` seconds after the first pending message.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/wake.py`` with changes:
no modes (every delivered message is direct), no ambient bookkeeping, and
the two-deadline rule replaces quiet-period decay.
"""

from dataclasses import dataclass
from typing import Literal

Action = Literal["wake", "wait", "idle"]


@dataclass(frozen=True)
class WakeDecision:
    """``wake`` now, ``wait`` ``delay`` seconds and check again, or stay ``idle``."""

    action: Action
    delay: float = 0.0


@dataclass(frozen=True)
class DebouncePolicy:
    """Compose a burst of messages into one delivery.

    After the newest message the conversation must stay quiet for
    ``batch_delay`` seconds before the batch is delivered — unless
    ``max_wait`` seconds have passed since the first pending message, in
    which case the batch goes out immediately so a very long burst cannot
    stall the reply forever.
    """

    batch_delay: float = 1.5
    max_wait: float = 8.0

    def __post_init__(self) -> None:
        if self.batch_delay < 0:
            raise ValueError("batch_delay must not be negative")
        if self.max_wait < 0:
            raise ValueError("max_wait must not be negative")

    def decide(self, pending: list[dict], now: float) -> WakeDecision:
        """Return the decision for one conversation's pending messages."""
        arrivals = [
            float(m.get("recv") or m.get("ts") or now) for m in pending
        ]
        if not arrivals:
            return WakeDecision("idle")
        return self.decide_summary(len(pending), min(arrivals), max(arrivals), now)

    def decide_summary(
        self, count: int, first: float, newest: float, now: float
    ) -> WakeDecision:
        """Return the decision from the pending count and arrival times."""
        if count <= 0:
            return WakeDecision("idle")
        # Cap from the first message: a stream of rapid messages must not
        # postpone delivery forever.
        due_cap = first + self.max_wait
        # Quiet requirement from the newest message: let a burst compose.
        due_quiet = newest + self.batch_delay
        due = min(due_cap, due_quiet)
        if now >= due:
            return WakeDecision("wake")
        return WakeDecision("wait", delay=due - now)
