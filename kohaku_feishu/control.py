"""「停」 and 「新对话」: what a person says to the program itself.

The hub takes them only as their own whole plain message in their private chat,
never hands them to the AI, and they act on the AI of that chat alone.

停 ends the AI's turn (``Agent.interrupt_and_wait``, and the calls KT moved to
the background, which an interrupt leaves running) and tells the AI it was stopped.

新对话 does a 停 first, then what KT's ``/clear`` does: the session file keeps
the past, the AI no longer remembers it, and no message from before reaches it.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from weakref import WeakKeyDictionary

from kohakuterrarium.core.events import EventType
from kohakuterrarium.errors import HistoryMutationConflictError
from kohakuterrarium.terrarium.creature.ops import agent_execute_command
from kohakuterrarium.utils.logging import get_logger

logger = get_logger("kohaku_feishu.control")

STOPS = frozenset({"停", "停止"})
NEW_WORDS = "新对话"
# what a message can be a command for
STOP = "stop"
NEW_CHAT = "new_chat"
# what may follow the word
_ENDS = " \t\r\n\u3000。.！!~～，,、；;…·"  # noqa: RUF001

_IDLE = "AI 现在没有在做的事。"
_STOPPED = "已停下。"
# a drawing under way when they stopped: its picture is not sent, but may be paid for
_DRAWING = "画图请求已经发出，可能已经用掉额度。"  # noqa: RUF001
# what the AI is told of it (by what stop_drawing answered), so it does not redraw
_DRAWING_NOTE = {
    False: "正要画的图也停了，还没有发给画图服务。不要自己重画。",  # noqa: RUF001
    True: "正在画的图不会保存，也不会发出。不要自己重画。",  # noqa: RUF001
}
_FRESH = (
    "已经开始新对话，之前聊的 AI 不记得了。"  # noqa: RUF001
    "要用到以前的内容，把那条消息引用或转发给我就行。"  # noqa: RUF001
)
_FAILED = "没能处理好这条指令，请让管理员看一下 KohakuTerrarium 的日志。"  # noqa: RUF001

# how long a stopped tool call may take to end
_SETTLE_S = 5.0

# one command at a time per chat
_locks: WeakKeyDictionary[Any, dict[str, asyncio.Lock]] = WeakKeyDictionary()


def command_of(record: dict) -> str:
    """STOP, NEW_CHAT, or "": plain text quoting nothing, that word and no more."""
    if record.get("type") != "text" or record.get("parent_id") or record.get("root_id"):
        return ""
    words = str(record.get("text") or "").strip().rstrip(_ENDS)
    if words in STOPS:
        return STOP
    return NEW_CHAT if words == NEW_WORDS else ""


def cleared_key(cid: str) -> str:
    """Store state: the last message a 新对话 of this chat leaves behind."""
    return f"new_chat:{cid}"


def clear_due_key(cid: str) -> str:
    """Store state: its AI was not running, and is still to forget."""
    return f"clear_due:{cid}"


async def forget(agent: Any) -> None:
    """KT's ``/clear``, and nothing from Feishu left waiting for the AI."""
    inbox = getattr(agent, "_event_inbox", None)
    if inbox is not None:
        inbox.remove_where(
            lambda event: (event.context or {}).get("source") == "feishu", "cancelled"
        )
    await agent_execute_command(agent, "clear", "--force")


async def obey(hub: Any, cid: str, word: str, seq: int) -> None:
    """Carry out one command of the chat ``cid``, its message ``seq``, and tell them."""
    async with _locks.setdefault(hub, {}).setdefault(cid, asyncio.Lock()):
        try:
            feed = hub.owner_feed(cid)
            agent = getattr(feed, "host_agent", None)
            stopped = await _stop(agent)
            if word == NEW_CHAT:
                await _start_over(hub, cid, feed, agent, seq)
                text = stopped + _FRESH
            else:
                text = stopped or _IDLE
        except Exception as exc:
            logger.warning("command not carried out", word=word, error=type(exc).__name__)
            text = _FAILED
        content = json.dumps({"text": text}, ensure_ascii=False)
        sent = await hub.send(cid, "text", content, display=text, program=True)
        if not sent.sent:
            logger.warning("command not answered", category=sent.category)


def _silence(agent: Any) -> list[Any]:
    """The tool calls the AI has running, none of which wakes it any more when done."""
    calls = [call for call in agent.model_calls.values() if call.runs]
    for call in calls:
        call.reports = False
    return calls


async def _stop(agent: Any) -> str:
    """End what this chat's AI is doing. What to tell them, "" if it was
    doing nothing.
    """
    from .drawing import stop_drawing  # drawing imports trigger, which imports this

    interrupt = getattr(agent, "interrupt_and_wait", None)
    if interrupt is None:
        return ""
    # first of all: a call that now ends by itself must not wake the AI either
    calls = _silence(agent)
    busy = bool(agent.is_processing or calls)
    # before the turn is ended: no picture of it is kept or sent
    drawing = stop_drawing(agent)
    if not busy and drawing is None:
        return ""
    try:
        # the conversation says who stopped it in our words: see _note
        await interrupt(by_user=False)
    except HistoryMutationConflictError:
        logger.warning("the turn did not end in time")
    # An interrupt leaves the calls in the background running.
    left = _silence(agent)
    for call in left:
        call.stop()
        agent.stop_call(call)
    if ends := {call.follower for call in left if call.follower is not None}:
        await asyncio.wait(ends, timeout=_SETTLE_S)
    # one that was done before, and waits to be told
    agent._event_inbox.remove_where(
        lambda event: event.type == EventType.TOOL_COMPLETE, "cancelled"
    )
    words = _STOPPED + (_DRAWING if drawing else "")
    await _note(agent, words, _DRAWING_NOTE.get(drawing, ""))
    return words


async def _save(agent: Any) -> None:
    """Wait until the session has the conversation as it is now: KT writes every
    change of it down by itself, in the order of the changes.
    """
    output = getattr(agent, "_session_output", None)
    if output is not None:
        await output.drain()


async def _note(agent: Any, words: str, drawing: str) -> None:
    """So that the next turn knows, and does not carry on by itself."""
    controller = getattr(agent, "controller", None)
    if controller is None:
        return
    controller.conversation.append(
        "user",
        "（程序通知，不是对方说的话）对方发了「停」，上一轮已被叫停。"  # noqa: RUF001
        f"程序告诉对方：「{words}」{drawing}不要自己接着做刚才的事，等对方说下一步。",  # noqa: RUF001
    )
    await _save(agent)


async def _start_over(hub: Any, cid: str, feed: Any, agent: Any, seq: int) -> None:
    """Forget: nothing up to message ``seq`` is ever handed to an AI again."""
    hub.store.set_state(cleared_key(cid), seq)
    if feed is not None:
        feed.start_over(cid)
    if agent is None:
        hub.store.set_state(clear_due_key(cid), True)
    else:
        await forget(agent)
