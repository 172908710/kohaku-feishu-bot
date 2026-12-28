"""The user documents must keep saying what the code does."""

from __future__ import annotations

import ast
import inspect
import json
import re
from pathlib import Path

import pytest
import yaml

from kohaku_feishu import ui_owner
from kohaku_feishu.longconn import TOO_MANY_CONNECTIONS
from kohaku_feishu.plugins.router import FeishuRouterPlugin
from kohaku_feishu.trigger import FeishuFeedTrigger

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
SETUP_GUIDE = ROOT / "docs" / "飞书后台开通步骤.md"
ADMIN_NOTE = ROOT / "docs" / "管理员说明.md"

KT_URL = "https://github.com/Kohaku-Lab/KohakuTerrarium"
SCOPE_COUNTS = {"必需": 3, "图片": 2, "可选": 3}

# sentences of the settings page that the documents quote to the reader
QUOTED_FROM_THE_PAGE = {
    "no_bot_info": (
        "已连上飞书，但还读不到机器人信息，现在收不到消息。"  # noqa: RUF001
        "应用发布版本并审批通过后会自动恢复；"  # noqa: RUF001
        "一直这样的话，请到飞书开放平台确认应用已开启「机器人」能力。"  # noqa: RUF001
    ),
    "router_running": "feishu-router 运行中",
    "unmentioned": (
        "飞书默认不把这类消息发给机器人，要另外申请敏感权限「获取群组中所有消息」"  # noqa: RUF001
        "（im:message.group_msg）才收得到；没有申请时打开也没有效果。"  # noqa: RUF001
    ),
    "unguarded": "飞书消息没有交给这些 AI",
    "not_enabled": (
        "应用在飞书里还没有启用，现在收不到消息。请发布版本并等管理员审批；"  # noqa: RUF001
        "已经发布过的话，请公司的飞书管理员在管理后台启用它。启用后这里会自动更新。"  # noqa: RUF001
    ),
    "test_not_enabled": (
        "凭证没问题，但应用在飞书里还没有启用，现在收不到消息。请发布版本并等管理员审批；"  # noqa: RUF001
        "已经发布过的话，请公司的飞书管理员在管理后台启用它。"  # noqa: RUF001
    ),
    "choose_a_model": (
        "它会成为这个 KT 的默认模型，以后新开的 AI 都用它。"  # noqa: RUF001
        "已经在跑的会话不会马上换，重启 KT 恢复后才换（在会话里手动换过模型的不换）。"  # noqa: RUF001
    ),
    "own_provider": (
        "填好密钥还是没有的话，到「设置 → 模型」里点「添加模型」，加好就会出现在这里。"  # noqa: RUF001
    ),
    "nothing_arrives": "发了消息它却不回，多半是第 3 步没做完，或者改完没有再发布一次。",  # noqa: RUF001
}

# one entry of the page's list of steps, such as ["model", "选 AI 模型", chosen]
PAGE_STEP = r'\["(?:app|credentials|publish|model|start)", "([^"]+)"'

# how the setup guide says the explanation after 连接出错 begins; longconn.py
# raises these, so page_text() does not have them
QUOTED_FROM_THE_LONG_CONNECTION = (
    "飞书不接受这个应用的长连接",
    "飞书拒绝了连接(无权访问, 状态 403)",
)

# lines of KT's log the README sends the reader to, and the module writing each
QUOTED_FROM_THE_LOG = {
    "feishu_feed: not delivering to": "trigger.py",
    "feishu_router could not add creature": "plugins/router.py",
}


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def test_readme_names_kohaku_terrarium_and_links_to_it():
    # KT licence, section 6
    text = read(README)
    assert "KohakuTerrarium" in text
    assert re.search(re.escape(KT_URL) + r"(?![\w-])", text)


