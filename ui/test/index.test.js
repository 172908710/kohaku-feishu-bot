// The settings page against the SDK mock host (aliased in vitest.config.js).
import { readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, describe, expect, test, vi } from "vitest"
import { h, KeepAlive } from "vue"
import { confirm, createMockHost } from "@kohakuterrarium/ui-sdk"

import register, { formatTime, SettingsSection } from "../index.js"

// Read from disk: vitest hands an imported stylesheet over as an empty string.
const here = dirname(fileURLToPath(import.meta.url))
const css = readFileSync(join(here, "..", "style.css"), "utf8")

// What the dashboard's SDK has: older versions of KohakuTerrarium miss some.
vi.mock("@kohakuterrarium/ui-sdk", async (importOriginal) => {
  const real = await importOriginal()
  return { ...real, confirm: vi.fn(real.confirm) }
})

afterEach(() => {
  vi.clearAllMocks()
  delete navigator.clipboard
})

const APP = "cli_a1b2c3d4e5f60718"
const OTHER_APP = "cli_0f9e8d7c6b5a4321"
const ABOUT = {
  package: "kohaku-feishu-bot",
  version: "0.3.1",
  text: "基于 KohakuTerrarium",
  url: "https://github.com/Kohaku-Lab/KohakuTerrarium",
}
const ACTIONS = [
  "save_connect",
  "test",
  "disconnect",
  "delete_credentials",
  "restore",
  "remove",
  "set_label",
  "set_store_unmentioned",
  "set_drawing",
  "clear_history",
  "prepare_router",
  "list_models",
  "list_provider_models",
  "set_model",
]
const MODELS = [
  { id: "fake/m-a", name: "m-a", provider: "fake" },
  { id: "other/m-b", name: "m-b", provider: "other" },
]
const listing = (over = {}) => ({ ok: true, message: "", models: MODELS, current: "", ...over })
const catalog = (over = {}) => ({ ok: true, message: "", models: [], failed: [], ...over })
const ROUTER = "@kohaku-feishu-bot/creatures/feishu-router"
const WORKDIR = "C:\\Users\\kt\\feishu-bot\\work\\router"

function setup(over = {}) {
  return {
    app_status: "unknown",
    message_seen: false,
    default_model: false,
    router_config: ROUTER,
    router_workdir: WORKDIR,
    ...over,
  }
}

function person(over = {}) {
  return {
    type: "p2p",
    id: "ou_a3f9c2d1e0b4",
    label: "",
    code: "#a3f9",
    name: "",
    first_seen: 1766400000,
    last_seen: 1766403600,
    ...over,
  }
}

const group = (over = {}) => person({ type: "group", id: "oc_9c12ab34cd56", code: "#9c12", ...over })

const app = (appId = APP, over = {}) => ({ app_id: appId, has_secret: !!appId, from_env: false, ...over })

function connection(state = "connected", text = "已连接", over = {}) {
  return { state, text, detail: "", bot_name: "小助手", held_by_settings: true, auto_connect: true, ai_count: 0, routers: 0, ...over }
}

function makeState(over = {}) {
  return {
    admin: true,
    app: app(),
    connection: connection(),
    warnings: [],
    settings_error: "",
    allowed: [],
    ignored: [],
    name_scopes: [],
    store_unmentioned: false,
    drawing: { enabled: false, last_failure: null },
    setup: setup(),
    about: { ...ABOUT },
    ...over,
  }
}

function open(state = makeState(), { actions = {}, ...options } = {}) {
  const replies = Object.fromEntries(ACTIONS.map((name) => [name, () => ({ ok: true, message: `${name} 完成` })]))
  replies.prepare_router = () => ({ ok: true, message: "工作目录已经准备好。", path: WORKDIR })
  replies.list_models = () => listing()
  replies.list_provider_models = () => catalog()
  const host = createMockHost({
    package: "kohaku-feishu-bot",
    locale: "en",
    ...options,
    owner: { state, actions: { ...replies, ...actions } },
  })
  return { host, page: mount(SettingsSection) }
}

const at = (wrapper, name) => wrapper.find(`[data-test="${name}"]`)
const all = (wrapper, name) => wrapper.findAll(`[data-test="${name}"]`)
const noted = (host, type) => host.notifications.filter((n) => n.type === type).map((n) => n.message)
// these two are the page's own readings; the rest is what someone clicked
const READINGS = ["list_models", "list_provider_models"]
const acted = (host) => host.ownerCalls.filter((call) => !READINGS.includes(call.action))
const reads = (host, action = "list_models") => host.ownerCalls.filter((call) => call.action === action).length
const disabled = (wrapper) => wrapper.attributes("disabled") !== undefined

async function click(wrapper, name) {
  await at(wrapper, name).trigger("click")
  await flushPromises()
}

test("registers the settings section under the id kohaku.yaml names", async () => {
  const host = createMockHost({ package: "kohaku-feishu-bot" })
  await host.register(register)
  expect([...host.registered.settings.keys()]).toEqual(["feishu-bot"])
  expect(host.registered.settings.get("feishu-bot").component).toBe(SettingsSection)
})

// ext/sdk/exports.js at KohakuTerrarium 3.0.0rc1, the oldest the package declares.
const SDK_3_0 = [
  "SDK_VERSION", "ActionButton", "SettingsGroup", "SettingsRow", "NewSessionDialog",
  "satisfiesRange", "defineExtension", "useExtension", "useOwner", "useWidget", "useOverlay",
  "useMessageBlock", "useMessage", "useFileView", "useGraphNode", "OwnerCallError", "useHost",
  "useWorkContext", "useSession", "useCreature", "useSessionEvents", "useLocale", "useTheme",
  "THEME_TOKENS", "notify", "notifyDesktop", "openExternal", "hostInfo", "confirm", "openTab",
  "openChat", "FRAME_PROTOCOL", "FRAME_MESSAGES", "FRAME_SUPPORTED",
  "FrameIsolationUnsupportedError", "createFrameBridge",
]

// A named import of a missing name keeps the whole page from loading.
test("imports by name only what KohakuTerrarium 3.0's SDK has", () => {
  const source = readFileSync(join(here, "..", "index.js"), "utf8")
  const names = [...source.matchAll(/import\s*\{([^}]*)\}\s*from\s*"@kohakuterrarium\/ui-sdk"/g)]
    .flatMap(([, list]) => list.split(",").map((name) => name.trim().split(/\s+as\s+/)[0]))
    .filter(Boolean)
  expect(names).toContain("useOwner") // the import line really was found
  expect(names.filter((name) => !SDK_3_0.includes(name))).toEqual([])
})

test("times are local MM-DD HH:MM, and a dash when unknown", () => {
  expect(formatTime(new Date(2026, 11, 3, 9, 5).getTime() / 1000)).toBe("12-03 09:05")
  expect(formatTime(null)).toBe("—")
  expect(formatTime(undefined)).toBe("—")
})

describe("connection", () => {
  test.each([
    ["no_credentials", "还没填凭证", ""],
    ["disconnected", "没连接", ""],
    ["connecting", "连接中", ""],
    ["connected", "已连接", ""],
    ["reconnecting", "重连中", "连接断开了，正在重连。"],
    ["bad_credentials", "App ID 或 App Secret 不正确", "飞书拒绝了凭证，请重新填写。"],
    ["in_use", "被另一个 KohakuTerrarium 占用", "关掉另一个之后会自动连上。"],
    ["offline", "网络不通", "连不上飞书服务器，会自动重试。"],
    ["error", "连接出错", "出错了（KeyError）"],
  ])("state %s is shown in words", (state, text, detail) => {
    const { page } = open(makeState({ connection: connection(state, text, { detail }) }))
    const line = at(page, "status").text()
    expect(line).toContain(text)
    expect(line).toContain(detail)
    // the bot's name belongs to a working connection only
    expect(line.includes("小助手")).toBe(state === "connected")
  })

  test("how many AIs are using the bot, when any are", async () => {
    const { host, page } = open()
    expect(at(page, "status").text()).not.toContain("正在使用的 AI")
    host.emit("state", makeState({ connection: connection("connected", "已连接", { ai_count: 2 }) }))
    await flushPromises()
    expect(at(page, "status").text()).toContain("正在使用的 AI：2 个")
  })

  test("says feishu-router is running when one is", () => {
    const { page } = open(makeState({ connection: connection("connected", "已连接", { routers: 1 }) }))
    expect(at(page, "routers").text()).toBe("feishu-router 运行中")
    expect(at(page, "status").text()).toContain("feishu-router 运行中")
    expect(at(page, "routers").classes()).toEqual(["fs-muted"])
  })

  test("says nothing about feishu-router when none runs", () => {
    const { page } = open()
    expect(at(page, "routers").exists()).toBe(false)
    expect(page.text()).not.toContain("feishu-router 运行中")
  })

  test("says what brings the bot online after a restart", () => {
    const { page } = open()
    expect(at(page, "connection").text()).toContain(
      "重启 KohakuTerrarium 之后，要打开一次这个页面，或者启动使用飞书的 AI，机器人才会上线。",
    )
  })

  test("warnings and the settings error sit above everything else", () => {
    const warnings = ["两种方式同时在用。", "另一个应用也还连着。"]
    const { page } = open(makeState({ warnings, settings_error: "设置文件读不了。" }))
    expect(all(page, "warning").map((w) => w.text())).toEqual(warnings)
    expect(at(page, "settings-error").text()).toBe("设置文件读不了。")
    const html = page.html()
    expect(html.indexOf("设置文件读不了。")).toBeLessThan(html.indexOf('data-test="connection"'))
  })
})

