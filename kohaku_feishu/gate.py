"""Whether the AI behind a feed may be handed anything from Feishu.

Nobody in Feishu may act on the computer KT runs on. ``feishu_guard`` sees to
that for an AI that KT can hold to it, and KT's own sandbox, shut, stands behind
it (:mod:`.plugins.sandbox`); the feed asks here before it hands over anything a
person wrote, and puts on whichever of the two is missing.
"""

from __future__ import annotations

import functools
from typing import Any

from kohakuterrarium.modules.plugin.base import BasePlugin
from kohakuterrarium.modules.plugin.manager.manager import PluginManager

GUARD_PLUGIN = "feishu_guard"
SANDBOX_PLUGIN = "sandbox"

# why an AI is handed nothing; the settings page has a line for each
NO_LOCK = "no_lock"
EXTERNAL = "external"
FORMAT = "format"
WIRED = "wired"
NO_GUARD = "no_guard"
NO_SANDBOX = "no_sandbox"
SCOPE = "scope"

# the same for the log
WHY = {
    NO_LOCK: "this KohakuTerrarium cannot lock a plugin, 3.0 or newer can",
    EXTERNAL: "it runs outside KohakuTerrarium, where no plugin limits it",
    FORMAT: "its tool_format is not native",
    WIRED: "its replies are wired to another AI",
    NO_GUARD: "the feishu_guard plugin could not be loaded",
    NO_SANDBOX: "the sandbox could not be loaded",
    SCOPE: "this AI must serve exactly one conversation; use feishu-router",
}


@functools.cache
def kt_can_lock() -> bool:
    """Whether a plugin that refuses to be switched off stays on: tried once."""

    class Probe(BasePlugin):
        name = "feishu_lock_probe"

        def refuses_disable(self) -> bool:
            return True

    plugins = PluginManager()
    plugins.register(Probe())
    try:
        plugins.disable(Probe.name)
    except ValueError:  # PluginLockedError
        return plugins.is_enabled(Probe.name)
    return False


def barred(agent: Any) -> str:
    """Why no guard would make ``agent`` safe to hand anything to, or ``""``.

    Replies sent on through a plugin or an output module of the user's own are
    not seen here: only KT's output wiring is.
    """
    if agent is None:
        return NO_GUARD
    if not kt_can_lock():
        return NO_LOCK
    # a program outside KT drives it, with whatever tools that program has
    if getattr(type(agent), "is_external_creature", False):
        return EXTERNAL
    # in the text formats KT runs some commands without asking any plugin
    config = getattr(agent, "config", None)
    controller = getattr(getattr(agent, "controller", None), "config", None)
    if getattr(config, "tool_format", None) != "native" or (
        controller is not None and getattr(controller, "tool_format", None) != "native"
    ):
        return FORMAT
    # KT sends its replies to another AI, which would act on them
    if getattr(config, "output_wiring", None):
        return WIRED
    return ""


def _in_place(agent: Any, name: str, own: type) -> bool:
    """Whether ``own``, not another plugin of that name, is on ``agent``.

    Whatever cannot be asked counts as no.
    """
    try:
        plugins = agent.plugins
        return type(plugins.get_plugin(name)) is own and bool(plugins.is_enabled(name))
    except Exception:  # no host, no plugin manager, an unexpected one
        return False


def guard_in_place(agent: Any) -> bool:
    """Whether this package's guard is on ``agent``."""
    from kohaku_feishu.plugins.guard import FeishuGuardPlugin  # it imports the feed

    return _in_place(agent, GUARD_PLUGIN, FeishuGuardPlugin)


def sandbox_in_place(agent: Any) -> bool:
    """Whether this package's sandbox is on ``agent``; KT's own can be widened."""
    from kohaku_feishu.plugins.sandbox import FeishuSandboxPlugin

    return _in_place(agent, SANDBOX_PLUGIN, FeishuSandboxPlugin)


async def install_guard(agent: Any) -> None:
    """Put the guard on a running AI, in the place of whatever has its name."""
    from kohaku_feishu.plugins.guard import FeishuGuardPlugin

    await agent.add_plugin(FeishuGuardPlugin())


async def install_sandbox(agent: Any) -> None:
    """Put the sandbox on a running AI. KT gives every AI one, switched off."""
    from kohaku_feishu.plugins.sandbox import FeishuSandboxPlugin

    await agent.add_plugin(FeishuSandboxPlugin())


__all__ = [
    "EXTERNAL",
    "FORMAT",
    "GUARD_PLUGIN",
    "NO_GUARD",
    "NO_LOCK",
    "NO_SANDBOX",
    "SANDBOX_PLUGIN",
    "SCOPE",
    "WHY",
    "WIRED",
    "barred",
    "guard_in_place",
    "install_guard",
    "install_sandbox",
    "kt_can_lock",
    "sandbox_in_place",
]
