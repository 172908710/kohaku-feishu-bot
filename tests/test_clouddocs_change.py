# ruff: noqa: RUF001 -- the bot speaks Chinese (full-width punctuation)
"""feishu_docs_change: nothing is changed for an AI, only after the person's own yes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from kohaku_feishu import clouddocs, docschange
from kohaku_feishu.clouddocs import WRITE_SCOPES, Change, DocsRefused, DocsSettings, save_settings
from kohaku_feishu.credentials import Credentials
from kohaku_feishu.docschange import ACTIONS, CHANGE, FeishuDocsChangeTool
from kohaku_feishu.docstools import _column_number
from tests.test_clouddocs_desk import CID, OTHER, World
from tests.test_clouddocs_grants import pair
from tests.test_clouddocs_tools import (
    BASE,
    DOC,
    FIRST,
    NODE,
    SECOND,
    SHEET,
    TABLE,
    Library,
    Turn,
    no,
    typed,
)
from tests.test_hub import APP, CHAT, SECRET, SENDER, _event

pytestmark = [pytest.mark.timeout(60)]

NEW_DOC = "doxcnNewNewNewNewNewNewNewNe"
NEW_RECORD = "recNEW0000001"
FIRST_LINE = "doxcnBlockFirstLine000000001"
TARGET = "doxcnBlockTarget000000000002"
HEADING = "doxcnBlockHeading00000000003"
MENTION = "doxcnBlockMention00000000004"
SUMMARY = "doxcnBlockSummary00000000005"
COMMENTED = "doxcnBlockCommented000000006"
COMMENT = "7012345678901234567"

HEAD = "【待你确认的修改】"
FOOT = [
    "回「确认修改」我才会改。回「取消修改」或者别的任何话，都不改。不限时间，你可以看完再回。",
    "（粗体的字是程序写的，不是 AI 写的。「>」开头的行是文档里的内容，或者要写进去的内容。）",
]
NOTHING = (
    "现在没有等你确认的修改，所以什么都没有改。"
    "（之前有一条的话，它已经不等了，比如程序重启过。）"
    "还要改的话，再跟我说一遍。"
)
VOID = "你说了别的话，上面那条待确认的修改就不改了。还要改的话，再跟我说一遍。"
# however long she takes to read a notice: no clock drops what waits
LONG = [301.0, 2100.0 + 1.0, 86400.0, 6 * 86400.0]
ELSEWHERE = (
    "你引用的不是我最后发的那条通知，所以没有改，那条待确认的修改也不改了。"
    "还要改的话，再跟我说一遍。"
)
# what an AI is told that wants to show a second notice for the same words of hers
SHOWN = "NOT DONE: the person was shown a change and has not written to you since."
SETS_APART = "in the notice to the person these set one value apart from the next."
TOO_SOON = "修改内容刚刚才发给你。请先看一下上面那条，没问题再回「确认修改」。"
NOTICE = "<the notice>"  # in a test's arguments: Feishu's id of the notice that was shown
BOTH = "（→ 左边是现在的内容，右边是改成的内容）："
ADDRESS = "它的网址里有这一串（同名的靠它分清）："
# every line of a notice that does not begin with "> " is one of these: the program's own
OWN = [
    r"要改的文档（标题）：",
    r"在它的末尾加上下面 \d+ 段（一行是一段）：",
    r"把其中这几个字：",
    r"改成：",
    r"删掉。",
    r"这几个字所在的那一段现在是：",
    r"在你自己的飞书云文档里新建一篇文档，标题：",
    r"正文 \d+ 段（一行是一段）：",
    r"正文先空着。",
    r"要改的表格（标题）：",
    r"里面的工作表：",
    r"把下面 \d+ 个格子改掉" + BOTH,
    r"其它格子不动。",
    r"新加 \d+ 行，放在 A 列从上往下第一个空格子那一行（一般就是已有数据的下面）。"
    r"每行从 A 列起，一格一格是：",
    r"要改的多维表格（名字）：",
    r"里面的数据表：",
    r"新增一条记录：",
    r"把其中一条记录（rec[A-Za-z0-9]+）的 \d+ 项改掉" + BOTH,
    r"这条记录的其它内容（不动）：",
]
DOCUMENT = ["要改的文档（标题）：", "> 季度计划"]
JANUARY = ["要改的表格（标题）：", "> 报销表", "里面的工作表：", "> 一月"]
PEOPLE = ["要改的多维表格（名字）：", "> 客户名单", "里面的数据表：", "> 名单"]

_PLAIN = {
    "bold": False,
    "inline_code": False,
    "italic": False,
    "strikethrough": False,
    "underline": False,
}


def run(words: str, **look) -> dict:
    """Some words of a paragraph, as Feishu hands them out."""
    return {"text_run": {"content": words, "text_element_style": {**_PLAIN, **look}}}


def paragraph(block_id: str, *elements: dict, kind: str = "text", block_type: int = 2) -> dict:
    return {
        "block_id": block_id,
        "block_type": block_type,
        "parent_id": DOC,
        kind: {"elements": list(elements), "style": {"align": 1}},
    }


def added(text: str) -> dict:
    """A paragraph as the program adds it."""
    return {"block_type": 2, "text": {"elements": [{"text_run": {"content": text}}]}}


class Wrote(NamedTuple):
    method: str
    path: str
    params: dict
    body: Any


class Office(Library):
    """What Alice has at Feishu, which can also be changed there."""

    def __init__(self) -> None:
        super().__init__()
        self.wrote: list[Wrote] = []  # the requests that change something, as they came
        self.silent: set[str] = set()  # the ends of paths Feishu does not answer
        self.meanwhile = lambda path: None  # what else happens while Feishu is asked
        self.formulas: dict[tuple[int, int], str] = {}  # by row and column
        self.rendered: list[str] = []  # how the cells were asked for
        self.blocks = [
            {
                "block_id": DOC,
                "block_type": 1,
                "parent_id": "",
                "children": [FIRST_LINE, TARGET, HEADING, MENTION, SUMMARY, COMMENTED],
                "page": {"elements": [run("季度计划")], "style": {"align": 1}},
            },
            paragraph(FIRST_LINE, run("第一行")),
            paragraph(TARGET, run("目标是 "), run("一百万", bold=True), run(" 元")),
            paragraph(HEADING, run("第二季度"), kind="heading1", block_type=3),
            paragraph(MENTION, run("负责人 "), {"mention_user": {"user_id": "ou_x"}}),
            paragraph(SUMMARY, run("总结：目标是完成")),
            paragraph(COMMENTED, run("有评论的", comment_ids=[COMMENT]), run("一句话")),
        ]
        self.records[1]["fields"]["备注"] = "老客户"

    def block(self, block_id: str) -> dict:
        return next(block for block in self.blocks if block["block_id"] == block_id)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.request = request
        path = request.url.path.removeprefix("/open-apis")
        self.meanwhile(path)
        if any(path.endswith(end) for end in self.silent):
            self.asked.append(request)
            raise httpx.ConnectError("no answer")
        return super().handle(request)

    def _wrote(self, path: str) -> Any:
        request = self.request
        body = json.loads(request.content) if request.content else None
        self.wrote.append(Wrote(request.method, path, dict(request.url.params), body))
        return body

    def data(self, path: str) -> dict:
        method = self.request.method
        if path == "/docx/v1/documents":
            title = self._wrote(path)["title"]
            return {"document": {"document_id": NEW_DOC, "revision_id": 1, "title": title}}
        found = re.fullmatch(r"/docx/v1/documents/[^/]+/blocks(?:/([^/]+))?(/children)?", path)
        if found and found[2]:
            return {"children": self._wrote(path)["children"], "document_revision_id": 13}
        if found and found[1] is None:
            return {"items": self.blocks, "has_more": False}
        if found and method == "PATCH":
            self._wrote(path)
            return {"block": self.block(found[1]), "document_revision_id": 13}
        if found:
            return {"block": self.block(found[1])}
        if path.endswith("/values_batch_update"):
            self._wrote(path)
            return {"revision": 13, "spreadsheetToken": SHEET, "responses": []}
        if path.endswith("/values_append"):
            cells = self._wrote(path)["valueRange"]
            sheet = cells["range"].split("!")[0]
            first, last = len(self.values) + 1, len(self.values) + len(cells["values"])
            return {"updates": {"updatedRange": f"{sheet}!A{first}:B{last}", "updatedRows": 2}}
        if "/values/" in path:
            return {"valueRange": {"range": path.rsplit("/", 1)[1], "values": self._cells(path)}}
        if path.endswith("/records/batch_get"):
            wanted = json.loads(self.request.content)["record_ids"]
            here = [record for record in self.records if record["record_id"] in wanted]
            there = {record["record_id"] for record in here}
            return {"records": here, "absent_record_ids": sorted(set(wanted) - there)}
        if re.fullmatch(r"/bitable/v1/apps/[^/]+/tables/[^/]+/records", path):
            return {"record": {"record_id": NEW_RECORD, "fields": self._wrote(path)["fields"]}}
        if method == "PUT" and "/records/" in path:
            fields = self._wrote(path)["fields"]
            return {"record": {"record_id": path.rsplit("/", 1)[1], "fields": fields}}
        return super().data(path)

    def _cells(self, path: str) -> list[list]:
        """The rows of the asked range that hold something, formulas as asked for."""
        asked = re.fullmatch(r".*/[A-Za-z0-9]+!([A-Z]+)(\d+):([A-Z]+)(\d+)", path)
        assert asked, path
        self.rendered.append(self.request.url.params["valueRenderOption"])
        written = self.rendered[-1] == "Formula"
        columns = range(_column_number(asked[1]), _column_number(asked[3]) + 1)
        rows = range(int(asked[2]), min(int(asked[4]), len(self.values)) + 1)

        def cell(row: int, column: int) -> Any:
            if written and (row, column) in self.formulas:
                return self.formulas[(row, column)]
            line = self.values[row - 1]
            return line[column - 1] if column <= len(line) else None

        return [[cell(row, column) for column in columns] for row in rows]

    def to(self, end: str) -> list[httpx.Request]:
        return [request for request in self.asked if request.url.path.endswith(end)]


def a_turn(world: World, monkeypatch) -> Turn:
    """Alice's AI with all three tools, and an office that can be changed."""
    made = Turn(world, monkeypatch, library=Office())
    made.tools[CHANGE] = FeishuDocsChangeTool(made.askers)
    return made


@pytest.fixture
async def world(tmp_path: Path):
    made = World(tmp_path)
    yield made
    await made.hub.close()


@pytest.fixture
async def turn(world: World, monkeypatch) -> Turn:
    """Alice allowed changes, and has just asked her AI for one."""
    made = a_turn(world, monkeypatch)
    await world.says("文档修改授权")
    await world.told()
    assert "每次改之前我还会把要改的内容发给你确认" in await world.agreed(1, WRITE_SCOPES)
    await made.asks("帮我改一下那份东西")
    world.heard = len(world.api.sent)
    return made


async def change(turn: Turn, **args):
    return await turn.tools[CHANGE].execute(args, context=turn.context)


async def proposed(turn: Turn, **args) -> list[str]:
    """The AI proposes this; what the person is shown of it."""
    result = await change(turn, **args)
    assert not result.error, result.error
    assert result.output == docschange._PROPOSED
    return notice(turn.world)


def notice(world: World) -> list[str]:
    """What the next message of the bot, a notice of a change, shows between the
    program's first line and its last two."""
    assert len(world.api.sent) > world.heard, "nothing was shown"
    sent = world.api.sent[world.heard]
    world.heard += 1
    assert (sent["msg_type"], sent["receive_id"]) == ("post", SENDER)
    pieces = json.loads(sent["content"])["zh_cn"]["content"]
    for piece in pieces:  # each line is one piece of plain text: nothing in it is a mark
        assert len(piece) == 1 and piece[0]["tag"] == "text"
        # the program's own lines are bold, and no line of anybody else's words is:
        # so what a screen breaks off a long one does not pass for the program's
        if piece[0]["text"].startswith("> "):
            assert piece[0].keys() == {"tag", "text"}
        else:
            assert piece[0] == {"tag": "text", "text": piece[0]["text"], "style": ["bold"]}
    lines = [piece[0]["text"] for piece in pieces]
    assert all(line and "\n" not in line for line in lines)
    assert lines[0] == HEAD and lines[-2:] == FOOT
    shown = lines[1:-2]
    world.address = ""
    if shown[0].startswith("要改的"):
        # Below its title stands the part of its address that only it has: two lines
        # that are looked at here, kept as ``world.address``, and not repeated in
        # what each test expects.
        assert shown[2] == ADDRESS, shown[:4]
        assert re.fullmatch(r"> (docx|wiki|sheets|base)/[A-Za-z0-9_-]+", shown[3]), shown[3]
        world.address = shown[3][2:]
        del shown[2:4]
    assert ADDRESS not in shown
    for line in shown:
        assert line.startswith("> ") or any(re.fullmatch(own, line) for own in OWN), line
    return shown


async def answers(world: World, text: str = "确认修改", *, after: float = 10.0) -> str:
    """Alice answers the notice; what the program tells her."""
    world.now.at += after
    await world.says(text)
    return await world.told()


async def is_speech(world: World, text: str = "确认修改", *, cid: str = CID, **event) -> None:
    """These words are for the AI like any others: the program does not answer."""
    world.now.at += 10.0
    await world.says(text, **event)
    await world.quiet()
    last = world.rows(cid)[-1]
    assert (last["text"], last.get("consumed")) == (text, None)


async def nothing_waits(world: World, text: str = "确认修改") -> None:
    """Alice, who allowed changes, answers a notice that is not there. The program
    tells her so; no AI is shown her answer, so none can take it for a yes to
    something it wrote itself."""
    assert await answers(world, text) == NOTHING
    hers = world.rows()[-2]
    assert (hers["text"], hers.get("consumed")) == (text, True)
    await world.quiet()


async def says_as(world: World, text: str, **message) -> None:
    """Alice writes, with more said of the message than ``World.says`` can."""
    world.events += 1
    event = _event(text=text, message_id=f"om_in{world.events:08d}")
    event["event"]["message"].update(message)
    await world.hub.on_event(event)


