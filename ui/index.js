// kohaku-feishu-bot settings page. Plain ESM: the dashboard supplies `vue` and the SDK.
//
// Adapted from kt-qqbot v0.3.2 (Apache-2.0): the SDK wiring (owner state and
// calls, notices, registration). The page itself is new.
//
// Every visible string is written here in Chinese on purpose, with no message
// catalog: the page must read the same whatever language the dashboard shows.
// Names, group names and labels come from outside; they are only ever rendered
// through interpolation, never as HTML.
import { computed, onActivated, onBeforeUnmount, reactive, ref, watch } from "vue"
import {
  NewSessionDialog, confirm, defineExtension, notify, openTab, useOwner,
} from "@kohakuterrarium/ui-sdk"

// Also shown when the backend cannot be reached: the licence asks for it.
const ABOUT = {
  package: "kohaku-feishu-bot",
  version: "",
  text: "基于 KohakuTerrarium",
  url: "https://github.com/Kohaku-Lab/KohakuTerrarium",
}

const BAD_STATES = new Set(["bad_credentials", "offline", "error"])
// The connection is on its way, or will be back by itself: nothing for the user to do.
const PASSING_STATES = new Set(["connecting", "reconnecting", "offline"])

const CONSOLE_URL = "https://open.feishu.cn/app"
// The permissions, as they are pasted into Feishu. One that is needed stands
// last: any other line can be taken out and the text still holds.
const SCOPES = [
  { name: "im:message.p2p_msg:readonly", what: "收私聊", needed: true },
  { name: "im:message.group_at_msg:readonly", what: "收群里 @ 它的消息", needed: true },
  { name: "im:message:readonly", what: "看别人发的图。它还允许读取和机器人的私聊历史" },
  { name: "im:resource", what: "发图" },
  { name: "im:chat:read", what: "在这一页显示群名" },
  { name: "contact:contact.base:readonly", what: "在这一页显示对方的姓名，要和下一项一起" },
  { name: "contact:user.base:readonly", what: "同上" },
  { name: "im:message:send_as_bot", what: "回消息", needed: true },
]
const SCOPES_TEXT = JSON.stringify({ scopes: { tenant: SCOPES.map((scope) => scope.name), user: [] } }, null, 2)
const SCOPE_GROUPS = [
  { title: "机器人不能少这三项：", scopes: SCOPES.filter((scope) => scope.needed) },
  { title: "少了也能聊天：", scopes: SCOPES.filter((scope) => !scope.needed) },
]

// Why an AI is handed nothing from Feishu, by the reason the backend gives.
const UNGUARDED_WHY = {
  scope: "它没有指定只负责哪一个会话，或指定了不止一个，一处聊到的话会被带到别处。请在左侧「运行中」里点它的「对话操作」→「结束对话」，再改用 feishu-router（接通步骤第 5 步的「启动」），每个人、每个群各有一个 AI；自己写配置的，让 feishu_feed 的 conversations 只写一个会话，改完从 KT 的「新对话」重新启动一个，不要恢复旧会话（旧会话里还留着别人的聊天）。",
  no_guard: "安全限制（feishu_guard）装不上。请重新启动这个 AI；还是不行，看 KT 日志里 feishu_feed 开头的提示。",
  no_sandbox: "沙箱（sandbox）装不上。请重新启动这个 AI；还是不行，看 KT 日志里 feishu_feed 开头的提示。",
  wired: "它的回复接到了别的 AI（输出连线），那个 AI 会照着做事。请在 KT 里删掉这条连线（或配置里的 output_wiring），删掉后自动恢复。",
  format: "它的工具格式不是 native，这种格式下 KT 会直接执行回复文字里的一些内部命令，不经过安全限制。请在它的配置里删掉 tool_format 或改成 native，再重新启动它；feishu-router 建的 AI 请改它的模板。",
  external: "它是外部 AI（由 KT 以外的智能体程序驱动），本插件限制不了那个程序能做什么。请换成 KT 自己运行的 AI。",
  no_lock: "这台电脑上的 KohakuTerrarium 锁不住安全限制。请升级到 3.0 或更新的版本。",
}

/** Unix seconds as local "MM-DD HH:MM"; "—" when unknown. */
export function formatTime(seconds) {
  if (typeof seconds !== "number") return "—"
  const date = new Date(seconds * 1000)
  const two = (value) => String(value).padStart(2, "0")
  return `${two(date.getMonth() + 1)}-${two(date.getDate())} ${two(date.getHours())}:${two(date.getMinutes())}`
}

