# ruff: noqa: RUF001 -- the bot speaks Chinese (full-width punctuation)
"""The switch, the words for the program, and the desk that asks a person (``clouddocs``)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from kohaku_feishu import clouddocs
from kohaku_feishu.clouddocs import (
    READ_SCOPES,
    WRITE_SCOPES,
    Desk,
    DocsRefused,
    DocsSettings,
    command_of,
    load_settings,
    person_of,
    save_settings,
)
from kohaku_feishu.credentials import Credentials
from kohaku_feishu.grants import Grants
from kohaku_feishu.userauth import DeviceCode, UserAuth, UserAuthError
from kohaku_feishu.usertokens import TokensUnavailable, UserTokens
from tests.test_clouddocs_grants import FakeAuth, Now, pair
from tests.test_hub import APP, CHAT, SECRET, SENDER, FakeApi, _event, _make_hub

pytestmark = [pytest.mark.timeout(60)]

OTHER = "ou_other000001"
CID = "p2p:" + SENDER


class CountingApi(FakeApi):
    """Every message the bot sends gets an id of its own, as at Feishu."""

    async def send(self, *args, **kwargs):
        self.next_message_id = f"om_sent{len(self.sent) + 1:07d}"
        return await super().send(*args, **kwargs)


class PersonAuth(FakeAuth):
    """Feishu's side with a person in it: a link waits until the test answers it."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[DeviceCode] = []
        self.answers: dict[str, asyncio.Future] = {}
        self.ask_error: Exception | None = None

    async def ask(self, scopes) -> DeviceCode:
        self.asked.append(tuple(scopes))
        if self.ask_error is not None:
            raise self.ask_error
        n = len(self.links) + 1
        code = DeviceCode(
            f"DEVICE-{n:04d}-secret",
            "WXYZ-1234",
            f"https://accounts.example/verify?flow=FLOW-{n:04d}-secret",
            240.0,
            5.0,
        )
        self.links.append(code)
        self.answers[code.device_code] = asyncio.get_running_loop().create_future()
        return code

    async def wait(self, code: DeviceCode):
        return await self.answers[code.device_code]

    def answer(self, n: int, result, who: str | Exception = SENDER) -> None:
        """The ``n``th link is used: Feishu hands out ``result`` for ``who``."""
        future = self.answers[self.links[n - 1].device_code]
        if isinstance(result, Exception):
            future.set_exception(result)
        else:
            future.set_result(result)
            self.whos.append(who)


class World:
    def __init__(self, tmp_path: Path, *, enabled: bool = True) -> None:
        api = CountingApi(Credentials(APP, SECRET))
        self.hub, self.api, self.store, self.settings = _make_hub(tmp_path, api=api)
        self.settings.allow_user(SENDER)
        self.auth = PersonAuth()
        self.now = Now()
        self.desk = Desk(self.hub, auth_factory=lambda creds: self.auth, now=self.now)
        self.hub.docs = self.desk
        self.heard = 0  # how many of the bot's messages the test has read
        self.events = 0
        if not enabled:  # on is how it comes: nobody has set anything
            save_settings(DocsSettings(enabled=False))

    async def says(self, text: str, *, sender: str = SENDER, **event) -> None:
        self.events += 1
        await self.hub.on_event(
            _event(text=text, sender=sender, message_id=f"om_in{self.events:08d}", **event)
        )

    async def chats(self, sender: str = SENDER) -> None:
        """The person wrote to the bot: an AI's turn, and its tools, start from that."""
        await self.says("帮我看看我的飞书文档", sender=sender)

    async def told(self) -> str:
        """The next message the bot sent, once it is there."""
        for _ in range(500):
            if len(self.api.sent) > self.heard:
                self.heard += 1
                return json.loads(self.api.sent[self.heard - 1]["content"])["text"]
            await asyncio.sleep(0.01)
        raise AssertionError("the bot said nothing")

    async def quiet(self) -> None:
        """Nothing more is said: every task that can end has ended."""
        for _ in range(30):
            await asyncio.sleep(0.01)
        waiting = {asking.task for asking in self.desk._asking.values()}
        for _ in range(200):
            if all(job.done() for job in self.desk._jobs - waiting):
                break
            await asyncio.sleep(0.01)
        assert len(self.api.sent) == self.heard, "the bot said more than the test read"

    def rows(self, cid: str = CID) -> list[dict]:
        return self.store.range(cid, 0)

    async def agreed(self, n: int = 1, scopes=READ_SCOPES) -> str:
        """The person used link ``n``; returns what they were told."""
        self.auth.answer(n, pair(n, ("offline_access", *scopes)))
        return await self.told()

    def held(self, who: str = SENDER):
        return UserTokens(APP).get(who)