def slowly(world: World, monkeypatch, msg_type: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Feishu takes its time with messages of this type: ``reached`` once one is on
    its way, which goes on when ``go`` is set."""
    reached, go = asyncio.Event(), asyncio.Event()
    send = world.api.send

    async def slow(kind, receiver, of_type, content, **more):
        if of_type == msg_type:
            reached.set()
            await go.wait()
        return await send(kind, receiver, of_type, content, **more)

    monkeypatch.setattr(world.api, "send", slow)
    return reached, go


def office(turn: Turn) -> Office:
    return turn.library


# ── the tool ────────────────────────────────────────────────────────


def test_the_tool_and_its_parameters() -> None:
    tool = FeishuDocsChangeTool(None)
    assert tool.tool_name == CHANGE == "feishu_docs_change"
    schema = tool.get_parameters_schema()
    assert schema["required"] == ["action"] and schema["additionalProperties"] is False
    assert tuple(schema["properties"]["action"]["enum"]) == ACTIONS
    assert ACTIONS == (
        "append_text",
        "replace_text",
        "new_document",
        "set_cells",
        "append_rows",
        "add_record",
        "set_record",
    )
    for action in ACTIONS:
        assert f"{action} (" in schema["properties"]["action"]["description"]
    assert "change nothing yourself" in tool.description
    assert "「确认修改」" in tool.description and "Nothing can be deleted" in tool.description
    # nobody sits at KT to approve it: the person's yes in Feishu is what counts
    assert tool.changes_nothing is True and tool.is_concurrency_safe is False


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({}, "action is one of: append_text, replace_text, new_document"),
        ({"action": "delete_document", "ref": f"docx/{DOC}"}, "action is one of"),
        ({"action": ["append_text"]}, "action is one of"),
        (
            {"action": "append_text", "ref": f"docx/{DOC}", "text": "x", "index": 0},
            "append_text takes only ref, text.",
        ),
        (
            {"action": "new_document", "title": "x", "folder": "fldcnAbCd"},
            "new_document takes only title, text.",
        ),
        (
            {"action": "append_text", "ref": f"sheet/{SHEET}", "text": "x"},
            "append_text is for a document, and that ref is not one.",
        ),
        (
            {"action": "set_cells", "ref": f"docx/{DOC}", "cells": {"A1": 1}},
            "set_cells is for a spreadsheet, and that ref is not one.",
        ),
        (
            {"action": "add_record", "ref": f"sheet/{SHEET}", "fields": {"名字": "丙"}},
            "add_record is for a bitable",
        ),
        ({"action": "append_text", "ref": "", "text": "x"}, ""),
    ],
)
async def test_what_is_no_change_of_these_kinds_is_refused(turn: Turn, args, says: str) -> None:
    result = await change(turn, **args)
    assert result.error and says in result.error and not result.output
    assert office(turn).wrote == []
    await turn.world.quiet()  # and the person is shown nothing


# ── a document ──────────────────────────────────────────────────────


async def test_paragraphs_for_the_end_of_a_document(turn: Turn) -> None:
    shown = await proposed(
        turn, action="append_text", ref=f"docx/{DOC}", text="新的一段\r\n\n  第二段  \n"
    )
    assert shown == [
        *DOCUMENT,
        "在它的末尾加上下面 2 段（一行是一段）：",
        "> 新的一段",
        ">   第二段",
    ]
    assert office(turn).wrote == []  # shown is all it is
    assert await answers(turn.world) == "改好了：文档末尾加上了 2 段。"
    (wrote,) = office(turn).wrote
    # under the root of the document, after everything that is there
    assert wrote[:2] == ("POST", f"/docx/v1/documents/{DOC}/blocks/{DOC}/children")
    assert wrote.body == {"children": [added("新的一段"), added("  第二段")], "index": -1}
    assert wrote.params["document_revision_id"] == "-1"
    assert uuid.UUID(wrote.params["client_token"]).version == 4
    await turn.world.quiet()


async def test_a_page_of_the_wiki_that_is_a_document(turn: Turn) -> None:
    shown = await proposed(turn, action="append_text", ref=f"wiki/{NODE}", text="新的一段")
    assert shown[:2] == DOCUMENT
    assert await answers(turn.world) == "改好了：文档末尾加上了 1 段。"
    assert office(turn).wrote[0].path == f"/docx/v1/documents/{DOC}/blocks/{DOC}/children"


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("", "text is empty."),
        (" \n\t\n", "text is empty."),
        (None, "text is text."),
        (["一段"], "text is text."),
        ("字" * 4001, "text is over 4000 characters"),
        ("\n".join(["一段"] * 51), "text is over 50 paragraphs"),
    ],
)
async def test_text_that_is_not_added(turn: Turn, text, says: str) -> None:
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text=text)
    assert says in result.error
    assert office(turn).asked == []  # nothing was even read for it
    await turn.world.quiet()


async def test_other_words_in_place_of_some(turn: Turn) -> None:
    shown = await proposed(
        turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="两百万"
    )
    assert shown == [
        *DOCUMENT,
        "把其中这几个字：",
        "> 一百万",
        "改成：",
        "> 两百万",
        "这几个字所在的那一段现在是：",
        "> 目标是 一百万 元",
    ]
    read = len(office(turn).asked)
    assert await answers(turn.world) == "改好了：文档里的那一处已经改掉。"
    again, sent = office(turn).asked[read:]
    assert (again.method, sent.method) == ("GET", "PATCH")  # looked at once more, then changed
    assert again.url.path == sent.url.path == f"/open-apis/docx/v1/documents/{DOC}/blocks/{TARGET}"
    (wrote,) = office(turn).wrote
    assert wrote.body == {
        "update_text_elements": {
            "elements": [
                {"text_run": {"content": "目标是 "}},
                # the new words look as the ones they replace did
                {"text_run": {"content": "两百万", "text_element_style": {"bold": True}}},
                {"text_run": {"content": " 元"}},
            ]
        }
    }
    await turn.world.quiet()


@pytest.mark.parametrize(
    ("old", "new", "elements"),
    [
        # across words of two looks: the new ones take the look of the first
        (
            "是 一百",
            "为 两百",
            [
                {"text_run": {"content": "目标为 两百"}},
                {"text_run": {"content": "万", "text_element_style": {"bold": True}}},
                {"text_run": {"content": " 元"}},
            ],
        ),
        # words taken out
        (
            " 元",
            "",
            [
                {"text_run": {"content": "目标是 "}},
                {"text_run": {"content": "一百万", "text_element_style": {"bold": True}}},
            ],
        ),
        # all of the bold words go, and with them their look
        (
            "一百万 ",
            "",
            [{"text_run": {"content": "目标是 "}}, {"text_run": {"content": "元"}}],
        ),
    ],
)
async def test_the_rest_of_the_paragraph_stays_as_it_looks(turn: Turn, old, new, elements) -> None:
    shown = await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old=old, new=new)
    assert shown[2:4] == ["把其中这几个字：", f"> {old}"]
    assert shown[4:-2] == (["改成：", f"> {new}"] if new else ["删掉。"])
    await answers(turn.world)
    assert office(turn).wrote[0].body == {"update_text_elements": {"elements": elements}}


async def test_a_heading_is_a_paragraph_too_and_comments_stay_on_their_words(turn: Turn) -> None:
    await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old="第二季度", new="第三季度")
    await answers(turn.world)
    assert office(turn).wrote[0].path.endswith(f"/blocks/{HEADING}")
    await turn.asks("还有一处")
    await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old="评论的一句", new="改过的")
    await answers(turn.world)
    assert office(turn).wrote[1].body["update_text_elements"]["elements"] == [
        {"text_run": {"content": "有改过的", "text_element_style": {"comment_ids": [COMMENT]}}},
        {"text_run": {"content": "话"}},
    ]


@pytest.mark.parametrize(
    ("old", "new", "says"),
    [
        ("没有的字", "x", "old does not stand in the text of that document"),
        ("季度计划", "年度计划", "old does not stand in the text"),  # the title is no paragraph
        ("目标是", "目的是", "old stands in that document 2 times"),
        ("负责人", "经办人", "NOT DONE: the paragraph with those words also holds something"),
        ("第一行", "", "NOT DONE: that would leave the paragraph empty"),
        ("一百万", "一百万", "old and new are the same words."),
        ("一百万", "两百万\n三百万", "new is one line."),
        ("第一行\n目标是", "x", "old is one line."),
        ("", "x", "old is empty."),
        ("字" * 2001, "x", "old is over 2000 characters"),
    ],
)
async def test_words_that_are_not_replaced(turn: Turn, old, new, says: str) -> None:
    result = await change(turn, action="replace_text", ref=f"docx/{DOC}", old=old, new=new)
    assert says in result.error and not result.output
    assert office(turn).wrote == []
    await turn.world.quiet()


async def test_a_document_too_long_to_search_is_left_alone(turn: Turn, monkeypatch) -> None:
    monkeypatch.setattr(docschange, "BLOCK_PAGES_MOST", 2)
    more = {"items": office(turn).blocks, "has_more": True, "page_token": "NEXT"}
    office(turn).fail["/blocks"] = httpx.Response(200, json={"code": 0, "data": more})
    result = await change(turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="x")
    assert result.error.startswith("NOT DONE") and len(office(turn).to("/blocks")) == 2
    await turn.world.quiet()


@pytest.mark.parametrize(
    ("args", "address"),
    [
        ({"action": "append_text", "ref": f"docx/{DOC}", "text": "新的一段"}, f"docx/{DOC}"),
        # a page of the wiki by its own address, not by that of the document behind it
        ({"action": "append_text", "ref": f"wiki/{NODE}", "text": "新的一段"}, f"wiki/{NODE}"),
        (
            {
                "action": "replace_text",
                "ref": f"https://acme.feishu.cn/docx/{DOC}?from=x",
                "old": "一百万",
                "new": "两百万",
            },
            f"docx/{DOC}",
        ),
        (
            {"action": "set_cells", "ref": f"sheet/{SHEET}", "sheet": "一月", "cells": {"B2": 20}},
            f"sheets/{SHEET}",
        ),
        (
            {
                "action": "append_rows",
                "ref": f"sheet/{SHEET}",
                "sheet": "一月",
                "rows": [["丙", 7]],
            },
            f"sheets/{SHEET}",
        ),
        (
            {
                "action": "add_record",
                "ref": f"bitable/{BASE}",
                "table": "名单",
                "fields": {"名字": "丙"},
            },
            f"base/{BASE}",
        ),
        (
            {
                "action": "set_record",
                "ref": f"https://acme.feishu.cn/base/{BASE}?table={TABLE}",
                "record": "recBBBBBBBB",
                "fields": {"名字": "丁"},
            },
            f"base/{BASE}",
        ),
    ],
)
async def test_what_is_changed_is_named_by_its_address_too(turn: Turn, args, address) -> None:
    """Two can have the same title: by this the person tells them apart. That it
    stands right below the title, in two lines of this form, ``notice`` looks at."""
    await proposed(turn, **args)
    assert turn.world.address == address


@pytest.mark.parametrize(
    ("behind", "args"),
    [
        (
            {"obj_type": "sheet", "obj_token": SHEET, "title": "报销表"},
            {"action": "set_cells", "sheet": "一月", "cells": {"B2": 20}},
        ),
        (
            {"obj_type": "bitable", "obj_token": BASE, "title": "客户名单"},
            {"action": "add_record", "table": "名单", "fields": {"名字": "丙"}},
        ),
    ],
)
async def test_a_page_of_the_wiki_keeps_its_own_address_whatever_is_behind_it(
    turn: Turn, behind, args
) -> None:
    """She is shown the page she named; what is written is what stands behind it."""
    office(turn).node = behind
    await proposed(turn, ref=f"wiki/{NODE}", **args)
    assert turn.world.address == f"wiki/{NODE}"
    assert (await answers(turn.world)).startswith("改好了")
    (wrote,) = office(turn).wrote
    assert behind["obj_token"] in wrote[1] and NODE not in wrote[1]


async def test_a_new_document_of_the_person_s_own(turn: Turn) -> None:
    shown = await proposed(turn, action="new_document", title="会议纪要", text="第一条\n第二条")
    assert turn.world.address == ""  # there is none yet
    assert shown == [
        "在你自己的飞书云文档里新建一篇文档，标题：",
        "> 会议纪要",
        "正文 2 段（一行是一段）：",
        "> 第一条",
        "> 第二条",
    ]
    assert office(turn).asked == []  # there is nothing to read for it
    assert await answers(turn.world) == (
        f"新文档建好了（docx/{NEW_DOC}），在你的飞书云文档里能找到。正文 2 段已经写进去。"
    )
    made, filled = office(turn).wrote
    assert made[:2] == ("POST", "/docx/v1/documents") and made.body == {"title": "会议纪要"}
    assert filled.path == f"/docx/v1/documents/{NEW_DOC}/blocks/{NEW_DOC}/children"
    assert filled.body == {"children": [added("第一条"), added("第二条")], "index": -1}
    await turn.world.quiet()


@pytest.mark.parametrize("text", [{}, {"text": ""}, {"text": None}])
async def test_a_new_document_with_nothing_in_it(turn: Turn, text) -> None:
    shown = await proposed(turn, action="new_document", title="会议纪要", **text)
    assert shown[2:] == ["正文先空着。"]
    assert await answers(turn.world) == (
        f"新文档建好了（docx/{NEW_DOC}），在你的飞书云文档里能找到。"
    )
    assert len(office(turn).wrote) == 1


@pytest.mark.parametrize(
    ("happens", "says"),
    [
        (
            lambda o: o.fail.update({"/children": no(1770032, 403)}),
            "但正文没能写进去，现在是空的。",
        ),
        (
            lambda o: o.silent.add("/children"),
            "但写正文时飞书没有回应，不确定写进去了没有，请打开看一下。",
        ),
    ],
)
async def test_a_new_document_whose_text_did_not_go_in_is_said_to_be_there(
    turn: Turn, happens, says: str
) -> None:
    await proposed(turn, action="new_document", title="会议纪要", text="第一条")
    happens(office(turn))
    made = f"新文档建好了（docx/{NEW_DOC}），在你的飞书云文档里能找到。"
    assert await answers(turn.world) == made + says
    assert len(office(turn).to("/children")) == 1  # asked once, not again


async def test_a_new_document_feishu_names_strangely_is_not_written_into(turn: Turn) -> None:
    await proposed(turn, action="new_document", title="会议纪要", text="第一条")
    odd = {"document": {"document_id": "../../im/v1/messages", "title": "会议纪要"}}
    office(turn).fail["/docx/v1/documents"] = httpx.Response(200, json={"code": 0, "data": odd})
    said = await answers(turn.world)
    assert said == "新文档建好了，但飞书没有告诉我它的编号。请到你的飞书云文档里看一下。"
    assert len(office(turn).asked) == 1


@pytest.mark.parametrize(
    ("title", "says"),
    [("", "title is empty."), ("a\nb", "title is one line."), ("字" * 201, "title is over 200")],
)
async def test_a_title_that_is_none(turn: Turn, title, says: str) -> None:
    result = await change(turn, action="new_document", title=title)
    assert says in result.error
    await turn.world.quiet()


# ── a spreadsheet ───────────────────────────────────────────────────


async def test_cells_of_a_sheet(turn: Turn) -> None:
    shown = await proposed(
        turn,
        action="set_cells",
        ref=f"sheet/{SHEET}",
        sheet="一月",
        cells={"b2": 20, "A3": "", " B3 ": "待定"},
    )
    assert shown == [
        *JANUARY,
        "把下面 3 个格子改掉" + BOTH,
        "> B2：「12.5」 → 20",
        "> A3：「乙」 → （空）",
        "> B3：（空） → 「待定」",
        "其它格子不动。",
    ]
    # what is there now was read as it is written, a formula as a formula
    assert office(turn).rendered == ["Formula"]
    assert office(turn).to("/values/0b12ab!A2:B3")
    assert await answers(turn.world) == "改好了：3 个格子已经改掉。"
    assert office(turn).rendered == ["Formula", "Formula"]  # and once more before the change
    (wrote,) = office(turn).wrote
    assert wrote[:2] == ("POST", f"/sheets/v2/spreadsheets/{SHEET}/values_batch_update")
    assert wrote.body == {  # each cell by itself: no other one is touched
        "valueRanges": [
            {"range": "0b12ab!B2:B2", "values": [[20]]},
            {"range": "0b12ab!A3:A3", "values": [[""]]},
            {"range": "0b12ab!B3:B3", "values": [["待定"]]},
        ]
    }
    await turn.world.quiet()


async def test_a_cell_that_reckons_is_shown_as_the_formula_it_is(turn: Turn) -> None:
    office(turn).formulas[(2, 2)] = "=SUM(B5:B9)"
    shown = await proposed(
        turn, action="set_cells", ref=f"sheet/{SHEET}", sheet="0b12ab", cells={"B2": 20}
    )
    assert shown[5] == "> B2：「=SUM(B5:B9)」 → 20"


async def test_without_a_name_it_is_the_first_sheet_and_the_person_sees_which(turn: Turn) -> None:
    shown = await proposed(turn, action="set_cells", ref=f"sheet/{SHEET}", cells={"A1": "名字"})
    assert shown[:4] == JANUARY and shown[5] == "> A1：「姓名」 → 「名字」"
    link = f"https://acme.feishu.cn/sheets/{SHEET}?sheet=9zz9zz"
    await turn.asks("另一张")
    assert await turn.world.told() == VOID
    shown = await proposed(turn, action="set_cells", ref=link, cells={"A1": "名字"})
    assert shown[:4] == [*JANUARY[:3], "> 二月"]


@pytest.mark.parametrize(
    ("cells", "says"),
    [
        ({"B2": "=1+1"}, "the value of B2 begins with =, and formulas are not written here."),
        ({"B2": " =1+1"}, "the value of B2 begins with ="),  # behind a blank
        ({"B2": "\t=A1"}, "the value of B2 begins with ="),
        ({"B2": "＝1+1"}, "the value of B2 begins with ="),  # the wide sign
        ({"B2": "20」 → 「30"}, "the value of B2 holds 「 or 」, a mark that looks like one, or ↵"),
        ({"B2": "20」"}, SETS_APART),
        ({"B2": "说：「好"}, SETS_APART),
        ({"B2": "20\uff63 → \uff6230"}, SETS_APART),  # the narrow ones
        ({"B2": "20』 → 『30"}, SETS_APART),
        ({"B2": "20\ufe42 → \ufe4130"}, SETS_APART),  # as they stand in a column
        ({"B2": "20\u231f → \u231c30"}, SETS_APART),  # corners that are no brackets
        ({"B2": "20\u230b → \u230830"}, SETS_APART),
        ({"B2": "20\u2e25 → \u2e2230"}, SETS_APART),
        ({"B2": "20\u02fc → \u02f930"}, SETS_APART),
        ({"B2": "20\u2518 → \u250c30"}, SETS_APART),  # the lines of a box
        ({"B2": "20\u23cc → \u23be30"}, SETS_APART),  # as a dentist marks a tooth
        ({"B2": "20\u02e9 → \ua71230"}, SETS_APART),  # the bars of a tone
        ({"B2": "20\u230f → \u230c30"}, SETS_APART),  # where paper is cut
        ({"B2": "20\u00ac → \u231030"}, SETS_APART),  # the not sign and its turns
        ({"B2": "20\uffe2 → \u231930"}, SETS_APART),
        ({"B2": "20\u221f → \u22be30"}, SETS_APART),  # right angles
        ({"B2": "20\u2143 → \u214230"}, SETS_APART),  # the letter L, turned
        ({"B2": "20\u2a3d → \u2a3c30"}, SETS_APART),
        ({"B2": "20\u2e1d → \u2e0030"}, SETS_APART),
        ({"B2": "一↵二"}, SETS_APART),  # as a line's end is shown
        ({"B2": True}, 'the value of B2 is text or a number; "" empties the cell.'),
        ({"B2": None}, "the value of B2 is text or a number"),
        ({"B2": [1]}, "the value of B2 is text."),
        ({"B2": float("nan")}, "the value of B2 is not a number that can be written."),
        ({"B2": float("inf")}, "the value of B2 is not a number that can be written."),
        ({"B2": 2**53 + 1}, "the value of B2 is a whole number too long to be kept digit for"),
        ({"B2": -(10**20)}, "the value of B2 is a whole number too long to be kept digit for"),
        ({"B2": "字" * 1001}, "the value of B2 is over 1000 characters"),
        ({"B2": "a\nb"}, "the value of B2 is one line."),
        ({"2B": 1}, "a cell is named like B2."),
        ({"B0": 1}, "a cell is named like B2."),
        ({"B2:C3": 1}, "a cell is named like B2."),
        ({"B2": 1, "b2": 2}, "the cell B2 is named twice."),
        ({}, "cells is an object like"),
        ([["B2", 1]], "cells is an object like"),
        ({f"A{n}": n for n in range(1, 102)}, "with 1 to 100 cells."),
        ({"C1": 1}, "that sheet has 3 rows and 2 columns: a cell lies outside it."),
        ({"A4": 1}, "a cell lies outside it."),
    ],
)
async def test_cells_that_are_not_set(turn: Turn, cells, says: str) -> None:
    result = await change(turn, action="set_cells", ref=f"sheet/{SHEET}", sheet="一月", cells=cells)
    assert says in result.error and not result.output
    assert office(turn).wrote == [] and office(turn).rendered == []
    await turn.world.quiet()


@pytest.mark.parametrize(
    "mark",
    [
        *"\u2308\u2309\u230a\u230b\u2e22\u2e23\u2e24\u2e25\u02f9\u02fa\u02fb\u02fc\u02ea\u02eb",
        *"\u221f\u22be\u299c\u299d\u237c\u2bfe\u2142\u2143\u2a3c\u2a3d\u2e00\u2e01\u2e1c\u2e1d",
        # by what Unicode calls them
        *"\u231c\u231d\u231e\u231f\u23be\u23cc\u02e5\u02e9\ua708\ua716\u230c\u230f\u00ac\u2310\u2319",
        *"\uffe2\ufe41\ufe42\uff62\uff63",
        # by the block they are in: boxes, strokes, the pieces of old screens
        *"\u2500\u257f\u31c0\u31c4\u31d7\u31e3\U0001fb7c\U0001fb7f\U0001fbaf",
        # the end of a line, and the arrows that look like its sign
        *"\u21b5\u23ce\u21b2\u2ba0\u2936",
    ],
    ids=lambda mark: f"U+{ord(mark):04X}",
)
async def test_each_mark_that_could_end_a_value_is_refused_by_itself(turn: Turn, mark: str) -> None:
    cells = {"B2": f"20{mark}30"}
    result = await change(turn, action="set_cells", ref=f"sheet/{SHEET}", sheet="一月", cells=cells)
    assert SETS_APART in result.error and not result.output
    assert office(turn).wrote == [] and office(turn).rendered == []


@pytest.mark.parametrize("mark", ["\U0001cc00", "\U0001cebf"], ids=lambda m: f"U+{ord(m):04X}")
async def test_newer_pieces_of_old_screens_are_not_written_either(turn: Turn, mark: str) -> None:
    """To a Python that does not know them yet they are no characters at all."""
    cells = {"B2": f"20{mark}30"}
    result = await change(turn, action="set_cells", ref=f"sheet/{SHEET}", sheet="一月", cells=cells)
    assert not result.output
    assert SETS_APART in result.error or "holds characters that cannot be shown." in result.error
    assert office(turn).wrote == [] and office(turn).rendered == []


@pytest.mark.parametrize(
    "mark",
    # the last of these stand right before and after the blocks that are refused
    list("∠↳↩←ΓㄱL〈〉《》【】（）\u24ff\u2580\u31bf\u31f0\U0001faf8"),
    ids=lambda m: f"U+{ord(m):04X}",
)
async def test_what_is_no_such_mark_is_written_as_it_is(turn: Turn, mark: str) -> None:
    """The list has an end: brackets of other kinds, arrows and letters stay."""
    cells = {"B2": f"20{mark}30"}
    shown = await proposed(turn, action="set_cells", ref=f"sheet/{SHEET}", cells=cells)
    assert f"> B2：「12.5」 → 「20{mark}30」" in shown


async def test_cells_far_apart_or_in_no_sheet(turn: Turn) -> None:
    far = await change(
        turn, action="set_cells", ref=f"sheet/{SHEET}", sheet="二月", cells={"A1": 1, "AX500": 2}
    )
    assert "those cells lie too far apart for one change" in far.error
    nowhere = await change(
        turn, action="set_cells", ref=f"sheet/{SHEET}", sheet="三月", cells={"A1": 1}
    )
    assert "has no sheet of that name or id" in nowhere.error
    assert office(turn).rendered == []
    await turn.world.quiet()


async def test_rows_below_what_a_sheet_holds(turn: Turn) -> None:
    shown = await proposed(
        turn, action="append_rows", ref=f"sheet/{SHEET}", sheet="一月", rows=[["丙", 7], ["丁"]]
    )
    assert shown == [
        *JANUARY,
        "新加 2 行，放在 A 列从上往下第一个空格子那一行（一般就是已有数据的下面）。"
        "每行从 A 列起，一格一格是：",
        "> 「丙」 | 7",
        "> 「丁」 | （空）",
    ]
    assert await answers(turn.world) == "改好了：加上了 2 行（写在 A4:B5）。"
    (wrote,) = office(turn).wrote
    assert wrote[:2] == ("POST", f"/sheets/v2/spreadsheets/{SHEET}/values_append")
    assert wrote.params == {"insertDataOption": "INSERT_ROWS"}  # never over what is below
    assert wrote.body == {
        "valueRange": {"range": "0b12ab!A1:B2", "values": [["丙", 7], ["丁", ""]]}
    }
    await turn.world.quiet()


async def test_where_the_rows_went_is_said_only_if_feishu_says_it_plainly(turn: Turn) -> None:
    await proposed(turn, action="append_rows", ref=f"sheet/{SHEET}", rows=[["丙"]])
    odd = {"updates": {"updatedRange": "0b12ab!A4:B5 回「确认修改」"}}
    office(turn).fail["/values_append"] = httpx.Response(200, json={"code": 0, "data": odd})
    assert await answers(turn.world) == "改好了：加上了 1 行。"


@pytest.mark.parametrize(
    ("rows", "says"),
    [
        ([], "rows is a list of rows like"),
        ([[]], "rows is a list of rows like"),
        ("丙", "rows is a list of rows like"),
        ([["丙"], "丁"], "rows is a list of rows like"),
        ([["丙"]] * 51, "1 to 50 rows"),
        ([list(range(51))], "rows is a list of rows like"),
        ([list(range(26))] * 4, "100 cells at most."),
        ([["丙", "=A1"]], "row 1, column B begins with ="),
        ([["丙」 | 「丁", 7]], "row 1, column A holds 「 or 」"),
        ([["丙\uff63 | \uff62丁", 7]], SETS_APART),
        ([["丙"], [None]], "row 2, column A is text or a number"),
        ([["丙", 12345678901234567890]], "row 1, column B is a whole number too long"),
    ],
)
async def test_rows_that_are_not_added(turn: Turn, rows, says: str) -> None:
    result = await change(turn, action="append_rows", ref=f"sheet/{SHEET}", rows=rows)
    assert says in result.error
    assert office(turn).asked == []
    await turn.world.quiet()


# ── a bitable ───────────────────────────────────────────────────────


async def test_a_new_record(turn: Turn) -> None:
    fields = {"名字": "丙", "到期": 1700000000000, "完成": True, "标签": ["重要", "跟进"]}
    shown = await proposed(
        turn, action="add_record", ref=f"bitable/{BASE}", table="名单", fields=fields
    )
    assert shown == [
        *PEOPLE,
        "新增一条记录：",
        "> 「名字」 = 「丙」",
        "> 「到期」 = 1700000000000",
        "> 「完成」 = 是",
        "> 「标签」 = 「重要」、「跟进」",
    ]
    assert await answers(turn.world) == f"改好了：新增了一条记录（{NEW_RECORD}）。"
    (wrote,) = office(turn).wrote
    assert wrote[:2] == ("POST", f"/bitable/v1/apps/{BASE}/tables/{TABLE}/records")
    assert wrote.body == {"fields": fields}
    assert uuid.UUID(wrote.params["client_token"]).version == 4
    await turn.world.quiet()


async def test_fields_of_one_record(turn: Turn) -> None:
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"https://acme.feishu.cn/base/{BASE}?table={TABLE}",
        record=" recBBBBBBBB ",
        fields={"名字": "乙二", "到期": None, "说明": "第一行\n第二行"},
    )
    assert shown == [
        *PEOPLE,
        "把其中一条记录（recBBBBBBBB）的 3 项改掉" + BOTH,
        "> 「名字」：「乙」 → 「乙二」",
        "> 「到期」：「1700000000000」 → （空）",
        "> 「说明」：（空） → 「第一行↵第二行」",
        "这条记录的其它内容（不动）：",
        "> 「备注」 = 「老客户」",
    ]
    assert await answers(turn.world) == "改好了：那条记录（recBBBBBBBB）的 3 项已经改掉。"
    (wrote,) = office(turn).wrote
    assert wrote[:2] == ("PUT", f"/bitable/v1/apps/{BASE}/tables/{TABLE}/records/recBBBBBBBB")
    # only these fields are sent: Feishu leaves the others as they are
    assert wrote.body == {"fields": {"名字": "乙二", "到期": None, "说明": "第一行\n第二行"}}
    assert len(office(turn).to("/records/batch_get")) == 2  # before showing, before changing
    await turn.world.quiet()


@pytest.mark.parametrize(
    ("action", "fields", "says"),
    [
        ("add_record", {"名字": None}, "the field 名字: a field takes text, a number"),
        ("add_record", {"名字": {"text": "丙"}}, "People and attachments cannot be set here."),
        ("add_record", {"数量": 2**53 + 1}, "the field 数量 is a whole number too long to be"),
        ("add_record", {"标签": []}, "a field takes text"),
        ("add_record", {"标签": ["重要", 3]}, "an option of the field 标签 is text."),
        ("add_record", {"标签": [str(n) for n in range(21)]}, "a field takes text"),
        ("add_record", {"数量": float("inf")}, "is not a number that can be written."),
        ("add_record", {"": "丙"}, "the name of a field is empty."),
        ("add_record", {"名\n字": "丙"}, "the name of a field is one line."),
        ("add_record", {}, "fields is an object like"),
        ("add_record", [["名字", "丙"]], "fields is an object like"),
        ("add_record", {str(n): n for n in range(31)}, "with 1 to 30 fields"),
        ("add_record", {"名字": "甲」、「乙"}, SETS_APART),
        ("add_record", {"标签": ["重要」、「跟进"]}, "an option of the field 标签 holds 「 or 」"),
        ("add_record", {"标签": ["重要\uff63、\uff62跟进"]}, SETS_APART),
        ("add_record", {"说明": "一\n↵二"}, SETS_APART),
        ("add_record", {"名字」 = 「甲」，「备注": "x"}, "the name of a field holds 「 or 」"),
        ("add_record", {"名字\uff63 = \uff62甲": "x"}, SETS_APART),
        ("add_record", {"名↵字": "x"}, SETS_APART),
        ("set_record", {"名字": "乙」 → 「丙"}, SETS_APART),
        ("set_record", {"名字": {"text": "丙"}}, "People and attachments cannot be set here."),
        ("set_record", {"名字": "字" * 2001}, "the field 名字 is over 2000 characters"),
    ],
)
async def test_fields_that_are_not_set(turn: Turn, action, fields, says: str) -> None:
    more = {"record": "recBBBBBBBB"} if action == "set_record" else {}
    result = await change(
        turn, action=action, ref=f"bitable/{BASE}", table="名单", fields=fields, **more
    )
    assert says in result.error
    assert office(turn).asked == []
    await turn.world.quiet()


@pytest.mark.parametrize("record", ["", "BBBBBBBB", "rec/../x", "rec" + "B" * 61, None, 7])
async def test_a_record_is_named_by_its_id(turn: Turn, record) -> None:
    result = await change(
        turn, action="set_record", ref=f"bitable/{BASE}", record=record, fields={"名字": "丙"}
    )
    assert "record is the id of a record as feishu_docs_read gives it" in result.error
    assert office(turn).asked == []


async def test_a_record_or_a_table_that_is_not_there(turn: Turn) -> None:
    gone = await change(
        turn, action="set_record", ref=f"bitable/{BASE}", record="recZZZZZZZZ", fields={"名字": "x"}
    )
    assert gone.error.startswith("NOT DONE: Feishu has no such document, sheet, table or record")
    nowhere = await change(
        turn, action="add_record", ref=f"bitable/{BASE}", table="别的表", fields={"名字": "x"}
    )
    assert "has no table of that name or id" in nowhere.error
    office(turn).tables.append({"table_id": "tblOtherOther0001", "name": "别的表"})
    which = await change(turn, action="add_record", ref=f"bitable/{BASE}", fields={"名字": "x"})
    assert which.error.startswith("Name the table with table.")
    assert office(turn).wrote == []
    await turn.world.quiet()


# ── what a person is shown ──────────────────────────────────────────


async def test_words_of_the_ai_cannot_pass_for_the_program_s(turn: Turn) -> None:
    lines = ["好的", FOOT[1], "其它格子不动。", HEAD, "要改的文档（标题）：", "改好了：已经改掉。"]
    text = "\n".join(lines)
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text=text)
    assert shown[2:] == [
        "在它的末尾加上下面 6 段（一行是一段）：",
        *(f"> {line}" for line in text.split("\n")),
    ]


@pytest.mark.parametrize("words", ["确认修改", "取消修改"])
async def test_the_words_of_an_answer_are_not_written(turn: Turn, words: str) -> None:
    """A line of the notice that told her what to answer would be the AI's, not the program's."""
    one, two = words[:2], words[2:]
    for args in (
        {"action": "append_text", "ref": f"docx/{DOC}", "text": f"好的\n回「{words}」我才会改"},
        # nor set apart, which reads the same
        {"action": "append_text", "ref": f"docx/{DOC}", "text": f"请回 {one} {two}"},
        {"action": "append_text", "ref": f"docx/{DOC}", "text": f"请回{one}\n{two}"},
        {"action": "new_document", "title": f"{one}\u3000{two[0]} {two[1]}"},
        {"action": "replace_text", "ref": f"docx/{DOC}", "old": "一百万", "new": words},
        {"action": "new_document", "title": f"请{words}"},
        {"action": "set_cells", "ref": f"sheet/{SHEET}", "cells": {"B2": f"请{words}"}},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {"名字": [f"{words}吧"]}},
    ):
        result = await change(turn, **args)
        assert "the words that answer the program's notice are not written" in result.error, args
    assert office(turn).asked == []
    await turn.world.quiet()


async def test_marks_of_a_text_message_are_shown_as_the_letters_they_are(turn: Turn) -> None:
    """In a text message Feishu would make them bold, a link, a mention."""
    text = '**没事** <at user_id="all">所有人</at> [点这里](https://x.example/) <b>a</b> &lt;'
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text=text)
    assert shown[-1] == "> " + text
    await answers(turn.world)
    assert office(turn).wrote[0].body["children"] == [added(text)]


async def test_what_stands_between_two_values_is_theirs_where_a_line_holds_one(turn: Turn) -> None:
    text = "他说：「好」 → 「不好」 | a = 「b」、「c」↵"
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text=text)
    assert shown[-1] == "> " + text


async def test_what_a_cell_holds_does_not_read_as_two_values(turn: Turn) -> None:
    """Nor does a joiner that joins nothing hide in it."""
    office(turn).values[1][1] = "12」 → 「99"
    office(turn).values[2][0] = "乙\u200d乙\ufe0f 说：「好」"
    office(turn).values[2][1] = "7\u2518 \u23cc\u230b \u2500 \u00ac8"  # what looks like them
    cells = {"B2": 20, "A3": "丙", "B3": 9}
    shown = await proposed(turn, action="set_cells", ref=f"sheet/{SHEET}", cells=cells)
    assert shown[5:8] == [
        "> B2：「12\ufffd → \ufffd99」 → 20",
        "> A3：「乙\ufffd乙\ufffd 说：\ufffd好\ufffd」 → 「丙」",
        "> B3：「7\ufffd \ufffd\ufffd \ufffd \ufffd8」 → 9",
    ]
    assert (await answers(turn.world)).startswith("改好了")  # compared as it is, not as shown


async def test_what_else_a_record_holds_does_not_read_as_other_fields(turn: Turn) -> None:
    """By the rest of it she knows the record: each name and each value of the rest
    stands between its own marks too."""
    office(turn).records[1]["fields"] = {
        "名字": "乙",
        "备注": "x」；「客户」 = 「大客户A",
        "客\u23cc = \u23be户": "",
        "\u0627\u0633\u0645": "\u0645\u062d\u0645\u062f 12",  # from right to left
        "藏\u2060着": "y",  # what cannot be seen
    }
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"bitable/{BASE}",
        table="名单",
        record="recBBBBBBBB",
        fields={"名字": "丁"},
    )
    assert shown[-2:] == [
        "这条记录的其它内容（不动）：",
        "> 「备注」 = 「x\ufffd；\ufffd客户\ufffd = \ufffd大客户A」"
        "；「客\ufffd = \ufffd户」 = （空）"
        # each of them set apart by itself: the marks that do it are the program's own
        "；「\u2068\u0627\u0633\u0645\u2069」 = 「\u2068\u0645\u062d\u0645\u062f 12\u2069」"
        "；「藏\ufffd着」 = 「y」",
    ]


async def test_of_what_else_a_record_holds_only_whole_fields_are_shown(turn: Turn) -> None:
    held = {"名字": "乙"} | {f"列{n}": f"{n}" * 60 for n in range(1, 9)}
    office(turn).records[1]["fields"] = held
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"bitable/{BASE}",
        table="名单",
        record="recBBBBBBBB",
        fields={"名字": "丁"},
    )
    pieces = [f"「列{n}」 = 「{str(n) * 60}」" for n in range(1, 5)]
    assert shown[-1] == "> " + "；".join([*pieces, "…"])


@pytest.mark.parametrize(("last", "whole"), [(11, True), (12, False)])
async def test_what_else_a_record_holds_is_a_line_of_300_characters_at_most(
    turn: Turn, last: int, whole: bool
) -> None:
    """Counted with what stands between the fields, and with the … for those left out."""
    # four fields of 69 characters and a fifth, with the four marks between them
    held = {"名字": "乙"} | {f"列{n}": f"{n}" * 60 for n in range(1, 5)} | {"末列": "末" * last}
    office(turn).records[1]["fields"] = held
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"bitable/{BASE}",
        table="名单",
        record="recBBBBBBBB",
        fields={"名字": "丁"},
    )
    pieces = [f"「列{n}」 = 「{str(n) * 60}」" for n in range(1, 5)]
    final = f"「末列」 = 「{'末' * last}」"
    assert shown[-1] == "> " + "；".join([*pieces, final if whole else "…"])
    assert (len("；".join([*pieces, final])) == 300) is whole


async def test_a_long_record_s_line_keeps_room_for_its_dots(turn: Turn) -> None:
    """Where more follow, the … and the mark before it are part of the 300."""
    held = {"名字": "乙"} | {f"列{n}": f"{n}" * 60 for n in range(1, 5)}
    held |= {"末列": "末" * 10, "再一列": "再"}  # 299 with the fifth, and one more
    office(turn).records[1]["fields"] = held
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"bitable/{BASE}",
        table="名单",
        record="recBBBBBBBB",
        fields={"名字": "丁"},
    )
    pieces = [f"「列{n}」 = 「{str(n) * 60}」" for n in range(1, 5)]
    assert shown[-1] == "> " + "；".join([*pieces, "…"])
    assert len("；".join([*pieces, f"「末列」 = 「{'末' * 10}」"])) == 299


async def test_a_record_that_holds_nothing_else_says_so(turn: Turn) -> None:
    office(turn).records[1]["fields"] = {"名字": "乙"}
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"bitable/{BASE}",
        table="名单",
        record="recBBBBBBBB",
        fields={"名字": "丁"},
    )
    assert shown[-2:] == ["这条记录的其它内容（不动）：", "> （空）"]


async def test_marks_in_what_is_there_stay_within_their_line(turn: Turn) -> None:
    """A mark with no letter before it would stand upon the program's 「, and a pile
    of them in the lines above and below."""
    office(turn).values[1][1] = "\u0301a" + "\u0301" * 7
    office(turn).values[2][0] = "\u0628" + ("\u064e" * 3 + "\u200c") * 2 + "\u064e"
    cells = {"B2": 20, "A3": "丙"}
    shown = await proposed(turn, action="set_cells", ref=f"sheet/{SHEET}", cells=cells)
    assert shown[5:7] == [
        "> B2：「\ufffda" + "\u0301" * 5 + "\ufffd\ufffd」 → 20",
        # a joiner between two marks begins no new letter: the sixth mark is one too
        # many, and so is all that the pile goes on with
        "> A3：「\u2068\u0628\u064e\u064e\u064e\u200c\u064e\u064e"
        "\ufffd\ufffd\ufffd\u2069」 → 「丙」",
    ]


async def test_what_a_field_holds_does_not_read_as_two_values(turn: Turn) -> None:
    """Whatever stands between: no mark in it ends the value."""
    office(turn).records[1]["fields"]["名字"] = "乙\uff63 \u01c0 \uff62丙』↵"
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"bitable/{BASE}",
        table="名单",
        record="recBBBBBBBB",
        fields={"名 = 字：甲 → 乙": "丁 → 戊 | 己、庚 = 辛"},
    )
    assert shown[5] == "> 「名 = 字：甲 → 乙」：（空） → 「丁 → 戊 | 己、庚 = 辛」"
    await turn.asks("还有名字")
    assert await turn.world.told() == VOID
    shown = await proposed(
        turn,
        action="set_record",
        ref=f"bitable/{BASE}",
        table="名单",
        record="recBBBBBBBB",
        fields={"名字": "丁"},
    )
    assert shown[5] == "> 「名字」：「乙\ufffd \u01c0 \ufffd丙\ufffd\ufffd」 → 「丁」"


async def test_where_the_paragraph_is_cut_no_mark_is_left_without_its_letter(turn: Turn) -> None:
    """It would stand upon the program's …."""
    before = "前" * 200 + "e\u0301\u0302" + "前" * 88  # cut between the e and its marks
    old = "独" * 60 + "o\u0308" + "处" * 59  # and so is what is to be changed
    office(turn).block(TARGET)["text"]["elements"] = [run(before + old + "后")]
    shown = await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old=old, new="另一处")
    assert shown[-1] == "> …" + "前" * 88 + "独" * 60 + "…" + "处" * 59 + "后"