// who the bot answers, said where the page lists them and in the last step
const REACH = "公司里能找到这个机器人的人都能用，会用掉模型的额度；想限制范围，到飞书后台改应用的「可用范围」。"
const rowKey = (row) => `${row.type}:${row.id}`
const kindName = (row) => (row.type === "group" ? "群" : "私聊")

/** The sentence for a call that never reached our backend's own reply. */
function failureText(error) {
  const detail = String(error?.message || "")
  // Our backend writes Chinese; anything else comes from the host or the network.
  return /[\u4e00-\u9fff]/.test(detail) ? detail : "操作没有完成，请刷新页面后重试。"
}

export const SettingsSection = {
  name: "FeishuBotSettings",
  setup() {
    const owner = useOwner()
    const state = computed(() => owner.state.value)
    const about = computed(() => state.value?.about || ABOUT)
    const connection = computed(() => state.value?.connection || {})
    const connected = computed(() => connection.value.state === "connected")
    const stateClass = computed(() => {
      if (connected.value) return "fs-ok"
      return BAD_STATES.has(connection.value.state) ? "fs-bad" : ""
    })
    const unavailable = computed(() => {
      if (owner.status.value === "error") return "读取设置失败。请点「重试」；还不行就刷新页面。"
      if (owner.status.value === "absent") {
        return "设置页后台没有加载。请确认这个插件已启用，然后重启 KohakuTerrarium。"
      }
      return "正在读取…"
    })

    const busy = ref(false) // every button is disabled while an action runs

    async function run(action, args = {}) {
      busy.value = true
      try {
        const result = await owner.call(action, args)
        notify(result.message, result.ok ? "success" : "error")
        await owner.refresh() // do not depend on the push socket being up
        return result.ok
      } catch (error) {
        notify(failureText(error), "error")
        return false
      } finally {
        busy.value = false
      }
    }

    // ── the setup steps ────────────────────────────────────────────
    const steps = computed(() => {
      const facts = state.value?.setup
      if (!facts) return []
      const { state: link, routers, ai_count: ais } = connection.value
      // Once a message has come through, the setup is known to work: a restart
      // or a dropped line undoes no step.
      const seen = facts.message_seen
      // An AI that serves no single chat is running, but is told nothing.
      const idle = (state.value.unguarded || []).some((one) => one.reason === "scope")
      const linked = connected.value || (seen && PASSING_STATES.has(link))
      const running = routers > 0 || (ais > 0 && !idle)
      const coming = {
        enabled: "已发布，收到第一条消息后打勾",
        disabled: "",
      }[facts.app_status] ?? "收到第一条消息后打勾"
      return [
        ["app", "建应用，导入权限", linked], // nothing else can tell
        ["credentials", "填凭证并连接", linked],
        ["publish", "收消息，然后发布", seen && facts.app_status !== "disabled", coming],
        ["model", "选 AI 模型", facts.default_model === true],
        ["start", "启动并试一句", running && state.value.allowed.length > 0, running ? "已启动，去飞书里发一句" : ""],
      ].map(([id, title, done, waiting]) => {
        return { id, title, done: !!done, status: done ? "✓ 已完成" : waiting || "未完成" }
      })
    })
    const allDone = computed(() => steps.value.every((step) => step.done))

    // The card and each step open and close by themselves until the user says.
    // Step 3 is ticked by the first message, which waits for the company's
    // approval: it holds no later step back, and stays open beside the next one.
    const nextStep = computed(() => steps.value.find((step) => !step.done && step.id !== "publish")?.id)
    const opensByItself = (step) =>
      step.id === "publish" ? !step.done && steps.value[1].done : step.id === nextStep.value // [1]: connected
    const cardChoice = ref(null)
    const stepChoices = reactive({})
    const cardOpen = computed(() => cardChoice.value ?? !allDone.value)
    const stepOpen = (step) => stepChoices[step.id] ?? opensByItself(step)
    const toggleCard = () => (cardChoice.value = !cardOpen.value)
    const toggleStep = (step) => (stepChoices[step.id] = !stepOpen(step))

    const appConsole = computed(() => {
      const appId = state.value?.app?.app_id
      return appId ? `${CONSOLE_URL}/${encodeURIComponent(appId)}` : CONSOLE_URL
    })

    const showScopes = ref(false) // to be copied by hand

    async function copyScopes() {
      try {
        await navigator.clipboard.writeText(SCOPES_TEXT) // absent on a plain-http page
        notify("已复制，去飞书后台粘贴。", "success")
      } catch {
        showScopes.value = true
        notify("复制不了，请选中下面的文字手动复制。", "error")
      }
    }

    /** Have the backend make feishu-router's folder; "" when that failed. */
    async function routerFolder() {
      busy.value = true
      try {
        const result = await owner.call("prepare_router", {})
        if (result.ok) return result.path
        notify(result.message, "error")
      } catch (error) {
        notify(failureText(error), "error")
      } finally {
        busy.value = false
      }
      return ""
    }

    const dialog = ref(null) // what KT's new-session window is open with

    async function startRouter() {
      const folder = await routerFolder()
      if (folder) dialog.value = { config: state.value.setup.router_config, folder }
    }

    async function started() {
      dialog.value = null
      await owner.refresh()
    }

    const openModels = () => openTab({ kind: "settings", id: "settings", section: "providers" })

    // ── choosing the model ─────────────────────────────────────────
    // The list is not part of the state: it is asked for when it is looked at.
    const shelf = ref(null) // the last answer to list_models; null before the first
    const picked = ref("") // chosen in the box and not saved yet
    let reading = null // the reading on its way

    async function fetchModels() {
      let answer
      try {
        answer = await owner.call("list_models", {})
      } catch {
        answer = { ok: false }
      }
      if (answer.ok || !shelf.value?.ok) shelf.value = answer // one that fails keeps what is shown
    }

    const hasSteps = computed(() => !!(state.value?.admin && state.value.setup))

    /** Read the list; while one reading is on its way, that one will do. */
    function readModels() {
      if (!hasSteps.value) return Promise.resolve()
      reading ??= fetchModels().finally(() => (reading = null))
      return reading
    }

    // What the providers have besides. Asking them goes over the network, so
    // that waits until the step is open, and holds up nothing else.
    const catalog = ref(null) // the last answer to list_provider_models
    const asking = ref(false)
    let askAgain = false // wanted while one question was on its way

    async function askProviders() {
      if (!modelStepOpen.value) return
      askAgain = asking.value // a key added since then is not in that answer
      if (asking.value) return
      asking.value = true
      let answer
      try {
        answer = await owner.call("list_provider_models", {})
      } catch {
        answer = { ok: false }
      }
      if (answer.ok) {
        // one that did not answer this time still has what it had before
        const silent = answer.failed || []
        const before = (catalog.value?.models || []).filter((model) => silent.includes(model.provider))
        catalog.value = { ...answer, models: [...answer.models, ...before] }
      } else if (!catalog.value?.ok) catalog.value = answer
      asking.value = false
      if (askAgain) await askProviders()
    }

    const models = computed(() => shelf.value?.models || [])
    const added = (id) => models.value.some((model) => model.id === id)
    const offers = computed(() => (catalog.value?.models || []).filter((model) => !added(model.id)))
    const groups = computed(() =>
      [
        { label: "已经添加的", models: models.value },
        { label: "供应商还有的", models: offers.value },
      ].filter((group) => group.models.length),
    )
    const unanswered = computed(() => {
      if (!catalog.value) return ""
      const from = catalog.value.ok ? (catalog.value.failed || []).join("、") : "供应商"
      if (!from) return ""
      return `没要到${catalog.value.ok ? ` ${from} ` : from}的模型列表。切到别的窗口再回来，会再要一次。`
    })
    const current = computed(() => shelf.value?.current || "")
    const usable = (id) => added(id) || offers.value.some((model) => model.id === id)
    const currentUsable = computed(() => added(current.value))
    const currentName = computed(() => {
      const model = models.value.find((one) => one.id === current.value)
      if (model) return `${model.name}（${model.provider}）`
      const [provider, ...name] = current.value.split("/") // an id is provider/name
      return name.length ? `${name.join("/")}（${provider}）` : provider
    })
    // What the user picked while it is still there, else the one in use; with
    // none in use, the only one there is.
    const choice = computed({
      get() {
        if (usable(picked.value)) return picked.value
        if (current.value) return currentUsable.value ? current.value : ""
        return models.value.length === 1 ? models.value[0].id : ""
      },
      set: (id) => (picked.value = id),
    })

    async function useModel() {
      if (busy.value || !choice.value) return
      const id = choice.value
      const offer = offers.value.find((model) => model.id === id)
      const saved = await run("set_model", { id })
      await reading // one that began before the save is out of date
      if (saved) {
        // holds even if it cannot be read back; an offer has been added by now
        const known = offer && !added(id) ? [...models.value, offer] : models.value
        shelf.value = { ...shelf.value, models: known, current: id }
        if (picked.value === id) picked.value = "" // anything else was chosen since
      }
      await readModels()
    }

    // as the page opens, as the step opens, and on the way back to the page
    const modelStepOpen = computed(
      () => hasSteps.value && cardOpen.value && steps.value.some((step) => step.id === "model" && stepOpen(step)),
    )
    const lookAgain = () => {
      readModels()
      askProviders()
    }
    watch(hasSteps, readModels, { immediate: true })
    watch(modelStepOpen, (open) => open && lookAgain())
    askProviders() // the step may be open from the start
    window.addEventListener("focus", lookAgain)
    onBeforeUnmount(() => window.removeEventListener("focus", lookAgain))
    onActivated(lookAgain) // KT keeps its settings tab alive: no new page, no focus

    // ── credentials ────────────────────────────────────────────────
    const form = reactive({ app_id: "", app_secret: "" })
    // Follow the saved App ID unless the user has typed something else.
    watch(
      () => state.value?.app?.app_id ?? "",
      (now, before) => {
        if (form.app_id === (before ?? "")) form.app_id = now
      },
      { immediate: true },
    )
    const secretHint = computed(() => {
      const app = state.value?.app
      if (app?.from_env) return "来自环境变量"
      return app?.has_secret ? "已保存，留空表示不改" : "应用的 App Secret"
    })

    async function saveConnect() {
      if (busy.value) return
      const args = { app_id: form.app_id, app_secret: form.app_secret }
      form.app_secret = "" // gone from the page as soon as it is sent
      await run("save_connect", args)
    }

    // The app named in a confirmation is the one that gets sent: if the page
    // moves to another app while the box is open, the backend refuses.
    const deleting = ref(null)

    function askDelete() {
      deleting.value = { appId: state.value.app.app_id, clear: false }
    }

    async function confirmDelete() {
      const { appId, clear } = deleting.value
      deleting.value = null
      await run("delete_credentials", { app_id: appId, clear_history: clear })
    }

    async function clearHistory() {
      const appId = state.value.app.app_id
      const target = appId ? `应用 ${appId} ` : "最近用过的应用"
      const agreed = await confirm(
        `清空${target}保存在这台电脑上的聊天记录？清掉后不能恢复。`,
        "清空聊天记录",
        { confirmButtonText: "清空", cancelButtonText: "取消" },
      )
      if (agreed) await run("clear_history", { app_id: appId })
    }

    // ── people and groups ──────────────────────────────────────────
    const drafts = reactive({}) // label inputs the user has touched

    const draft = (row, saved) => drafts[rowKey(row)] ?? saved
    const setDraft = (row, event) => (drafts[rowKey(row)] = event.target.value)
    const dropDraft = (row) => delete drafts[rowKey(row)]

    /** How to have names shown, when a permission is all that is missing. */
    const nameHint = computed(() => {
      const scopes = state.value?.name_scopes || []
      if (!scopes.length) return ""
      const kinds = []
      if (scopes.some((one) => one !== "查看群信息")) kinds.push("姓名")
      if (scopes.includes("查看群信息")) kinds.push("群名")
      const open = scopes.map((one) => `「${one}」`).join("")
      return `想直接显示${kinds.join("和")}：到飞书后台的「权限管理」开通${open}，再重新发布一次，管理员审核通过后生效。`
    })

    async function act(action, row, extra = {}) {
      if (await run(action, { type: row.type, id: row.id, ...extra })) dropDraft(row)
    }

    function saveLabel(row) {
      return act("set_label", row, { label: draft(row, row.label).trim() })
    }

    async function remove(row) {
      const who = row.label || row.name
      const target = who ? `「${who}」（${kindName(row)} ${row.code}）` : `${kindName(row)} ${row.code} `
      const effect =
        row.type === "group"
          ? "只是这个群不回，也不保存这个群里的消息；群里的人私聊机器人照常。"
          : "这个人在私聊和群里都得不到回复，也不保存他的消息。"
      const agreed = await confirm(
        `把${target}移除？移除后立刻生效：${effect}要再回复，在「不回复的」里点恢复。`,
        "移除",
        { confirmButtonText: "移除", cancelButtonText: "取消" },
      )
      if (agreed) await act("remove", row)
    }

    /** The AIs that are handed no Feishu messages, one line for each reason. */
    const unguardedLines = computed(() => {
      const held = state.value?.unguarded || []
      return Object.entries(UNGUARDED_WHY).flatMap(([reason, why]) => {
        const names = held.filter((one) => one.reason === reason).map((one) => one.name)
        if (!names.length) return []
        const listed = names.slice(0, 3).join("、") + (names.length > 3 ? ` 等 ${names.length} 个` : "")
        return [{ reason, text: `飞书消息没有交给这些 AI：${listed}。原因：${why}` }]
      })
    })

    // ── options ────────────────────────────────────────────────────
    const storeDraft = ref(null) // what was clicked, until the reply is in

    async function setStore(value) {
      storeDraft.value = value
      await run("set_store_unmentioned", { value })
      storeDraft.value = null
    }

    const drawingDraft = ref(null) // what was clicked, until the reply is in

    async function setDrawing(value) {
      drawingDraft.value = value
      await run("set_drawing", { value })
      drawingDraft.value = null
    }

    const drawingFailure = computed(() => {
      const failure = state.value?.drawing?.last_failure
      if (!failure) return ""
      const when = failure.at ? new Date(failure.at * 1000).toLocaleString("zh-CN", { hour12: false }) : ""
      return `最近一次没画成${when ? `（${when}）` : ""}：${failure.reason}`
    })

    return {
      NewSessionDialog,
      drawingDraft,
      drawingFailure,
      setDrawing,
      SCOPES,
      SCOPES_TEXT,
      SCOPE_GROUPS,
      REACH,
      nameHint,
      about,
      act,
      allDone,
      appConsole,
      asking,
      askDelete,
      busy,
      catalog,
      cardOpen,
      choice,
      clearHistory,
      confirmDelete,
      connected,
      connection,
      copyScopes,
      current,
      currentName,
      currentUsable,
      deleting,
      dialog,
      draft,
      form,
      formatTime,
      kindName,
      groups,
      offers,
      openModels,
      owner,
      remove,
      rowKey,
      run,
      saveConnect,
      saveLabel,
      secretHint,
      setDraft,
      setStore,
      shelf,
      showScopes,
      startRouter,
      started,
      state,
      stateClass,
      stepOpen,
      steps,
      storeDraft,
      toggleCard,
      toggleStep,
      unanswered,
      unavailable,
      unguardedLines,
      useModel,
    }
  },
  template: `
    <div class="fs-page">
      <section v-if="!state" class="fs-card" data-test="unavailable">
        <p class="fs-text">{{ unavailable }}</p>
        <div v-if="owner.status.value === 'error' || owner.status.value === 'absent'" class="fs-row">
          <button type="button" class="fs-btn" data-test="retry" @click="owner.refresh()">重试</button>
        </div>
      </section>

      <section v-else-if="!state.admin" class="fs-card" data-test="connection">
        <div class="fs-row">
          <span>连接状态：</span>
          <strong class="fs-state" :class="stateClass">{{ connection.text }}</strong>
        </div>
        <p class="fs-muted">只有管理员可以设置</p>
      </section>

      <template v-else>
        <p v-for="warning in state.warnings" :key="warning" class="fs-alert fs-alert-warn" data-test="warning">{{ warning }}</p>
        <p v-for="line in unguardedLines" :key="line.reason" class="fs-alert fs-alert-warn" data-test="unguarded">{{ line.text }}</p>
        <p v-if="state.settings_error" class="fs-alert fs-alert-bad" data-test="settings-error">{{ state.settings_error }}</p>

        <details v-if="state.setup" class="fs-card" data-test="setup" :open="cardOpen">
          <summary class="fs-title" data-test="setup-title" @click.prevent="toggleCard">{{ allDone ? "接通步骤：已全部完成" : "接通步骤" }}</summary>
          <div class="fs-steps">
            <details v-for="(step, index) in steps" :key="step.id" class="fs-item" data-test="step" :data-step="step.id" :open="stepOpen(step)">
              <summary class="fs-step-head" @click.prevent="toggleStep(step)">
                <span>{{ index + 1 }}.</span>
                <strong>{{ step.title }}</strong>
                <span :class="step.done ? 'fs-state fs-ok' : 'fs-muted'" data-test="step-status">{{ step.status }}</span>
              </summary>
              <div class="fs-step-body">
                <ul v-if="step.id === 'app'">
                  <li>打开 <a href="https://open.feishu.cn/app" target="_blank" rel="noopener noreferrer">飞书开发者后台</a>，点「创建应用」，选「企业自建应用」。</li>
                  <li>左侧「添加应用能力」→ 添加「机器人」。</li>
                  <li>
                    点 <button type="button" class="fs-btn fs-copy" data-test="copy-scopes" :disabled="busy" @click="copyScopes">复制权限清单</button>，再到左侧「权限管理」→「批量导入/导出权限」，把框里原来的内容全部换成它，点「下一步，确认新增权限」→「申请开通」。
                    <pre v-if="showScopes" class="fs-scopes" data-test="scopes-text">{{ SCOPES_TEXT }}</pre>
                  </li>
                  <li>如果问到通讯录的「权限可访问的数据范围」，选「与应用的可用范围一致」，保存。</li>
                  <li class="fs-folded">
                    <details>
                      <summary>这 {{ SCOPES.length }} 项权限各有什么用</summary>
                      <template v-for="group in SCOPE_GROUPS" :key="group.title">
                        {{ group.title }}
                        <ul>
                          <li v-for="scope in group.scopes" :key="scope.name"><code>{{ scope.name }}</code>：{{ scope.what }}</li>
                        </ul>
                      </template>
                      不想给哪一项，粘贴后删掉它那一行。
                    </details>
                  </li>
                </ul>
                <p v-else-if="step.id === 'credentials'" class="fs-text">在应用的「凭证与基础信息」里找到 App ID 和 App Secret，填到下面的「连接」里，点「保存并连接」。App Secret 相当于密码，不要发给任何人。</p>
                <ul v-else-if="step.id === 'publish'">
                  <li>打开 <a :href="appConsole" target="_blank" rel="noopener noreferrer">这个应用的后台</a>，左侧「事件与回调」→「事件配置」。</li>
                  <li>「订阅方式」点编辑，选「使用长连接接收事件」，保存。要在这里显示「已连接」的时候保存才会成功。</li>
                  <li>点「添加事件」，选「应用身份订阅」，勾选「接收消息 v2.0」（<code>im.message.receive_v1</code>）。</li>
                  <li>左侧「版本管理与发布」→「创建版本」，「可用范围」先只选自己和一起测试的同事，保存后点「申请线上发布」，等公司的飞书管理员审批。</li>
                  <li>飞书提示机器人「已停用」，就是还没审批通过，或者被管理员停用了。</li>
                  <li>以后改了权限或事件，要再发布一次才生效。聊天窗口写着「暂时无法给该机器人发消息」，多半是漏了添加事件，或者改完没再发布。</li>
                </ul>
                <template v-else-if="step.id === 'model'">
                  <template v-if="shelf?.ok && groups.length">
                    <p v-if="current" class="fs-text" data-test="model-current">现在用的是：{{ currentName }}<template v-if="!currentUsable">，它现在不能用，请换一个。</template></p>
                    <div class="fs-row">
                      <select v-model="choice" class="fs-input fs-select" data-test="model-select" aria-label="AI 模型" :disabled="busy">
                        <option v-if="!choice" value="" disabled>请选择</option>
                        <optgroup v-for="group in groups" :key="group.label" :label="group.label">
                          <option v-for="model in group.models" :key="model.id" :value="model.id">{{ model.name }}（{{ model.provider }}）</option>
                        </optgroup>
                      </select>
                      <button type="button" class="fs-btn fs-primary" data-test="use-model" :disabled="busy || !choice" @click="useModel">使用这个模型</button>
                    </div>
                    <p class="fs-muted">它会成为这个 KT 的默认模型，以后新开的 AI 都用它。已经在跑的会话不会马上换，重启 KT 恢复后才换（在会话里手动换过模型的不换）。</p>
                  </template>
                  <template v-else-if="shelf?.ok">
                    <p class="fs-text">还没有能用的模型。先点「添加模型密钥」，在「供应商」里填好密钥，再回到这里选。</p>
                    <p class="fs-muted">填好密钥还是没有的话，到「设置 → 模型」里点「添加模型」，加好就会出现在这里。</p>
                  </template>
                  <p v-else-if="shelf" class="fs-text">在「设置 → 供应商」填好密钥，再到「设置 → 模型」，在「默认模型」里选一个。</p>
                  <template v-if="shelf?.ok">
                    <p v-if="offers.length" class="fs-muted" data-test="offers-note">「供应商还有的」是供应商报上来的，没有逐个试过。选好后在飞书里发一句，看它回不回；不回就换一个。</p>
                    <p v-else-if="asking && !catalog" class="fs-muted" data-test="offers-note">正在向供应商要模型列表……</p>
                    <p v-if="unanswered" class="fs-muted" data-test="offers-failed">{{ unanswered }}</p>
                  </template>
                  <p class="fs-text">同事发给机器人的话会发给这家模型服务，请先确认公司同意。</p>
                  <div class="fs-row">
                    <button type="button" class="fs-btn" data-test="open-models" :disabled="busy" @click="openModels">添加模型密钥</button>
                  </div>
                </template>
                <template v-else>
                  <div class="fs-row">
                    <button type="button" class="fs-btn fs-primary" data-test="start-router" :disabled="busy" @click="startRouter">启动</button>
                    <span>会打开一个窗口，里面都已填好，再点窗口里的「启动」就行。每个人、每个群各用一个 AI，互相看不到。</span>
                  </div>
                  <p class="fs-text">启动后 KT 会跳到一个空的对话，那里什么都不用写。到飞书里搜机器人的名字，给它发一条私聊，它就会回。群里要先把它拉进群，再 @ 它。</p>
                  <p class="fs-muted">{{ REACH }}</p>
                  <p v-if="connected && !state.setup.message_seen" class="fs-text" data-test="no-answer">发了消息它却不回，多半是第 3 步没做完，或者改完没有再发布一次。</p>
                </template>
              </div>
            </details>
          </div>
        </details>
        <Teleport to="body">
          <component :is="NewSessionDialog" v-if="dialog" :initial-config="dialog.config" :initial-pwd="dialog.folder" @close="dialog = null" @started="started" />
        </Teleport>

        <section class="fs-card" data-test="connection">
          <h3 class="fs-title">连接</h3>
          <div class="fs-row" data-test="status">
            <span>连接状态：</span>
            <strong class="fs-state" :class="stateClass">{{ connection.text }}</strong>
            <span v-if="connection.detail">{{ connection.detail }}</span>
            <span v-if="connected && connection.bot_name">机器人：{{ connection.bot_name }}</span>
            <span v-if="connection.ai_count" class="fs-muted">正在使用的 AI：{{ connection.ai_count }} 个</span>
            <span v-if="connection.routers > 0" class="fs-muted" data-test="routers">feishu-router 运行中</span>
          </div>
          <p class="fs-muted">重启 KohakuTerrarium 之后，要打开一次这个页面，或者启动使用飞书的 AI，机器人才会上线。</p>

          <form class="fs-form" @submit.prevent="saveConnect">
            <label class="fs-field">
              <span>App ID</span>
              <input v-model="form.app_id" type="text" class="fs-input" data-test="app-id" placeholder="cli_ 开头" autocomplete="off" spellcheck="false" />
            </label>
            <label class="fs-field">
              <span>App Secret</span>
              <input v-model="form.app_secret" type="password" class="fs-input" data-test="app-secret" :placeholder="secretHint" autocomplete="new-password" />
            </label>
            <p v-if="state.app.from_env" class="fs-muted" data-test="from-env">现在用的凭证来自这台电脑的环境变量。</p>
            <div class="fs-row">
              <button type="submit" class="fs-btn fs-primary" data-test="save" :disabled="busy">保存并连接</button>
              <button type="button" class="fs-btn" data-test="test" :disabled="busy" @click="run('test')">测试连接</button>
              <button type="button" class="fs-btn" data-test="disconnect" :disabled="busy" @click="run('disconnect')">断开</button>
              <button type="button" class="fs-btn fs-danger" data-test="delete" :disabled="busy || !state.app.app_id" @click="askDelete">删除凭证</button>
            </div>
          </form>

          <div v-if="deleting" class="fs-confirm" role="alertdialog" data-test="delete-box">
            <p class="fs-text">删除应用 <code>{{ deleting.appId }}</code> 的凭证？删除后机器人不再收发消息。在用和不回复的名单、备注会保留。</p>
            <label class="fs-check">
              <input v-model="deleting.clear" type="checkbox" data-test="delete-clear" />
              <span>同时清空聊天记录</span>
            </label>
            <div class="fs-row">
              <button type="button" class="fs-btn fs-danger" data-test="delete-yes" :disabled="busy" @click="confirmDelete">确定删除</button>
              <button type="button" class="fs-btn" data-test="delete-no" @click="deleting = null">取消</button>
            </div>
          </div>
        </section>

        <section class="fs-card" data-test="allowed">
          <h3 class="fs-title">在用的人和群（{{ state.allowed.length }}）</h3>
          <p class="fs-muted" data-test="reach">{{ REACH }}</p>
          <p v-if="!state.allowed.length" class="fs-muted">还没有人用过。有人给机器人发私聊，或在群里 @ 它，就会出现在这里。</p>
          <p v-else-if="state.allowed.some((row) => !row.name)" class="fs-muted" data-test="who">不知道某一行是谁，就让对方现在再发一条消息，看哪一行的「最近」时间变了。</p>
          <p v-if="nameHint" class="fs-muted" data-test="name-hint">{{ nameHint }}</p>
          <div v-for="row in state.allowed" :key="rowKey(row)" class="fs-item" data-test="allowed-row">
            <div class="fs-row">
              <span class="fs-tag">{{ kindName(row) }}</span>
              <strong v-if="row.name">{{ row.name }}</strong>
              <code>{{ row.code }}</code>
              <span class="fs-muted">最近 {{ formatTime(row.last_seen) }}</span>
            </div>
            <div class="fs-row">
              <input type="text" class="fs-input" data-test="label" maxlength="40" placeholder="备注" :value="draft(row, row.label)" @input="setDraft(row, $event)" />
              <button type="button" class="fs-btn" data-test="save-label" :disabled="busy || draft(row, row.label).trim() === row.label" @click="saveLabel(row)">保存备注</button>
              <button type="button" class="fs-btn fs-danger" data-test="remove" :disabled="busy" @click="remove(row)">移除</button>
            </div>
          </div>
        </section>

        <details class="fs-card" data-test="ignored">
          <summary class="fs-title">不回复的（{{ state.ignored.length }}）</summary>
          <p class="fs-muted">移除的人和群在这里：机器人不回复，也不保存他们的消息。点「恢复」就能接着用。</p>
          <p v-if="!state.ignored.length" class="fs-muted">没有。</p>
          <div v-for="row in state.ignored" :key="rowKey(row)" class="fs-item fs-row" data-test="ignored-row">
            <span class="fs-tag">{{ kindName(row) }}</span>
            <strong v-if="row.label || row.name">{{ row.label || row.name }}</strong>
            <code>{{ row.code }}</code>
            <button type="button" class="fs-btn" data-test="restore" :disabled="busy" @click="act('restore', row)">恢复</button>
          </div>
        </details>

        <section class="fs-card" data-test="options">
          <h3 class="fs-title">选项</h3>
          <label class="fs-check">
            <input type="checkbox" data-test="store-unmentioned" :checked="storeDraft ?? state.store_unmentioned" :disabled="busy || !state.app.app_id" @change="setStore($event.target.checked)" />
            <span>保存群里没有 @ 机器人的消息</span>
          </label>
          <p class="fs-muted">打开后，群里没有 @ 机器人的消息也会保存在这台电脑上，在有人 @ 机器人时作为上文一起交给 AI。默认关闭。飞书默认不把这类消息发给机器人，要另外申请敏感权限「获取群组中所有消息」（im:message.group_msg）才收得到；没有申请时打开也没有效果。</p>
          <p v-if="!state.app.app_id" class="fs-muted">填好凭证后才能改。</p>
        </section>

        <section class="fs-card" data-test="drawing">
          <h3 class="fs-title">画图</h3>
          <label class="fs-check">
            <input type="checkbox" data-test="drawing-switch" :checked="drawingDraft ?? state.drawing.enabled" :disabled="busy" @change="setDrawing($event.target.checked)" />
            <span>让 AI 能画图、改图</span>
          </label>
          <p class="fs-muted">默认打开。同事在飞书里说一声，AI 就会画，没有张数上限，会用掉中转站账号的额度；同事写的文字和当参考的图会发给画图的服务。不想让它画，就取消勾选。</p>
          <p v-if="drawingFailure" class="fs-alert fs-alert-warn" data-test="drawing-failure">{{ drawingFailure }}</p>
        </section>

        <section class="fs-card fs-danger-zone" data-test="history">
          <h3 class="fs-title">清空聊天记录</h3>
          <p class="fs-muted">清掉这台电脑上为当前应用保存的聊天内容、群名和人名、下载过的图片和文件，清掉后不能恢复。不受影响的：在用和不回复的名单、备注，KohakuTerrarium 里 AI 的对话记录，以及飞书里的消息。</p>
          <div class="fs-row">
            <button type="button" class="fs-btn fs-danger" data-test="clear-history" :disabled="busy" @click="clearHistory">清空聊天记录</button>
          </div>
        </section>
      </template>

      <footer class="fs-about" data-test="about">
        <span>{{ about.package }}<template v-if="about.version"> 版本 {{ about.version }}</template></span>
        <span>{{ about.text }}</span>
        <a :href="about.url" target="_blank" rel="noopener noreferrer">{{ about.url }}</a>
      </footer>
    </div>`,
}

export default defineExtension((kt) => {
  kt.registerSettingsSection("feishu-bot", SettingsSection)
})