def guide_scopes() -> dict[str, tuple[str, str]]:
    """``{scope: (group, official name)}`` from the setup guide's three tables."""
    found: dict[str, tuple[str, str]] = {}
    group = ""
    stated: dict[str, int] = {}
    for line in read(SETUP_GUIDE).splitlines():
        heading = re.match(r"\*\*(必需|图片|可选)（(\d+) 项）", line)  # noqa: RUF001
        if heading:
            group = heading[1]
            stated[group] = int(heading[2])
        elif line.startswith(("| `im:", "| `contact:")):
            row = cells(line)
            found[row[0].strip("`")] = (group, row[1])
    assert stated == SCOPE_COUNTS
    return found


def admin_scopes() -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for line in read(ADMIN_NOTE).splitlines():
        if line.startswith(("| `im:", "| `contact:")):
            row = cells(line)
            scope, name = row[0].split(maxsplit=1)
            found[scope.strip("`")] = (row[1], name)
    return found


def test_both_documents_ask_for_the_same_scopes():
    guide = guide_scopes()
    assert guide == admin_scopes()
    groups = [group for group, _name in guide.values()]
    assert {group: groups.count(group) for group in set(groups)} == SCOPE_COUNTS


def option_rows(heading: str) -> list[tuple[str, str]]:
    """``(name, default)`` of the first table under a README heading."""
    rows: list[tuple[str, str]] = []
    lines = iter(read(README).splitlines())
    for line in lines:
        if line.startswith("###") and heading in line:
            break
    for line in lines:
        if line.startswith("| `"):
            row = cells(line)
            rows.append((row[0].strip("`"), row[1].strip("`")))
        elif rows or line.startswith("#"):
            break
    return rows


def shown(default: object) -> str:
    """How the README writes a Python default."""
    if default is None:
        return "不填"
    if isinstance(default, bool):
        return "true" if default else "false"
    return str(default)


@pytest.mark.parametrize(
    "heading, owner",
    [("`feishu_feed`", FeishuFeedTrigger), ("`feishu_router`", FeishuRouterPlugin)],
)
def test_every_documented_option_exists_with_that_default(heading, owner):
    parameters = inspect.signature(owner.__init__).parameters
    rows = option_rows(heading)
    assert len(rows) >= 4, rows  # the table was found
    for name, default in rows:
        assert name in parameters, f"{owner.__name__} has no option {name!r}"
        assert default == shown(parameters[name].default), name


def test_step_references_point_at_steps_that_exist():
    text = read(SETUP_GUIDE)
    steps = [int(n) for n in re.findall(r"^## 第 (\d+) 步", text, re.MULTILINE)]
    assert steps == list(range(1, len(steps) + 1)) and steps
    referenced = [
        int(n)
        for numbers in re.findall(r"第\s*(\d+(?:\s*[、,，和到～-]\s*\d+)*)\s*步", text)  # noqa: RUF001
        for n in re.findall(r"\d+", numbers)
    ]
    assert referenced
    assert set(referenced) <= set(steps), sorted(set(referenced) - set(steps))


def literals(module: str) -> list[str]:
    """The string constants in a module of the plugin."""
    tree = ast.parse(read(ROOT / "kohaku_feishu" / module))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def page_text() -> str:
    """What the settings page can say: its Python literals and its template."""
    template = re.sub(r"\n\s*", "", read(ROOT / "ui" / "index.js"))
    return "\n".join([*literals("ui_owner.py"), template])


@pytest.mark.parametrize(
    "sentence", QUOTED_FROM_THE_PAGE.values(), ids=list(QUOTED_FROM_THE_PAGE)
)
def test_what_the_documents_quote_from_the_page_is_on_the_page(sentence):
    # quoted by a document, or the second check would guard nothing
    assert sentence in read(README) + read(SETUP_GUIDE)
    assert sentence in page_text()


def test_the_guide_has_the_steps_of_the_page():
    titles = re.findall(PAGE_STEP, read(ROOT / "ui" / "index.js"))
    assert len(titles) == 5, titles
    steps = re.findall(r"^## 第 (\d+) 步：(.+)$", read(SETUP_GUIDE), re.M)  # noqa: RUF001
    assert steps == [(str(n), title) for n, title in enumerate(titles, 1)]