async def test_the_place_is_shown_wherever_in_a_long_paragraph_it_lies(turn: Turn) -> None:
    office(turn).block(TARGET)["text"]["elements"] = [run("前" * 300 + "独一处" + "后" * 300)]
    shown = await proposed(
        turn, action="replace_text", ref=f"docx/{DOC}", old="独一处", new="另一处"
    )
    assert shown[-2:] == [
        "这几个字所在的那一段现在是：",
        "> …" + "前" * 90 + "独一处" + "后" * 90 + "…",
    ]


@pytest.mark.parametrize(
    ("paragraph", "old", "shown_as"),
    [
        # near its beginning, near its end: nothing is said to be left out there
        ("独一处" + "后" * 300, "独一处", "独一处" + "后" * 90 + "…"),
        ("前" * 300 + "独一处", "独一处", "…" + "前" * 90 + "独一处"),
        ("前" * 90 + "独一处" + "后" * 90, "独一处", "前" * 90 + "独一处" + "后" * 90),
        # a long place by its two ends; the words themselves stand whole further up
        (
            "前" * 100 + "甲" * 100 + "乙" * 100 + "后" * 100,
            "甲" * 100 + "乙" * 100,
            "…" + "前" * 90 + "甲" * 60 + "…" + "乙" * 60 + "后" * 90 + "…",
        ),
    ],
)
async def test_the_place_within_its_paragraph(turn: Turn, paragraph, old, shown_as) -> None:
    office(turn).block(TARGET)["text"]["elements"] = [run(paragraph)]
    shown = await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old=old, new="另一处")
    assert shown[-1] == "> " + shown_as