@pytest.fixture
async def world(tmp_path: Path):
    made = World(tmp_path)
    yield made
    await made.hub.close()


@pytest.fixture
async def off(tmp_path: Path):
    made = World(tmp_path, enabled=False)
    yield made
    await made.hub.close()


# ── the switch ──────────────────────────────────────────────────────


def test_the_feature_is_on_until_somebody_switches_it_off(safety: Path) -> None:
    assert load_settings() == DocsSettings(enabled=True)
    assert not (safety / "feishu-bot" / "clouddocs.json").exists()  # asking makes nothing
    save_settings(DocsSettings(enabled=False))
    assert load_settings().enabled is False
    assert json.loads((safety / "feishu-bot" / "clouddocs.json").read_text()) == {"enabled": False}
    save_settings(DocsSettings(enabled=True))
    assert load_settings().enabled is True
    left = [p.name for p in (safety / "feishu-bot").iterdir() if "clouddocs" in p.name]
    assert left == ["clouddocs.json"]  # and no half-written file beside it


def test_a_setting_that_cannot_be_opened_is_off() -> None:
    """One is there, and it may be one somebody switched off."""
    clouddocs.settings_path().mkdir(parents=True)  # a folder in its place
    assert load_settings().enabled is False


@pytest.mark.parametrize(
    "written",
    [
        b"",
        b"{",
        b"[]",
        b"{}",
        b"null",
        b'{"enabled": "true"}',
        b'{"enabled": 1}',
        b'{"on": true}',
        b"\xff\xfe",
    ],
)
def test_a_setting_that_cannot_be_understood_means_off(written: bytes) -> None:
    save_settings(DocsSettings(enabled=True))
    clouddocs.settings_path().write_bytes(written)
    assert load_settings().enabled is False


# ── the words ───────────────────────────────────────────────────────


def record(text: str, **more) -> dict:
    return {"type": "text", "text": text, "parent_id": "", "root_id": "", **more}


@pytest.mark.parametrize(
    "text, word",
    [
        ("文档授权", clouddocs.ASK),
        ("授权文档", clouddocs.ASK),
        ("文档修改授权", clouddocs.ASK_WRITE),
        ("取消文档授权", clouddocs.TAKE_BACK),
        ("文档授权状态", clouddocs.STATE),
        ("确认修改", clouddocs.CONFIRM),
        ("取消修改", clouddocs.CANCEL),
        ("  文档授权。 ", clouddocs.ASK),
        ("取消文档授权！\n", clouddocs.TAKE_BACK),
    ],
)
def test_a_word_for_the_program_is_that_word_and_no_more(text: str, word: str) -> None:
    assert command_of(record(text)) == word


@pytest.mark.parametrize(
    "text",
    [
        "",
        "文档",
        "帮我文档授权",
        "文档授权 吧",
        "请取消文档授权",
        "确认修改第二段",
        "docs",
        "文档授权?x",
    ],
)
def test_anything_longer_is_ordinary_speech(text: str) -> None:
    assert command_of(record(text)) == ""


def test_a_quote_or_another_kind_of_message_is_no_word() -> None:
    assert command_of(record("文档授权", parent_id="om_x")) == ""
    assert command_of(record("文档授权", root_id="om_x")) == ""
    assert command_of(record("文档授权", type="post")) == ""
    assert command_of({"text": "文档授权"}) == ""


@pytest.mark.parametrize(
    "cid, who",
    [
        ("p2p:ou_1", "ou_1"),
        ("group:oc_1", ""),
        ("p2p:", ""),
        ("ou_1", ""),
        ("", ""),
        (None, ""),
        ("P2P:ou_1", ""),
        ("p2p:a:b", "a:b"),
    ],
)
def test_only_a_private_chat_has_a_person(cid, who: str) -> None:
    assert person_of(cid) == who


def test_asking_to_change_asks_for_everything_reading_needs_too() -> None:
    assert set(READ_SCOPES) < set(WRITE_SCOPES)
    assert not any("delete" in scope or scope == "drive:drive" for scope in WRITE_SCOPES)