describe("AIs that are handed nothing from Feishu", () => {
  const held = (reason, ...names) => names.map((name) => ({ name, reason }))
  const linesOf = (page) => page.findAll('[data-test="unguarded"]')
  const linesFor = (unguarded) => linesOf(open(makeState({ unguarded })).page)
  const WHY = {
    scope: "它没有指定只负责哪一个会话，或指定了不止一个，一处聊到的话会被带到别处。请在左侧「运行中」里点它的「对话操作」→「结束对话」，再改用 feishu-router（接通步骤第 5 步的「启动」），每个人、每个群各有一个 AI；自己写配置的，让 feishu_feed 的 conversations 只写一个会话，改完从 KT 的「新对话」重新启动一个，不要恢复旧会话（旧会话里还留着别人的聊天）。",
    no_guard: "安全限制（feishu_guard）装不上。请重新启动这个 AI；还是不行，看 KT 日志里 feishu_feed 开头的提示。",
    no_sandbox: "沙箱（sandbox）装不上。请重新启动这个 AI；还是不行，看 KT 日志里 feishu_feed 开头的提示。",
    wired: "它的回复接到了别的 AI（输出连线），那个 AI 会照着做事。请在 KT 里删掉这条连线（或配置里的 output_wiring），删掉后自动恢复。",
    format: "它的工具格式不是 native，这种格式下 KT 会直接执行回复文字里的一些内部命令，不经过安全限制。请在它的配置里删掉 tool_format 或改成 native，再重新启动它；feishu-router 建的 AI 请改它的模板。",
    external: "它是外部 AI（由 KT 以外的智能体程序驱动），本插件限制不了那个程序能做什么。请换成 KT 自己运行的 AI。",
    no_lock: "这台电脑上的 KohakuTerrarium 锁不住安全限制。请升级到 3.0 或更新的版本。",
  }
  const sentence = (names, reason) => `飞书消息没有交给这些 AI：${names}。原因：${WHY[reason]}`

  test("says nothing when there is none", () => {
    expect(linesFor([])).toHaveLength(0)
    expect(linesFor(undefined)).toHaveLength(0)
  })

  test.each(Object.keys(WHY))("says why and what to do, as a warning: %s", (reason) => {
    const lines = linesFor(held(reason, "feishu-chat"))
    expect(lines.map((line) => line.text())).toEqual([sentence("feishu-chat", reason)])
    expect(lines[0].classes()).toEqual(["fs-alert", "fs-alert-warn"])
  })

  test("has one line for each reason", () => {
    const lines = linesFor([...held("wired", "b"), ...held("format", "a", "c")])
    expect(lines.map((line) => line.text())).toEqual([sentence("b", "wired"), sentence("a、c", "format")])
  })

  test("lists three names at most, then how many there are", () => {
    const text = (...names) => linesFor(held("no_guard", ...names))[0].text()
    expect(text("a", "b", "c")).toBe(sentence("a、b、c", "no_guard"))
    expect(text("a", "b", "c", "d", "e")).toBe(sentence("a、b、c 等 5 个", "no_guard"))
  })

  test("follows a push, and a name stays plain text", async () => {
    const { host, page } = open()
    const evil = "<img src=x onerror=alert(1)>"
    host.emit("state", makeState({ unguarded: held("wired", evil) }))
    await flushPromises()
    expect(linesOf(page)[0].text()).toBe(sentence(evil, "wired"))
    expect(page.findAll("img")).toHaveLength(0)
    host.emit("state", makeState({ unguarded: [] }))
    await flushPromises()
    expect(linesOf(page)).toHaveLength(0)
  })
})

describe("credentials", () => {
  test("the secret is a password box that is never filled in", () => {
    const { page } = open()
    const secret = at(page, "app-secret")
    expect(secret.attributes("type")).toBe("password")
    expect(secret.attributes("autocomplete")).toBe("new-password")
    expect(secret.attributes("placeholder")).toBe("已保存，留空表示不改")
    expect(secret.element.value).toBe("")
    expect(at(page, "app-id").element.value).toBe(APP)
    expect(at(page, "from-env").exists()).toBe(false)
  })

  test("nothing saved yet: an empty form and nothing to delete", () => {
    const { page } = open(makeState({ app: app(""), connection: connection("no_credentials", "还没填凭证") }))
    expect(at(page, "app-id").element.value).toBe("")
    expect(at(page, "app-secret").attributes("placeholder")).toBe("应用的 App Secret")
    expect(disabled(at(page, "delete"))).toBe(true)
  })

  test("credentials from the environment are called that", () => {
    const { page } = open(makeState({ app: app(APP, { from_env: true }) }))
    expect(at(page, "from-env").text()).toContain("环境变量")
    expect(at(page, "app-secret").attributes("placeholder")).toBe("来自环境变量")
  })

  test("saving sends both fields, empties the secret at once and waits", async () => {
    let finish
    const { host, page } = open(makeState(), {
      actions: { save_connect: () => new Promise((resolve) => (finish = resolve)) },
    })
    await at(page, "app-id").setValue("cli_new")
    await at(page, "app-secret").setValue("s3cret")
    await page.find("form").trigger("submit")
    expect(acted(host)).toEqual([{ action: "save_connect", args: { app_id: "cli_new", app_secret: "s3cret" } }])
    expect(at(page, "app-secret").element.value).toBe("")
    for (const name of ["save", "test", "disconnect", "delete", "clear-history"]) {
      expect(disabled(at(page, name)), name).toBe(true)
    }
    await page.find("form").trigger("submit") // Enter again while it runs
    expect(acted(host)).toHaveLength(1)

    finish({ ok: false, message: "App ID 或 App Secret 不正确，没有保存。" })
    await flushPromises()
    expect(noted(host, "error")).toEqual(["App ID 或 App Secret 不正确，没有保存。"])
    expect(noted(host, "success")).toEqual([])
    expect(disabled(at(page, "save"))).toBe(false)
  })

  test("a blank secret is sent as blank, so the saved one is kept", async () => {
    const { host, page } = open(makeState())
    await page.find("form").trigger("submit")
    await flushPromises()
    expect(acted(host)).toEqual([{ action: "save_connect", args: { app_id: APP, app_secret: "" } }])
  })

  test("test and disconnect report the backend's sentence", async () => {
    const { host, page } = open()
    await click(page, "test")
    await click(page, "disconnect")
    expect(acted(host)).toEqual([
      { action: "test", args: {} },
      { action: "disconnect", args: {} },
    ])
    expect(noted(host, "success")).toEqual(["test 完成", "disconnect 完成"])
  })

  test("a call the backend never answered is reported in Chinese", async () => {
    const fail = (message) => () => {
      throw new Error(message)
    }
    const { host, page } = open(makeState(), {
      actions: { test: fail("Network Error"), disconnect: fail("只有管理员可以操作") },
    })
    await click(page, "test")
    await click(page, "disconnect")
    expect(noted(host, "error")).toEqual(["操作没有完成，请刷新页面后重试。", "只有管理员可以操作"])
    expect(disabled(at(page, "test"))).toBe(false)
  })

  test("the App ID box follows the saved one until the user types", async () => {
    const { host, page } = open()
    host.emit("state", makeState({ app: app(OTHER_APP) }))
    await flushPromises()
    expect(at(page, "app-id").element.value).toBe(OTHER_APP)
    await at(page, "app-id").setValue("cli_typing")
    host.emit("state", makeState({ app: app(APP) }))
    await flushPromises()
    expect(at(page, "app-id").element.value).toBe("cli_typing")
  })
})

describe("deleting the credentials", () => {
  test("asks first, naming the app, with clearing off by default", async () => {
    const { host, page } = open()
    await click(page, "delete")
    expect(at(page, "delete-box").text()).toContain(APP)
    expect(at(page, "delete-clear").element.checked).toBe(false)
    expect(acted(host)).toEqual([])

    await click(page, "delete-yes")
    expect(acted(host)).toEqual([{ action: "delete_credentials", args: { app_id: APP, clear_history: false } }])
    expect(at(page, "delete-box").exists()).toBe(false)
  })

  test("clears the history too when ticked, and forgets the tick next time", async () => {
    const { host, page } = open()
    await click(page, "delete")
    await at(page, "delete-clear").setValue(true)
    await click(page, "delete-yes")
    expect(acted(host).at(-1).args).toEqual({ app_id: APP, clear_history: true })
    await click(page, "delete")
    expect(at(page, "delete-clear").element.checked).toBe(false)
  })

  test("cancel calls nothing", async () => {
    const { host, page } = open()
    await click(page, "delete")
    await click(page, "delete-no")
    expect(acted(host)).toEqual([])
    expect(at(page, "delete-box").exists()).toBe(false)
  })

  test("sends the app the box named even if the page moved on", async () => {
    const { host, page } = open()
    await click(page, "delete")
    host.emit("state", makeState({ app: app(OTHER_APP) }))
    await flushPromises()
    expect(at(page, "delete-box").text()).toContain(APP)
    await click(page, "delete-yes")
    expect(acted(host).at(-1).args.app_id).toBe(APP)
  })
})

describe("clearing the history", () => {
  test("only after the second yes, with the app named and Chinese buttons", async () => {
    const { host, page } = open()
    host.state.confirmAnswer = false
    await click(page, "clear-history")
    expect(acted(host)).toEqual([])
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining(APP), "清空聊天记录", {
      confirmButtonText: "清空",
      cancelButtonText: "取消",
    })

    host.state.confirmAnswer = true
    await click(page, "clear-history")
    expect(acted(host)).toEqual([{ action: "clear_history", args: { app_id: APP } }])
  })

  test("says what is and is not cleared", () => {
    const { page } = open()
    const text = at(page, "history").text()
    for (const words of ["聊天内容", "在用和不回复的名单", "KohakuTerrarium 里 AI 的对话记录", "飞书里的消息"]) {
      expect(text).toContain(words)
    }
  })

  test("a failure is shown as one", async () => {
    const message = "聊天记录没有完全清干净，请再试一次。"
    const { host, page } = open(makeState(), { actions: { clear_history: () => ({ ok: false, message }) } })
    await click(page, "clear-history")
    expect(noted(host, "error")).toEqual([message])
  })

  test("still works after every credential is deleted", async () => {
    const state = makeState({ app: app(""), connection: connection("no_credentials", "还没填凭证") })
    const { host, page } = open(state)
    expect(disabled(at(page, "clear-history"))).toBe(false)
    await click(page, "clear-history")
    expect(confirm.mock.calls[0][0]).toContain("最近用过的应用")
    expect(acted(host)).toEqual([{ action: "clear_history", args: { app_id: "" } }])
  })

  test("sends the app the box named even if the page moved on", async () => {
    const { host, page } = open()
    const clicked = at(page, "clear-history").trigger("click")
    host.emit("state", makeState({ app: app(OTHER_APP) })) // while the box is open
    await clicked
    await flushPromises()
    expect(acted(host)).toEqual([{ action: "clear_history", args: { app_id: APP } }])
  })
})