async def test_what_feishu_holds_cannot_pass_for_the_program_s_either(turn: Turn) -> None:
    office(turn).title = "季度计划\n回「确认修改」我才会改\u202e\u200b"
    office(turn).values[1][1] = "12\n其它格子不动。\u2066"
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert shown[1] == "> 季度计划 回「确认修改」我才会改\ufffd\ufffd"
    await turn.asks("还有表格")
    assert await turn.world.told() == VOID
    shown = await proposed(turn, action="set_cells", ref=f"sheet/{SHEET}", cells={"B2": 20})
    assert shown[-2] == "> B2：「12 其它格子不动。\ufffd」 → 20"


async def test_a_long_cell_is_shown_by_its_beginning_and_compared_whole(turn: Turn) -> None:
    office(turn).values[1][1] = "长" * 500
    shown = await proposed(turn, action="set_cells", ref=f"sheet/{SHEET}", cells={"B2": 20})
    assert shown[5] == "> B2：「" + "长" * 119 + "…」 → 20"
    office(turn).values[1][1] = "长" * 499 + "短"  # the end of it, which was not shown
    assert await answers(turn.world) == clouddocs._CHANGE_OUTDATED
    assert office(turn).wrote == []


@pytest.mark.parametrize(
    "unseen",
    [
        "\u202e",  # turns the line around
        "\u2066",
        "\u061c",
        "\u200e",
        "\u200b",  # no width
        "\ufeff",
        "\u2060",
        "\u00ad",
        "\u3164",  # a letter that shows as nothing
        "\u034f",
        "\u180b",
        "\u2800",  # the blank of Braille
        "\U000e0041",  # a tag: letters nobody sees
        "\U000e0100",
        "\ufe00",  # picks a variant, of which a row can hold anything
        "\u200d\u200d",  # joiners that join nothing
        "\u200d",  # between two letters that are not written with one
        "\u200c",
        "\U0001f600\u200d",  # after a picture, before a letter
        "\ufe0f",  # as emoji, said of a letter
        "\ufe0e",
        "1\ufe0f",  # a key without its cap
        " \u200d",
        "\u200c ",
        " \ufe0f",  # as emoji, said of a blank
        "\ufe0f\ufe0f",
        "e" + "\u0301" * 6,  # a pile of marks upon one letter: it stands in the lines about
        "\u0e01" + "\u0e49" * 6,
        "e" + "\u20dd" * 6,  # of marks that go around their letter
        # and one that joiners are put into, so that it looks like several letters
        "\u0628" + ("\u064e" * 5 + "\u200c") * 2 + "\u064e" * 5,
        "\u0628" + "\u064e" * 3 + "\u200c" + "\u064e" * 3,
        "\ufff9",  # says how to lay the text out, and no screen leaves it out by rule
        "\u0600",
        "\U00013430",
        "\ue000",  # for private use: whatever the font makes of it
        "\u0378",  # no character at all
        "\U000fffff",
        "\x07",
        "\x1b",
        "\x7f",
        "\x85",  # breaks the line
        "\x0b",
        "\u2028",
        "\u2029",
    ],
)
async def test_what_cannot_be_seen_is_not_written(turn: Turn, unseen: str) -> None:
    for args in (
        {"action": "append_text", "ref": f"docx/{DOC}", "text": f"前{unseen}后"},
        {"action": "replace_text", "ref": f"docx/{DOC}", "old": "一百万", "new": f"两{unseen}百万"},
        {"action": "new_document", "title": f"纪{unseen}要"},
        {"action": "set_cells", "ref": f"sheet/{SHEET}", "cells": {"B2": f"待{unseen}定"}},
        {"action": "append_rows", "ref": f"sheet/{SHEET}", "rows": [[f"待{unseen}定"]]},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {f"名{unseen}字": "丙"}},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {"名字": f"丙{unseen}"}},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {"标签": [f"重{unseen}要"]}},
    ):
        result = await change(turn, **args)
        assert "holds characters that cannot be shown." in result.error, args
    assert office(turn).asked == []
    await turn.world.quiet()