@pytest.mark.parametrize("path", [README, SETUP_GUIDE, ADMIN_NOTE], ids=lambda p: p.name)
def test_no_document_sends_the_reader_to_a_step_that_is_gone(path):
    titles = re.findall(PAGE_STEP, read(ROOT / "ui" / "index.js"))
    text = re.sub(r"装法一」?第 \d+ 步", "", read(path))
    for number, title in re.findall(r"第 (\d+) 步(?:「([^」]+)」)?", text):
        assert 1 <= int(number) <= len(titles), number
        assert title in ("", titles[int(number) - 1]), (number, title)


def test_the_guide_the_page_and_the_table_name_the_same_permissions():
    """One text to paste into Feishu: the page copies it, the guide shows it."""
    block = read(SETUP_GUIDE).split("```json\n")[1].split("```")[0]
    shown = json.loads(block)["scopes"]
    assert shown["user"] == []
    page = re.findall(r'^  \{ name: "([a-z_.:0-9]+)"', read(ROOT / "ui" / "index.js"), re.M)
    assert shown["tenant"] == page
    assert set(page) == set(guide_scopes()) and len(page) == 8


@pytest.mark.parametrize(
    "sentence", QUOTED_FROM_THE_LONG_CONNECTION, ids=["not_accepted", "status_403"]
)
def test_the_guide_quotes_the_refusals_as_they_are_raised(sentence):
    assert f"「{sentence}」" in read(SETUP_GUIDE)
    assert any(literal.startswith(sentence) for literal in literals("longconn.py"))


def test_the_guide_quotes_the_connection_limit_as_the_code_says_it():
    assert f"「{TOO_MANY_CONNECTIONS}」" in read(SETUP_GUIDE)


def test_the_readme_states_the_library_versions_the_package_declares():
    sentence = next((s for s in read(README).splitlines() if "处理三个库" in s), "")
    quoted = re.findall(r"`([\w-]+>=[^`]+)`", sentence)
    assert len(quoted) == 3, sentence
    manifest = yaml.safe_load(read(ROOT / "kohaku.yaml"))["python_dependencies"]
    assert sorted(quoted) == sorted(manifest)
    # not tomllib: the package supports Python 3.10
    pyproject = read(ROOT / "pyproject.toml")
    block = re.search(r"^dependencies = \[(.*?)^\]", pyproject, re.MULTILINE | re.DOTALL)
    assert block
    declared = re.findall(r'"([^"]+)"', block[1])
    assert set(quoted) <= set(declared), declared


@pytest.mark.parametrize("path", [README, SETUP_GUIDE], ids=lambda p: p.name)
def test_both_documents_quote_the_guard_reminder_as_the_page_says_it(path):
    assert QUOTED_FROM_THE_PAGE["unguarded"] in read(path)


@pytest.mark.parametrize(
    "line, module", QUOTED_FROM_THE_LOG.items(), ids=list(QUOTED_FROM_THE_LOG.values())
)
def test_the_log_lines_the_readme_quotes_are_the_ones_written(line, module):
    assert line in read(README)
    assert any(line in literal for literal in literals(module))


@pytest.mark.parametrize("path", [README, SETUP_GUIDE, ADMIN_NOTE], ids=lambda p: p.name)
def test_user_documents_carry_no_local_paths(path):
    # a drive letter, a UNC share or a unix home directory
    # (Feishu's own pages have /home/ in their addresses, so those go first)
    text = re.sub(r"https://open\.feishu\.cn/[A-Za-z0-9/._-]+", "", read(path))
    local = re.findall(r"\b[A-Za-z]:[\\/]|\\\\[\w-]+\\|/(?:home|Users)/\w", text)
    assert not local


# ── the words that ship with 0.2.0 ─────────────────────────────

CHAT_PROMPT = ROOT / "templates" / "feishu-chat" / "prompts" / "system.md"


def routed_prompt() -> str:
    """What an AI built by the router is actually told."""
    template = ROOT / "templates" / "feishu-chat" / "config.yaml"
    router = FeishuRouterPlugin(template=str(template))
    return router.build_config("p2p:ou_someone0001", "feishu-someone").system_prompt


