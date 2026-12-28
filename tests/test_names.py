"""Names on the settings page: people and groups, looked up in the background,
for the page only.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from kohaku_feishu import hub as hub_mod
from kohaku_feishu import ui_owner
from tests.test_hub import CHAT as OTHER_CHAT
from tests.test_hub import _event, _make_hub
from tests.test_ui_owner import (
    CHAT,
    USER,
    _until,
    call,
    deliver,
    feishu,  # noqa: F401 -- fixtures
    make_ui,  # noqa: F401
    no_real_sign_ins,  # noqa: F401
    online,
    stored,
    the_hub,
)

OTHER = "ou_other00002"
BOTH = {"base", "user_name"}
BASE = "获取通讯录基本信息"
NAME = "获取用户基本信息"
GROUPS = "查看群信息"


def rows(ui) -> dict[str, str]:
    state = ui.ui_state()
    return {r["id"]: r["name"] for r in state["allowed"] + state["ignored"]}


async def both_wrote(env, ui) -> None:
    await deliver(env, "om_1", text="private words")
    await deliver(env, "om_2", chat_type="group", chat_id=CHAT, mention_bot=True)
    await _until(lambda: len(ui.ui_state()["allowed"]) == 2)


async def settled(hub) -> None:
    await _until(lambda: not hub._name_jobs)


async def test_people_and_groups_are_shown_by_name(feishu, make_ui):  # noqa: F811
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "王小明"}
    ui = await online(feishu, make_ui)
    await both_wrote(feishu, ui)
    await _until(lambda: rows(ui) == {USER: "王小明", CHAT: "群-cd56"})
    assert ui.ui_state()["name_scopes"] == []
    await _until(lambda: ui.pushes and ui.pushes[-1][1]["allowed"][0]["name"] == "王小明")


@pytest.mark.parametrize(
    ("scopes", "wanted"),
    [(set(), [BASE, NAME]), ({"base"}, [NAME])],
    ids=["no contact permission", "no name field"],
)
async def test_without_permission_it_talks_and_says_what_to_open(
    feishu, make_ui, scopes, wanted  # noqa: F811
):
    feishu.http.state.contact_scopes = scopes
    feishu.http.state.chat_scope = False
    ui = await online(feishu, make_ui)
    await both_wrote(feishu, ui)
    assert stored("om_1") and stored("om_2")
    await _until(lambda: ui.ui_state()["name_scopes"] == [*wanted, GROUPS])
    assert set(rows(ui).values()) == {""}


async def test_outside_the_contact_range_is_not_a_missing_permission(feishu, make_ui):  # noqa: F811
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.users_out_of_range = {USER}
    ui = await online(feishu, make_ui)
    await deliver(feishu, "om_1")
    await settled(the_hub())
    assert stored("om_1") and rows(ui) == {USER: ""}
    assert ui.ui_state()["name_scopes"] == []


async def test_a_lookup_that_fails_holds_nothing_up(feishu, make_ui, monkeypatch):  # noqa: F811
    async def unreachable(*_args):
        raise OSError("network gone")

    ui = await online(feishu, make_ui)
    monkeypatch.setattr(the_hub().api, "user_name", unreachable)
    await deliver(feishu, "om_1")
    await settled(the_hub())
    assert stored("om_1") and rows(ui) == {USER: ""}


async def test_opened_permissions_show_on_the_next_look_at_the_page(
    feishu, make_ui, monkeypatch  # noqa: F811
):
    feishu.http.state.chat_scope = False
    ui = await online(feishu, make_ui)
    await both_wrote(feishu, ui)
    await settled(the_hub())
    assert set(rows(ui).values()) == {""}
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "王小明"}
    feishu.http.state.chat_scope = True
    # not again within five minutes of the last look
    asked = len(feishu.http.state.user_calls)
    ui.ui_state()
    await settled(the_hub())
    assert len(feishu.http.state.user_calls) == asked
    monkeypatch.setattr(hub_mod, "NAME_BACKFILL_S", 0.0)
    await _until(lambda: rows(ui) == {USER: "王小明", CHAT: "群-cd56"})
    assert ui.ui_state()["name_scopes"] == []


async def test_a_removed_one_has_a_name_too(feishu, make_ui, monkeypatch):  # noqa: F811
    monkeypatch.setattr(hub_mod, "NAME_BACKFILL_S", 0.0)
    ui = await online(feishu, make_ui)
    await deliver(feishu, "om_1")
    await settled(the_hub())
    assert (await call(ui, "remove", {"type": "p2p", "id": USER}))["ok"]
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "王小明"}
    await _until(lambda: rows(ui) == {USER: "王小明"})


async def test_only_listed_people_are_looked_up(feishu, make_ui):  # noqa: F811
    feishu.http.state.contact_scopes = BOTH
    ui = await online(feishu, make_ui)
    await deliver(feishu, "om_1", chat_type="group", chat_id=CHAT, sender=OTHER, mention_bot=True)
    ui.ui_state()
    await settled(the_hub())
    assert feishu.http.state.user_calls == []


async def test_a_name_is_asked_again_after_a_day(feishu, make_ui, monkeypatch):  # noqa: F811
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "旧名"}
    ui = await online(feishu, make_ui)
    await deliver(feishu, "om_1")
    await _until(lambda: rows(ui) == {USER: "旧名"})
    feishu.http.state.user_names = {USER: "新名"}
    await deliver(feishu, "om_2")
    await settled(the_hub())
    assert rows(ui) == {USER: "旧名"}
    later = time.time() + hub_mod.GROUP_NAME_RETRY_S + 1
    monkeypatch.setattr(hub_mod.time, "time", lambda: later)
    await deliver(feishu, "om_3")
    await _until(lambda: rows(ui) == {USER: "新名"})


async def test_two_people_of_one_name_keep_their_codes(feishu, make_ui):  # noqa: F811
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "王小明", OTHER: "王小明"}
    ui = await online(feishu, make_ui)
    await deliver(feishu, "om_1")
    await deliver(feishu, "om_2", sender=OTHER, chat_id="oc_other_private")
    await _until(lambda: list(rows(ui).values()) == ["王小明", "王小明"])
    assert len({r["code"] for r in ui.ui_state()["allowed"]}) == 2


async def test_a_long_or_odd_name_is_cut_and_cleaned(feishu, make_ui):  # noqa: F811
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "王\u202e\n小明" + "长" * 100}
    ui = await online(feishu, make_ui)
    await deliver(feishu, "om_1")
    await _until(lambda: rows(ui)[USER])
    assert rows(ui)[USER] == ("王 小明" + "长" * 100)[: hub_mod.NAME_MAX_CHARS]


async def test_clearing_the_history_forgets_the_names(feishu, make_ui):  # noqa: F811
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "王小明"}
    ui = await online(feishu, make_ui)
    await both_wrote(feishu, ui)
    await _until(lambda: all(rows(ui).values()))
    store = the_hub().store
    feishu.http.state.contact_scopes = set()
    feishu.http.state.chat_scope = False
    assert (await call(ui, "clear_history"))["ok"]
    assert store.page_name(USER) == ("", None) and store.page_name(CHAT) == ("", None)
    assert set(rows(ui).values()) == {""}


async def test_names_are_for_the_page_only(feishu, make_ui, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    feishu.http.state.contact_scopes = BOTH
    feishu.http.state.user_names = {USER: "王小明"}
    ui = await online(feishu, make_ui)
    await deliver(feishu, "om_1")
    await _until(lambda: rows(ui) == {USER: "王小明"})
    store = the_hub().store
    # what the AI is told comes from here, and has not learned it
    assert store.sender_names() == {}
    assert "王小明" not in store.display(f"p2p:{USER}", USER)
    assert "王小明" not in str(store.range(f"p2p:{USER}", 0))
    for text in (caplog.text, str(ui_owner._public_view(ui.ui_state()))):
        assert "王小明" not in text and "SECRET-CITY" not in text


@pytest.mark.parametrize("broken", ["page_name", "set_page_name", "update_conv"])
@pytest.mark.parametrize("chat_type", ["p2p", "group"])
async def test_a_name_that_cannot_be_noted_costs_no_reply(
    tmp_path, monkeypatch, caplog, broken, chat_type
):
    caplog.set_level(logging.DEBUG)
    hub, _api, store, _settings = _make_hub(tmp_path)
    woke = asyncio.Event()
    hub.subscribe(woke)
    heard: list[str] = []
    hub.add_listener(lambda kind, cid: heard.append(kind))

    def fails(*_args, **_kwargs):
        raise OSError("disk full SECRET-IN-ERROR")

    monkeypatch.setattr(store, broken, fails)
    event = _event(chat_type=chat_type, text="hi", mention_bot=chat_type == "group")
    await hub.on_event(event)  # raising would have Feishu push it again
    assert woke.is_set() and "message" in heard
    assert "SECRET-IN-ERROR" not in caplog.text


async def test_nor_does_it_for_a_message_kept_without_a_mention(tmp_path, monkeypatch):
    hub, _api, store, settings = _make_hub(tmp_path)
    settings.allow_chat(OTHER_CHAT)
    settings.set_store_unmentioned(True)

    def fails(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(store, "update_conv", fails)
    await hub.on_event(_event(chat_type="group", text="hi"))
    assert len(store.range(f"group:{OTHER_CHAT}", 0)) == 1