const REACH = "公司里能找到这个机器人的人都能用，会用掉模型的额度；想限制范围，到飞书后台改应用的「可用范围」。"

describe("who uses the bot", () => {
  const both = [person(), group({ name: "项目群", last_seen: null })]

  test("each row says who it is and when they last wrote", () => {
    const { page } = open(makeState({ allowed: both }))
    const card = at(page, "allowed")
    expect(card.text()).toContain("在用的人和群（2）")
    expect(at(card, "reach").text()).toBe(REACH)
    expect(card.text()).toContain("让对方现在再发一条消息")
    const [first, second] = all(page, "allowed-row").map((row) => row.text())
    for (const words of ["私聊", "#a3f9", `最近 ${formatTime(1766403600)}`]) expect(first).toContain(words)
    for (const words of ["群", "项目群", "#9c12", "最近 —"]) expect(second).toContain(words)
  })

  test("nobody is asked about: no queue and no button to let someone in", () => {
    const { page } = open(makeState({ allowed: both }))
    for (const name of ["pending", "pending-row", "allow", "ignore"]) {
      expect(at(page, name).exists(), name).toBe(false)
    }
    expect(page.text()).not.toMatch(/待批准|批准自己|允许名单|已忽略/)
  })

  test("the empty list says how someone gets onto it", () => {
    const { page } = open()
    const text = at(page, "allowed").text()
    expect(text).toContain("还没有人用过")
    expect(text).toContain("或在群里 @ 它")
    expect(at(at(page, "allowed"), "reach").text()).toBe(REACH)
  })

  test("a half-typed label survives a push", async () => {
    const { host, page } = open(makeState({ allowed: both }))
    await at(all(page, "allowed-row")[0], "label").setValue("张")
    host.emit("state", makeState({ allowed: [person({ last_seen: 1766410000 }), both[1]] }))
    await flushPromises()
    expect(at(all(page, "allowed-row")[0], "label").element.value).toBe("张")
  })
})

describe("names", () => {
  const who = (page) => at(at(page, "allowed"), "who")
  const hint = (page) => at(page, "name-hint")

  test("a row with a name shows it and keeps the short code", () => {
    const { page } = open(makeState({ allowed: [person({ name: "王小明" }), group({ name: "项目群" })] }))
    const [first, second] = all(page, "allowed-row").map((row) => row.text())
    for (const words of ["王小明", "#a3f9"]) expect(first).toContain(words)
    for (const words of ["项目群", "#9c12"]) expect(second).toContain(words)
    expect(who(page).exists()).toBe(false)
    expect(hint(page).exists()).toBe(false)
  })

  test("how to tell who a row is, only while a row has no name", () => {
    const { page } = open(makeState({ allowed: [person({ name: "王小明" }), group()] }))
    expect(who(page).exists()).toBe(true)
  })

  test.each([
    [
      ["获取通讯录基本信息", "获取用户基本信息", "查看群信息"],
      "想直接显示姓名和群名：到飞书后台的「权限管理」开通「获取通讯录基本信息」「获取用户基本信息」「查看群信息」，再重新发布一次，管理员审核通过后生效。",
    ],
    [["获取用户基本信息"], "想直接显示姓名：到飞书后台的「权限管理」开通「获取用户基本信息」，再重新发布一次，管理员审核通过后生效。"],
    [["查看群信息"], "想直接显示群名：到飞书后台的「权限管理」开通「查看群信息」，再重新发布一次，管理员审核通过后生效。"],
  ])("says what to open: %j", (scopes, words) => {
    const { page } = open(makeState({ allowed: [person()], name_scopes: scopes }))
    expect(hint(page).text()).toBe(words)
  })

  test("removing asks with the name", async () => {
    const { host, page } = open(makeState({ allowed: [person({ name: "王小明" })] }))
    host.state.confirmAnswer = false
    await click(page, "remove")
    expect(confirm.mock.calls[0][0]).toContain("「王小明」（私聊 #a3f9）")
  })

  test("a name is text, never markup", () => {
    const evil = "<img src=x onerror=alert(1)>"
    const { page } = open(makeState({ allowed: [person({ name: evil })] }))
    expect(at(page, "allowed-row").text()).toContain(evil)
    expect(at(page, "allowed-row").find("img").exists()).toBe(false)
  })
})

describe("removing and restoring", () => {
  test("a label is saved only once it differs, and can be emptied", async () => {
    const { host, page } = open(makeState({ allowed: [person({ label: "张三", name: "San" })] }))
    const row = at(page, "allowed-row")
    for (const words of ["私聊", "San", "#a3f9", `最近 ${formatTime(1766403600)}`]) {
      expect(row.text()).toContain(words)
    }
    expect(at(row, "label").element.value).toBe("张三")
    expect(disabled(at(row, "save-label"))).toBe(true)
    await at(row, "label").setValue("张三丰")
    await click(row, "save-label")
    await at(row, "label").setValue("")
    await click(row, "save-label")
    expect(acted(host).map((call) => call.args.label)).toEqual(["张三丰", ""])
    expect(acted(host)[0]).toEqual({
      action: "set_label",
      args: { type: "p2p", id: "ou_a3f9c2d1e0b4", label: "张三丰" },
    })
  })

  test("removing asks first", async () => {
    const { host, page } = open(makeState({ allowed: [group({ label: "项目组" })] }))
    host.state.confirmAnswer = false
    await click(page, "remove")
    expect(acted(host)).toEqual([])
    const [message, title, options] = confirm.mock.calls[0]
    expect(message).toBe(
      "把「项目组」（群 #9c12）移除？移除后立刻生效：只是这个群不回，也不保存这个群里的消息；群里的人私聊机器人照常。要再回复，在「不回复的」里点恢复。",
    )
    expect(title).toBe("移除")
    expect(options).toEqual({ confirmButtonText: "移除", cancelButtonText: "取消" })

    host.state.confirmAnswer = true
    await click(page, "remove")
    expect(acted(host)).toEqual([{ action: "remove", args: { type: "group", id: "oc_9c12ab34cd56" } }])
  })

  test("removing a person says it reaches into groups too", async () => {
    const { host, page } = open(makeState({ allowed: [person({ label: "张三" })] }))
    host.state.confirmAnswer = false
    await click(page, "remove")
    expect(confirm.mock.calls[0][0]).toBe(
      "把「张三」（私聊 #a3f9）移除？移除后立刻生效：这个人在私聊和群里都得不到回复，也不保存他的消息。要再回复，在「不回复的」里点恢复。",
    )
  })

  test("the ones not answered are folded away and each can be restored", async () => {
    const { host, page } = open(makeState({ ignored: [person({ first_seen: null, last_seen: null })] }))
    expect(at(page, "ignored").element.open).toBe(false)
    expect(at(page, "ignored").text()).toContain("不回复的（1）")
    expect(at(page, "ignored").text()).toContain("机器人不回复，也不保存他们的消息")
    await click(page, "restore")
    expect(acted(host)).toEqual([{ action: "restore", args: { type: "p2p", id: "ou_a3f9c2d1e0b4" } }])
  })
})

describe("no computer control", () => {
  test("nothing on the page offers or mentions a person's computer", async () => {
    const { page } = open(makeState({ allowed: [person({ label: "张三", computer: "pc.example.com" })] }))
    expect(at(page, "computer").exists()).toBe(false)
    expect(page.text()).not.toMatch(/绑定|pc\.example\.com|MCP/)
    await at(page, "delete").trigger("click")
    expect(at(page, "delete-box").text()).not.toContain("电脑会解除")
  })
})

describe("options", () => {
  test("the switch sends the new value and shows what is saved", async () => {
    const { host, page } = open()
    const box = at(page, "store-unmentioned")
    expect(box.element.checked).toBe(false)
    await box.setValue(true)
    await flushPromises()
    expect(acted(host)).toEqual([{ action: "set_store_unmentioned", args: { value: true } }])
    host.emit("state", makeState({ store_unmentioned: true }))
    await flushPromises()
    expect(box.element.checked).toBe(true)
    expect(at(page, "options").text()).toContain("默认关闭")
  })

  test("says the switch needs a Feishu permission of its own", () => {
    const { page } = open()
    expect(at(page, "options").text()).toContain(
      "默认关闭。飞书默认不把这类消息发给机器人，要另外申请敏感权限「获取群组中所有消息」（im:message.group_msg）才收得到；没有申请时打开也没有效果。",
    )
  })

  test("cannot be changed before there is an app", () => {
    const { page } = open(makeState({ app: app(""), connection: connection("no_credentials", "还没填凭证") }))
    expect(disabled(at(page, "store-unmentioned"))).toBe(true)
    expect(at(page, "options").text()).toContain("填好凭证后才能改")
    const ready = open().page
    expect(disabled(at(ready, "store-unmentioned"))).toBe(false)
    expect(at(ready, "options").text()).not.toContain("填好凭证后才能改")
  })

  test("a refused change does not leave the switch flipped", async () => {
    const message = "设置文件读不了。"
    const { host, page } = open(makeState(), { actions: { set_store_unmentioned: () => ({ ok: false, message }) } })
    await at(page, "store-unmentioned").setValue(true)
    await flushPromises()
    expect(at(page, "store-unmentioned").element.checked).toBe(false)
    expect(noted(host, "error")).toEqual([message])
  })
})

