"""The package has no way to another computer: it was taken out, not left unused."""

from __future__ import annotations

import re
from importlib.util import find_spec
from pathlib import Path

import pytest

from kohaku_feishu import clouddocs, drawing
from tests import chat_env
from tests.chat_env import say, until
from tests.test_stop import Running

world = chat_env.world

ROOT = Path(__file__).parent.parent
GONE = ("computers", "remote", "computer_question", "computer_tools", "consent")
WORDS = re.compile(r"computer_|_computer|computers|\bremote\b|ComputerStore|绑定电脑|绑电脑")


def shipped() -> list[Path]:
    """Every file of the package that can say or do something."""
    files = [ROOT / "kohaku.yaml", ROOT / "pyproject.toml"]
    files += (ROOT / "kohaku_feishu").rglob("*.py")
    files += [p for p in (ROOT / "creatures").rglob("*") if p.is_file()]
    files += [p for p in (ROOT / "ui").iterdir() if p.is_file()]
    return [p for p in files if "__pycache__" not in p.parts]


@pytest.mark.parametrize("name", GONE)
def test_the_modules_are_not_there(name):
    assert find_spec(f"kohaku_feishu.{name}") is None


def test_nothing_speaks_of_it():
    found = [
        f"{path.relative_to(ROOT)}: {line.strip()[:80]}"
        for path in shipped()
        for line in path.read_text(encoding="utf-8").splitlines()
        if WORDS.search(line)
    ]
    assert found == []


def test_mcp_is_only_where_the_guard_hides_the_local_servers():
    speaking = {
        path.relative_to(ROOT).as_posix()
        for path in shipped()
        if "mcp" in path.read_text(encoding="utf-8").lower()
    }
    assert speaking == {"kohaku_feishu/plugins/guard.py"}


TALKING = {"feishu_send", "feishu_history"}
DOCS = {"feishu_docs_change", "feishu_docs_find", "feishu_docs_read"}


@pytest.mark.parametrize(
    ("drawing_on", "documents_on", "tools"),
    [
        (None, None, TALKING | {"feishu_draw"} | DOCS),  # never set
        (False, None, TALKING | DOCS),
        (None, False, TALKING | {"feishu_draw"}),
        (False, False, TALKING),
        (True, True, TALKING | {"feishu_draw"} | DOCS),
    ],
)
async def test_the_ai_is_offered_only_these(world, drawing_on, documents_on, tools):
    if drawing_on is not None:
        drawing.save_settings(drawing.DrawingSettings(enabled=drawing_on))
    if documents_on is not None:
        clouddocs.save_settings(clouddocs.DocsSettings(enabled=documents_on))
    async with Running(world):
        await say(world, "你能做什么")
        await until(lambda: world.requests)
    assert world.requests[0]["tools"] == tools