@pytest.mark.parametrize("prompt", ["shipped", "routed"])
def test_the_prompt_leaves_drawing_to_the_tool_the_ai_has(prompt):
    """The switch can change any time, so the prompt may not say yes or no."""
    text = read(CHAT_PROMPT) if prompt == "shipped" else routed_prompt()
    lines = text.splitlines()
    denying = [line for line in lines if "画不了" in line]
    assert denying and all("feishu_draw" in line for line in denying), denying
    # turning it on is the operator's consent: not one of the things to send away
    spending = [line for line in lines if "花钱" in line]
    assert spending and all("feishu_draw" in line for line in spending), spending


@pytest.mark.parametrize("path", [README, SETUP_GUIDE, ADMIN_NOTE], ids=lambda p: p.name)
def test_nothing_shipped_calls_this_version_unreleased(path):
    # the Feishu application is "not released yet" in places, which is another matter
    assert not re.findall(r"0\.2\.0[^。\n]{0,4}还没发布", read(path))
    assert "生图功能还没有开" not in read(path)


def test_the_readme_tells_how_drawing_works():
    text = read(README)
    assert "\n## 画图\n" in text
    section = text.split("\n## 画图\n")[1].split("\n## ")[0]
    for words in (
        "默认开着",
        "取消勾选",
        "让 AI 能画图、改图",
        "没有张数上限",
        "不会自动重试",
        "画图还没开通",
        "允许当前分组生图",
        "ChatGPT",
    ):
        assert words in section, words
    untried = text.split("\n## 没验证过的事\n")[1].split("\n## ")[0]
    for words in ("私聊里画一张图", "照着发来的图修改", "群里看图和画图"):
        assert words in untried, words


def test_the_admin_note_agrees_about_what_was_tried_on_real_feishu():
    text = read(ADMIN_NOTE)
    assert "没有用真的飞书应用试过" not in text
    assert "长连接" in text.split("## 做到了哪一步")[1]
    assert "读到了机器人名字" in text.split("## 做到了哪一步")[1]
    assert "0.1.2 及以前" in text and "已安装的 0.1.2" not in text
    assert "ChatGPT" in text.split("\n## 画图")[1].split("\n## ")[0]


# ── nobody has to be approved (0.2.1) ──────────────────────────


@pytest.mark.parametrize("path", [README, SETUP_GUIDE, ADMIN_NOTE], ids=lambda p: p.name)
def test_no_document_asks_anybody_to_be_approved(path):
    text = read(path)
    gone = ("待批准", "允许名单", "已忽略", "点 **允许**", "点了「允许」")
    gone += ("默认谁都不回", "批准自己")
    assert [words for words in gone if words in text] == []
    # what replaces it: the console's range decides who, 移除 stops one of them
    assert "可用范围" in text and "移除" in text


def test_the_admin_note_says_who_can_use_it_and_where_their_words_go():
    section = read(ADMIN_NOTE).split("\n## 机器人读什么、不读什么\n")[1].split("\n## ")[0]
    for words in (
        "能找到这个机器人的人都能用",
        "保存在运行 KT 的那台电脑上",
        "发给模型服务",
        "可用范围",
        "移除",
        "没有在真的飞书上核实",
    ):
        assert words in section, words


def test_the_readme_says_what_remove_and_restore_do():
    text = read(README)
    for words in ("不用你先批准", "在用的人和群", "不回复的", "不会自动加回"):
        assert words in text, words
    drawing = text.split("\n## 画图\n")[1].split("\n## ")[0]
    assert "能用机器人的人" in drawing


def test_the_guide_answers_the_missing_input_box_by_feishu_s_own_words():
    text = read(SETUP_GUIDE)
    step3 = text.split("## 第 3 步")[1].split("## 第 4 步")[0]
    assert "开权限和加事件是两回事" in step3
    entry = text.split("\n**Q9：暂时无法给该机器人发消息")[1]  # noqa: RUF001
    entry = entry.split("\n**Q")[0].split("\n---")[0]
    for words in (
        "im:message.p2p_msg:readonly",
        "应用身份",
        "接收消息",
        "已上线",
        "第 1 步",
        "第 3 步",
        "重新创建版本",
        "还没有确认",
    ):
        assert words in entry, words


