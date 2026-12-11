const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const states = { enabled: "已启用", disabled: "已停用", draft: "草稿", deleted: "已删除" };
const sources = { builtin: "内置", human: "人工", ai: "AI" };
const transitions = {
  enabled: [["disable", "停用"], ["delete", "删除"]],
  disabled: [["enable", "启用"], ["delete", "删除"]],
  draft: [["enable", "启用"], ["delete", "删除"]],
  deleted: [["restore", "恢复"]],
};
let actions = {};
let editing = null;
let historyVersion = 0;
const beijingTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
function formatTime(value) {
  const ts = Date.parse(value);
  return Number.isFinite(ts) ? beijingTime.format(ts) : "—";
}

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function notice(text, error = false) {
  const node = $("notice");
  node.textContent = text;
  node.classList.toggle("error", error);
  node.hidden = !text;
}

async function perform(task, button) {
  if (button) button.disabled = true;
  try {
    notice("");
    await task();
  } catch (error) {
    notice(error.message || "操作失败，请重试。", true);
  } finally {
    if (button) button.disabled = false;
  }
}

function button(text, handler, danger = false) {
  const node = element("button", text);
  node.type = "button";
  node.className = danger ? "secondary danger" : "secondary";
  node.addEventListener("click", () => perform(handler, node));
  return node;
}

function parse(id, label) {
  try { return JSON.parse($(id).value); }
  catch { throw new Error(`${label}需要有效的 JSON。`); }
}

function template() {
  const action = $("template").value;
  return { step: { action, inputs: actions[action].inputs, fixed: {} }, example: actions[action].example };
}

function edit(row = null) {
  editing = row;
  const sample = template();
  const definition = row?.definition || { id: "", name: "", description: "", steps: [sample.step], example: sample.example };
  $("query-id").value = definition.id;
  $("query-id").readOnly = Boolean(row);
  $("name").value = definition.name;
  $("description").value = definition.description;
  $("steps").value = JSON.stringify(definition.steps, null, 2);
  $("example").value = JSON.stringify(definition.example, null, 2);
  $("edit-title").textContent = row ? `编辑 v${row.version}` : "新建查询";
  $("save").textContent = row ? "保存新版本" : "保存草稿";
  $("edit").hidden = false;
  $(row ? "name" : "query-id").focus();
}

function render(items) {
  const rows = items.map((row) => {
    const ident = row.definition.id;
    const article = element("article", "");
    article.className = "item";
    article.dataset.queryId = ident;
    const meta = element("p", `${ident} · ${states[row.state]} · v${row.version} · ${sources[row.origin.kind]}`);
    meta.className = "muted";
    const controls = element("div", "");
    controls.className = "controls";
    if (row.state !== "deleted") controls.append(button("编辑", async () => edit(row)));
    for (const [operation, label] of transitions[row.state]) {
      controls.append(button(label, async () => {
        if (operation === "delete") {
          const dialog = $("delete-dialog");
          $("delete-message").textContent = `删除「${row.definition.name}」？可在此页面恢复。`;
          dialog.returnValue = "";
          const decision = new Promise((resolve) => {
            dialog.addEventListener("close", () => resolve(dialog.returnValue), { once: true });
          });
          dialog.showModal();
          if (await decision !== "delete") return;
        }
        await bridge.apiPost("admin/queries/change", { operation, id: ident, version: row.version });
        if (editing?.definition.id === ident) $("edit").hidden = true;
        await load();
        notice(`已${label}「${row.definition.name}」。`);
      }, operation === "delete"));
    }
    controls.append(button("版本", () => history(ident)));
    article.append(element("strong", row.definition.name), meta, element("p", row.definition.description), controls);
    return article;
  });
  $("items").replaceChildren(...rows);
}

async function history(id) {
  const version = ++historyVersion;
  const data = await bridge.apiGet("admin/queries/history", { id });
  if (version !== historyVersion) return;
  const rows = data.items.map((row) => {
    const entry = element("details", "");
    const rev = row.revision;
    entry.append(element("summary", `v${row.version} · ${states[row.state]} · ${sources[rev.kind]} · ${formatTime(rev.at)}`));
    if (rev.actor || row.origin.provider) entry.append(element("p", rev.actor || row.origin.provider));
    entry.append(element("pre", JSON.stringify(row.definition, null, 2)));
    return entry;
  });
  $("history").replaceChildren(...rows);
  $("history-panel").hidden = false;
}

async function load() {
  const data = await bridge.apiGet("admin/queries");
  const before = $("template").value;
  actions = data.actions;
  $("template").replaceChildren(...Object.entries(actions).map(([key, action]) => new Option(action.label, key)));
  if (actions[before]) $("template").value = before;
  $("parameters").replaceChildren(...Object.entries(data.parameters).flatMap(([name, text]) => [element("dt", name), element("dd", text)]));
  $("draft-status").textContent = data.drafts_enabled
    ? (data.draft_provider_configured ? "AI 草稿已开启，待管理员审核。" : "AI 草稿开关已开启，等待配置独立模型。")
    : "AI 草稿扩展已关闭。";
  render(data.items);
  $("new").disabled = false;
}

$("new").addEventListener("click", () => edit());
$("cancel").addEventListener("click", () => { $("edit").hidden = true; });
$("close-history").addEventListener("click", () => { $("history-panel").hidden = true; });
$("insert").addEventListener("click", () => perform(async () => {
  const steps = parse("steps", "动作步骤");
  if (!Array.isArray(steps) || steps.length >= 3) throw new Error("每个定义最多 3 个白名单动作。");
  steps.push(template().step);
  $("steps").value = JSON.stringify(steps, null, 2);
}, $("insert")));
$("form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const data = {
      operation: editing ? "update" : "create",
      definition: {
        id: $("query-id").value, name: $("name").value, description: $("description").value,
        steps: parse("steps", "动作步骤"), example: parse("example", "调试示例参数"),
      },
    };
    if (editing) data.version = editing.version;
    await bridge.apiPost("admin/queries/change", data);
    $("edit").hidden = true;
    await load();
    notice("查询定义已保存。");
  }, $("save"));
});

perform(async () => {
  try {
    if (!bridge) throw new Error("请从 AstrBot 管理面板打开此页面。");
    const setTheme = ({ isDark }) => { document.documentElement.dataset.theme = isDark ? "dark" : "light"; };
    setTheme(await bridge.ready());
    const detach = bridge.onContext?.(setTheme);
    if (typeof detach === "function") window.addEventListener("beforeunload", detach, { once: true });
    await load();
  } catch (error) {
    if ($("items").textContent === "正在读取…") $("items").textContent = "暂时无法读取登记查询。";
    throw error;
  }
});