describe("the whole page", () => {
  const full = () =>
    makeState({
      allowed: [person({ label: "张三" }), group()],
      ignored: [person({ id: "ou_x", code: "#77aa" })],
      warnings: ["两种方式同时在用。"],
    })

  test("nothing can be clicked while an action runs", async () => {
    const { page } = open(full(), { actions: { test: () => new Promise(() => {}) } })
    await click(page, "test")
    const buttons = page.findAll("button")
    expect(buttons.length).toBeGreaterThan(8)
    expect(buttons.filter((button) => !disabled(button)).map((button) => button.text())).toEqual([])
    expect(disabled(at(page, "store-unmentioned"))).toBe(true)
  })

  test("a push redraws it", async () => {
    const { host, page } = open(makeState({ connection: connection("connecting", "连接中") }))
    expect(all(page, "allowed-row")).toHaveLength(0)
    host.emit("state", full())
    await flushPromises()
    expect(at(page, "status").text()).toContain("已连接")
    expect(all(page, "allowed-row")).toHaveLength(2)
    expect(all(page, "warning")).toHaveLength(1)
  })

  test("someone who is not an admin sees the connection and the about line only", () => {
    const { page } = open({ admin: false, connection: { state: "connected", text: "已连接" }, setup: setup(), about: ABOUT })
    for (const words of ["连接状态", "已连接", "只有管理员可以设置", "基于 KohakuTerrarium"]) {
      expect(page.text()).toContain(words)
    }
    expect(page.findAll("input")).toHaveLength(0)
    expect(page.findAll("button")).toHaveLength(0)
    for (const name of ["setup", "allowed", "ignored", "options", "history"]) {
      expect(at(page, name).exists(), name).toBe(false)
    }
  })

  test("names and labels from outside stay plain text", () => {
    const evil = "<img src=x onerror=alert(1)>"
    const { page } = open(
      makeState({
        allowed: [person({ label: evil, name: evil })],
        ignored: [person({ id: "ou_x", label: evil })],
        warnings: [evil],
      }),
    )
    expect(page.findAll("img")).toHaveLength(0)
    expect(at(page, "allowed-row").text()).toContain(evil)
    expect(at(page, "ignored-row").text()).toContain(evil)
    expect(at(page, "warning").text()).toBe(evil)
  })

  test("reads the same whatever language the dashboard shows", () => {
    const english = open(full(), { locale: "en" }).page.html()
    const chinese = open(full(), { locale: "zh" }).page.html()
    expect(english).toBe(chinese)
    for (const words of ["保存并连接", "测试连接", "断开", "删除凭证", "在用的人和群", "不回复的", "清空聊天记录"]) {
      expect(english).toContain(words)
    }
  })

  test("names the project it is built on, with a safe new-window link", () => {
    const { page } = open()
    const about = at(page, "about")
    for (const words of ["kohaku-feishu-bot", "版本 0.3.1", "基于 KohakuTerrarium"]) {
      expect(about.text()).toContain(words)
    }
    const link = about.find("a")
    expect(link.attributes("href")).toBe(ABOUT.url)
    expect(link.attributes("target")).toBe("_blank")
    expect(link.attributes("rel")).toBe("noopener noreferrer")
  })

  test("asks no other site for anything and keeps to its own class names", () => {
    const { page } = open(full())
    expect(page.findAll("[src], link, iframe")).toHaveLength(0)
    expect(css).toContain(".fs-page") // the file really was read
    expect(css).not.toMatch(/url\(|@import|@font-face|https?:/)
    const classes = page.findAll("[class]").flatMap((node) => node.classes())
    expect(classes.length).toBeGreaterThan(10)
    expect(classes.filter((name) => !name.startsWith("fs-"))).toEqual([])
  })

  // the declarations of every rule whose selector list names `selector`
  const rule = (selector) =>
    [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^}]*)\}/g)]
      .filter(([, names]) => names.split(",").some((name) => name.trim() === selector))
      .map(([, , body]) => body)
      .join("\n")

  // jsdom computes no colours: the lead measures contrast in a real browser
  test.each([".fs-muted", ".fs-about"])("%s text is mixed from the theme to stay readable", (selector) => {
    expect(rule(selector)).toContain("color: color-mix(in srgb, var(--color-text) 72%, var(--color-surface));")
    expect(rule(".fs-about a")).toContain("color: inherit")
  })

  test("the remark box can grow to show forty characters, and still shrink", () => {
    const { page } = open(full())
    const boxes = page.findAll(".fs-item .fs-input")
    expect(boxes.length).toBe(all(page, "label").length)
    expect(boxes.length).toBeGreaterThan(1)
    // in a row the flex basis is a width; in a column it would be a height
    expect(boxes.every((box) => box.element.parentElement.classList.contains("fs-row"))).toBe(true)
    expect(rule(".fs-item .fs-input")).toContain("flex: 1 1 12rem;")
    expect(rule(".fs-item .fs-input")).toContain("max-width: min(24rem, 100%);")
    expect(rule(".fs-input")).toContain("min-width: 0;")
  })

  test.each([
    ["absent", "设置页后台没有加载", true],
    ["error", "读取设置失败", true],
    ["loading", "正在读取", false],
  ])("with no state (%s) it says so and still names the project", async (status, words, retry) => {
    const host = createMockHost({ package: "kohaku-feishu-bot", owner: null })
    host.owner.status.value = status
    const refresh = vi.spyOn(host.owner, "refresh")
    const page = mount(SettingsSection)
    expect(at(page, "unavailable").text()).toContain(words)
    expect(at(page, "about").text()).toContain("基于 KohakuTerrarium")
    expect(at(page, "about").find("a").attributes("href")).toBe(ABOUT.url)
    expect(at(page, "retry").exists()).toBe(retry)
    if (retry) {
      await click(page, "retry")
      expect(refresh).toHaveBeenCalled()
    }
  })
})

