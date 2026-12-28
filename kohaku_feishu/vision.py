"""A model that cannot see must not be left stuck on a picture.

A picture a colleague sends goes into the conversation. A model without vision
has the whole request refused, and would refuse every one after it, so the chat
would stay dead. KT takes media out by itself only for errors it recognises as
being about the content; for the rest this listens for the failed turn, takes
the pictures out again and tells the chat.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from weakref import WeakKeyDictionary

from kohakuterrarium.core.recovery.budget import repair_controller
from kohakuterrarium.llm.recovery.context_repair import ContextRepair
from kohakuterrarium.modules.output.base import BaseOutputModule
from kohakuterrarium.utils.logging import get_logger

logger = get_logger("kohaku_feishu.vision")

# ImagePart.source_type of the pictures that came from Feishu (see media.py)
SOURCE = "feishu"
_ABOUT_PICTURES = re.compile(r"image|vision|multi-?modal", re.IGNORECASE)
# A picture never seen is taken out whatever failed, so this names no cause.
_SORRY = (
    "请求模型时出错，图片没能交给 AI 看：可能是现在用的模型看不了图，"  # noqa: RUF001
    "也可能是模型服务暂时有问题。图已经从对话里拿掉了，刚才要问的事请再发一次。"  # noqa: RUF001
)

_watches: WeakKeyDictionary[Any, _Watch] = WeakKeyDictionary()


def _from_feishu(message: dict) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(part, dict)
        and part.get("type") == "image_url"
        and (part.get("meta") or {}).get("source_type") == SOURCE
        for part in content
    )


class _Watch(BaseOutputModule):
    """Listens to one AI for turns that fail while it holds such a picture."""

    def __init__(self, agent: Any):
        super().__init__()
        self._agent = agent
        self.hub: Any = None
        self.cid = ""
        self._telling: set[asyncio.Task] = set()

    async def write(self, content: str) -> None:
        """Only failures are of interest."""

    def on_activity(self, activity_type: str, detail: str) -> None:
        # a summary KT wrote beside the turn has nothing to do with the picture
        if activity_type != "processing_error" or detail.startswith("[CompactError]"):
            return
        try:
            self._take_out(detail)
        except Exception as exc:
            logger.warning("picture not taken out", error=type(exc).__name__)

    def _take_out(self, detail: str) -> None:
        conversation = self._agent.controller.conversation
        messages = conversation.snapshot_messages(preserve_pending_tail=True)
        held = [i for i, message in enumerate(messages) if _from_feishu(message)]
        if not held:
            return
        replies = [i for i, message in enumerate(messages) if message.get("role") == "assistant"]
        never_seen = held[-1] > max(replies, default=-1)
        # one it has seen goes only when the refusal speaks of pictures: the
        # model was changed, say. A busy or broken service leaves it be.
        if not never_seen and not _ABOUT_PICTURES.search(detail):
            return
        reason = "this model may not be able to see pictures"
        if repair_controller(self._agent, ContextRepair("strip_media", "all", reason)):
            task = asyncio.create_task(self._tell())
            self._telling.add(task)
            task.add_done_callback(self._telling.discard)

    async def _tell(self) -> None:
        content = json.dumps({"text": _SORRY}, ensure_ascii=False)
        sent = await self.hub.send(self.cid, "text", content, display=_SORRY, program=True)
        if not sent.sent:
            logger.warning("could not tell them about the picture", category=sent.category)


def watch(agent: Any, hub: Any, cid: str) -> None:
    """Listen to ``agent``, whose Feishu chat is ``cid``; once is enough."""
    router = getattr(agent, "output_router", None)
    if router is None or getattr(agent, "controller", None) is None:
        return
    listening = _watches.get(agent)
    if listening is None:
        listening = _watches[agent] = _Watch(agent)
        router.add_secondary(listening)
    listening.hub, listening.cid = hub, cid


__all__ = ["SOURCE", "watch"]