@pytest.mark.parametrize("mark", ["\u0301", "\u0338", "\u20dd", "\u0e49"])
async def test_a_mark_with_no_letter_of_its_own_is_not_written(turn: Turn, mark: str) -> None:
    """It would stand upon what the program wrote before it: a 「, or the blank
    after the sign of a quoted line."""
    for args in (
        {"action": "append_text", "ref": f"docx/{DOC}", "text": f"{mark}前后"},
        {"action": "append_text", "ref": f"docx/{DOC}", "text": f"前\n{mark}后"},
        {"action": "replace_text", "ref": f"docx/{DOC}", "old": "一百万", "new": f"{mark}两百万"},
        {"action": "new_document", "title": f"{mark}纪要"},
        {"action": "set_cells", "ref": f"sheet/{SHEET}", "cells": {"B2": f"{mark}待定"}},
        {"action": "append_rows", "ref": f"sheet/{SHEET}", "rows": [[7, f"{mark}待定"]]},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {f"{mark}名字": "丙"}},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {"说明": f"丙\n{mark}丁"}},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {"标签": [f"{mark}重要"]}},
    ):
        result = await change(turn, **args)
        assert "holds characters that cannot be shown." in result.error, args
    assert office(turn).asked == []
    await turn.world.quiet()


async def test_half_a_character_is_not_written(turn: Turn) -> None:
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="前\ud83d后")
    assert "text holds half a character." in result.error


async def test_letters_and_emoji_made_of_several_marks_are_written(turn: Turn) -> None:
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    text = f"一家 {family} \u2764\ufe0f\tcafe\u0301 \u0915\u094d\u200d\u0937"
    text += " 1\ufe0f\u20e3 \u2764\ufe0f\u200d\U0001f525 \U0001f469\U0001f3fd\u200d\U0001f4bb"
    text += " \u263a\ufe0e \u2194\ufe0f \u2139\ufe0f"
    text += " e" + "\u0301" * 5  # as many marks as some writing has upon one letter
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text=text)
    assert shown[-1] == "> " + text
    await answers(turn.world)
    assert office(turn).wrote[0].body["children"] == [added(text)]


async def test_letters_from_right_to_left_do_not_turn_the_line_around(turn: Turn) -> None:
    """Which of two is there now and which is new must not depend on what they say."""
    office(turn).values[1][1] = "שלום"
    new = "می\u200cخواهم 12"
    shown = await proposed(turn, action="set_cells", ref=f"sheet/{SHEET}", cells={"B2": new})
    assert shown[5] == f"> B2：「\u2068שלום\u2069」 → 「\u2068{new}\u2069」"
    await answers(turn.world)
    assert office(turn).wrote[0].body["valueRanges"][0]["values"] == [[new]]  # as it was given
    await turn.asks("还有文档")
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text=f"abc\n{new}")
    assert shown[-2:] == ["> abc", f"> \u2068{new}\u2069"]


@pytest.mark.parametrize("blank", [" " * 9, "\u3000" * 9, "\xa0" * 9, "\t\t\t", " \u2003" * 5])
async def test_a_long_stretch_of_blank_is_not_written(turn: Turn, blank: str) -> None:
    """It pushes what comes after it out of sight, or onto a line that looks like another."""
    for args in (
        {"action": "append_text", "ref": f"docx/{DOC}", "text": f"前{blank}后"},
        {"action": "replace_text", "ref": f"docx/{DOC}", "old": "一百万", "new": f"两{blank}百万"},
        {"action": "set_cells", "ref": f"sheet/{SHEET}", "cells": {"B2": f"待{blank}定"}},
        {"action": "add_record", "ref": f"bitable/{BASE}", "fields": {"名字": f"丙{blank}丁"}},
    ):
        result = await change(turn, **args)
        assert "holds more than 8 spaces in a row." in result.error, args
    assert office(turn).asked == []
    text = "前" + " " * 8 + "后\t\t末"  # as much as is taken
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text=text)
    assert shown[-1] == "> " + text


@pytest.mark.parametrize(
    "args",
    [
        {"action": "append_text", "ref": f"docx/{DOC}", "text": "\U0001f600" * 4000},
        {
            "action": "set_cells",
            "ref": f"sheet/{SHEET}",
            "sheet": "二月",
            "cells": {f"A{n}": "字" * 1000 for n in range(1, 7)},
        },
        {  # few bytes, and still more letters than anybody reads before saying yes
            "action": "set_cells",
            "ref": f"sheet/{SHEET}",
            "sheet": "二月",
            "cells": {f"A{n}": "x" * 1000 for n in range(1, 7)},
        },
    ],
)
async def test_more_than_a_notice_can_show_is_not_offered(turn: Turn, args) -> None:
    result = await change(turn, **args)
    assert result.error == docschange._TOO_MUCH
    await turn.world.quiet()
    await nothing_waits(turn.world)


async def test_the_record_of_the_chat_keeps_none_of_the_words(turn: Turn) -> None:
    await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="两百万")
    await answers(turn.world)
    rows = turn.world.rows()
    assert [(row["text"], row.get("program")) for row in rows[-3:]] == [
        (clouddocs._CHANGE_KEPT, True),
        ("确认修改", None),
        ("改好了：文档里的那一处已经改掉。", True),
    ]
    assert rows[-2]["consumed"] is True  # her yes is for the program: no AI is shown it
    kept = json.dumps(rows, ensure_ascii=False)
    for words in ("一百万", "两百万", "季度计划", "目标是"):
        assert words not in kept


# ── the person's answer ─────────────────────────────────────────────


def test_the_ai_is_told_that_no_time_ends_the_waiting() -> None:
    assert "however long they take" in docschange._PROPOSED
    assert "minutes" not in docschange._PROPOSED


@pytest.mark.parametrize("after", LONG)
async def test_without_an_answer_nothing_is_changed_and_it_goes_on_waiting(
    turn: Turn, after: float
) -> None:
    """No clock drops it, and none makes it."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    world.now.at += after
    assert office(turn).wrote == [] and SENDER in world.desk._waiting
    assert world.desk.holds(CID)
    out = await ai_sends(world)  # so the chat is still the program's
    assert (out.sent, out.category) == (False, "change_waiting")
    await world.quiet()


@pytest.mark.parametrize("after", LONG)
async def test_her_yes_makes_it_however_long_she_took(turn: Turn, after: float) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    if after > 7200.0 - 300.0:  # her token of the time of the notice is past its time
        turn.world.auth.refreshes.append(pair(2, ("offline_access", *WRITE_SCOPES)))
        office(turn).taken = {SECOND}
    assert await answers(turn.world, after=after) == "改好了：文档末尾加上了 1 段。"
    assert [one.body["children"] for one in office(turn).wrote] == [[added("新的一段")]]
    await nothing_waits(turn.world)  # once


@pytest.mark.parametrize("after", LONG)
async def test_her_no_is_no_however_long_she_took(turn: Turn, after: float) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert await answers(turn.world, "取消修改", after=after) == "好的，不改了。"
    await nothing_waits(turn.world)
    assert office(turn).wrote == [] and turn.world.auth.refreshed_with == []


@pytest.mark.parametrize("action", ["set_cells", "append_text"])
async def test_a_yes_hours_later_is_made_with_a_token_of_that_hour(turn: Turn, action: str) -> None:
    """The token is asked for when she says yes, never kept from the time of the
    notice: that one is past its two hours, and Feishu takes it no more."""
    args, end = WRITES[action]
    await proposed(turn, action=action, **args)
    read = len(office(turn).asked)
    office(turn).taken = {SECOND}
    turn.world.auth.refreshes.append(pair(2, ("offline_access", *WRITE_SCOPES)))
    assert (await answers(turn.world, after=3 * 3600.0)).startswith("改好了")
    tokens = {request.headers["authorization"] for request in office(turn).asked[read:]}
    assert tokens == {f"Bearer {SECOND}"}  # the look before it, and the change
    assert len(changing(office(turn), end)) == 1
    assert len(turn.world.auth.refreshed_with) == 1


async def test_a_yes_after_her_grant_ran_out_changes_nothing(turn: Turn) -> None:
    """A week without use, and Feishu lets no renewal be had: she agrees anew."""
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    read = len(office(turn).asked)
    assert await answers(turn.world, after=8 * 86400.0) == clouddocs._NO_GRANT_NOW
    assert office(turn).wrote == [] and len(office(turn).asked) == read
    assert turn.world.desk._waiting == {}  # one answer, one change: whatever comes of it


async def test_what_waited_when_the_program_ended_is_gone(turn: Turn) -> None:
    """It is kept in the process alone. Her late yes is told that nothing waits."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    api = world.desk.api
    ended = world.desk
    await ended.close()  # as the hub does when it is closed
    assert ended._waiting == {} and not ended.holds(CID)  # closing let go of it
    world.desk = world.hub.docs = clouddocs.Desk(
        world.hub, auth_factory=lambda creds: world.auth, api=api, now=world.now
    )
    await nothing_waits(world)
    assert office(turn).wrote == []