describe("the setup steps", () => {
  const DONE = "✓ 已完成"
  const TITLES = [
    "建应用，导入权限",
    "填凭证并连接",
    "收消息，然后发布",
    "选 AI 模型",
    "启动并试一句",
  ]
  const NOT_SEEN = "发了消息它却不回，多半是第 3 步没做完，或者改完没有再发布一次。"

  const offline = () => connection("disconnected", "没连接")
  const online = (over = {}) => connection("connected", "已连接", over)
  const finished = (over = {}) =>
    makeState({
      connection: online({ routers: 1 }),
      setup: setup({ app_status: "enabled", message_seen: true, default_model: true }),
      allowed: [person()],
      ...over,
    })

  const card = (page) => at(page, "setup")
  const steps = (page) => all(page, "step")
  const step = (page, id) => page.find(`[data-step="${id}"]`)
  const isOpen = (node) => node.attributes("open") !== undefined
  const openSteps = (page) => steps(page).flatMap((node, i) => (isOpen(node) ? [i + 1] : []))
  const ticked = (page) =>
    all(page, "step-status").flatMap((node, i) => (node.text() === DONE ? [i + 1] : []))
  const toggle = async (node) => {
    await node.find("summary").trigger("click")
    await flushPromises()
  }
  const clipboard = (writeText = vi.fn(async () => {})) => {
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true })
    return writeText
  }

  test("five numbered steps in a card of their own, above the connection", () => {
    const { page } = open()
    expect(card(page).find('[data-test="setup-title"]').text()).toBe("接通步骤")
    expect(steps(page).map((node) => node.find("summary strong").text())).toEqual(TITLES)
    expect(steps(page).map((node) => node.find("summary span").text())).toEqual(
      ["1.", "2.", "3.", "4.", "5."],
    )
    const html = page.html()
    expect(html.indexOf('data-test="setup"')).toBeLessThan(html.indexOf('data-test="connection"'))
    expect(page.find('[data-test="connection"] [data-test="setup"]').exists()).toBe(false)
    // but for the name of a button of Feishu's
    expect(page.text().replace("「下一步，确认新增权限」", "")).not.toContain("下一步")
    expect(page.text()).not.toContain("飞书后台开通步骤")
  })

  test.each([
    ["nothing done", { connection: offline() }, []],
    ["connected", { connection: online() }, [1, 2]],
    // which also answers for the release, when that has not been read
    ["a message has arrived", { connection: offline(), setup: setup({ message_seen: true }) }, [3]],
    ["the app is enabled", { connection: offline(), setup: setup({ app_status: "enabled" }) }, []],
    ["the app is disabled", { connection: offline(), setup: setup({ app_status: "disabled" }) }, []],
    ["a default model is set", { connection: offline(), setup: setup({ default_model: true }) }, [4]],
    ["the default model cannot be told", { connection: offline(), setup: setup({ default_model: null }) }, []],
    ["the router runs", { connection: connection("disconnected", "没连接", { routers: 1 }) }, []],
    ["someone is allowed", { connection: offline(), allowed: [person()] }, []],
    ["the router has someone", { connection: connection("disconnected", "没连接", { routers: 1 }), allowed: [person()] }, [5]],
    ["another AI has someone", { connection: connection("disconnected", "没连接", { ai_count: 1 }), allowed: [person()] }, [5]],
  ])("ticks: %s", (_, over, expected) => {
    const { page } = open(makeState(over))
    expect(ticked(page)).toEqual(expected)
  })

  test.each([
    ["nothing done", { connection: offline() }, 2, "收到第一条消息后打勾"],
    ["the app is enabled", { setup: setup({ app_status: "enabled" }) }, 2, "已发布，收到第一条消息后打勾"],
    ["the app was disabled", { setup: setup({ app_status: "disabled", message_seen: true }) }, 2, "未完成"],
    ["no AI", {}, 4, "未完成"],
    ["the AI runs", { connection: online({ routers: 1 }) }, 4, "已启动，去飞书里发一句"],
    ["no model", {}, 3, "未完成"],
  ])("a step not done says so, or what it waits for: %s", (_, over, index, words) => {
    const { page } = open(makeState(over))
    expect(all(page, "step-status")[index].text()).toBe(words)
  })

  const published = { app_status: "enabled" }
  const chosen = { ...published, default_model: true }
  const started = () => online({ routers: 1 })
  test.each([
    ["not connected", { connection: offline() }, [1]],
    ["just connected", { connection: online() }, [3, 4]],
    ["published", { connection: online(), setup: setup(published) }, [3, 4]],
    ["a model chosen", { connection: online(), setup: setup(chosen) }, [3, 5]],
    ["the AI started", { connection: started(), setup: setup(chosen) }, [3, 5]],
    ["only step 3 left", { connection: started(), setup: setup(chosen), allowed: [person()] }, [3]],
    ["a message has come", { connection: started(), setup: setup({ ...chosen, message_seen: true }) }, [5]],
    ["a message before the model", { connection: online(), setup: setup({ ...published, message_seen: true }) }, [4]],
  ])("the steps that open by themselves: %s", (_, over, expected) => {
    const { page } = open(makeState(over))
    expect(openSteps(page)).toEqual(expected)
  })

  test("a title opens and closes its step, and a push keeps the choice", async () => {
    const { host, page } = open()
    await toggle(step(page, "start"))
    await toggle(step(page, "publish"))
    expect(openSteps(page)).toEqual([4, 5])
    host.emit("state", makeState({ connection: online({ ai_count: 1 }) }))
    await flushPromises()
    expect(openSteps(page)).toEqual([4, 5])
  })

  test("the open steps follow what gets done", async () => {
    const { host, page } = open()
    expect(openSteps(page)).toEqual([3, 4])
    host.emit("state", makeState({ setup: setup({ message_seen: true }) }))
    await flushPromises()
    expect(openSteps(page)).toEqual([4])
  })

  test("all five done folds the card into one line that opens again", async () => {
    const { page } = open(finished())
    expect(isOpen(card(page))).toBe(false)
    expect(card(page).find('[data-test="setup-title"]').text()).toBe("接通步骤：已全部完成")
    await toggle(card(page))
    expect(isOpen(card(page))).toBe(true)
  })

  const ON_ITS_WAY = ["connecting", "reconnecting", "offline"] // comes back by itself
  const CONNECTION_STATES = ["connected", ...ON_ITS_WAY, "no_credentials", "bad_credentials", "error", "disconnected", "in_use"]

  test.each(CONNECTION_STATES.flatMap((state) => [[state, true], [state, false]]))(
    "steps 1 and 2 with the connection %s, message seen: %s",
    (state, seen) => {
      const { page } = open(
        makeState({ connection: connection(state, "状态"), setup: setup({ message_seen: seen }) }),
      )
      const done = state === "connected" || (seen && ON_ITS_WAY.includes(state))
      expect(ticked(page).filter((n) => n < 3)).toEqual(done ? [1, 2] : [])
    },
  )

  test.each([
    ["enabled", false, false],
    ["enabled", true, true],
    ["unknown", false, false],
    ["unknown", true, true],
    ["disabled", false, false],
    ["disabled", true, false],
  ])("step 3 with the app %s, message seen: %s", (status, seen, done) => {
    const { page } = open(makeState({ setup: setup({ app_status: status, message_seen: seen }) }))
    expect(ticked(page).includes(3)).toBe(done)
  })

  test.each(ON_ITS_WAY)("a finished setup stays folded while the connection is %s", async (state) => {
    const { host, page } = open(finished())
    // as after a restart: the app's state has not been read again yet
    host.emit(
      "state",
      finished({
        connection: connection(state, "状态", { routers: 1 }),
        setup: setup({ message_seen: true, default_model: true }),
      }),
    )
    await flushPromises()
    expect(isOpen(card(page))).toBe(false)
    expect(card(page).find('[data-test="setup-title"]').text()).toBe("接通步骤：已全部完成")
  })

  test("an AI that serves no single chat does not finish the setup", async () => {
    const unguarded = [{ name: "feishu-chat", reason: "scope" }]
    const { host, page } = open(finished({ connection: online({ ai_count: 1 }), unguarded }))
    const title = () => card(page).find('[data-test="setup-title"]').text()
    expect(isOpen(card(page))).toBe(true)
    expect(title()).toBe("接通步骤")
    expect(ticked(page)).not.toContain(5)
    host.emit("state", finished())
    await flushPromises()
    expect(isOpen(card(page))).toBe(false)
    expect(title()).toBe("接通步骤：已全部完成")
  })

  test("the card folds by itself only until the user has decided", async () => {
    const first = open(finished())
    await toggle(first.page.find('[data-test="setup"]'))
    first.host.emit("state", makeState())
    first.host.emit("state", finished())
    await flushPromises()
    expect(isOpen(card(first.page))).toBe(true)

    const second = open()
    expect(isOpen(card(second.page))).toBe(true)
    await toggle(card(second.page))
    second.host.emit("state", makeState({ setup: setup({ message_seen: true }) }))
    await flushPromises()
    expect(isOpen(card(second.page))).toBe(false)
  })

  test("the words of the steps", async () => {
    const { page } = open()
    await flushPromises() // the model list arrives after the page
    const text = (id) => step(page, id).text().replace(/\s+/g, "")
    const want = {
      app: [
        "打开飞书开发者后台，点「创建应用」，选「企业自建应用」。",
        "左侧「添加应用能力」→添加「机器人」。",
        "点复制权限清单，再到左侧「权限管理」→「批量导入/导出权限」，把框里原来的内容全部换成它，点「下一步，确认新增权限」→「申请开通」。",
        "如果问到通讯录的「权限可访问的数据范围」，选「与应用的可用范围一致」，保存。",
        "这8项权限各有什么用",
        "机器人不能少这三项",
        "im:message.p2p_msg:readonly：收私聊",
        "im:message.group_at_msg:readonly：收群里@它的消息",
        "im:message:send_as_bot：回消息",
        "少了也能聊天",
        "im:message:readonly：看别人发的图。它还允许读取和机器人的私聊历史",
        "im:resource：发图",
        "im:chat:read：在这一页显示群名",
        "contact:contact.base:readonly：在这一页显示对方的姓名，要和下一项一起",
        "contact:user.base:readonly：同上",
        "不想给哪一项，粘贴后删掉它那一行。",
      ],
      credentials: [
        "在应用的「凭证与基础信息」里找到AppID和AppSecret，填到下面的「连接」里，点「保存并连接」。AppSecret相当于密码，不要发给任何人。",
      ],
      publish: [
        "打开这个应用的后台，左侧「事件与回调」→「事件配置」。",
        "「订阅方式」点编辑，选「使用长连接接收事件」，保存。要在这里显示「已连接」的时候保存才会成功。",
        "点「添加事件」，选「应用身份订阅」，勾选「接收消息v2.0」（im.message.receive_v1）。",
        "左侧「版本管理与发布」→「创建版本」，「可用范围」先只选自己和一起测试的同事，保存后点「申请线上发布」，等公司的飞书管理员审批。",
        "飞书提示机器人「已停用」，就是还没审批通过，或者被管理员停用了。",
        "以后改了权限或事件，要再发布一次才生效。聊天窗口写着「暂时无法给该机器人发消息」，多半是漏了添加事件，或者改完没再发布。",
      ],
      model: [
        "使用这个模型",
        "它会成为这个KT的默认模型，以后新开的AI都用它。已经在跑的会话不会马上换，重启KT恢复后才换（在会话里手动换过模型的不换）。",
        "同事发给机器人的话会发给这家模型服务，请先确认公司同意。",
      ],
      start: [
        "会打开一个窗口，里面都已填好，再点窗口里的「启动」就行。每个人、每个群各用一个AI，互相看不到。",
        "启动后KT会跳到一个空的对话，那里什么都不用写。到飞书里搜机器人的名字，给它发一条私聊，它就会回。群里要先把它拉进群，再@它。",
        REACH,
      ],
    }
    for (const [id, sentences] of Object.entries(want)) {
      for (const sentence of sentences) {
        expect(text(id), id).toContain(sentence.replace(/\s+/g, ""))
      }
    }
    // what "已停用" means comes before the reminder about later changes
    expect(text("publish").indexOf("「已停用」")).toBeLessThan(text("publish").indexOf("以后改了权限或事件"))
    // the events are added before the release that brings them
    expect(text("publish").indexOf("「添加事件」")).toBeLessThan(text("publish").indexOf("「创建版本」"))
  })

  test("the links open in a new window and name the saved app", async () => {
    const { host, page } = open()
    const hrefs = () => card(page).findAll("a").map((link) => link.attributes("href"))
    expect(hrefs()).toEqual(["https://open.feishu.cn/app", `https://open.feishu.cn/app/${APP}`])
    for (const link of card(page).findAll("a")) {
      expect(link.attributes("target")).toBe("_blank")
      expect(link.attributes("rel")).toBe("noopener noreferrer")
    }
    host.emit("state", makeState({ app: app(OTHER_APP) }))
    await flushPromises()
    expect(hrefs()[1]).toBe(`https://open.feishu.cn/app/${OTHER_APP}`)
    host.emit("state", makeState({ app: app("") }))
    await flushPromises()
    expect(hrefs()).toEqual(["https://open.feishu.cn/app", "https://open.feishu.cn/app"])
  })

  const REQUIRED = ["im:message.p2p_msg:readonly", "im:message.group_at_msg:readonly", "im:message:send_as_bot"]
  const OPTIONAL = [
    "im:message:readonly",
    "im:resource",
    "im:chat:read",
    "contact:contact.base:readonly",
    "contact:user.base:readonly",
  ]

  test("all permissions are copied as the one text Feishu imports", async () => {
    const writeText = clipboard()
    const { host, page } = open()
    expect(at(page, "copy-scopes").text()).toBe("复制权限清单")
    await click(page, "copy-scopes")
    const [text] = writeText.mock.calls[0]
    const { scopes, ...rest } = JSON.parse(text)
    expect(rest).toEqual({})
    expect(scopes.user).toEqual([])
    expect([...scopes.tenant].sort()).toEqual([...REQUIRED, ...OPTIONAL].sort())
    expect(noted(host, "success")).toEqual(["已复制，去飞书后台粘贴。"])
    expect(at(page, "scopes-text").exists()).toBe(false)
  })

  test("the text still holds with the lines someone does not want taken out", async () => {
    const writeText = clipboard()
    const { page } = open()
    await click(page, "copy-scopes")
    const lines = writeText.mock.calls[0][0].split("\n")
    for (const gone of [...OPTIONAL.map((one) => [one]), OPTIONAL]) {
      const left = lines.filter((line) => !gone.some((one) => line.includes(`"${one}"`)))
      expect(left).toHaveLength(lines.length - gone.length)
      expect(JSON.parse(left.join("\n")).scopes.tenant).toEqual(expect.arrayContaining(REQUIRED))
    }
  })

  test("shows the text when the browser will not copy", async () => {
    const { host, page } = open()
    await click(page, "copy-scopes")
    expect(noted(host, "error")).toEqual(["复制不了，请选中下面的文字手动复制。"])
    expect(JSON.parse(at(page, "scopes-text").text()).scopes.tenant).toHaveLength(8)
  })

  test("a disabled app is told in the connection line and leaves step 3 open", () => {
    const detail =
      "应用在飞书里还没有启用，现在收不到消息。请发布版本并等管理员审批；已经发布过的话，请公司的飞书管理员在管理后台启用它。启用后这里会自动更新。"
    const { page } = open(
      makeState({
        connection: online({ detail }),
        setup: setup({ app_status: "disabled", message_seen: true }),
      }),
    )
    expect(at(page, "status").text()).toContain("已连接")
    expect(at(page, "status").text()).toContain(detail)
    expect(ticked(page)).not.toContain(3)
    expect(openSteps(page)).toEqual([3, 4])
  })

  test.each([
    ["only an AI of no single chat", { ai_count: 1, routers: 0 }, "scope", false],
    ["the router beside it", { ai_count: 2, routers: 1 }, "scope", true],
    ["an AI of one's own for one chat", { ai_count: 1, routers: 0 }, "", true],
    ["no AI yet", { ai_count: 0, routers: 0 }, "", false],
  ])("step 5 is done when an AI can be told something: %s", (_, over, reason, done) => {
    const unguarded = reason ? [{ name: "feishu-chat", reason }] : []
    const { page } = open(makeState({ connection: online(over), unguarded, allowed: [person()] }))
    expect(ticked(page).includes(5)).toBe(done)
    expect(page.find('[data-test="shared-ai"]').exists()).toBe(false)
  })

  test.each([
    ["connected, nothing has come", {}, true],
    ["not connected", { connection: offline() }, false],
    ["someone has used it", { allowed: [person()] }, true],
    ["a message has come", { setup: setup({ message_seen: true }) }, false],
  ])("explains a message that never shows up: %s", (_, over, expected) => {
    const { page } = open(makeState(over))
    expect(step(page, "start").text().includes(NOT_SEEN)).toBe(expected)
  })

  test("opens KohakuTerrarium's model settings", async () => {
    const { host, page } = open()
    const button = step(page, "model").find('[data-test="open-models"]')
    expect(button.text()).toBe("添加模型密钥")
    expect(button.classes()).not.toContain("fs-primary")
    await button.trigger("click")
    expect(host.openedTabs).toEqual([{ kind: "settings", id: "settings", section: "providers" }])
  })

  test("启动 makes the folder, then opens KT's new-session window filled in", async () => {
    const { host, page } = open()
    const dialog = () => page.findComponent({ name: "NewSessionDialog" })
    expect(dialog().exists()).toBe(false)
    const button = step(page, "start").find('[data-test="start-router"]')
    expect(button.text()).toBe("启动")
    await button.trigger("click")
    await flushPromises()
    expect(acted(host)).toEqual([{ action: "prepare_router", args: {} }])
    expect(dialog().props()).toMatchObject({ initialConfig: ROUTER, initialPwd: WORKDIR })
    dialog().vm.$emit("close")
    await flushPromises()
    expect(dialog().exists()).toBe(false)
  })

  test("reads the state again once the session has started", async () => {
    const { host, page } = open()
    const refresh = vi.spyOn(host.owner, "refresh")
    await click(page, "start-router")
    refresh.mockClear()
    page.findComponent({ name: "NewSessionDialog" }).vm.$emit("started", {})
    await flushPromises()
    expect(refresh).toHaveBeenCalled()
    expect(page.findComponent({ name: "NewSessionDialog" }).exists()).toBe(false)
  })

  test("opens no window when the folder cannot be made", async () => {
    const { host, page } = open(makeState(), {
      actions: { prepare_router: () => ({ ok: false, message: "建不了目录。" }) },
    })
    await click(page, "start-router")
    expect(noted(host, "error")).toEqual(["建不了目录。"])
    expect(page.findComponent({ name: "NewSessionDialog" }).exists()).toBe(false)
  })

  // the browser's own link blue is lost on the dark theme
  test("links in the steps take the text's colour and stay underlined", () => {
    const css = readFileSync(join(here, "..", "style.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "")
    const rules = [...css.matchAll(/([^{}]+)\{([^}]*)\}/g)]
    const body = rules
      .filter(([, selectors]) => selectors.split(",").some((one) => one.trim() === ".fs-step-body a"))
      .map(([, , declarations]) => declarations)
      .join("")
    expect(body).toMatch(/(^|[;\s])color:\s*inherit/)
    expect(body).toMatch(/text-decoration:\s*underline/)
  })

  test("what the backend sends stays plain text", () => {
    const evil = "<img src=x onerror=alert(1)>"
    const { page } = open(makeState({ app: app(evil) }))
    expect(page.findAll("img")).toHaveLength(0)
    expect(card(page).findAll("a")[1].attributes("href")).toBe(
      `https://open.feishu.cn/app/${encodeURIComponent(evil)}`,
    )
  })
})

