"""Tests for outbound.py: at-escaping, mention resolution, splitting."""

from __future__ import annotations

from kohaku_feishu.outbound import (
    MAX_TEXT_PARTS,
    build_text_content,
    neutralize_at,
    resolve_mentions,
    split_text,
)

KNOWN = {"a3f9": "ou_user123", "b2cd": "ou_user456"}
NAME_OF = {"ou_user123": "张三", "ou_user456": "李四"}


class TestNeutralizeAt:
    def test_at_tag_all_variants(self):
        for probe in (
            '<at user_id="all"></at>',
            '<at user_id="ou_x">Tom</at>',
            "</at>",
            "<at user_id='all'>",
            "<AT USER_ID = 'all' >x</AT>",
            "< at user_id=\"all\" >",
            "<\n at \n user_id='all' >",
        ):
            out = neutralize_at(probe)
            assert "<at" not in out.lower(), probe
            assert "</at" not in out.lower(), probe

    def test_partial_broken_tag_stays_escaped_when_complete(self):
        # A complete tag is neutralized; the angle becomes ⟨.
        out = neutralize_at('<at user_id="all"></at>')
        assert out.count("⟨") == 2

    def test_plain_text_untouched(self):
        assert neutralize_at("hello <b>bold</b>") == "hello <b>bold</b>"

    def test_markdown_image_syntax_neutralized(self):
        out = neutralize_at("look ![alt](img_v3_abc123)")
        assert "img_v3" not in out
        assert "⟨image⟩" in out


class TestResolveMentions:
    def test_known_mention_resolved(self):
        staged, mentions = resolve_mentions("hi @张三#a3f9 bye", KNOWN, NAME_OF)
        assert len(mentions) == 1
        assert mentions[0].open_id == "ou_user123"
        assert "\x00" in staged

    def test_name_with_spaces_resolves(self):
        # Round-6 #11: "Tom Lee" — spaces are normal in display names.
        known = {"a3f9": "ou_user123", "b2cd": "ou_user456"}
        names = {"ou_user123": "Tom Lee", "ou_user456": "李四"}
        _staged, mentions = resolve_mentions(
            "hi @Tom Lee#a3f9 bye", known, names
        )
        assert len(mentions) == 1
        assert mentions[0].open_id == "ou_user123"

    def test_name_containing_hash_resolves(self):
        # Round-6 #11: names may themselves contain #.
        known = {"c0de": "ou_x9"}
        names = {"ou_x9": "Boss#1"}
        _staged, mentions = resolve_mentions("hey @Boss#1#c0de!", known, names)
        assert len(mentions) == 1
        assert mentions[0].open_id == "ou_x9"

    def test_code_must_not_run_into_letters(self):
        known = {"a3f9": "ou_user123"}
        _, mentions = resolve_mentions("ref @#a3f9abc", known, {})
        assert mentions == []  # a3f9abc is not the a3f9 person

    def test_nul_in_text_stripped_before_placeholder(self):
        known = {"a3f9": "ou_user123"}
        staged, mentions = resolve_mentions("a" + chr(0) + "b @#a3f9", known, {})
        assert len(mentions) == 1
        assert staged.count(chr(0)) == 1  # only the real placeholder remains

    def test_code_only_mention_resolved(self):
        _, mentions = resolve_mentions("hi @#a3f9 bye", KNOWN, NAME_OF)
        assert len(mentions) == 1

    def test_multiple_mentions_in_order(self):
        _, mentions = resolve_mentions(
            "@李四#b2cd then @张三#a3f9", KNOWN, NAME_OF
        )
        assert [m.open_id for m in mentions] == ["ou_user456", "ou_user123"]

    def test_unknown_code_stays_plain(self):
        staged, mentions = resolve_mentions("hi @张三#zzzz bye", KNOWN, NAME_OF)
        assert mentions == []
        assert "@张三#zzzz" in staged

    def test_all_never_resolves(self):
        staged, mentions = resolve_mentions("@all hi", KNOWN, NAME_OF)
        assert mentions == []
        assert "@all" in staged
        staged, mentions = resolve_mentions("@所有人 hi", KNOWN, NAME_OF)
        assert mentions == []
        # 所有人 has no # so it never even matches the pattern

    def test_last_hash_rule(self):
        # "按最后一个 # 后的短码认人": only the text after the LAST # counts.
        _, mentions = resolve_mentions("@#a3f9#a3f9", KNOWN, NAME_OF)
        # The regex matches @#a3f9 (code a3f9); the trailing "#a3f9" is plain.
        assert len(mentions) == 1

    def test_name_mismatch_still_resolves(self):
        # The code is authoritative; a wrong written name still resolves.
        _, mentions = resolve_mentions("@王五#a3f9", KNOWN, NAME_OF)
        assert len(mentions) == 1