# ── a person asks for it themselves ─────────────────────────────────


async def test_the_person_gets_the_notice_and_the_link_in_their_own_chat(world: World) -> None:
    await world.says("文档授权")
    text = await world.told()
    link = world.auth.links[0].link
    assert text.endswith("\n" + link)
    for must in (
        "AI 模型",
        "管理员看得到",
        "由管理员保管",
        "取消文档授权",
        "4 分钟",
        "只能看到你自己",
    ):
        assert must in text
    sent = world.api.sent[0]
    assert (sent["receive_id_type"], sent["receive_id"]) == ("open_id", SENDER)
    assert world.auth.asked == [tuple(sorted(READ_SCOPES))]
    await world.quiet()  # and nothing else is said while they have not answered


async def test_the_record_keeps_the_notice_without_the_link(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    theirs, ours = world.rows()
    assert theirs["text"] == "文档授权" and theirs["consumed"] is True
    assert theirs["direct"] is False  # never handed to the AI
    assert ours["self"] is True and ours["program"] is True
    assert "AI 模型" in ours["text"] and "这里不保存" in ours["text"]
    kept = json.dumps(world.rows(), ensure_ascii=False)
    for secret in ("accounts.example", "FLOW-0001", "DEVICE-0001"):
        assert secret not in kept


async def test_when_they_agree_it_is_kept_and_they_are_told(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    assert "授权好了" in await world.agreed(1)
    grant = world.held()
    assert grant.access_token == "u-ACCESS-0001-secret" and grant.covers(READ_SCOPES)
    assert not grant.covers(WRITE_SCOPES)
    assert world.desk._asking == {}
    await world.quiet()


async def test_asking_again_while_the_link_is_good_sends_no_second_one(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    world.now.at += 100
    await world.says("文档授权")
    assert "已经发给你了" in await world.told()
    assert len(world.auth.links) == 1
    assert "授权好了" in await world.agreed(1)  # the first link still counts


async def test_a_link_about_to_run_out_is_replaced(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    first = world.desk._asking[SENDER].task
    world.now.at += 240 - 59
    await world.says("文档授权")
    assert (await world.told()).endswith(world.auth.links[1].link)
    await world.quiet()
    assert first.cancelled()  # the old link is not waited for any more
    assert "授权好了" in await world.agreed(2)


async def test_somebody_who_agreed_already_is_not_asked_again(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    await world.says("授权文档")
    text = await world.told()
    assert "已经授权过了" in text and "只能看" in text
    assert len(world.auth.links) == 1


@pytest.mark.parametrize(
    ("later", "anew"),
    [
        (3 * 86400.0, False),  # its token is long past its time, a renewal is to be had
        (604800.0 - 61.0, False),
        (604800.0 - 60.0, True),  # as close to its end as no renewal is tried any more
        (30 * 86400.0, True),
    ],
)
async def test_a_grant_that_ran_out_is_asked_for_anew(world: World, later, anew) -> None:
    """Unused for a week, Feishu lets it run out, and what is kept of it is worth
    nothing. She is not told that she agreed already: the page tells the admin
    that she is to ask again."""
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    world.now.at += later
    await world.says("文档授权状态")
    told = await world.told()
    assert ("已经过期" in told and "「文档授权」" in told) if anew else ("只能看" in told)
    await world.says("文档授权")
    told = await world.told()
    if not anew:
        assert "已经授权过了" in told and len(world.auth.links) == 1
        return
    assert told.endswith(world.auth.links[1].link)
    assert "授权好了" in await world.agreed(2)
    await world.says("文档授权状态")
    assert "只能看" in await world.told()
    assert world.held().access_token == pair(2).access_token


async def test_asking_to_change_sends_the_other_notice_and_asks_for_more(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    await world.says("文档修改授权")
    text = await world.told()
    assert "确认修改" in text and "才会真的改" in text and "AI 模型" in text
    assert "由管理员保管" in text and "管理员看得到" in text
    assert world.auth.asked[-1] == tuple(sorted(WRITE_SCOPES))
    assert "每次改之前" in await world.agreed(2, WRITE_SCOPES)
    assert world.held().covers(WRITE_SCOPES)
    await world.says("文档修改授权")
    assert "能看，也能在你确认后修改" in await world.told()


@pytest.mark.parametrize(
    "kind, said",
    [
        ("denied", "你没有同意授权"),
        ("expired", "链接过期了"),
        ("person", "不能使用这个飞书应用"),
        ("app", "正在等公司管理员审核"),
        ("network", "连不上飞书"),
        ("other", "授权没有成功"),
    ],
)
async def test_a_link_that_comes_to_nothing_is_said_in_our_own_words(
    world: World, kind: str, said: str
) -> None:
    await world.says("文档授权")
    await world.told()
    world.auth.answer(1, UserAuthError(kind, detail="SERVER-WORDS", error="server_error"))
    text = await world.told()
    assert said in text and "SERVER-WORDS" not in text and "server_error" not in text
    assert world.held() is None and world.desk._asking == {}


async def test_a_link_somebody_else_used_gives_nobody_anything(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    world.auth.answer(1, pair(1), who=OTHER)
    assert "不是你本人的账号" in await world.told()
    assert world.held() is None and world.held(OTHER) is None
    assert len(world.auth.revoked) == 2


async def test_agreed_but_not_kept_is_said(world: World, monkeypatch) -> None:
    await world.says("文档授权")
    await world.told()

    def refuse(self, open_id, grant):
        raise TokensUnavailable("a file cannot be written")

    monkeypatch.setattr(UserTokens, "put", refuse)
    world.auth.answer(1, pair(1))
    assert "没能把授权保存下来" in await world.told()


@pytest.mark.parametrize(
    "kind, said",
    [
        ("scope", "还没开通文档相关的权限"),
        ("app", "现在还不能授权"),
        ("network", "连不上飞书"),
        ("temporary", "暂时没有回应"),
        ("other", "没能向飞书要到授权链接"),
    ],
)
async def test_when_feishu_gives_no_link_the_person_is_told_why(
    world: World, kind: str, said: str
) -> None:
    world.auth.ask_error = UserAuthError(kind, detail="SERVER-WORDS")
    await world.says("文档授权")
    text = await world.told()
    assert said in text and "SERVER-WORDS" not in text
    assert world.desk._asking == {}
    await world.quiet()


# ── taking it back, and asking how things stand ─────────────────────


async def test_taking_it_back_forgets_it_here_and_at_feishu(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    await world.says("取消文档授权")
    assert "已取消文档授权" in await world.told()
    assert world.held() is None
    assert [hint for _, hint in world.auth.revoked] == ["refresh_token", "access_token"]
    await world.says("取消文档授权")
    assert "不需要取消" in await world.told()


async def test_taking_it_back_ends_the_wait_for_a_link(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    waiting = world.desk._asking[SENDER].task
    await world.says("取消文档授权")
    assert "不再等了" in await world.told()
    await world.quiet()
    assert waiting.cancelled() and world.desk._asking == {}
    assert world.held() is None


async def test_how_things_stand(world: World) -> None:
    await world.says("文档授权状态")
    assert "还没有授权" in await world.told()
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    await world.says("文档授权状态")
    text = await world.told()
    assert "只能看" in text and "授权时间" in text and "取消文档授权" in text
    for secret in ("u-ACCESS", "ur-REFRESH", SENDER):
        assert secret not in text


async def test_the_words_of_one_person_are_about_that_person_alone(world: World) -> None:
    world.settings.allow_user(OTHER)
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    await world.says("文档授权状态", sender=OTHER)
    assert "还没有授权" in await world.told()
    assert world.api.sent[-1]["receive_id"] == OTHER
    await world.says("取消文档授权", sender=OTHER)
    assert "不需要取消" in await world.told()
    assert world.held() is not None  # the first person's stays


# ── when the words are ordinary speech ──────────────────────────────


async def test_while_the_feature_is_off_the_words_go_to_the_ai(off: World) -> None:
    for text in ("文档授权", "文档修改授权", "取消文档授权", "文档授权状态"):
        await off.says(text)
    await off.quiet()
    assert off.api.sent == [] and off.auth.asked == []
    assert [(row["text"], row["direct"], row.get("consumed")) for row in off.rows()] == [
        ("文档授权", True, None),
        ("文档修改授权", True, None),
        ("取消文档授权", True, None),
        ("文档授权状态", True, None),
    ]


async def test_what_was_agreed_can_be_taken_back_after_the_feature_was_switched_off(
    world: World,
) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    save_settings(DocsSettings(enabled=False))
    await world.says("文档授权状态")
    assert "没有打开文档功能" in await world.told()
    await world.says("文档授权")  # ordinary speech now
    await world.quiet()
    await world.says("取消文档授权")
    assert "已取消文档授权" in await world.told()
    assert world.held() is None


async def test_confirming_is_ordinary_speech_while_nothing_waits_for_it(world: World) -> None:
    await world.says("确认修改")
    await world.says("取消修改")
    await world.quiet()
    assert world.api.sent == []
    assert [row.get("consumed") for row in world.rows()] == [None, None]


async def test_in_a_group_the_words_are_ordinary_speech(world: World) -> None:
    world.settings.allow_chat(CHAT)
    await world.says("文档授权", chat_type="group", mention_bot=True)
    await world.says("取消文档授权", chat_type="group", mention_bot=True)
    await world.quiet()
    assert world.api.sent == [] and world.auth.asked == []
    assert [row.get("consumed") for row in world.rows("group:" + CHAT)] == [None, None]


async def test_somebody_removed_is_answered_nothing(world: World) -> None:
    world.settings.disallow_user(SENDER)
    await world.says("文档授权")
    await world.quiet()
    assert world.api.sent == [] and world.auth.asked == [] and world.rows() == []


async def test_a_word_that_cannot_be_weighed_is_still_the_programs(
    world: World, monkeypatch
) -> None:
    def broken(self, word, open_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(Desk, "_takes", broken)
    await world.says("文档授权状态")  # must not raise: Feishu would send it again and again
    assert world.rows()[0]["consumed"] is True
    await world.told()


async def test_a_word_that_cannot_be_carried_out_is_answered_so(world: World, monkeypatch) -> None:
    async def broken(self, open_id):
        raise RuntimeError(f"boom {SENDER}")

    monkeypatch.setattr(Grants, "held", broken)
    await world.says("文档授权状态")
    assert "没能处理好这条指令" in await world.told()


# ── what the tools ask ──────────────────────────────────────────────


async def test_a_tool_gets_the_token_of_the_person_whose_chat_it_is(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    assert await world.desk.token(CID, READ_SCOPES) == "u-ACCESS-0001-secret"
    await world.quiet()  # and the person is told nothing


async def test_a_tool_that_finds_no_grant_has_the_person_asked(world: World) -> None:
    await world.chats()
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "sent"
    assert caught.value.said.startswith("NOT DONE: the person has not allowed this yet")
    text = await world.told()
    assert text.endswith(world.auth.links[0].link) and "AI 模型" in text
    shown = f"{caught.value} {caught.value.said} {caught.value!r}"
    for secret in ("accounts.example", "FLOW-0001", "DEVICE-0001", SENDER):
        assert secret not in shown


async def test_a_tool_that_tries_again_does_not_have_them_asked_again(world: World) -> None:
    await world.chats()
    with pytest.raises(DocsRefused):
        await world.desk.token(CID, READ_SCOPES)
    await world.told()
    for _ in range(5):
        with pytest.raises(DocsRefused) as caught:
            await world.desk.token(CID, READ_SCOPES)
        assert caught.value.why == "already"
    await world.quiet()
    assert len(world.auth.links) == 1
    assert "授权好了" in await world.agreed(1)
    assert await world.desk.token(CID, READ_SCOPES) == "u-ACCESS-0001-secret"


async def test_an_ai_can_have_a_person_asked_three_times_in_half_an_hour(world: World) -> None:
    await world.chats()
    for n in (1, 2, 3):
        with pytest.raises(DocsRefused) as caught:
            await world.desk.token(CID, READ_SCOPES)
        assert caught.value.why == "sent"
        assert (await world.told()).endswith(world.auth.links[n - 1].link)
        world.now.at += 241  # that link ran out unanswered
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "quiet" and "文档授权" in caught.value.said
    await world.quiet()
    assert len(world.auth.links) == 3
    await world.says("文档授权")  # the person can always ask themselves
    assert (await world.told()).endswith(world.auth.links[3].link)
    world.now.at += 1800
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "sent"
    await world.told()


async def test_after_a_no_an_ai_does_not_have_them_asked_again_soon(world: World) -> None:
    await world.chats()
    with pytest.raises(DocsRefused):
        await world.desk.token(CID, READ_SCOPES)
    await world.told()
    world.auth.answer(1, UserAuthError("denied"))
    assert "你没有同意授权" in await world.told()
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "quiet"
    await world.quiet()
    await world.says("文档授权")  # their own word still works
    assert (await world.told()).endswith(world.auth.links[1].link)


async def test_an_app_that_waits_for_approval_is_not_their_no(world: World) -> None:
    """Real Feishu answers a link like a refusal then; the person has refused nothing."""
    await world.chats()
    with pytest.raises(DocsRefused):
        await world.desk.token(CID, READ_SCOPES)
    await world.told()
    world.auth.answer(1, UserAuthError("app", code=20096, error="access_denied"))
    assert "正在等公司管理员审核" in await world.told()
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "sent"  # an AI may have them asked again
    assert (await world.told()).endswith(world.auth.links[1].link)


async def test_a_tool_that_needs_more_than_was_agreed_has_them_asked_for_it(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, WRITE_SCOPES)
    assert caught.value.why == "sent"
    assert "才会真的改" in await world.told()
    assert world.auth.asked[-1] == tuple(sorted(WRITE_SCOPES))
    assert await world.desk.token(CID, READ_SCOPES) == "u-ACCESS-0001-secret"  # reading goes on


async def test_while_the_feature_is_off_a_tool_gets_nothing_and_nobody_is_asked(
    off: World,
) -> None:
    await off.chats()
    with pytest.raises(DocsRefused) as caught:
        await off.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "off"
    await off.quiet()
    assert off.api.sent == [] and off.auth.asked == []


async def test_a_grant_is_not_used_after_the_feature_was_switched_off(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    save_settings(DocsSettings(enabled=False))
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "off"


@pytest.mark.parametrize("cid", ["group:" + CHAT, "p2p:", "", SENDER, "group:" + SENDER])
async def test_outside_a_private_chat_a_tool_gets_nothing(world: World, cid: str) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(cid, READ_SCOPES)
    assert caught.value.why == "not_private"
    await world.quiet()


async def test_one_persons_chat_never_gets_another_persons_token(world: World) -> None:
    world.settings.allow_user(OTHER)
    await world.chats(OTHER)
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token("p2p:" + OTHER, READ_SCOPES)
    assert caught.value.why == "sent"
    await world.told()
    assert world.api.sent[-1]["receive_id"] == OTHER  # asked in their own chat


async def test_a_grant_is_not_used_for_somebody_taken_off_the_list(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    world.settings.disallow_user(SENDER)
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "not_allowed"
    await world.quiet()
    assert world.auth.asked == [tuple(sorted(READ_SCOPES))]  # and they are not asked


@pytest.mark.parametrize("kind", ["network", "temporary"])
async def test_a_renewal_out_of_reach_is_said_and_nobody_is_asked(world: World, kind: str) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    world.now.at += 7200
    world.auth.refreshes.append(UserAuthError(kind))
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == kind and "later" in caught.value.said
    await world.quiet()
    assert world.held() is not None


async def test_a_refused_renewal_has_the_person_asked_anew(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    world.now.at += 7200
    world.auth.refreshes.append(UserAuthError("gone"))
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "sent"
    assert (await world.told()).endswith(world.auth.links[1].link)
    assert world.held() is None


@pytest.mark.parametrize("kind", ["scope", "app", "network", "person", "other"])
async def test_when_feishu_gives_no_link_the_ai_is_told_and_the_person_is_not(
    world: World, kind: str
) -> None:
    await world.chats()
    world.auth.ask_error = UserAuthError(kind, detail="SERVER-WORDS")
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == kind and "SERVER-WORDS" not in caught.value.said
    await world.quiet()
    assert world.api.sent == []


async def test_a_notice_that_cannot_be_sent_leaves_nothing_waiting(world: World) -> None:
    await world.chats()
    world.api.send_error = RuntimeError("down")
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "unsent"
    assert world.desk._asking == {} and world.desk._jobs == set()
    assert len(world.auth.links) == 1  # Feishu was asked; the send is what failed
    world.api.send_error = None
    with pytest.raises(DocsRefused) as caught:  # and it did not count as having asked them
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "sent"
    await world.told()


async def test_a_chat_the_bot_never_heard_from_is_not_written_to(world: World) -> None:
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "unsent"
    assert world.api.sent == [] and world.desk._asking == {}


async def test_entries_that_cannot_be_read_are_said_as_such(world: World, monkeypatch) -> None:
    def refuse(self, open_id):
        raise TokensUnavailable("a file cannot be read")

    await world.chats()
    monkeypatch.setattr(UserTokens, "get", refuse)
    with pytest.raises(DocsRefused) as caught:
        await world.desk.token(CID, READ_SCOPES)
    assert caught.value.why == "store"
    await world.quiet()
    assert world.api.sent == []


def test_a_reason_nobody_knows_is_said_as_other() -> None:
    refused = DocsRefused("something new")
    assert refused.why == "other" and refused.said.startswith("NOT DONE: that did not work")


# ── forgetting, and the end ─────────────────────────────────────────


async def test_forgetting_a_person_drops_their_link_and_their_grant(world: World) -> None:
    world.settings.allow_user(OTHER)
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    await world.says("文档修改授权")
    await world.told()
    await world.says("文档授权", sender=OTHER)
    await world.told()
    assert await world.desk.forget(SENDER) is True
    assert world.held() is None and set(world.desk._asking) == {OTHER}
    assert await world.desk.forget(SENDER) is False
    world.auth.answer(3, pair(3), who=OTHER)
    assert "授权好了" in await world.told()
    assert world.held(OTHER) is not None


async def test_forgetting_everybody(world: World) -> None:
    world.settings.allow_user(OTHER)
    await world.says("文档授权")
    await world.told()
    await world.agreed(1)
    await world.says("文档授权", sender=OTHER)
    await world.told()
    assert await world.desk.forget_all() == 1
    await world.quiet()
    assert world.desk._asking == {} and world.held() is None
    assert UserTokens(APP).count() == 0


async def test_closing_the_hub_ends_every_wait_and_says_nothing(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    waiting = world.desk._asking[SENDER].task
    await world.hub.close()
    assert waiting.cancelled() and world.desk._jobs == set()
    assert len(world.api.sent) == 1


async def test_another_app_starts_with_nobody_asked_and_its_own_entries(world: World) -> None:
    await world.says("文档授权")
    await world.told()
    waiting = world.desk._asking[SENDER].task
    first = world.desk.grants()
    assert world.desk.grants() is first  # the same app: the same grants
    world.hub.creds = Credentials("cli_secondapp1234", SECRET)
    second = world.desk.grants()
    assert second is not first and world.desk._asking == {}
    await world.quiet()
    assert waiting.cancelled()
    assert world.desk._tokens.app_id == "cli_secondapp1234"
    world.hub.creds = Credentials("cli_secondapp1234", "another-secret-0001")
    assert world.desk.grants() is not second  # a new secret: asked anew as well


async def test_the_desk_talks_to_the_address_the_hub_talks_to(tmp_path: Path) -> None:
    hub, api, _store, _settings = _make_hub(tmp_path)
    assert isinstance(hub.docs, Desk)  # every hub has one
    auth = hub.docs._default_auth(hub.creds)
    assert isinstance(auth, UserAuth)
    assert (auth._open, auth._accounts) == ("https://open.feishu.cn", "https://accounts.feishu.cn")
    api.base_url = "http://127.0.0.1:8123"
    auth = hub.docs._default_auth(hub.creds)
    assert (auth._open, auth._accounts) == ("http://127.0.0.1:8123", "http://127.0.0.1:8123")
    client = hub.docs._http
    assert client is not None and client.follow_redirects is False
    await hub.close()
    assert client.is_closed and hub.docs._http is None


async def test_nothing_of_a_person_reaches_the_log(world: World, debug_log_cap: list[str]) -> None:
    await world.says("文档授权")
    await world.told()
    world.auth.answer(1, pair(1), who=OTHER)
    await world.told()
    await world.says("文档授权")
    await world.told()
    await world.agreed(2)
    await world.desk.token(CID, READ_SCOPES)
    with pytest.raises(DocsRefused):
        await world.desk.token(CID, WRITE_SCOPES)
    await world.told()
    world.auth.answer(3, UserAuthError("denied", detail="SERVER-WORDS"))
    await world.told()
    world.auth.ask_error = UserAuthError("scope", detail="SERVER-WORDS")
    await world.says("文档修改授权")
    await world.told()
    await world.says("取消文档授权")
    await world.told()
    logged = "\n".join(debug_log_cap)
    assert "no authorization link was given: scope" in logged  # the log was caught
    for secret in ("accounts.example", "FLOW-", "DEVICE-", "ACCESS", "REFRESH", "SERVER-WORDS"):
        assert secret not in logged
    assert SENDER not in logged and OTHER not in logged
