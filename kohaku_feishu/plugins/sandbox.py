"""KT's ``sandbox`` plugin, shut and locked, for an AI that talks to Feishu.

Everything Feishu asks of an AI is worked on inside KT's own sandbox, in its
tightest profile, ``PURE``: a tool may read no file, write no file, open no
connection and start no program. This package's three tools name no path and no
address of the AI's choosing, so they run as before.

``feishu_guard`` already refuses every other tool. This is a second wall that
does not depend on the first: were a tool to get past the guard, it would be
stopped here.

KT's sandbox judges a tool by the paths and addresses it says it uses, and lets
through one that says nothing (KT has one that starts a program that way). So
this one runs no tool but the three, whatever a tool says of itself.

What it is not: KT checks before a tool runs. On Windows the operating system
confines nothing, and the KT process itself, which receives the messages and
asks the model, runs outside any sandbox.

It goes by KT's name, ``sandbox``, so that the AI's plugin page shows the switch
everybody looks for, on. KT's own class would not do:

- its ``locked`` option gives way to an environment variable
  (``KT_SANDBOX_ALLOW_UNLOCK``); here nothing unlocks;
- its options can widen it. Here every option is ignored, with a line in the
  log. They are not refused: KT gives a new AI the sandbox options the user saved
  for all of them, and takes the AI away again if the plugin objects.

Do not list it in ``kohaku.yaml``: see :mod:`.guard`, which says why.
"""

from __future__ import annotations

import logging
from typing import Any

from kohakuterrarium.builtins.plugins.sandbox.plugin import SandboxPlugin
from kohakuterrarium.modules.plugin.base import PluginBlockError

from .guard import OWN_TOOLS

logger = logging.getLogger(__name__)

SHUT = {"profile": "PURE", "locked": True}


class FeishuSandboxPlugin(SandboxPlugin):
    """The sandbox at its tightest, whatever is configured."""

    name = "sandbox"
    # after feishu_guard (5): KT's refusal spells out a path of this computer,
    # and the guard's does not
    priority = 6
    description = "Feishu chats run in the tightest sandbox: no files, network or programs."

    def __init__(self, options: Any = None, /, **ignored: Any) -> None:
        super().__init__(dict(SHUT))
        if options or ignored:
            self._say_ignored()

    @staticmethod
    def _say_ignored() -> None:
        logger.warning("sandbox: options ignored, a Feishu chat always runs in PURE")

    def refuses_disable(self) -> bool:
        """Always, also where KT's own sandbox could be unlocked."""
        return True

    def set_options(self, values: dict[str, Any]) -> dict[str, Any]:
        """Change nothing; the answer says what holds."""
        if values:
            self._say_ignored()
        return self.get_options()

    async def pre_tool_execute(self, args: dict, **kwargs: Any) -> dict | None:
        """Run this package's tools and no other, then ask KT's sandbox too."""
        name = str(kwargs.get("tool_name") or "")
        # KT runs the call if a hook fails in any way but this refusal
        if name not in OWN_TOOLS or type(kwargs.get("tool")) is not OWN_TOOLS[name]:
            raise PluginBlockError(
                f"SandboxViolation[tool]: {name} does not run for a Feishu chat"
            )
        return await super().pre_tool_execute(args, **kwargs)


__all__ = ["FeishuSandboxPlugin"]
