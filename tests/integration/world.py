"""The world of one integration scenario.

A real Terrarium engine, a scripted LLM and the fake Feishu servers; nothing
in the package is patched. Events, creature configs and the fake connection
are the journey test's.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from kohakuterrarium.terrarium import Terrarium
from kohakuterrarium.testing.llm import ScriptedLLM, ScriptEntry

import kohaku_feishu.credentials as creds_mod
import kohaku_feishu.hub as hub_registry
from kohaku_feishu.api import FeishuApi
from kohaku_feishu.credentials import Credentials, CredentialStore
from kohaku_feishu.paths import lock_path
from kohaku_feishu.plugins.router import creature_id_for
from kohaku_feishu.settings import Settings
from kohaku_feishu.store import ChatStore
from tests.integration import test_journey as journey

APP_ID = journey.APP_ID
U1, U2 = journey.U1, journey.U2
CHAT_U1 = creature_id_for(APP_ID, f"p2p:{U1}")
CHAT_U2 = creature_id_for(APP_ID, f"p2p:{U2}")
# creature names of the two test configs
ROUTER_NAME = "feishu-router-test"
CHAT_NAME = "feishu-chat-test"


def one_chat(config: dict[str, Any], sender: str = U1) -> None:
    """Narrow a config's feed to ``sender``'s private chat, as a user writing
    their own config must: a feed naming anything else is handed nothing."""
    (feed,) = [t for t in config["triggers"] if t["name"] == "feishu_feed"]
    feed["conversations"] = [f"p2p:{sender}"]


def user_texts(call: list[dict[str, Any]]) -> list[str]:
    """The text of every user message one LLM call was given."""
    texts = []
    for message in call:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        else:
            texts.append(" ".join(str(part.get("text") or "") for part in content))
    return texts


def blocks(text: str, tag: str) -> str:
    """The contents of every ``<tag ...>`` block of one delivery."""
    return "".join(re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", text, re.S))


def trigger_names(engine: Terrarium, creature_id: str) -> list[str]:
    """The classes of the triggers a creature has registered."""
    manager = engine.get_creature(creature_id).agent.trigger_manager
    return [
        type(manager.get_trigger(info.trigger_id)).__name__ for info in manager.list()
    ]


class World:
    """Config root, fake Feishu, scripted LLM and the engines of one test."""

    def __init__(self, root: Path, monkeypatch: Any, ws: Any, http: Any) -> None:
        self.root, self.ws, self.http = root, ws, http
        self.llms: dict[str, list[ScriptedLLM]] = {}
        self._monkeypatch = monkeypatch
        self._engines: list[Terrarium] = []
        self._messages = 0
        # the fake server's app id is not shaped like a real one
        real_valid = creds_mod.valid_app_id
        monkeypatch.setattr(
            creds_mod, "valid_app_id", lambda a: a == APP_ID or real_valid(a)
        )
        CredentialStore().save(Credentials(APP_ID, journey.APP_SECRET))
        self.router_config = journey._write_configs(root)
        # what the router builds each chat's AI from
        self.chat_config = root / "chat" / "config.yaml"
        settings = self._settings()
        settings.allow_user(U1)
        settings.allow_user(U2)
        monkeypatch.setattr(hub_registry, "HUB_FACTORY", self._hub)

    def _settings(self) -> Settings:
        return Settings(APP_ID, self.root / "settings.json")

    def open_store(self) -> ChatStore:
        return ChatStore(self.root / "chat.kvault")

    def _hub(self, creds: Credentials) -> hub_registry.FeishuHub:
        lock = hub_registry.HubLock(lock_path(APP_ID))
        lock.acquire()  # as the real factory does
        store = self.open_store()
        store.set_state("bot_open_id", journey.BOT_ID)
        return hub_registry.FeishuHub(
            creds,
            api=FeishuApi(APP_ID, journey.APP_SECRET, base_url=self.http.base_url),
            store=store,
            settings=self._settings(),
            conn_factory=journey._ConnFactory(self.ws),
            lock=lock,
        )

    def own_config(self) -> Path:
        """A user's own AI for U1's private chat: the chat config, narrowed."""
        config = yaml.safe_load(self.chat_config.read_text(encoding="utf-8"))
        one_chat(config)
        path = self.root / "own" / "config.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        return path

    # ── the AI side ──────────────────────────────────────────────

    def script(self, *words: str, also: dict[str, str] | None = None) -> None:
        """Answer a turn whose last user message holds ``word`` with ``re:word``.

        Later words are tried first, so a delivery that also quotes older
        chat answers the newest one. ``also`` maps further words to the
        message the AI then sends.
        """
        replies = {word: f"re:{word}" for word in reversed(words)} | (also or {})
        entries = [
            ScriptEntry(response=journey._send(reply), match=word)
            for word, reply in replies.items()
        ]
        entries.append(ScriptEntry(response="(done)"))
        self.llms = journey._install_script(self._monkeypatch, entries)

    def calls(self) -> list[tuple[str, list[dict[str, Any]]]]:
        """Every LLM call so far, with the name of the creature that made it."""
        return [
            (name, call)
            for name, instances in self.llms.items()
            for instance in instances
            for call in instance.call_log
        ]

    def shown_to(self, word: str) -> set[str]:
        """Names of the creatures whose LLM was given ``word``."""
        return {
            name
            for name, call in self.calls()
            if any(word in text for text in user_texts(call))
        }

    def engine(self) -> Terrarium:
        engine = Terrarium(session_dir=str(self.root / "sessions"))
        self._engines.append(engine)
        return engine

    async def add(self, engine: Terrarium, config: Path) -> str:
        creature = await engine.add_creature(str(config))
        await journey._wait_connected(self.ws)
        return creature.creature_id

    async def shutdown(self, engine: Terrarium) -> None:
        self._engines.remove(engine)
        await engine.shutdown()
        await self.until(lambda: not hub_registry.running_hubs(), "hub released")

    async def close(self) -> None:
        for engine in list(self._engines):
            await self.shutdown(engine)

    # ── the Feishu side ──────────────────────────────────────────

    async def say(self, text: str, *, sender: str = U1, ts: float | None = None) -> None:
        """One private message from ``sender``."""
        self._messages += 1
        event = journey._event(
            text, sender=sender, message_id=f"om_w_{self._messages}"
        )
        if ts is not None:
            event["event"]["message"]["create_time"] = str(int(ts * 1000))
        await self.ws.send_event(event)

    def sent(self) -> list[str]:
        """The texts the bot has sent to Feishu."""
        calls = [*self.http.state.send_calls, *self.http.state.reply_calls]
        return [json.loads(c["body"]["content"])["text"] for c in calls]

    async def until(
        self, predicate: Callable[[], Any], what: str, timeout: float = 60.0
    ) -> None:
        await journey._until(predicate, timeout, what)

    async def replied(self, word: str, timeout: float = 60.0) -> None:
        await self.until(
            lambda: f"re:{word}" in self.sent(), f"reply to {word}", timeout
        )