describe("choosing the model", () => {
  const SMALL = "它会成为这个 KT 的默认模型，以后新开的 AI 都用它。已经在跑的会话不会马上换，重启 KT 恢复后才换（在会话里手动换过模型的不换）。"
  const CONSENT = "同事发给机器人的话会发给这家模型服务，请先确认公司同意。"
  const BY_HAND = "在「设置 → 供应商」填好密钥，再到「设置 → 模型」，在「默认模型」里选一个。"
  const NONE = "还没有能用的模型。先点「添加模型密钥」，在「供应商」里填好密钥，再回到这里选。"
  const OWN = "填好密钥还是没有的话，到「设置 → 模型」里点「添加模型」，加好就会出现在这里。"

  const part = (page) => page.find('[data-step="model"]')
  const select = (page) => at(page, "model-select")
  const use = (page) => at(page, "use-model")
  const offered = (page) => select(page).findAll("option").map((option) => option.text())
  const chosen = (page) => select(page).element.value
  const focus = async () => {
    window.dispatchEvent(new Event("focus"))
    await flushPromises()
  }
  const toggle = async (node) => {
    await node.find("summary").trigger("click")
    await flushPromises()
  }
  /** The page once the list has arrived; `shelf.reply` is what the next reading gets. */
  // not connected yet: the step of the model stays closed until it is clicked
  const before = () => makeState({ connection: connection("disconnected", "没连接") })

  async function shown(over = {}, { state = before(), actions = {} } = {}) {
    const shelf = { reply: listing(over) }
    const made = open(state, { actions: { list_models: () => shelf.reply, ...actions } })
    await flushPromises()
    return { ...made, shelf }
  }

  test("offers the usable models, and nothing is chosen for the user among several", async () => {
    const { page } = await shown()
    expect(offered(page)).toEqual(["请选择", "m-a（fake）", "m-b（other）"])
    expect(chosen(page)).toBe("")
    expect(disabled(use(page))).toBe(true)
    expect(use(page).text()).toBe("使用这个模型")
    expect(use(page).classes()).toContain("fs-primary")
    expect(select(page).attributes("aria-label")).toBe("AI 模型")
    expect(at(page, "model-current").exists()).toBe(false)
    for (const words of [SMALL, CONSENT, "添加模型密钥"]) expect(part(page).text()).toContain(words)
    expect(part(page).text()).not.toContain(BY_HAND)
  })

  test.each([
    ["none chosen, only one usable", { models: [MODELS[1]] }, "other/m-b"],
    ["chosen and usable", { current: "other/m-b" }, "other/m-b"],
    ["chosen, not usable now", { current: "gone/m-x" }, ""],
    ["chosen and not usable, one other usable", { current: "gone/m-x", models: [MODELS[0]] }, ""],
  ])("is preselected: %s", async (_, over, expected) => {
    const { page } = await shown(over)
    expect(chosen(page)).toBe(expected)
    expect(disabled(use(page))).toBe(expected === "")
  })

  test.each([
    ["fake/m-a", "现在用的是：m-a（fake）"],
    ["gone/org/m-x", "现在用的是：org/m-x（gone），它现在不能用，请换一个。"],
    ["lonely", "现在用的是：lonely，它现在不能用，请换一个。"],
  ])("says which model is in use: %s", async (current, expected) => {
    const { page } = await shown({ current })
    expect(at(page, "model-current").text()).toBe(expected)
  })

  test("says how to get one when no model is usable", async () => {
    const { page } = await shown({ models: [] })
    for (const sentence of [NONE, OWN, CONSENT]) expect(part(page).text()).toContain(sentence)
    expect(select(page).exists()).toBe(false)
    expect(use(page).exists()).toBe(false)
    expect(at(page, "open-models").exists()).toBe(true)
  })

  test.each([
    ["the backend cannot", () => ({ ok: false, message: "读不出模型列表。", models: [], current: "" })],
    ["the call fails", () => Promise.reject(new Error("offline"))],
  ])("sends the user to the settings when the list cannot be read: %s", async (_, list_models) => {
    const { host, page } = open(makeState(), { actions: { list_models } })
    await flushPromises()
    for (const words of [BY_HAND, CONSENT]) expect(part(page).text()).toContain(words)
    expect(at(page, "open-models").exists()).toBe(true)
    expect(select(page).exists()).toBe(false)
    expect(host.notifications).toEqual([]) // nobody asked for anything
  })

  test("says nothing about the models before the first answer", async () => {
    const { page } = open(makeState(), { actions: { list_models: () => new Promise(() => {}) } })
    await flushPromises()
    expect(select(page).exists()).toBe(false)
    for (const words of [BY_HAND, OWN]) expect(part(page).text()).not.toContain(words)
    expect(part(page).text()).toContain(CONSENT)
  })

  test("reads the list once as the page opens, the step folded or not", async () => {
    expect(reads((await shown()).host)).toBe(1)
    const seen = setup({ app_status: "enabled", message_seen: true }) // step 4 opens by itself
    const { host, page } = await shown({}, { state: makeState({ setup: seen }) })
    expect(part(page).attributes("open")).toBeDefined()
    expect(reads(host)).toBe(1)
  })

  test("asks for no list on behalf of someone who is not an admin", async () => {
    // setup() too: nothing but "admin" may decide this
    const viewer = { admin: false, connection: { state: "connected", text: "已连接" }, setup: setup(), about: ABOUT }
    const { host } = open(viewer)
    await flushPromises()
    await focus()
    expect(host.ownerCalls).toEqual([])
  })

  test("reads it again each time the step is opened", async () => {
    const { host, page } = await shown()
    expect(part(page).attributes("open")).toBeUndefined()
    await toggle(part(page))
    expect(reads(host)).toBe(2)
    await toggle(part(page)) // closing reads nothing
    expect(reads(host)).toBe(2)
    await toggle(part(page))
    expect(reads(host)).toBe(3)
  })

  test("reads it again when the step opens by itself", async () => {
    const { host } = await shown()
    host.emit("state", makeState({ setup: setup({ app_status: "enabled", message_seen: true }) }))
    await flushPromises()
    expect(reads(host)).toBe(2)
  })

  test("reads it again when the window gets the focus, until the page is gone", async () => {
    const { host, page } = await shown()
    await focus()
    expect(reads(host)).toBe(2)
    page.unmount()
    await focus()
    expect(reads(host)).toBe(2)
  })

  test("reads it again when the dashboard brings the kept page back", async () => {
    // KohakuTerrarium keeps its settings tab alive: coming back neither mounts
    // the page again nor moves the window's focus
    const host = createMockHost({
      package: "kohaku-feishu-bot",
      owner: { state: makeState(), actions: { list_models: () => listing() } },
    })
    const Holder = {
      props: { away: Boolean },
      setup: (props) => () => h(KeepAlive, null, { default: () => h(props.away ? "div" : SettingsSection) }),
    }
    const page = mount(Holder, { props: { away: false } })
    await flushPromises()
    expect(reads(host)).toBe(1)
    await page.setProps({ away: true })
    await page.setProps({ away: false })
    await flushPromises()
    expect(reads(host)).toBe(2)
  })

  test("a choice not yet saved outlives a new reading, and nothing blinks", async () => {
    const { page, shelf } = await shown({ current: "fake/m-a" })
    await select(page).setValue("other/m-b")
    const box = select(page).element
    let answer
    shelf.reply = new Promise((resolve) => (answer = resolve))
    await focus()
    expect(offered(page)).toEqual(["m-a（fake）", "m-b（other）"]) // still there while it reads
    expect(chosen(page)).toBe("other/m-b")
    const more = [{ id: "fake/m-0", name: "m-0", provider: "fake" }, ...MODELS]
    answer(listing({ current: "fake/m-a", models: more }))
    await flushPromises()
    expect(select(page).element).toBe(box)
    expect(chosen(page)).toBe("other/m-b")
    shelf.reply = listing({ current: "fake/m-a", models: [MODELS[0]] }) // the choice is gone
    await focus()
    expect(chosen(page)).toBe("fake/m-a")
  })

  test("follows the model in use until the user chooses", async () => {
    const { page, shelf } = await shown({ current: "fake/m-a" })
    shelf.reply = listing({ current: "other/m-b" }) // set elsewhere in the dashboard
    await focus()
    expect(chosen(page)).toBe("other/m-b")
  })

  test("使用这个模型 saves the choice, reads the state and the list again", async () => {
    let current = ""
    const { host, page } = open(makeState(), {
      actions: {
        list_models: () => listing({ current }),
        set_model: ({ id }) => {
          current = id
          return { ok: true, message: "已设为默认模型：m-b（other）。" }
        },
      },
    })
    await flushPromises()
    const refresh = vi.spyOn(host.owner, "refresh")
    await select(page).setValue("other/m-b")
    expect(disabled(use(page))).toBe(false)
    await click(page, "use-model")
    expect(acted(host)).toEqual([{ action: "set_model", args: { id: "other/m-b" } }])
    expect(noted(host, "success")).toEqual(["已设为默认模型：m-b（other）。"])
    expect(refresh).toHaveBeenCalled()
    expect(at(page, "model-current").text()).toBe("现在用的是：m-b（other）")
    current = "fake/m-a" // the saved choice no longer pins the box
    await focus()
    expect(chosen(page)).toBe("fake/m-a")
  })

  test("a reading that began before the save does not undo it", async () => {
    let answer
    let current = ""
    let hold = false
    const { page } = await shown(
      {},
      {
        actions: {
          list_models: () => {
            const reply = listing({ current })
            return hold ? new Promise((resolve) => (answer = () => resolve(reply))) : reply
          },
          set_model: ({ id }) => ((current = id), { ok: true, message: "好" }),
        },
      },
    )
    await select(page).setValue("other/m-b")
    hold = true
    await focus() // answers only later, with what was true before the click
    hold = false
    await click(page, "use-model")
    answer()
    await flushPromises()
    expect(at(page, "model-current").text()).toBe("现在用的是：m-b（other）")
    expect(chosen(page)).toBe("other/m-b")
  })

  test("a refused choice says why and takes the model off the list", async () => {
    const refusal = "这个模型现在不能用，请重新选一个。"
    const { host, page, shelf } = await shown({}, { actions: { set_model: () => ({ ok: false, message: refusal }) } })
    await select(page).setValue("other/m-b")
    shelf.reply = listing({ models: [MODELS[0]] })
    await click(page, "use-model")
    expect(noted(host, "error")).toEqual([refusal])
    expect(offered(page)).toEqual(["m-a（fake）"])
    expect(chosen(page)).toBe("fake/m-a")
  })

  test("the box and the button wait while the choice is saved", async () => {
    const { page } = await shown({ models: [MODELS[0]] }, { actions: { set_model: () => new Promise(() => {}) } })
    await click(page, "use-model")
    expect(disabled(use(page))).toBe(true)
    expect(disabled(select(page))).toBe(true)
  })

  const UNREAD = { ok: false, message: "读不出模型列表。", models: [], current: "" }

  test("a later reading that fails keeps what is shown", async () => {
    const { page, shelf } = await shown({ current: "fake/m-a" })
    await select(page).setValue("other/m-b")
    shelf.reply = UNREAD
    await focus()
    expect(offered(page)).toEqual(["m-a（fake）", "m-b（other）"])
    expect(chosen(page)).toBe("other/m-b")
    expect(part(page).text()).not.toContain(BY_HAND)
  })

  test("what was just saved is shown even if it cannot be read back", async () => {
    let saved = false
    const { page } = await shown(
      {},
      {
        actions: {
          list_models: () => (saved ? UNREAD : listing({ current: "fake/m-a" })),
          set_model: () => ((saved = true), { ok: true, message: "好" }),
        },
      },
    )
    await select(page).setValue("other/m-b")
    await click(page, "use-model")
    expect(at(page, "model-current").text()).toBe("现在用的是：m-b（other）")
    expect(chosen(page)).toBe("other/m-b")
  })

  test("a choice made while the list is read back after a save stays", async () => {
    let answer
    let current = ""
    const { page } = await shown(
      {},
      {
        actions: {
          list_models: () => {
            const reply = listing({ current })
            return current ? new Promise((resolve) => (answer = () => resolve(reply))) : reply
          },
          set_model: ({ id }) => ((current = id), { ok: true, message: "好" }),
        },
      },
    )
    await select(page).setValue("other/m-b")
    await click(page, "use-model")
    await select(page).setValue("fake/m-a") // picked before the reading came back
    answer()
    await flushPromises()
    expect(chosen(page)).toBe("fake/m-a")
  })

  test("step 4 is ticked as soon as the model is set", async () => {
    const made = await shown(
      { models: [MODELS[0]] },
      {
        actions: {
          set_model: () => {
            made.host.emit("state", makeState({ setup: setup({ default_model: true }) }))
            return { ok: true, message: "好" }
          },
        },
      },
    )
    const title = () => part(made.page).find("summary").text()
    expect(title()).not.toContain("✓ 已完成")
    await click(made.page, "use-model")
    expect(title()).toContain("✓ 已完成")
  })

  test("names from outside are shown as text", async () => {
    const odd = { id: "x/y", name: "<img src=x onerror=alert(1)>", provider: "<b>p</b>" }
    const { page } = await shown({ models: [odd], current: "x/y" })
    expect(offered(page)).toEqual(["<img src=x onerror=alert(1)>（<b>p</b>）"])
    expect(part(page).findAll("img")).toHaveLength(0)
    expect(part(page).findAll("b")).toHaveLength(0)
  })

  describe("what the providers have besides", () => {
    const OFFERS = [
      { id: "fake/m-x", name: "m-x", provider: "fake" },
      { id: "fake/m-y", name: "m-y", provider: "fake" },
    ]
    const NOTE = "「供应商还有的」是供应商报上来的，没有逐个试过。选好后在飞书里发一句，看它回不回；不回就换一个。"
    const READING = "正在向供应商要模型列表……"
    const note = (page) => at(page, "offers-note")
    const groups = (page) =>
      select(page).findAll("optgroup").map((g) => [g.attributes("label"), g.findAll("option").map((o) => o.text())])
    /** The page with step 4 open; `store.catalog` is what the next question gets. */
    async function opened(over = {}, actions = {}, list = {}) {
      const store = { catalog: catalog({ models: OFFERS, ...over }) }
      const made = await shown(list, { actions: { list_provider_models: () => store.catalog, ...actions } })
      await toggle(part(made.page))
      return { ...made, store }
    }
    const asks = (host) => reads(host, "list_provider_models")

    test("nobody is asked before the step is open", async () => {
      const { host, page } = await shown()
      await focus()
      expect(asks(host)).toBe(0)
      await toggle(part(page))
      expect(asks(host)).toBe(1)
      await toggle(part(page))
      await focus()
      expect(asks(host)).toBe(1)
    })

    test("are asked for at once when the page opens on the step", async () => {
      const seen = setup({ app_status: "enabled", message_seen: true })
      const { host } = await shown({}, { state: makeState({ setup: seen }) })
      expect(asks(host)).toBe(1)
    })

    test("stand in a group of their own, below those already added", async () => {
      const { page } = await opened()
      expect(groups(page)).toEqual([
        ["已经添加的", ["m-a（fake）", "m-b（other）"]],
        ["供应商还有的", ["m-x（fake）", "m-y（fake）"]],
      ])
      expect(chosen(page)).toBe("")
      expect(note(page).text()).toBe(NOTE)
    })

    test("are offered when nothing has been added yet, and none is chosen for the user", async () => {
      const { page } = await opened({ models: [OFFERS[0]] }, {}, { models: [] })
      expect(groups(page)).toEqual([["供应商还有的", ["m-x（fake）"]]])
      expect(chosen(page)).toBe("")
      expect(part(page).text()).not.toContain(OWN)
    })

    test("one click uses it, and it moves up to those added", async () => {
      const added = []
      const { host, page } = await opened(
        {},
        {
          list_models: () => listing({ models: [...MODELS, ...added], current: added[0]?.id ?? "" }),
          set_model: ({ id }) => {
            added.push(OFFERS.find((one) => one.id === id))
            return { ok: true, message: "已设为默认模型：m-y（fake）。" }
          },
        },
      )
      await select(page).setValue("fake/m-y")
      await click(page, "use-model")
      expect(acted(host)).toEqual([{ action: "set_model", args: { id: "fake/m-y" } }])
      expect(at(page, "model-current").text()).toBe("现在用的是：m-y（fake）")
      expect(chosen(page)).toBe("fake/m-y")
      expect(groups(page)).toEqual([
        ["已经添加的", ["m-a（fake）", "m-b（other）", "m-y（fake）"]],
        ["供应商还有的", ["m-x（fake）"]],
      ])
    })

    test("one just used is shown as in use even if the list cannot be read back", async () => {
      let saved = false
      const { page } = await opened(
        {},
        {
          list_models: () => (saved ? UNREAD : listing()),
          set_model: () => ((saved = true), { ok: true, message: "好" }),
        },
      )
      await select(page).setValue("fake/m-x")
      await click(page, "use-model")
      expect(at(page, "model-current").text()).toBe("现在用的是：m-x（fake）")
      expect(chosen(page)).toBe("fake/m-x")
    })

    test("a choice among them outlives the next reading", async () => {
      const { page } = await opened({}, {}, { current: "fake/m-a" })
      await select(page).setValue("fake/m-x")
      await focus()
      expect(chosen(page)).toBe("fake/m-x")
    })

    test("the page says it is asking, and what is there already can be used meanwhile", async () => {
      let answer
      const { page } = await opened({}, { list_provider_models: () => new Promise((resolve) => (answer = resolve)) })
      expect(note(page).text()).toBe(READING)
      expect(disabled(select(page))).toBe(false)
      expect(offered(page)).toEqual(["请选择", "m-a（fake）", "m-b（other）"])
      answer(catalog({ models: OFFERS }))
      await flushPromises()
      expect(note(page).text()).toBe(NOTE)
      expect(offered(page)).toHaveLength(5)
    })

    test("coming back while it is asking asks once more afterwards", async () => {
      // a key added in the meantime is not in the answer on its way
      const answers = []
      const { host, page } = await opened({}, { list_provider_models: () => new Promise((resolve) => answers.push(resolve)) })
      await focus()
      await focus()
      expect(asks(host)).toBe(1) // one question at a time
      answers[0](catalog({ models: [OFFERS[0]] }))
      await flushPromises()
      expect(asks(host)).toBe(2)
      answers[1](catalog({ models: OFFERS }))
      await flushPromises()
      expect(asks(host)).toBe(2)
      expect(offered(page)).toHaveLength(5)
    })

    test("a provider that fails later keeps the models it had, and the user's choice", async () => {
      const { page, store } = await opened({}, {}, { current: "fake/m-a" })
      await select(page).setValue("fake/m-x")
      store.catalog = catalog({ models: [{ id: "new/m-n", name: "m-n", provider: "new" }], failed: ["fake"] })
      await focus()
      expect(chosen(page)).toBe("fake/m-x")
      expect(groups(page)[1][1]).toEqual(["m-n（new）", "m-x（fake）", "m-y（fake）"])
      store.catalog = catalog({ models: [] }) // it answers again and has them no more
      await focus()
      expect(chosen(page)).toBe("fake/m-a")
    })

    test("asking again does not blink", async () => {
      const { page, store } = await opened()
      store.catalog = new Promise(() => {})
      await focus()
      expect(note(page).text()).toBe(NOTE)
      expect(offered(page)).toHaveLength(5)
    })

    test("names the provider that did not answer and asks again on the way back", async () => {
      const { page, store } = await opened({ models: [], failed: ["my-provider", "other"] })
      expect(at(page, "offers-failed").text()).toBe("没要到 my-provider、other 的模型列表。切到别的窗口再回来，会再要一次。")
      expect(note(page).exists()).toBe(false)
      store.catalog = catalog({ models: OFFERS })
      await focus()
      expect(at(page, "offers-failed").exists()).toBe(false)
      expect(offered(page)).toHaveLength(5)
    })

    test.each([
      ["the backend cannot", () => ({ ok: false, message: "读不出供应商的模型列表。", models: [], failed: [] })],
      ["the call fails", () => Promise.reject(new Error("offline"))],
    ])("says so and leaves the rest usable: %s", async (_, list_provider_models) => {
      const { host, page } = await opened({}, { list_provider_models })
      expect(at(page, "offers-failed").text()).toBe("没要到供应商的模型列表。切到别的窗口再回来，会再要一次。")
      expect(offered(page)).toEqual(["请选择", "m-a（fake）", "m-b（other）"])
      expect(host.notifications).toEqual([])
    })

    test("says nothing when the providers have nothing else", async () => {
      const { page } = await opened({ models: [] })
      expect(note(page).exists()).toBe(false)
      expect(at(page, "offers-failed").exists()).toBe(false)
      expect(groups(page)).toEqual([["已经添加的", ["m-a（fake）", "m-b（other）"]]])
    })
  })
})