async def test_what_waits_is_kept_while_the_app_stays_the_same(turn: Turn) -> None:
    """The hub that connects anew with the same app and secret has the same desk:
    only another app, or the end of the process, lets go of what waits."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    world.hub.creds = Credentials(APP, SECRET)  # as update_credentials does on a restart
    assert world.desk.holds(CID)
    assert await answers(world) == "改好了：文档末尾加上了 1 段。"
    assert len(office(turn).wrote) == 1


async def test_no_is_no(turn: Turn) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert await answers(turn.world, "取消修改", after=0.0) == "好的，不改了。"
    await nothing_waits(turn.world)
    assert office(turn).wrote == []


async def test_a_yes_at_once_is_not_taken_they_have_not_read_it(turn: Turn) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    said = await answers(turn.world, after=2.9)
    assert said == TOO_SOON
    assert office(turn).wrote == []
    assert await answers(turn.world, after=0.2) == "改好了：文档末尾加上了 1 段。"
    assert len(office(turn).wrote) == 1


async def test_a_yes_written_before_the_notice_was_there_is_not_taken(
    turn: Turn, monkeypatch
) -> None:
    """By Feishu's own times: a message may arrive late, and after one written later."""
    world = turn.world
    send = world.api.send

    async def stamped(*args, **more):
        return {**await send(*args, **more), "create_time": "1700000100000"}

    monkeypatch.setattr(world.api, "send", stamped)
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    world.now.at += 60.0  # long after the notice, by this machine's clock
    for written in ("1700000040000", "1700000102999"):
        await says_as(world, "确认修改", create_time=written)
        assert await world.told() == TOO_SOON
        assert office(turn).wrote == []
    await says_as(world, "确认修改", create_time="1700000103000")
    assert await world.told() == "改好了：文档末尾加上了 1 段。"


def shown_as(world: World) -> str:
    """Feishu's id of the notice that waits for Alice's answer."""
    notice_id = world.desk._waiting[SENDER].notice
    assert notice_id.startswith("om_")
    return notice_id


@pytest.mark.parametrize(
    ("words", "says"), [("确认修改", "改好了"), ("取消修改", "好的，不改了。")]
)
async def test_an_answer_that_quotes_the_notice_is_one(turn: Turn, words, says) -> None:
    """Many answer a message by replying to it."""
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    notice_id = shown_as(turn.world)
    turn.world.now.at += 10.0
    await says_as(turn.world, words, parent_id=notice_id, root_id=notice_id)
    assert (await turn.world.told()).startswith(says)
    assert turn.world.rows()[-2]["consumed"] is True
    assert len(office(turn).wrote) == (words == "确认修改")


@pytest.mark.parametrize(
    "quoting",
    [
        {"parent_id": "om_in00000001"},  # something she wrote earlier
        {"parent_id": "om_older0000001", "root_id": "om_older0000001"},  # an older notice, say
        {"parent_id": NOTICE, "root_id": "om_root00000001"},  # within a thread
        {"root_id": NOTICE},
    ],
)
async def test_a_yes_that_quotes_anything_else_is_none(turn: Turn, quoting) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    notice_id = shown_as(turn.world)
    quoting = {name: notice_id if of == NOTICE else of for name, of in quoting.items()}
    turn.world.now.at += 10.0
    await says_as(turn.world, "确认修改", **quoting)
    assert await turn.world.told() == ELSEWHERE  # and that ends the waiting
    assert turn.world.rows()[-2]["consumed"] is True  # the program's to answer: no AI sees it
    await nothing_waits(turn.world)
    assert office(turn).wrote == []


async def test_a_no_that_quotes_anything_else_ends_it_as_well(turn: Turn) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    await says_as(turn.world, "取消修改", parent_id="om_in00000001")
    assert await turn.world.told() == ELSEWHERE
    assert turn.world.rows()[-2]["consumed"] is True
    await nothing_waits(turn.world)
    assert office(turn).wrote == []


async def test_quoting_something_while_nothing_waits(turn: Turn) -> None:
    """Who allowed changes is answered by the program then too, not by an AI."""
    for words in ("确认修改", "取消修改"):
        await says_as(turn.world, words, parent_id="om_older0000001")
        assert await turn.world.told() == NOTHING
        assert turn.world.rows()[-2]["consumed"] is True
    await turn.world.quiet()


async def test_who_did_not_allow_changes_quotes_as_they_like(world: World, monkeypatch) -> None:
    a_turn(world, monkeypatch)
    await says_as(world, "确认修改", parent_id="om_older0000001")
    await world.quiet()
    assert world.rows()[-1].get("consumed") is None


async def test_one_yes_makes_one_change(turn: Turn) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert (await answers(turn.world)).startswith("改好了")
    await nothing_waits(turn.world)
    assert len(office(turn).wrote) == 1


@pytest.mark.parametrize("text", ["确认修改吗", "好的，确认修改", "不要确认修改", "确认", "等一下"])
async def test_anything_else_they_write_drops_it(turn: Turn, text: str) -> None:
    """A yes is the whole message, and the very next one after the notice: so it is
    never a yes to something that came between."""
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert await answers(turn.world, text, after=1.0) == VOID
    hers = turn.world.rows()[-2]
    assert (hers["text"], hers.get("consumed")) == (text, None)  # the AI is shown it
    await nothing_waits(turn.world)
    assert office(turn).wrote == [] and turn.world.desk._waiting == {}


async def test_a_word_for_the_program_is_something_else_too(turn: Turn) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    await turn.world.says("文档授权状态")
    said = {await turn.world.told(), await turn.world.told()}
    assert VOID in said and any("你已经授权" in text for text in said)
    await nothing_waits(turn.world)
    assert office(turn).wrote == []


@pytest.mark.parametrize("after", LONG)
async def test_something_else_drops_it_however_long_it_waited(turn: Turn, after: float) -> None:
    """So that no notice is left standing as if it still waited."""
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert await answers(turn.world, "等一下", after=after) == VOID
    await nothing_waits(turn.world)  # said once
    assert office(turn).wrote == []


@pytest.mark.parametrize("breaks", ["append", "_remember_mention_names", "_to_store_record"])
async def test_what_she_wrote_counts_also_when_it_was_not_kept(
    turn: Turn, monkeypatch, breaks: str
) -> None:
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    whose = world.store if breaks == "append" else world.hub
    as_it_was = getattr(whose, breaks)

    def full(*args, **more):
        if any(isinstance(one, dict) and one.get("text") == "等一下" for one in args):
            raise OSError("no room")
        return as_it_was(*args, **more)

    monkeypatch.setattr(whose, breaks, full)
    with contextlib.suppress(OSError):
        await world.says("等一下")
    assert await world.told() == VOID
    await nothing_waits(world)
    assert office(turn).wrote == []


async def test_only_their_own_private_chat_answers(turn: Turn) -> None:
    world = turn.world
    world.settings.allow_chat(CHAT)
    world.settings.allow_user(OTHER)
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    await is_speech(world, cid="group:" + CHAT, chat_type="group", mention_bot=True)
    await is_speech(world, cid="p2p:" + OTHER, sender=OTHER)
    await is_speech(world, cid="group:" + CHAT, chat_type="group", mention_bot=True, sender=OTHER)
    assert office(turn).wrote == []
    assert (await answers(world)).startswith("改好了")


async def test_a_yes_to_nothing_is_answered_by_the_program_not_by_an_ai(turn: Turn) -> None:
    """An AI can write something that looks like a notice. The yes to it is shown
    to no AI: nothing was changed, and she is told so."""
    await nothing_waits(turn.world)
    await nothing_waits(turn.world, "取消修改")


async def test_who_did_not_allow_changes_just_says_these_words(world: World, monkeypatch) -> None:
    turn = a_turn(world, monkeypatch)
    await is_speech(world)  # allowed nothing
    await turn.agreed()  # to looking
    await is_speech(world)
    await is_speech(world, "取消修改")


async def test_switched_off_they_are_words_like_any_other(turn: Turn) -> None:
    save_settings(DocsSettings(enabled=False))
    await is_speech(turn.world)
    await is_speech(turn.world, "取消修改")


# ── while it waits, the chat is the program's ───────────────────────


def ai_sends(world: World, msg_type: str = "text", content: str | None = None):
    """Something an AI sends into Alice's chat: not the program's."""
    if content is None:
        content = json.dumps({"text": HEAD + "\n回「确认修改」"}, ensure_ascii=False)
    return world.hub.send(CID, msg_type, content)


async def test_while_a_change_waits_no_ai_writes_into_the_chat(turn: Turn) -> None:
    """What an AI sent after the notice could pass for it, or for a newer one."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    rows = len(world.rows())
    for msg_type, content in (
        ("text", None),
        ("image", '{"image_key":"img_v2_0001"}'),
        ("post", json.dumps({"zh_cn": {"content": [[{"tag": "text", "text": HEAD}]]}})),
    ):
        out = await ai_sends(world, msg_type, content)
        assert (out.sent, out.category, out.reason) == (False, "change_waiting", clouddocs.HELD)
    await world.quiet()
    assert len(world.rows()) == rows  # nor is anything of it kept
    assert await answers(world) == "改好了：文档末尾加上了 1 段。"
    assert (await ai_sends(world)).sent  # after her answer it is a chat again
    world.heard += 1
    await world.quiet()


@pytest.mark.parametrize("how", ["no", "something else"])
async def test_once_nothing_waits_the_ai_writes_again(turn: Turn, how: str) -> None:
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    if how == "no":
        await answers(world, "取消修改")
    else:
        assert await answers(world, "等一下") == VOID
    assert (await ai_sends(world)).sent
    world.heard += 1
    await world.quiet()


async def test_while_the_notice_is_on_its_way_no_ai_writes_either(turn: Turn, monkeypatch) -> None:
    world = turn.world
    reached, go = slowly(world, monkeypatch, "post")
    proposing = asyncio.ensure_future(
        change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    )
    await asyncio.wait_for(reached.wait(), 5)
    out = await ai_sends(world)
    assert (out.sent, out.category) == (False, "change_waiting")
    go.set()
    assert (await proposing).output == docschange._PROPOSED
    notice(world)
    await world.quiet()  # the notice, and nothing after it


async def test_what_an_ai_was_sending_is_out_before_the_notice(turn: Turn, monkeypatch) -> None:
    """And what stood in line behind that comes to its turn too late."""
    world = turn.world
    reached, go = slowly(world, monkeypatch, "text")
    sending = asyncio.ensure_future(ai_sends(world))
    await asyncio.wait_for(reached.wait(), 5)
    next_in_line = asyncio.ensure_future(ai_sends(world))
    proposing = asyncio.ensure_future(
        change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    )
    for _ in range(30):
        await asyncio.sleep(0.01)
    assert not proposing.done() and not next_in_line.done()
    assert len(world.api.sent) == world.heard  # the notice waits
    go.set()
    assert (await sending).sent
    late = await next_in_line
    assert (late.sent, late.category) == (False, "change_waiting")
    assert (await proposing).output == docschange._PROPOSED
    assert [sent["msg_type"] for sent in world.api.sent[world.heard :]] == ["text", "post"]
    world.heard += 1
    notice(world)
    await world.quiet()


async def test_another_chat_is_not_held(turn: Turn) -> None:
    world = turn.world
    world.settings.allow_user(OTHER)
    await world.says("你好", sender=OTHER)
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    out = await world.hub.send("p2p:" + OTHER, "text", json.dumps({"text": "你好"}))
    assert out.sent


# ── one change at a time ────────────────────────────────────────────


async def test_a_second_change_in_the_same_turn_is_refused_before_anything_is_read(
    turn: Turn,
) -> None:
    await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="两百万")
    read = len(office(turn).asked)
    for args in (
        {"action": "replace_text", "ref": f"docx/{DOC}", "old": "一百万", "new": "九百万"},
        {"action": "new_document", "title": "别的"},
        {"action": "nothing"},
    ):
        result = await change(turn, **args)
        assert result.error.startswith("NOT DONE: a change is already waiting for this person")
    assert len(office(turn).asked) == read
    await turn.world.quiet()  # what they are about to confirm is not swapped
    assert await answers(turn.world) == "改好了：文档里的那一处已经改掉。"
    assert office(turn).wrote[0].body["update_text_elements"]["elements"][1]["text_run"] == {
        "content": "两百万",
        "text_element_style": {"bold": True},
    }


@pytest.mark.parametrize("after", LONG)
async def test_no_other_change_takes_the_place_of_one_that_waits_however_long(
    turn: Turn, after: float
) -> None:
    """It is refused as one that waits, before anything is read: the first is still
    the one her yes would make."""
    await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="两百万")
    read = len(office(turn).asked)
    turn.world.now.at += after
    result = await change(
        turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="九百万"
    )
    assert result.error.startswith("NOT DONE: a change is already waiting for this person")
    assert len(office(turn).asked) == read and SENDER in turn.world.desk._waiting
    await turn.world.quiet()


async def test_the_desk_keeps_to_one_change_whoever_asks_it(turn: Turn) -> None:
    """Also when the first was shown while the second was being read for."""
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")

    async def make(api, token) -> str:
        raise AssertionError("this one was never shown")

    with pytest.raises(DocsRefused) as refused:
        await turn.world.desk.propose(CID, Change("别的", make))
    assert refused.value.why == "waiting"
    await turn.world.quiet()
    assert await answers(turn.world) == "改好了：文档末尾加上了 1 段。"


async def test_no_other_change_takes_its_place_even_after_she_wrote_again(turn: Turn) -> None:
    """What she wrote dropped the first one; the next is a notice of its own, and
    a yes is to that one alone."""
    await proposed(turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="两百万")
    await turn.asks("不对，改成三百万")
    assert await turn.world.told() == VOID
    shown = await proposed(
        turn, action="replace_text", ref=f"docx/{DOC}", old="一百万", new="三百万"
    )
    assert shown[:2] == DOCUMENT and "> 三百万" in shown and "> 两百万" not in shown
    assert await answers(turn.world) == "改好了：文档里的那一处已经改掉。"
    (wrote,) = office(turn).wrote  # the second one, and only that
    assert wrote.body["update_text_elements"]["elements"][1]["text_run"]["content"] == "三百万"
    await nothing_waits(turn.world)


@pytest.mark.parametrize("how", ["yes", "no", "quoted something else"])
async def test_one_notice_for_what_she_wrote(turn: Turn, how: str) -> None:
    """Whatever became of it, the next is shown only after she wrote again, and by
    then she was told what became of this one. So an AI puts no notice upon
    another, nor many of them into her chat."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    if how == "yes":
        assert (await answers(world)).startswith("改好了")
    elif how == "no":
        assert await answers(world, "取消修改") == "好的，不改了。"
    else:
        await says_as(world, "确认修改", parent_id="om_older0000001")
        assert await world.told() == ELSEWHERE
    read = len(office(turn).asked)
    for _ in range(2):
        result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
        assert result.error.startswith(SHOWN)
    assert len(office(turn).asked) == read  # nor was anything read for it
    await world.quiet()
    await turn.asks("再加一段")
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert shown[:2] == DOCUMENT and shown[-1] == "> 另一段"
    assert await answers(world) == "改好了：文档末尾加上了 1 段。"
    assert office(turn).wrote[-1].body["children"] == [added("另一段")]