@pytest.mark.parametrize("path", [README, SETUP_GUIDE, ADMIN_NOTE], ids=lambda p: p.name)
def test_removing_a_person_and_removing_a_group_are_told_apart(path):
    text = read(path)
    assert "在私聊和所有群里都得不到回复" in text
    assert "不会让那个群进名单" in text
    assert "群里的人私聊机器人不受影响" in text
    assert "也不保存这个群里的消息" in text


def test_the_admin_note_warns_that_0_2_0_kept_no_record_of_removals():
    text = read(ADMIN_NOTE)
    assert "0.2.0 里移除过的人和群没有留下记录" in text
    assert "需要再移除一次" in text


# ── where the chat template is, and which version this is (0.2.1) ──


@pytest.mark.parametrize("path", [README, SETUP_GUIDE, ADMIN_NOTE], ids=lambda p: p.name)
def test_no_document_points_at_the_old_place_of_the_template(path):
    assert not re.findall(r"creatures[/\\]+feishu-chat", read(path))


def test_the_readme_sends_the_reader_to_files_that_exist():
    text = read(README)
    for path in ("templates/feishu-chat/config.yaml", "templates/feishu-chat/prompts/system.md"):
        assert path in text.replace("\\", "/"), path
        assert (ROOT / path).is_file(), path


def test_the_readme_names_the_package_version_it_ships_in():
    version = yaml.safe_load(read(ROOT / "kohaku.yaml"))["version"]
    text = read(README)
    named = re.findall(r"kohaku-feishu-bot[- ](\d+\.\d+\.\d+)", text)
    assert named and set(named) == {version}, named


# ── drawing is on until switched off (0.2.2) ───────────────────


@pytest.mark.parametrize("path", [README, ADMIN_NOTE], ids=lambda p: p.name)
def test_nothing_shipped_still_says_drawing_starts_off(path):
    lines = [line for line in read(path).splitlines() if "画图" in line]
    assert [line for line in lines if "默认关" in line or "先在设置页打开" in line] == []


def test_the_admin_note_says_at_the_top_that_drawing_is_on():
    top = read(ADMIN_NOTE).split("\n## ")[0]
    for words in ("画图默认开着", "文字和当参考的图", "画图的服务", "取消勾选"):
        assert words in top, words


def test_the_readme_tells_what_an_upgrade_does_to_the_drawing_switch():
    section = read(README).split("\n### 升级\n")[1].split("\n### ")[0]
    for words in ("没动过画图开关", "变成开", "关过的仍然是关"):
        assert words in section, words


@pytest.mark.parametrize("path", [README, ADMIN_NOTE], ids=lambda p: p.name)
def test_private_text_is_no_longer_called_untried_on_real_feishu(path):
    text = read(path)
    assert "收发消息没有在真的飞书上验证过" not in text
    assert "真人发消息、机器人回复还没有验证" not in text


# ── names on the settings page (0.2.2) ─────────────────────────

CONTACT_SCOPES = ("contact:contact.base:readonly", "contact:user.base:readonly")


def test_the_two_contact_scopes_are_offered_as_optional():
    guide = guide_scopes()
    for scope in CONTACT_SCOPES:
        assert guide[scope][0] == "可选", scope


@pytest.mark.parametrize("path", [README, SETUP_GUIDE, ADMIN_NOTE], ids=lambda p: p.name)
def test_no_document_still_says_contact_permissions_are_left_alone(path):
    text = read(path)
    gone = ["没申请任何通讯录", "不申请通讯录", "通讯录类权限"]
    gone += ["和通讯录权限，说明见"]  # noqa: RUF001
    assert [words for words in gone if words in text] == []


