const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const states = { enabled: "已启用", disabled: "已停用", draft: "草稿", unsaved: "未保存" };
let catalog;
let loading;
let running = false;

function node(tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  return element;
}

function showError(message) {
  $("debug-notice").textContent = message;
  $("debug-notice").hidden = !message;
}

function decode(id, label) {
  try { return JSON.parse($(id).value); }
  catch { throw new Error(`${label}需要有效的 JSON。`); }
}

function selection() {
  return catalog.items.find((item) => item.definition.id === $("definition").value);
}

function useExample(definition) {
  $("args").value = JSON.stringify(definition.example ?? {}, null, 2);
  const inputs = [...new Set(definition.steps.flatMap((step) => step.inputs))].sort();
  $("debug-parameters").replaceChildren(...inputs.flatMap((key) => [
    node("dt", key), node("dd", catalog.parameters[key] ?? "未识别的参数。"),
  ]));
}

function selectSaved() {
  $("draft-label").hidden = true;
  $("try-draft").textContent = "试跑未保存定义";
  useExample(selection().definition);
  $("output").hidden = true;
}

function hitText(item) {
  const columns = [item.title, item.level === 4 ? "鬼" : "里", item.route];
  if (item.pattern) columns.push(`第 ${item.startMeasure}–${item.endMeasure} 小节`, item.pattern);
  if (item.hitsPerSecond !== null && item.hitsPerSecond !== undefined) columns.push(`${item.hitsPerSecond} 击/秒`);
  if (item.distance !== undefined) columns.push(`距离 ${item.distance}`);
  if (item.mapping === "ESE-only") columns.push("未核对实装");
  return columns.join(" · ");
}

function render(response) {
  $("meta").textContent = `${response.name} · ${response.version === null ? states.unsaved : `v${response.version} · ${states[response.state]}`} · ${response.elapsed_ms} ms`;
  $("results").replaceChildren(...response.results.map((part) => {
    const entry = node("article", "");
    entry.append(node("h3", catalog.actions[part.action]?.label || part.action));
    const build = node("p", part.buildId ? `谱面库 ${part.buildId}` : "无法读取谱面库版本");
    build.className = "muted";
    entry.append(build);
    if (part.status === "ok") {
      if (part.reference?.title) entry.append(node("p", `参考谱面 ${hitText(part.reference)}`));
      const list = node("ol", "");
      list.append(...part.items.map((item) => node("li", hitText(item))));
      entry.append(part.items.length ? list : node("p", "没有符合条件的条目。"));
    } else {
      entry.append(node("p", part.message));
      if (part.candidates?.length) {
        const list = node("ul", "");
        for (const row of part.candidates) {
          const field = node("li", `${row.title} · ${row.level === 4 ? "鬼" : "里"} · ${row.variant} `);
          const choose = node("button", "使用此谱面");
          choose.type = "button";
          choose.className = "secondary";
          choose.addEventListener("click", () => attempt(() => {
            const args = decode("args", "查询参数");
            $("args").value = JSON.stringify({ ...args, song_name: row.chartKey, build_id: part.buildId }, null, 2);
          }));
          field.append(choose);
          list.append(field);
        }
        entry.append(list);
      }
    }
    return entry;
  }));
  $("json").textContent = JSON.stringify(response, null, 2);
  $("output").hidden = false;
}

async function attempt(action) {
  try {
    showError("");
    await action();
  } catch (error) {
    showError(error.message || "操作失败，请重试。");
  }
}

$("definition").addEventListener("change", selectSaved);
$("use-example").addEventListener("click", () => attempt(() => {
  const def = $("draft-label").hidden ? selection().definition : decode("draft", "未保存的定义");
  if (!Array.isArray(def?.steps)) throw new Error("定义需要 steps 动作数组。");
  useExample(def);
}));
$("try-draft").addEventListener("click", () => {
  if (!$("draft-label").hidden) { selectSaved(); return; }
  $("draft").value = JSON.stringify(selection().definition, null, 2);
  $("draft-label").hidden = false;
  $("try-draft").textContent = "返回登记查询";
  $("draft").focus();
});
$("run").addEventListener("submit", (event) => {
  event.preventDefault();
  attempt(async () => {
    if (running) return;
    running = true;
    $("submit").disabled = true;
    $("submit").textContent = "运行中…";
    $("output").hidden = true;
    try {
      const args = decode("args", "查询参数");
      const spec = $("draft-label").hidden ? { id: selection().definition.id } : { definition: decode("draft", "未保存的定义") };
      render(await bridge.apiPost("admin/queries/run", { ...spec, args }));
    } finally {
      running = false;
      $("submit").disabled = !catalog.items.length;
      $("submit").textContent = "运行查询";
    }
  });
});

async function refreshDefinitions() {
  const data = await bridge.apiGet("admin/queries");
  const previous = catalog && selection();
  catalog = { ...data, items: data.items.filter((row) => row.state !== "deleted") };
  const controls = ["definition", "use-example", "try-draft", "submit"];
  const select = $("definition");
  select.replaceChildren(...catalog.items.map((row) => new Option(
    `${row.definition.name} · ${states[row.state]} · v${row.version}`, row.definition.id,
  )));
  for (const id of controls) $(id).disabled = !catalog.items.length;
  if (!catalog.items.length) {
    $("output").hidden = true;
    throw new Error("请先在「查询管理」创建或恢复一项定义。");
  }
  const current = catalog.items.find((row) => row.definition.id === previous?.definition.id);
  if (current) select.value = current.definition.id;
  else if (catalog.items.some((row) => row.definition.id === "find_configuration")) select.value = "find_configuration";

  // 切换标签时保留正在试跑的草稿和参数。已保存定义变更时才重新装入示例。
  if ($("draft-label").hidden && (!current || current.version !== previous.version)) selectSaved();
}

export function loadDebugger() {
  if (running) return;
  if (!loading) loading = attempt(refreshDefinitions).finally(() => { loading = null; });
  return loading;
}
