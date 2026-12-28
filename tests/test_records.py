"""records.parse_event tests: event shapes from recv.md / message_content.md."""

from __future__ import annotations

import json

import pytest

from kohaku_feishu.records import EVENT_TYPE, MissingBotId, parse_event

BOT = "ou_bot1234567890"
USER = "ou_userabcdefghi"


def _event(
    *,
    event_type=EVENT_TYPE,
    sender_type="user",
    chat_type="p2p",
    msg_type="text",
    content='{"text":"hi"}',
    mentions=None,
    message_id="om_0000000001",
    create_time="1609073151345",
    parent_id="",
    root_id="",
    thread_id="",
):
    return {
        "schema": "2.0",
        "header": {
            "event_id": "e1",
            "event_type": event_type,
            "create_time": "1608725989000",
            "token": "t",
            "app_id": "cli_x",
            "tenant_key": "tk",
        },
        "event": {
            "sender": {
                "sender_id": {
                    "union_id": "on_x",
                    "user_id": "uid",
                    "open_id": USER,
                },
                "sender_type": sender_type,
                "tenant_key": "tk",
            },
            "message": {
                "message_id": message_id,
                "root_id": root_id,
                "parent_id": parent_id,
                "thread_id": thread_id,
                "create_time": create_time,
                "chat_id": "oc_chat0000001" if chat_type == "p2p" else "oc_groupch0001",
                "chat_type": chat_type,
                "message_type": msg_type,
                "content": content,
                "mentions": mentions or [],
            },
        },
    }