describe("drawing", () => {
  const card = (page) => at(page, "drawing")

  test("says it is on unless unticked and what it costs, and sends the choice", async () => {
    const { host, page } = open(makeState({ drawing: { enabled: true, last_failure: null } }))
    const box = at(page, "drawing-switch")
    expect(box.element.checked).toBe(true)
    expect(card(page).text()).toContain(
      "默认打开。同事在飞书里说一声，AI 就会画，没有张数上限，会用掉中转站账号的额度；同事写的文字和当参考的图会发给画图的服务。不想让它画，就取消勾选。",
    )
    await box.setValue(false)
    await flushPromises()
    expect(acted(host)).toEqual([{ action: "set_drawing", args: { value: false } }])
    host.emit("state", makeState({ drawing: { enabled: false, last_failure: null } }))
    await flushPromises()
    expect(box.element.checked).toBe(false)
  })

  test("can be switched before there is an app", () => {
    const { page } = open(makeState({ app: app(""), connection: connection("no_credentials", "还没填凭证") }))
    expect(disabled(at(page, "drawing-switch"))).toBe(false)
  })

  test("a refused change does not leave the switch flipped", async () => {
    const { page } = open(makeState(), { actions: { set_drawing: () => ({ ok: false, message: "这项设置没有保存成功。" }) } })
    await at(page, "drawing-switch").setValue(true)
    await flushPromises()
    expect(at(page, "drawing-switch").element.checked).toBe(false)
  })

  test("shows why the last picture was not made", async () => {
    const when = Date.UTC(2026, 11, 25, 12, 0, 0) / 1000
    const reason = "画图还没开通（403）到中转站后台打开「允许当前分组生图」。"
    const { host, page } = open(makeState({ drawing: { enabled: true, last_failure: { at: when, reason } } }))
    expect(at(page, "drawing-failure").text()).toContain(reason)
    expect(at(page, "drawing-failure").text()).toContain("最近一次没画成")
    host.emit("state", makeState())
    await flushPromises()
    expect(at(page, "drawing-failure").exists()).toBe(false)
  })
})