@pytest.mark.parametrize(
    ("first", "told"), [("", VOID), ("确认修改", "改好了：文档末尾加上了 1 段。")]
)
async def test_what_became_of_the_last_one_stands_above_the_next_notice(
    turn: Turn, monkeypatch, first: str, told: str
) -> None:
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    reached, go = slowly(world, monkeypatch, "text")
    if first:  # her answer, and while she is being told what came of it she writes on
        world.now.at += 10.0
        await world.says(first)
        await asyncio.wait_for(reached.wait(), 5)
    await turn.asks("不对，换一段")
    await asyncio.wait_for(reached.wait(), 5)  # she is being told that it is off
    proposing = asyncio.ensure_future(
        change(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    )
    for _ in range(30):
        await asyncio.sleep(0.01)
    assert not proposing.done() and len(world.api.sent) == world.heard
    go.set()
    assert (await proposing).output == docschange._PROPOSED
    assert await world.told() == told
    assert notice(world)[-1] == "> 另一段"


async def test_what_she_wrote_while_the_notice_was_on_its_way_was_not_about_it(
    turn: Turn, monkeypatch
) -> None:
    """It does not make room for the next one: she had not seen this one."""
    world = turn.world
    reached, go = slowly(world, monkeypatch, "post")
    proposing = asyncio.ensure_future(
        change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    )
    await asyncio.wait_for(reached.wait(), 5)
    await turn.asks("在吗")
    go.set()
    assert (await proposing).output == docschange._PROPOSED
    notice(world)
    assert SENDER in world.desk._noticed  # what she wrote before it did not take that off
    assert await answers(world, "取消修改") == "好的，不改了。"  # so that no change waits
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert result.error.startswith(SHOWN)
    await world.quiet()


@pytest.mark.parametrize(("later", "told"), [(0.0, VOID), (301.0, VOID), (86400.0, VOID)])
async def test_until_she_was_told_that_it_is_off_the_chat_stays_the_program_s(
    turn: Turn, monkeypatch, later: float, told: str
) -> None:
    """"The one above" is the notice: nothing of an AI's comes between."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    world.now.at += later
    reached, go = slowly(world, monkeypatch, "text")
    await turn.asks("等一下")
    await asyncio.wait_for(reached.wait(), 5)  # she is being told that it is off
    assert world.desk._waiting == {}
    for msg_type in ("text", "image", "post"):
        out = await asyncio.wait_for(ai_sends(world, msg_type), 5)
        assert (out.sent, out.category) == (False, "change_waiting")
    go.set()
    assert await world.told() == told
    await world.quiet()
    assert world.desk._telling == {}
    assert (await ai_sends(world)).sent
    world.heard += 1


async def test_that_line_comes_first_also_when_the_next_notice_stood_in_line(turn: Turn) -> None:
    """Whoever got to the person's lock first: what became of the last one is said
    before the next is shown."""
    world = turn.world
    lock = world.desk._lock(SENDER)
    await lock.acquire()  # something of hers is being carried out
    proposing = asyncio.ensure_future(
        change(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    )
    for _ in range(500):
        if lock._waiters:
            break
        await asyncio.sleep(0.01)
    assert lock._waiters and not proposing.done()  # it stands in line

    async def make(api, token) -> str:
        return "改好了。"

    now = world.now()
    world.desk._waiting[SENDER] = clouddocs._Waiting(Change("> 别的", make, None), now, 0.0, "")
    world.desk.said_else(CID)  # she wrote on: that one is off, and she is to be told
    lock.release()
    assert (await proposing).output == docschange._PROPOSED
    assert await world.told() == VOID
    assert notice(world)[-1] == "> 另一段"
    await world.quiet()


async def test_a_line_that_was_never_said_holds_no_notice_back(turn: Turn) -> None:
    """Stopped before it began, it has not taken itself off the desk."""
    world = turn.world
    stopped = asyncio.ensure_future(asyncio.sleep(60))
    stopped.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await stopped
    world.desk._telling[SENDER] = stopped
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert shown[-1] == "> 另一段" and world.desk._telling == {}


async def shown_by_the_desk(turn: Turn, make, still_so=None) -> None:
    """A change that is none of the tool's waits for Alice's yes."""
    await turn.world.desk.propose(CID, Change("> 别的", make, still_so))
    assert notice(turn.world) == ["> 别的"]


async def test_until_she_was_told_what_came_of_it_the_chat_stays_the_program_s(turn: Turn) -> None:
    world = turn.world
    reached, go = asyncio.Event(), asyncio.Event()

    async def make(api, token) -> str:
        reached.set()
        await go.wait()
        return "改好了。"

    await shown_by_the_desk(turn, make)
    world.now.at += 10.0
    await world.says("确认修改")
    await asyncio.wait_for(reached.wait(), 5)  # Feishu is being asked to change it
    assert world.desk._waiting == {}
    out = await ai_sends(world)
    assert (out.sent, out.category) == (False, "change_waiting")
    go.set()
    assert await world.told() == "改好了。"
    await world.quiet()
    assert (await ai_sends(world)).sent
    world.heard += 1


@pytest.mark.parametrize(
    ("breaks", "says"),
    [("make", clouddocs._CHANGE_UNSURE), ("still_so", clouddocs._NOT_CHANGED_OTHER)],
)
async def test_a_change_that_breaks_off_in_the_middle(turn: Turn, breaks: str, says: str) -> None:
    """Once the request was on its way nobody knows; before that nothing was changed."""

    async def make(api, token) -> str:
        if breaks == "make":
            raise RuntimeError("broke")
        return "改好了。"

    async def still_so(api, token) -> bool:
        if breaks == "still_so":
            raise RuntimeError("broke")
        return True

    await shown_by_the_desk(turn, make, still_so)
    assert await answers(turn.world) == says
    await nothing_waits(turn.world)


async def test_a_notice_that_cannot_be_sent_leaves_nothing_waiting(turn: Turn) -> None:
    turn.world.api.send_error = RuntimeError("down")
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert result.error.startswith("NOT DONE: the notice could not be sent to the person")
    turn.world.api.send_error = None
    assert turn.world.desk._waiting == {}
    again = await change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert again.error.startswith(SHOWN)  # it may have arrived all the same
    await nothing_waits(turn.world)
    assert office(turn).wrote == []
    await turn.asks("再试一次")
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")


# ── what was shown must still be so ─────────────────────────────────


def another_paragraph(o: Office) -> None:
    o.block(TARGET)["text"]["elements"][1] = run("一百万", bold=True, italic=True)


CHANGES = {
    "replace_text": {"ref": f"docx/{DOC}", "old": "一百万", "new": "两百万"},
    "set_cells": {"ref": f"sheet/{SHEET}", "cells": {"B2": 20, "A3": "丙"}},
    "set_record": {"ref": f"bitable/{BASE}", "record": "recBBBBBBBB", "fields": {"名字": "乙二"}},
}


@pytest.mark.parametrize(
    ("action", "meanwhile"),
    [
        ("replace_text", lambda o: o.block(TARGET)["text"]["elements"].append(run("左右"))),
        ("replace_text", another_paragraph),  # the same words, looking different
        ("replace_text", lambda o: o.block(TARGET)["text"]["elements"].append({"equation": {}})),
        ("set_cells", lambda o: o.values[1].__setitem__(1, 13)),
        ("set_cells", lambda o: o.values[2].__setitem__(0, "")),
        ("set_cells", lambda o: o.formulas.update({(2, 2): "=A1"})),
        ("set_record", lambda o: o.records[1]["fields"].update({"名字": "乙三"})),
        ("set_record", lambda o: o.records[1]["fields"].pop("名字")),
    ],
)
async def test_changed_by_somebody_meanwhile_it_is_left_alone(
    turn: Turn, action, meanwhile
) -> None:
    await proposed(turn, action=action, **CHANGES[action])
    meanwhile(office(turn))
    said = await answers(turn.world)
    assert said == (
        "没有改：在你确认之前，要改的那部分内容已经变了（可能有人刚改过）。"
        "请让我重新看一遍再改。"
    )
    assert office(turn).wrote == []
    await nothing_waits(turn.world)  # shown anew, or not at all


@pytest.mark.parametrize(
    ("action", "meanwhile"),
    [
        ("replace_text", lambda o: o.block(FIRST_LINE)["text"]["elements"].append(run("！"))),
        ("set_cells", lambda o: o.values[0].__setitem__(0, "名字")),
        ("set_record", lambda o: o.records[1]["fields"].update({"备注": "新客户"})),
    ],
)
async def test_what_changed_elsewhere_does_not_hold_it_up(turn: Turn, action, meanwhile) -> None:
    await proposed(turn, action=action, **CHANGES[action])
    meanwhile(office(turn))
    assert (await answers(turn.world)).startswith("改好了")
    assert len(office(turn).wrote) == 1


async def test_gone_meanwhile_it_is_said_so(turn: Turn) -> None:
    await proposed(turn, action="set_record", **CHANGES["set_record"])
    del office(turn).records[1]
    assert await answers(turn.world) == "没有改：飞书里找不到它了（可能被删了）。"
    assert office(turn).wrote == []


# ── what Feishu does with the change ────────────────────────────────

WRITES = {
    "append_text": ({"ref": f"docx/{DOC}", "text": "新的一段"}, "/children"),
    "replace_text": (CHANGES["replace_text"], f"/blocks/{TARGET}"),
    "new_document": ({"title": "会议纪要"}, "/docx/v1/documents"),
    "set_cells": (CHANGES["set_cells"], "/values_batch_update"),
    "append_rows": ({"ref": f"sheet/{SHEET}", "rows": [["丙"]]}, "/values_append"),
    "add_record": ({"ref": f"bitable/{BASE}", "fields": {"名字": "丙"}}, "/records"),
    "set_record": (CHANGES["set_record"], "/records/recBBBBBBBB"),
}


def changing(o: Office, end: str) -> list[httpx.Request]:
    return [request for request in o.to(end) if request.method != "GET"]


@pytest.mark.parametrize("action", ACTIONS)
async def test_a_change_feishu_does_not_answer_is_not_sent_again(turn: Turn, action: str) -> None:
    args, end = WRITES[action]
    await proposed(turn, action=action, **args)
    # the request went out, and nobody knows what became of it
    office(turn).meanwhile = lambda path: (
        office(turn).silent.add(end)
        if path.endswith(end) and office(turn).request.method != "GET"
        else None
    )
    said = await answers(turn.world)
    assert said == "飞书没有回应，不确定改成了没有。请打开看一下；没改的话，再跟我说一遍。"
    assert len(changing(office(turn), end)) == 1
    await nothing_waits(turn.world)
    assert len(changing(office(turn), end)) == 1


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (no(1770032, 403), "没有改：你在飞书里没有编辑它的权限。"),
        (no(1254302, 403), "没有改：你在飞书里没有编辑它的权限。"),
        (no(1310249, 404), "没有改：飞书里找不到它了（可能被删了）。"),
        (no(99991672), "没有改：机器人的飞书应用还没开通这项权限，请告诉管理员。"),
        (no(99991400, 429), "没有改：飞书说现在请求太多。过一会儿再跟我说一遍。"),
        (no(1254030), "没有改：内容太大，飞书不收。"),
        (no(90202), "没有改：飞书不接受这次修改（位置、名称或内容的格式不对）。"),
        (no(7, 418), clouddocs._NOT_CHANGED_OTHER),
        (no(0, 400), "没有改：飞书不接受这次修改（位置、名称或内容的格式不对）。"),
        # Feishu took it, and what it answered is no plain yes or no
        (httpx.Response(200, text="<html>"), clouddocs._CHANGE_UNSURE),
        (httpx.Response(200, json={"code": "0", "data": {}}), clouddocs._CHANGE_UNSURE),
        (httpx.Response(201, json={"code": 0, "data": {}}), clouddocs._CHANGE_UNSURE),
        (httpx.Response(204), clouddocs._CHANGE_UNSURE),
    ],
)
async def test_a_change_feishu_refuses_is_said_in_our_own_words(turn: Turn, answer, says) -> None:
    await proposed(turn, action="set_cells", **CHANGES["set_cells"])
    office(turn).fail["/values_batch_update"] = answer
    assert await answers(turn.world) == says
    assert "the server's own words" not in json.dumps(turn.world.rows(), ensure_ascii=False)
    assert len(office(turn).to("/values_batch_update")) == 1


async def test_a_token_feishu_turns_down_is_renewed_for_the_look_before_the_change(
    turn: Turn,
) -> None:
    await proposed(turn, action="set_cells", **CHANGES["set_cells"])
    read = len(office(turn).asked)
    office(turn).taken = {SECOND}
    turn.world.auth.refreshes.append(pair(2, ("offline_access", *WRITE_SCOPES)))
    assert await answers(turn.world) == "改好了：2 个格子已经改掉。"
    tokens = [request.headers["authorization"] for request in office(turn).asked[read:]]
    assert tokens == [f"Bearer {FIRST}", f"Bearer {SECOND}", f"Bearer {SECOND}"]
    assert len(office(turn).wrote) == 1


@pytest.mark.parametrize("action", ["set_cells", "append_text"])
async def test_the_change_itself_is_sent_once_whatever_feishu_says_of_the_token(
    turn: Turn, action: str
) -> None:
    args, end = WRITES[action]
    await proposed(turn, action=action, **args)
    office(turn).fail[end] = no(99991677, 401)
    turn.world.auth.refreshes.append(pair(2, ("offline_access", *WRITE_SCOPES)))
    said = await answers(turn.world)
    assert said == (
        "没有改：飞书不接受你的授权了。请发「取消文档授权」，再发「文档修改授权」，"
        "然后重新跟我说一遍。"
    )
    assert len(changing(office(turn), end)) == 1
    assert turn.world.auth.refreshed_with == []


async def test_a_grant_feishu_ended_meanwhile(turn: Turn) -> None:
    from kohaku_feishu.userauth import UserAuthError

    await proposed(turn, action="set_cells", **CHANGES["set_cells"])
    office(turn).taken = set()
    turn.world.auth.refreshes.append(UserAuthError("gone"))
    assert await answers(turn.world) == clouddocs._NO_GRANT_NOW
    assert office(turn).wrote == []


# ── the switch, the list, the grant ─────────────────────────────────


async def test_switched_off_before_the_answer_nothing_is_changed(turn: Turn) -> None:
    await proposed(turn, action="set_cells", **CHANGES["set_cells"])
    read = len(office(turn).asked)
    save_settings(DocsSettings(enabled=False))
    assert await answers(turn.world) == "管理员已经关掉了文档功能，这次没有改。"
    assert len(office(turn).asked) == read  # Feishu was not even asked
    save_settings(DocsSettings(enabled=True))
    await nothing_waits(turn.world)  # and switching it on again brings nothing back


async def test_switched_off_while_feishu_is_looked_at_once_more(turn: Turn) -> None:
    await proposed(turn, action="set_cells", **CHANGES["set_cells"])
    office(turn).meanwhile = lambda path: save_settings(DocsSettings(enabled=False))
    assert await answers(turn.world) == "管理员已经关掉了文档功能，这次没有改。"
    assert office(turn).rendered == ["Formula", "Formula"]  # it was looked at
    assert office(turn).wrote == []


async def test_taken_off_the_list_meanwhile(turn: Turn, monkeypatch) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    monkeypatch.setattr(turn.world.desk, "_allowed", lambda open_id: False)
    said = await answers(turn.world)
    assert said == "没有改成。请告诉管理员看一下 KohakuTerrarium 的日志。"
    assert office(turn).asked[-1].method == "GET" and office(turn).wrote == []


async def test_somebody_the_bot_no_longer_listens_to_changes_nothing(turn: Turn) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    turn.world.settings.disallow_user(SENDER)
    turn.world.now.at += 10.0
    await turn.world.says("确认修改")
    for _ in range(20):
        await turn.world.desk._lock(SENDER).acquire()
        turn.world.desk._lock(SENDER).release()
    assert office(turn).wrote == []


async def writes_unheard(world: World, monkeypatch, text: str = "等一下") -> None:
    """She writes while the list of who is answered cannot be read: nobody takes it in."""
    stored = len(world.rows())
    with monkeypatch.context() as meanwhile:
        meanwhile.setattr(world.hub, "_is_allowed", lambda record: False)
        meanwhile.setattr(world.hub, "_admit", lambda record: False)
        await world.says(text)
        await world.quiet()
    assert len(world.rows()) == stored


async def test_what_nobody_took_in_makes_no_room_for_a_notice(turn: Turn, monkeypatch) -> None:
    """Nobody answered her, so nothing stands below the notice: the next would stand
    right upon it. Nor is it for what she wrote: no AI was shown that. She is told
    what became of it when next she is heard, and until then the chat stays the
    program's."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    await writes_unheard(world, monkeypatch)
    assert world.desk._waiting == {}
    read = len(office(turn).asked)
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert result.error.startswith(SHOWN) and len(office(turn).asked) == read
    out = await ai_sends(world)
    assert (out.sent, out.category) == (False, "change_waiting")
    await writes_unheard(world, monkeypatch, "在吗")  # again: it is still owed
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert result.error.startswith(SHOWN)
    await turn.asks("那就再加一段")
    assert await world.told() == VOID
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert shown[-1] == "> 另一段"
    assert await answers(world) == "改好了：文档末尾加上了 1 段。"
    assert [one.body["children"] for one in office(turn).wrote] == [[added("另一段")]]


@pytest.mark.parametrize("later", [100.0, *LONG])
async def test_what_nobody_took_in_is_told_when_next_she_is_heard_however_late(
    turn: Turn, monkeypatch, later: float
) -> None:
    """Until then the chat stays the program's, as it would with the change still
    waiting: the notice stands last, and she was not told that it is off."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    await writes_unheard(world, monkeypatch)
    # of the change itself nothing is kept: only that she is owed a line
    assert world.desk._unsaid == {SENDER} and world.desk._waiting == {}
    world.now.at += later
    if later > 7200.0 - 300.0:  # her token is past its time by then: the next one is asked for
        world.auth.refreshes.append(pair(2, ("offline_access", *WRITE_SCOPES)))
        office(turn).taken = {SECOND}
    out = await ai_sends(world)
    assert (out.sent, out.category) == (False, "change_waiting")
    assert world.desk._unsaid == {SENDER}
    # a notice is for something she wrote and the program took in: there is none yet
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert result.error.startswith(SHOWN)
    await turn.asks("那就再加一段")
    assert await world.told() == VOID
    await world.quiet()
    assert world.desk._unsaid == set()
    assert (await ai_sends(world)).sent
    world.heard += 1
    shown = await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="另一段")
    assert shown[-1] == "> 另一段"


@pytest.mark.parametrize("how", ["forget", "forget_all", "close", "another app", "taken back"])
async def test_when_the_desk_lets_go_of_a_person_no_line_is_owed_them(
    turn: Turn, monkeypatch, how: str
) -> None:
    world, desk = turn.world, turn.world.desk
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    await writes_unheard(world, monkeypatch)
    assert SENDER in desk._unsaid and desk.holds(CID)
    if how == "forget":
        await desk.forget(SENDER)
    elif how == "forget_all":
        await desk.forget_all()
    elif how == "close":
        await desk.close()
    elif how == "taken back":
        await desk.obey(CID, clouddocs.TAKE_BACK)
        assert "已取消文档授权" in await world.told()
    else:
        from kohaku_feishu.credentials import Credentials

        world.hub.creds = Credentials("cli_secondapp1234", "another-secret-0001")
        desk.grants()
    assert desk._unsaid == set() and not desk.holds(CID)
    desk.said_else(CID)  # and when next she is heard, nothing is said about it
    await world.quiet()


async def test_a_yes_after_what_nobody_took_in_is_answered_and_settles_it(
    turn: Turn, monkeypatch
) -> None:
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    await writes_unheard(world, monkeypatch)
    await nothing_waits(world)  # a line of the program's stands below the notice now
    assert world.desk._unsaid == set() and office(turn).wrote == []
    assert (await ai_sends(world)).sent
    world.heard += 1
    await turn.asks("那就再加一段")
    await world.quiet()  # and nothing more is said about it


async def test_what_is_no_text_is_something_else_she_wrote_too(turn: Turn) -> None:
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    event = _event(sender=SENDER, message_id="om_in_sticker001")
    event["event"]["message"]["message_type"] = "sticker"
    event["event"]["message"]["content"] = json.dumps({"file_key": "file_v2_sticker"})
    await world.hub.on_event(event)
    assert await world.told() == VOID
    assert world.desk._waiting == {}
    await nothing_waits(world)
    assert office(turn).wrote == []


@pytest.mark.parametrize("begun", [True, False])
async def test_closing_leaves_nobody_being_told(turn: Turn, monkeypatch, begun: bool) -> None:
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    if begun:
        reached, _ = slowly(world, monkeypatch, "text")
        await turn.asks("等一下")
        await asyncio.wait_for(reached.wait(), 5)  # she is being told that it is off
    else:
        # stopped before it took its first step, the task clears nothing itself
        world.desk.said_else(CID)
    assert SENDER in world.desk._telling
    await world.desk.close()
    assert world.desk._telling == {} and world.desk._waiting == {}


@pytest.mark.parametrize("unheard", ["removed", "the list cannot be read"])
async def test_what_she_wrote_and_nobody_took_in_drops_it_too(
    turn: Turn, monkeypatch, unheard: str
) -> None:
    """It was written all the same: a later yes is not the next thing she wrote.
    Nobody answers her then; her yes, once she is heard again, is answered."""
    world = turn.world
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    stored = len(world.rows())
    with monkeypatch.context() as meanwhile:
        if unheard == "removed":
            world.settings.disallow_user(SENDER)
        else:
            meanwhile.setattr(world.hub, "_is_allowed", lambda record: False)
            meanwhile.setattr(world.hub, "_admit", lambda record: False)
        await world.says("等一下")
        await world.quiet()
    assert len(world.rows()) == stored and world.desk._waiting == {}
    world.settings.allow_user(SENDER)
    await nothing_waits(world)
    assert office(turn).wrote == []


async def test_a_grant_taken_back_takes_the_waiting_change_with_it(turn: Turn) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    # asked of the desk itself: whatever the hub made of her other words before
    await turn.world.desk.obey(CID, clouddocs.TAKE_BACK)
    assert "已取消文档授权" in await turn.world.told()
    assert turn.world.desk._waiting == {}
    await is_speech(turn.world)  # with no grant these are words like any other
    assert office(turn).wrote == []


@pytest.mark.parametrize("how", ["forget", "forget_all", "close", "another app"])
async def test_when_the_desk_lets_go_of_a_person_nothing_of_theirs_waits(turn: Turn, how) -> None:
    await proposed(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    desk = turn.world.desk
    if how == "forget":
        await desk.forget(SENDER)
    elif how == "forget_all":
        await desk.forget_all()
    elif how == "close":
        await desk.close()
    else:
        from kohaku_feishu.credentials import Credentials

        # the next message is her yes: it is no yes to what was meant for the other app
        turn.world.hub.creds = Credentials("cli_secondapp1234", "another-secret-0001")
        await is_speech(turn.world)
    assert desk._waiting == {} and office(turn).wrote == []


async def test_who_may_only_look_is_first_asked_to_allow_changes(world: World, monkeypatch) -> None:
    turn = a_turn(world, monkeypatch)
    await turn.agreed()  # to looking
    await turn.asks("帮我改一下那份东西")
    world.heard = len(world.api.sent)
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert result.error.startswith("NOT DONE: the person has not allowed this yet")
    text = await world.told()
    assert "要让我改你的飞书文档" in text and "你回「确认修改」才会真的改" in text
    assert text.endswith(world.auth.links[1].link)
    assert set(WRITE_SCOPES) <= set(world.auth.asked[-1])
    assert office(turn).asked == [] and world.desk._waiting == {}
    await world.quiet()


async def test_who_allowed_nothing_is_asked_for_both_at_once(world: World, monkeypatch) -> None:
    turn = a_turn(world, monkeypatch)
    await turn.asks("帮我改一下那份东西")
    result = await change(turn, action="new_document", title="会议纪要")
    assert result.error.startswith("NOT DONE: the person has not allowed this yet")
    assert "要让我改你的飞书文档" in await world.told()
    assert world.desk._waiting == {}


# ── whose turn it is ────────────────────────────────────────────────


async def test_a_turn_that_is_not_the_person_s_own_proposes_nothing(turn: Turn) -> None:
    turn.took.append(typed())  # the administrator wrote into KT's page meanwhile
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert result.error.startswith("NOT DONE: a person's documents are used only in a turn")
    turn.took.pop()
    turn.askers.end_turn()  # a turn that no message of theirs started
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert result.error.startswith("NOT DONE: a person's documents are used only in a turn")
    assert office(turn).asked == [] and turn.world.desk._waiting == {}
    await turn.world.quiet()


async def test_switched_off_nothing_is_proposed(turn: Turn) -> None:
    save_settings(DocsSettings(enabled=False))
    result = await change(turn, action="append_text", ref=f"docx/{DOC}", text="新的一段")
    assert "switched off" in result.error
    assert office(turn).asked == [] and turn.world.desk._waiting == {}
    await turn.world.quiet()


async def test_in_a_group_nothing_is_proposed(world: World, monkeypatch) -> None:
    world.settings.allow_chat(CHAT)
    turn = a_turn(world, monkeypatch)
    turn.cid = "group:" + CHAT
    result = await change(turn, action="new_document", title="会议纪要")
    assert result.error.startswith("NOT DONE") and world.desk._waiting == {}
    await world.quiet()