def _content(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


class TestEventFiltering:
    def test_other_event_returns_none(self):
        assert parse_event(_event(event_type="im.chat.updated"), BOT) is None

    def test_bot_sender_returns_none(self):
        assert parse_event(_event(sender_type="bot"), BOT) is None

    def test_non_dict_payload_returns_none(self):
        assert parse_event(None, BOT) is None
        assert parse_event("string", BOT) is None

    def test_missing_bot_open_id_raises(self):
        with pytest.raises(MissingBotId):
            parse_event(_event(), "")

    def test_missing_required_fields_return_none(self):
        ev = _event()
        del ev["event"]["message"]["message_id"]
        assert parse_event(ev, BOT) is None
        ev = _event()
        del ev["event"]["message"]["chat_id"]
        assert parse_event(ev, BOT) is None
        ev = _event()
        del ev["event"]["sender"]["sender_id"]
        assert parse_event(ev, BOT) is None

    def test_unknown_chat_type_returns_none(self):
        assert parse_event(_event(chat_type="topic"), BOT) is None


class TestBasicRecord:
    def test_text_p2p(self):
        record = parse_event(_event(content='{"text":"hello"}'), BOT)
        assert record == {
            "message_id": "om_0000000001",
            "chat_id": "oc_chat0000001",
            "chat_type": "p2p",
            "sender_id": USER,
            "sender_type": "user",
            "ts": 1609073151.345,
            "type": "text",
            "text": "hello",
            "mentions": [],
            "mentioned_me": True,  # p2p always counts
            "parent_id": "",
            "root_id": "",
            "thread_id": "",
            "images": [],
            "files": [],
        }

    def test_reply_fields_are_kept(self):
        record = parse_event(
            _event(
                content='{"text":"hi"}',
                parent_id="om_parent0001",
                root_id="om_root00001",
                thread_id="omt_d4be107c",
            ),
            BOT,
        )
        assert record["parent_id"] == "om_parent0001"
        assert record["root_id"] == "om_root00001"
        assert record["thread_id"] == "omt_d4be107c"

    def test_create_time_degrades_to_zero(self):
        record = parse_event(_event(create_time=None), BOT)
        assert record["ts"] == 0.0
        record = parse_event(_event(create_time="abc"), BOT)
        assert record["ts"] == 0.0


class TestMentions:
    def _mentions(self, *entries):
        return list(entries)

    def test_mention_of_bot_marks_me(self):
        mentions = [
            {
                "key": "@_user_1",
                "id": {"open_id": BOT, "union_id": "", "user_id": ""},
                "mentioned_type": "user",
                "name": "",
                "tenant_key": "tk",
            }
        ]
        record = parse_event(
            _event(chat_type="group", content='{"text":"@_user_1 hi"}', mentions=mentions),
            BOT,
        )
        assert record["mentioned_me"] is True
        assert record["mentions"][0] == {"open_id": BOT, "name": "", "me": True}

    def test_at_all_is_not_me(self):
        mentions = [
            {
                "key": "@_user_1",
                "id": {"open_id": "ou_otheruser01", "union_id": "", "user_id": ""},
                "mentioned_type": "user",
                "name": "张三",
                "tenant_key": "tk",
            }
        ]
        record = parse_event(
            _event(chat_type="group", content='{"text":"@所有人"}', mentions=mentions),
            BOT,
        )
        assert record["mentioned_me"] is False

    def test_group_without_mention_is_not_me(self):
        record = parse_event(_event(chat_type="group", content='{"text":"plain"}'), BOT)
        assert record["mentioned_me"] is False

    def test_placeholder_replaced_with_name(self):
        mentions = [
            {
                "key": "@_user_1",
                "id": {"open_id": "ou_otheruser01", "union_id": "", "user_id": ""},
                "mentioned_type": "user",
                "name": "李四",
                "tenant_key": "tk",
            }
        ]
        record = parse_event(
            _event(chat_type="group", content='{"text":"@_user_1 你好"}', mentions=mentions),
            BOT,
        )
        assert record["text"] == "@李四 你好"

    def test_placeholder_1_and_10_do_not_merge(self):
        mentions = [
            {
                "key": "@_user_1",
                "id": {"open_id": "ou_userone0001"},
                "mentioned_type": "user",
                "name": "一",
                "tenant_key": "tk",
            },
            {
                "key": "@_user_10",
                "id": {"open_id": "ou_userten001"},
                "mentioned_type": "user",
                "name": "十",
                "tenant_key": "tk",
            },
        ]
        record = parse_event(
            _event(
                chat_type="group",
                content='{"text":"@_user_1 和 @_user_10 和 @_user_1"}',
                mentions=mentions,
            ),
            BOT,
        )
        assert record["text"] == "@一 和 @十 和 @一"

    def test_placeholder_without_name_stays(self):
        record = parse_event(
            _event(chat_type="group", content='{"text":"@_user_2 嘿"}'), BOT
        )
        assert record["text"] == "@_user_2 嘿"


class TestPostContent:
    def test_post_flattens_paragraphs_and_images(self):
        content = _content(
            {
                "title": "标题",
                "content": [
                    [
                        {"tag": "text", "text": "第一行:", "style": ["bold"]},
                        {"tag": "a", "text": "链接", "href": "http://x"},
                    ],
                    [
                        {"tag": "at", "user_id": "@_user_1", "user_name": "王五"},
                        {"tag": "text", "text": " 看这张"},
                    ],
                    [{"tag": "img", "image_key": "img_v2_key001"}],
                    [{"tag": "text", "text": "尾行"}],
                    [{"tag": "hr"}],
                    [{"tag": "code_block", "language": "PYTHON", "text": "print(1)"}],
                ],
            }
        )
        mentions = [
            {
                "key": "@_user_1",
                "id": {"open_id": "ou_wangwu0001"},
                "mentioned_type": "user",
                "name": "王五",
                "tenant_key": "tk",
            }
        ]
        record = parse_event(
            _event(chat_type="group", msg_type="post", content=content, mentions=mentions),
            BOT,
        )
        assert record["images"] == ["img_v2_key001"]
        assert "第一行:链接 (http://x)" in record["text"]
        assert "@王五 看这张" in record["text"]
        assert "[图片]" in record["text"]
        assert "尾行" in record["text"]
        assert "---" in record["text"]
        assert "print(1)" in record["text"]
        assert "标题" in record["text"]

    def test_post_media_tag_collects_cover_image(self):
        content = _content(
            {
                "content": [
                    [
                        {"tag": "media", "file_key": "fk", "image_key": "img_cover001"}
                    ]
                ]
            }
        )
        record = parse_event(
            _event(chat_type="group", msg_type="post", content=content), BOT
        )
        assert record["images"] == ["img_cover001"]
        assert "[视频]" in record["text"]

    def test_post_link_keeps_url_when_different(self):
        # Controller finding 17: a link shows "文字 (网址)"; identical
        # text and href collapse to one copy.
        content = _content(
            {
                "content": [
                    [
                        {"tag": "a", "text": "飞书", "href": "https://feishu.cn"},
                        {"tag": "text", "text": " 和 "},
                        {"tag": "a", "text": "https://x.com", "href": "https://x.com"},
                    ]
                ]
            }
        )
        record = parse_event(
            _event(chat_type="group", msg_type="post", content=content), BOT
        )
        assert "飞书 (https://feishu.cn) 和 https://x.com" in record["text"]

    def test_deeply_nested_json_yields_marker_not_crash(self):
        # Controller finding 18: json.loads raises RecursionError on very
        # deep nesting; the parser must degrade to a marker.
        deep = "[" * 3000 + "]" * 3000
        record = parse_event(_event(msg_type="text", content=deep), BOT)
        assert record["text"] == "[无法解析的消息]"
        record = parse_event(_event(msg_type="post", content=deep), BOT)
        assert record["text"] == "[无法解析的消息]"

    def test_at_all_in_text_renders_placeholder(self):
        # In a text message @所有人 arrives like any other mention; the
        # placeholder stays when no name is provided, and it never counts
        # as @ the bot. (recv.md key "@_user_N"; no dedicated form.)
        record = parse_event(
            _event(chat_type="group", content='{"text":"@所有人 开会"}'), BOT
        )
        assert "@所有人" in record["text"] or "@_user" in record["text"]
        assert record["mentioned_me"] is False

    def test_post_with_at_all_tag(self):
        # @所有人: create_json.md documents user_id "all" for @-all on the
        # send side; recv.md/message_content.md do not document a receive
        # placeholder for it, so we render the tag form we can see and never
        # count it as a mention of the bot.
        content = _content(
            {"content": [[{"tag": "at", "user_id": "all", "user_name": ""}]]}
        )
        record = parse_event(
            _event(chat_type="group", msg_type="post", content=content), BOT
        )
        assert "@所有人" in record["text"]
        assert record["mentioned_me"] is False

    def test_post_bad_content_yields_marker_not_crash(self):
        record = parse_event(
            _event(chat_type="group", msg_type="post", content="not json"), BOT
        )
        assert record["text"] == "[无法解析的消息]"
        record = parse_event(
            _event(chat_type="group", msg_type="post", content='{"content": "str"}'), BOT
        )
        assert record["text"] == "[无法解析的消息]"


class TestOtherMsgTypes:
    def test_image(self):
        record = parse_event(
            _event(msg_type="image", content='{"image_key": "img_v2_abc"}'), BOT
        )
        assert record["images"] == ["img_v2_abc"]
        assert record["type"] == "image"

    def test_file(self):
        record = parse_event(
            _event(
                msg_type="file",
                content='{"file_key": "fk123", "file_name": "季度报表.pdf"}',
            ),
            BOT,
        )
        assert record["files"] == ["季度报表.pdf"]
        assert record["text"] == "[文件：季度报表.pdf]"  # noqa: RUF001

    def test_image_marker_has_no_key(self, tmp_path):
        # Controller finding 16: markers must not leak the resource key.
        r = parse_event(_event(msg_type="image", content='{"image_key": "img_v3_xxyy"}'), BOT)
        assert r["text"] == "[图片]"
        assert "img_v3_xxyy" not in r["text"]

    def test_audio_media_sticker(self):
        r = parse_event(_event(msg_type="audio", content='{"file_key": "fk1"}'), BOT)
        assert r["text"] == "[语音]"
        r = parse_event(
            _event(msg_type="media", content='{"file_key": "fk", "image_key": "cover"}'),
            BOT,
        )
        assert r["images"] == ["cover"]
        assert r["text"] == "[视频]"
        r = parse_event(
            _event(msg_type="sticker", content='{"emoji_type": "SMILE"}'), BOT
        )
        assert r["text"] == "[表情包]"

    @pytest.mark.parametrize(
        ("msg_type", "marker"),
        [
            ("interactive", "[卡片消息]"),
            ("share_chat", "[分享的群名片]"),
            ("share_user", "[分享的个人名片]"),
            ("merge_forward", "[合并转发消息]"),
        ],
    )
    def test_markers(self, msg_type, marker):
        record = parse_event(_event(msg_type=msg_type, content="{}"), BOT)
        assert record["text"] == marker

    def test_unknown_type_gets_unsupported_marker(self):
        record = parse_event(_event(msg_type="hongbao", content="{}"), BOT)
        assert record["text"] == "[不支持的消息：hongbao]"  # noqa: RUF001

    def test_bad_json_content_yields_marker(self):
        record = parse_event(_event(msg_type="text", content="not json"), BOT)
        assert record["text"] == "[无法解析的消息]"
        assert record["images"] == [] and record["files"] == []

    def test_text_with_wrong_shape_yields_marker(self):
        record = parse_event(_event(msg_type="text", content='{"no_text": 1}'), BOT)
        assert record["text"] == "[无法解析的消息]"
        record = parse_event(_event(msg_type="text", content='"plain string"'), BOT)
        assert record["text"] == "[无法解析的消息]"