def test_the_admin_note_says_what_the_contact_permissions_are_for():
    text = read(ADMIN_NOTE)
    for words in (
        "只取姓名",
        "只在设置页显示",
        "不额外交给 AI",
        "通讯录权限范围",
        "与应用的可用范围一致",
        "共 8 项",
    ):
        assert words in text, words


def test_the_guide_says_a_new_permission_needs_a_new_release():
    step1 = read(SETUP_GUIDE).split("## 第 1 步")[1].split("## 第 2 步")[0]
    assert "姓名" in step1 and "重新创建版本" in step1 and "不开也能用" in step1


# ── what 0.2.2 showed on the real Feishu ───────────────────────


@pytest.mark.parametrize("path", [README, ADMIN_NOTE], ids=lambda p: p.name)
def test_editing_a_sent_picture_is_no_longer_called_untried_in_private_chat(path):
    text = read(path)
    old = ("照图修改、在群里画，还没有", "照着发来的图修改、在群里画，还没有")  # noqa: RUF001
    assert [words for words in old if words in text] == []
    assert "看同事发来的图、照图修改" not in text
    assert "群里 @、照图修改" not in text
    assert "私聊里照着发来的图修改" in text


def test_the_guide_says_which_data_range_to_pick():
    step1 = read(SETUP_GUIDE).split("## 第 1 步")[1].split("## 第 2 步")[0]
    for words in ("权限可访问的数据范围", "与应用的可用范围一致", "保存", "创建新版本"):
        assert words in step1, words


# ── restarting KohakuTerrarium (0.2.3) ─────────────────────────


def test_the_readme_says_why_to_upgrade_past_0_2_2():
    section = read(README).split("\n### 升级\n")[1].split("\n### ")[0]
    for words in ("0.2.2 和更早的版本", "没人回", "忘了之前聊过的内容", "0.2.3 修好了"):
        assert words in section, words


@pytest.mark.parametrize("path", [README, ADMIN_NOTE], ids=lambda p: p.name)
def test_the_wait_for_restored_sessions_is_told_with_its_limit(path):
    text = read(path)
    for words in ("KT 恢复完一个会话", "卡住不动", "要重启 KT"):
        assert words in text, words


# ── the sandbox and the providers' models (0.2.4) ──────────────


@pytest.mark.parametrize("path", [README, ADMIN_NOTE], ids=lambda p: p.name)
def test_the_sandbox_is_told_with_its_limits(path):
    (part,) = [p for p in read(path).split("\n**沙箱") if p.startswith("（0.2.4 起）")]  # noqa: RUF001
    for words in ("第二道墙", "不能联网", "不是虚拟机", "Windows 上没有", "不在沙箱里"):
        assert words in part, words


def test_the_guide_names_the_groups_of_models_as_the_page_does():
    for words in ("「已经添加的」", "「供应商还有的」"):
        assert words in read(SETUP_GUIDE)
        assert f'"{words[1:-1]}"' in read(ROOT / "ui" / "index.js")
    assert str(ui_owner._MAX_CONTEXT) in read(SETUP_GUIDE)


def test_the_admin_note_says_who_is_asked_for_the_list_of_models():
    assert "models.dev" in read(ADMIN_NOTE)


# ── finding the bot, and people from outside the company ───────


def question(title: str) -> str:
    (found,) = [p for p in read(SETUP_GUIDE).split("\n**Q") if title in p.split("\n")[0]]
    return found


def test_the_guide_helps_a_colleague_who_cannot_find_the_bot():
    text = question("同事搜不到机器人")
    for words in ("「联系人」", "可用范围", "只保存不生效", "已上线", "禁用成员", "缓存", "Q12"):
        assert words in text, words


def test_the_guide_tells_how_outsiders_get_in_and_that_it_is_untried():
    text = question("公司外的人")
    for words in ("对外共享", "允许外部用户与机器人单聊", "需审核", "分享", "没有试过", "短代号"):
        assert words in text, words
    for path in (README, SETUP_GUIDE):
        assert "只有你们公司内部能用" not in read(path) and "只在本公司用" not in read(path)