class TestNeutralizeUnclosedAt:
    def test_unclosed_at_tag_neutralized(self):
        # A-#5: "<at user_id=\"all\"" with no ">" must not survive.
        out = neutralize_at('<at user_id="all"')
        assert "<at" not in out.lower()
        assert "user_id" in out  # the body stays as harmless text

    def test_spaced_unclosed_at_neutralized(self):
        out = neutralize_at("x < at user_id=1 y")
        assert "<" not in out or " at" not in out.split("<")[-1][:4]

    def test_closed_tags_still_neutralized(self):
        out = neutralize_at('ok <at user_id="all">hi</at>')
        assert "<at" not in out.lower()


class TestBuildTextContent:
    def test_placeholder_replaced_with_at_tag(self):
        staged, mentions = resolve_mentions("hi @张三#a3f9", KNOWN, NAME_OF)
        content = build_text_content(staged, mentions)
        assert '<at user_id="ou_user123"></at>' in content
        assert "张三" not in content  # name not carried in the tag
        assert "\x00" not in content

    def test_newline_survives_once(self):
        # Round-6 #6: exactly one JSON quoting, in json.dumps. The builder
        # returns the raw text; a literal \n in the payload would show as
        # "\n" in Feishu (double-escaped).
        content = build_text_content("line1\nline2", [])
        assert content == "line1\nline2"
        import json as _json
        payload = _json.dumps({"text": content}, ensure_ascii=False)
        assert _json.loads(payload)["text"] == "line1\nline2"

    def test_quotes_survive_once(self):
        content = build_text_content('he said "hi"', [])
        assert content == 'he said "hi"'
        import json as _json
        payload = _json.dumps({"text": content}, ensure_ascii=False)
        assert _json.loads(payload)["text"] == 'he said "hi"'

    def test_mention_placeholder_not_double_escaped(self):
        staged, mentions = resolve_mentions("ok @#a3f9", KNOWN, NAME_OF)
        content = build_text_content(staged, mentions)
        assert content == 'ok <at user_id="ou_user123"></at>'
        import json as _json
        payload = _json.dumps({"text": content}, ensure_ascii=False)
        assert _json.loads(payload)["text"] == content


class TestSplitText:
    def test_short_text_single_piece(self):
        assert split_text("hello", 4000) == ["hello"]

    def test_split_at_paragraph_boundaries(self):
        text = "\n\n".join(f"para{i} " + "x" * 200 for i in range(30))
        pieces = split_text(text, 400)
        assert len(pieces) > 1
        assert all(len(p) <= 400 for p in pieces)
        assert "".join(pieces).replace(" ", "") .count("para") == 30

    def test_split_at_sentence_ends(self):
        text = ("这是一句话。又是话\uff01真的吗\uff1f很短\uff1b" * 80)
        pieces = split_text(text, 200)
        assert all(len(p) <= 200 for p in pieces)

    def test_hard_cut_without_boundaries(self):
        pieces = split_text("x" * 1000, 300)
        assert len(pieces) == 4
        assert all(len(p) <= 300 for p in pieces)

    def test_max_three_parts_enforced_by_caller(self):
        # split_text itself returns everything; the caller checks the count.
        text = "x" * 20000
        pieces = split_text(text, 4000)
        assert len(pieces) == 5
        assert MAX_TEXT_PARTS == 3

    def test_no_empty_pieces(self):
        pieces = split_text("\n\n\n\nhello", 4000)
        assert pieces == ["hello"]


class TestSplitBoundaries:
    def test_boundaries_prefer_paragraph_over_line(self):
        text = "para one a\n\npara two b" + "x" * 100
        pieces = split_text(text, 20)
        joined = "".join(pieces)
        assert "para one a" in joined and "para two" in joined
