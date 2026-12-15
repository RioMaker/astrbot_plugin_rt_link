import { loadQueries } from "./queries.js";
import { loadDebugger } from "./query-debug.js";
import { formatTotalRt, setupRatingHistory } from "./rating-history.js";

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const names = { kinoko: "菌菌", sakura: "Sakura" };
const state = {
  tab: "users",
  users: { page: 1, pages: 1, filters: {}, version: 0, loaded: false },
  botVersion: 0,
  accountVersion: 0,
  owner: null,
  pending: null,
  settingsBusy: false,
  settingsReady: false,
  groups: [],
  multiplePlatforms: false,
  groupsComplete: false,
};
const pageSize = 20;
const dialog = $("account-dialog");
const confirmDialog = $("confirm-dialog");
function confirmAction(title, message, okText = "确认") {
  $("confirm-title").textContent = title;
  $("confirm-message").textContent = message;
  $("confirm-ok").textContent = okText;
  confirmDialog.returnValue = "cancel";
  return new Promise((resolve) => {
    confirmDialog.addEventListener("close", () => resolve(confirmDialog.returnValue === "confirm"), { once: true });
    confirmDialog.showModal();
  });
}
const settingsLimit = $("ai-query-limit");
const saveSettings = $("save-settings");
const syncEnabled = $("auto-sync-enabled");
const syncFrequency = $("auto-sync-frequency");
const syncTime = $("auto-sync-time");
const syncInterval = $("auto-sync-interval");
const syncMaxRetries = $("auto-sync-max-retries");
const syncAll = $("sync-all");
const syncWeekday = $("auto-sync-weekday");
const syncMonthDay = $("auto-sync-month-day");
const saveSyncSettings = $("save-sync-settings");
const progressPeriod = $("leaderboard-progress-period");
const leaderboardEnabled = $("leaderboard-enabled");
const saveLeaderboardSettings = $("save-leaderboard-settings");
const leaderboardPlans = $("leaderboard-plans");
const addLeaderboardPlan = $("add-leaderboard-plan");
const dateFormat = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
function date(value) { const d = new Date(value); return value && !Number.isNaN(d.getTime()) ? dateFormat.format(d) : "尚未同步"; }
function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; }
function notice(message, error = false, id = dialog.open ? "dialog-notice" : "notice") {
  const node = $(id);
  node.textContent = message;
  node.classList.toggle("error", error);
  node.hidden = !message;
}
function button(text, cls, action) { const n = el("button", cls, text); n.type = "button"; n.onclick = () => run(action, n); return n; }
async function run(action, node) {
  if (node) node.disabled = true;
  try { await action(); } catch (error) { notice(error.message || "操作失败，请重试。", true); }
  finally { if (node) node.disabled = false; }
}
const api = (endpoint, params) => bridge.apiGet(`admin/${endpoint}`, params);
const ratingHistory = setupRatingHistory(api, names);
function ratingText(account, unbound = "当前来源未绑定") {
  if (account.rating !== null) return formatTotalRt(account.rating);
  if (account.rating_state === "unbound") return unbound;
  if (account.rating_state === "no_ratable_scores") return "暂无可评级成绩";
  return "待同步评级";
}
function chip(text, source = "") { return el("span", `chip ${source}`, text); }

function attemptText(attempt) {
  const result = { success: "成功", partial: "部分成功", failed: "失败" }[attempt.result];
  const retry = attempt.attempt > 1 ? `（重试 ${attempt.attempt - 1} 次）` : "";
  return `${result}${retry}`;
}

function tableMessage(message) {
  const row = el("tr"), cell = el("td", "empty", message);
  cell.colSpan = 6;
  row.append(cell);
  $("users-body").replaceChildren(row);
}

function renderUsers(data) {
  for (const key of ["total", "bound", "unbound"]) $(`stat-${key}`).textContent = data.stats[key];
  const body = $("users-body"); body.replaceChildren();
  for (const row of data.items) {
    const tr = el("tr"), user = el("td", "user-identity"), origin = el("td", "binding-origin"), sources = el("td"), sync = el("td"), rating = el("td"), action = el("td");
    const name = row.name || row.owner_id;
    user.append(button(name, "name", () => openAccount(row.owner_id)));
    if (name !== row.owner_id) user.append(el("small", "", row.owner_id));
    const previous = row.sources.filter((source) => source.ever_bound);
    for (const source of previous) {
      const binding = source.binding_origin;
      const entry = el("div", "origin-entry");
      const prefix = previous.length > 1 ? `${names[source.source]} · ` : "";
      if (binding?.group_id) {
        entry.append(el("span", "", prefix + (binding.group_name || "群聊发起")));
        entry.append(el("small", "", `群号 ${binding.group_id} · 私聊绑定`));
      } else {
        const label = binding?.kind === "dashboard" ? "管理页绑定" : binding?.kind === "private" ? "私聊绑定" : "未记录";
        entry.append(el("span", label === "未记录" ? "muted" : "", prefix + label));
      }
      origin.append(entry);
    }
    if (!previous.length) origin.append(el("span", "muted", "未记录"));
    for (const source of row.bound_sources) sources.append(chip(names[source], source));
    if (!row.bound_sources.length) sources.append(chip("已解绑", "quiet"));
    sync.append(el("span", "", date(row.last_sync_at)));
    for (const source of row.sources) {
      const attempt = source.auto_sync;
      if (!attempt) continue;
      const state = el("small", "auto-sync-state", `${names[source.source]}全员同步${attemptText(attempt)} · ${date(attempt.attempted_at)}`);
      if (attempt.detail) {
        state.classList.add("attention");
        state.append(el("span", "", attempt.detail));
      }
      sync.append(state);
    }
    rating.append(el("span", row.rating === null ? "muted" : "rating", ratingText(row)), el("small", "", names[row.current_source]));
    if (row.rating_at) rating.append(el("small", "", `评级于 ${date(row.rating_at)}`));
    action.append(button("个人档案", "secondary", () => openAccount(row.owner_id)));
    tr.append(user, origin, sources, sync, rating, action); body.append(tr);
  }
  if (!data.items.length) tableMessage(data.stats.total ? "没有符合条件的用户记录" : "暂无绑定记录");
  $("page-info").textContent = `共 ${data.total} 位用户 · 第 ${state.users.page} / ${state.users.pages} 页`;
}

function setListLoading(loading) {
  $("users-body").setAttribute("aria-busy", String(loading));
  $("previous").disabled = loading || state.users.page <= 1;
  $("next").disabled = loading || state.users.page >= state.users.pages;
}

async function loadUsers(page = state.users.page, filters = state.users.filters) {
  const list = state.users, version = ++list.version;
  setListLoading(true);
  notice("", false, "users-notice");
  if (!list.loaded) tableMessage("正在读取用户记录…");
  try {
    const data = await api("users", { page, page_size: pageSize, ...filters });
    if (version !== list.version) return;
    list.page = data.page;
    list.pages = Math.max(1, Math.ceil(data.total / data.page_size));
    list.filters = filters;
    renderUsers(data);
    list.loaded = true;
  } catch (error) {
    if (version !== list.version) return;
    if (!list.loaded) tableMessage("暂时无法显示用户记录");
    notice(error.message || "读取用户记录失败，请重试。", true, "users-notice");
  } finally {
    if (version === list.version) setListLoading(false);
  }
}

async function openAccount(owner) {
  const version = ++state.accountVersion;
  notice("", false, "notice");
  try {
    const account = await api("account", { owner_id: owner });
    if (version !== state.accountVersion || state.tab !== "users" || dialog.open) return;
    state.owner = owner;
    const name = account.name || owner;
    $("dialog-title").textContent = name === owner ? `用户 ${owner}` : `${name}（${owner}）`;
    renderAccount($("dialog-content"), account);
    dialog.showModal();
  } catch (error) {
    if (version === state.accountVersion && state.tab === "users") throw error;
  }
}

async function loadBot() {
  if (state.pending?.is_bot) return;
  const container = $("bot-account"), version = ++state.botVersion;
  if (!container.querySelector(".account-summary")) {
    container.replaceChildren(el("p", "empty", "正在读取可可子账号…"));
  }
  try {
    const account = await api("account");
    if (version === state.botVersion) renderAccount(container, account);
  } catch (error) {
    if (version !== state.botVersion || state.tab !== "bot") return;
    if (!container.querySelector(".account-summary")) {
      container.replaceChildren(el("p", "empty", "暂时无法显示可可子账号"));
    }
    throw error;
  }
}

function field(text, input) { const label = el("label", "", text); label.append(input); return label; }
function input(name, type, placeholder, value = "") {
  const n = el("input"); n.name = name; n.type = type; n.placeholder = placeholder; n.value = value; n.required = true; return n;
}
function renderAccount(container, account) {
  container.replaceChildren();
  const summary = el("div", "account-summary"), info = el("div");
  info.append(el("span", "", `${names[account.current_source]} · 当前来源 Rating`));
  if (account.rating_at) info.append(el("small", "", `Rating 更新于 ${date(account.rating_at)}`));
  summary.append(el("strong", "", ratingText(account)), info);
  summary.append(button("查看 RTLink 历史", "secondary history-shortcut", async () => {
    if (dialog.open) dialog.close();
    const loading = tab("settings", account);
    $("rating-history").scrollIntoView({ block: "start" });
    $("rating-history-title").focus({ preventScroll: true });
    await loading;
  }));
  container.append(summary);
  if (!account.is_bot) container.append(ownedMedals(account));
  const grid = el("div", "source-grid");
  for (const source of account.sources) {
    const card = el("article", "source-card"), header = el("div", "source-header"), badges = el("div");
    header.append(el("h3", "", names[source.source]));
    badges.append(chip(source.bound ? "已绑定" : source.ever_bound ? "已解绑" : "未绑定", source.bound ? source.source : "quiet"));
    if (account.current_source === source.source) badges.append(chip("当前来源"));
    header.append(badges); card.append(header);
    const dl = el("dl");
    const values = [["玩家 ID", source.player_id || "—"], ["服务器", source.server || "—"], ["最新同步", date(source.last_sync_at)], ["来源 Rating", ratingText(source, "未绑定")]];
    if (source.bound) values.push(["最近成功", date(source.last_success_at)]);
    if (source.auto_sync) {
      const attempt = source.auto_sync;
      values.push(["全员同步", `${attemptText(attempt)} · ${date(attempt.attempted_at)}`]);
      if (attempt.detail) values.push(["异常原因", attempt.detail]);
    }
    for (const [title, value] of values) dl.append(el("dt", "", title), el("dd", "", value));
    card.append(dl);
    const actions = el("div", "actions");
    if (source.bound) {
      actions.append(button("同步成绩", "", () => mutate(account, source, "sync")));
      if (account.current_source !== source.source) actions.append(button("设为当前来源", "secondary", () => mutate(account, source, "select")));
      actions.append(button("解绑", "danger", async () => {
        if (await confirmAction("确认解绑", `确认解绑 ${account.name} 的 ${names[source.source]}？历史成绩会保留。`, "确认解绑")) {
          await mutate(account, source, "unbind");
        }
      }));
    }
    card.append(actions);
    const details = el("details"), form = el("form", "bind-form");
    details.append(el("summary", "", source.bound ? "更换绑定凭据" : "绑定此来源"));
    if (!source.bound && account.is_bot) details.open = true;
    const token = input("token", "password", source.source === "kinoko" ? "tk_ 开头的 API Key" : "48 位字母或数字");
    token.autocomplete = "new-password"; token.maxLength = source.source === "sakura" ? 48 : 512;
    if (source.source === "sakura") token.pattern = "[A-Za-z0-9]{48}";
    form.append(field(source.source === "kinoko" ? "菌菌 API Key" : "Sakura Token", token));
    if (source.source === "kinoko") {
      const row = el("div", "form-row"), player = input("player_id", "text", "玩家 ID", source.player_id);
      player.maxLength = 64; player.pattern = "[A-Za-z0-9_\\-]{1,64}";
      const server = el("select"); server.name = "server";
      for (const [value, text] of [["cn", "国服 cn"], ["jp", "日服 jp"], ["custom", "custom"]]) { const option = el("option", "", text); option.value = value; server.append(option); }
      server.value = ["cn", "jp", "custom"].includes(source.server) ? source.server : "cn";
      row.append(field("玩家 ID", player), field("服务器", server)); form.append(row);
    }
    form.append(el("small", "", "验证成功后自动设为当前来源。"));
    const submit = el("button", "", "验证并保存"); submit.type = "submit"; form.append(submit);
    form.onsubmit = (event) => {
      event.preventDefault();
      if (state.pending) return;
      const credentials = Object.fromEntries(new FormData(form));
      token.value = "";
      run(() => mutate(account, source, "bind", credentials), submit);
    };
    details.append(form); card.append(details); grid.append(card);
  }
  container.append(grid);
}

async function mutate(account, source, action, credentials = {}) {
  if (state.pending) return;
  state.pending = account;
  if (account.is_bot) state.botVersion++;
  const nodes = [...document.querySelectorAll(".account-content :is(button,input,select):enabled")];
  nodes.forEach((n) => { n.disabled = true; });
  const messageRegion = () => !account.is_bot && dialog.open && state.owner === account.owner_id ? "dialog-notice" : "notice";
  const status = { sync: "正在同步成绩…", bind: "正在验证绑定凭据…", select: "正在切换来源…", unbind: "正在解绑…" };
  notice(status[action], false, messageRegion());
  try {
    const result = await bridge.apiPost("admin/action", { owner_id: account.owner_id, source: source.source, action, ...credentials });
    if (account.is_bot) renderAccount($("bot-account"), result.account);
    else if (messageRegion() === "dialog-notice") renderAccount($("dialog-content"), result.account);
    notice(result.message, false, messageRegion());
    if (!account.is_bot) void loadUsers();
  } catch (error) {
    let message = error.message || "操作失败，请重试。";
    const token = credentials.token?.trim();
    if (token && message.includes(token)) message = "验证绑定凭据失败，请检查后重试。";
    notice(message, true, messageRegion());
  } finally {
    state.pending = null;
    nodes.forEach((n) => { n.disabled = false; });
  }
}

function medalImage(art) {
  const fallback = el("span", "medal-image", art?.name?.slice(0, 1) || "章");
  fallback.setAttribute("aria-hidden", "true");
  if (!art?.image?.startsWith("data:image/png;base64,")) return fallback;
  const image = el("img", "medal-image");
  image.alt = "";
  image.onerror = () => image.replaceWith(fallback);
  image.src = art.image;
  return image;
}

function medalRule({ kind, threshold }) {
  return {
    bound: "绑定任一成绩来源",
    rating: `任一已绑定来源 Rating ≥ ${Number(threshold).toFixed(2)}`,
    sync: `累计同步成绩 ≥ ${threshold} 次`,
    event: "活动 · 当前已绑定用户",
  }[kind];
}

const medalKinds = { bound: "账号绑定", rating: "RT 目标", sync: "同步任务", event: "活动纪念" };
const medalsPerPage = 12;
function medalNumber(medal) {
  return Number.isSafeInteger(medal.serial) && medal.serial > 0 ? `No.${String(medal.serial).padStart(3, "0")}` : "";
}

// 档案和勋章库共用筛选与翻页。只挂载当前页，翻页不重新请求账号或图样。
function browseMedals(host, items, render, view = {}) {
  const tools = el("div", "medal-tools"), content = el("div", "medal-results");
  const search = el("input"), kind = el("select");
  search.type = "search";
  search.placeholder = items.some(m => m.serial) ? "搜索勋章或编号" : "搜索名称或说明";
  search.setAttribute("aria-label", "搜索勋章");
  search.value = view.query || "";
  kind.setAttribute("aria-label", "勋章类型");
  kind.append(new Option("全部类型", ""));
  for (const [key, label] of Object.entries(medalKinds)) kind.append(new Option(label, key));
  kind.value = view.kind || "";
  const pager = el("div", "medal-pager"), status = el("span");
  status.setAttribute("role", "status");
  const previous = el("button", "secondary", "上一页"), next = el("button", "secondary", "下一页");
  previous.type = next.type = "button";
  previous.onclick = () => show(view.page - 1);
  next.onclick = () => show(view.page + 1);
  pager.append(previous, status, next);
  tools.append(search, kind, pager);
  host.replaceChildren(tools, content);
  function show(page) {
    view.query = search.value;
    view.kind = kind.value;
    const query = search.value.trim().toLowerCase();
    const filtered = items.filter(m => (!view.kind || m.kind === view.kind) &&
      (!query || [m.name, m.description, medalRule(m), medalNumber(m)].some(s => s?.toLowerCase().includes(query))));
    const pages = Math.max(1, Math.ceil(filtered.length / medalsPerPage));
    view.page = Math.min(pages, Math.max(1, page));
    tools.hidden = items.length <= 6 && !view.kind && !view.query;
    previous.hidden = next.hidden = pages === 1;
    previous.disabled = view.page === 1;
    next.disabled = view.page === pages;
    status.textContent = pages > 1 ? `${filtered.length} 枚 · ${view.page} / ${pages}` : `${filtered.length} 枚`;
    const start = (view.page - 1) * medalsPerPage;
    content.replaceChildren();
    if (filtered.length) render(content, filtered.slice(start, start + medalsPerPage));
    else content.append(el("p", "empty", "没有符合条件的勋章"),
      button("清除筛选", "secondary", () => {
        kind.value = search.value = "";
        show(1);
      }));
  }
  search.oninput = kind.onchange = () => show(1);
  show(view.page || 1);
}

function ownedMedals({ medals = [], arts = [], medals_error }) {
  const section = el("section", "owned-medals");
  if (medals_error) {
    section.append(el("h3", "", "已获勋章"), el("p", "muted settings-status error", medals_error));
    return section;
  }
  section.append(el("h3", "", `勋章墙 · ${medals.length} 枚`));
  if (!medals.length) {
    section.append(el("p", "muted", "暂未获得勋章。"));
    return section;
  }
  const icons = new Map(arts.map(art => [art.id, art]));
  const collection = [...medals].reverse();
  const dayOf = medal => date(medal.awarded_at).split(" ")[0].replaceAll("/", ".");
  const detail = el("article", "medal-info medal-detail");
  detail.setAttribute("aria-live", "polite");
  function select(medal) {
    const info = el("div");
    info.append(el("small", "", [medalNumber(medal), medalRule(medal)].filter(Boolean).join(" · ")), el("strong", "", medal.name));
    if (medal.description) info.append(el("p", "muted", medal.description));
    const badge = el("div", "detail-badge");
    badge.title = `${date(medal.awarded_at)} 获得`;
    badge.append(medalImage(icons.get(medal.icon)), el("small", "tile-date", dayOf(medal)));
    detail.replaceChildren(badge, info);
  }
  if (medals.length === 1) {
    select(collection[0]);
    section.append(detail);
    return section;
  }
  const wall = el("div");
  section.append(wall);
  browseMedals(wall, collection, (content, page) => {
    const list = el("div", "owned-grid");
    detail.hidden = true;
    function choose(node, medal) {
      const expanded = node.getAttribute("aria-pressed") === "true";
      list.querySelector('[aria-pressed="true"]')?.setAttribute("aria-pressed", "false");
      detail.hidden = expanded;
      if (expanded) return;
      node.setAttribute("aria-pressed", "true");
      select(medal);
      detail.scrollIntoView({ block: "nearest" });
    }
    for (const medal of page) {
      const tile = el("button", "medal-tile");
      tile.type = "button";
      tile.title = medal.name;
      tile.setAttribute("aria-pressed", "false");
      const day = dayOf(medal);
      tile.setAttribute("aria-label", `查看${medal.name} ${medalNumber(medal)}，${day} 获得`);
      tile.append(el("span", "tile-name", medal.name), el("span", "tile-serial", medalNumber(medal)),
        medalImage(icons.get(medal.icon)), el("small", "tile-date", day));
      tile.onclick = () => choose(tile, medal);
      list.append(tile);
    }
    content.append(list, detail);
  });
  return section;
}

const medalDialog = $("medal-dialog"), medalForm = $("medal-form");
const medalList = $("medal-list"), newMedal = $("new-medal");
const medalActions = { create: "新建勋章", update: "修改", grant: "批量发放", revoke: "全部收回", delete: "删除" };
let medalsBusy = false;
let catalogView = {};

function medalCard(medal, arts, templates) {
  const card = el("article", "panel medal-card");
  const header = el("div", "medal-info"), info = el("div");
  const mode = medal.kind === "event" ? "手动发放" : medal.enabled ? "自动发放" : "已暂停";
  info.append(el("h3", "", medal.name), chip(mode, medal.enabled ? "" : "quiet"), el("small", "", `${medal.holder_count} 人持有`));
  if (medal.number) info.append(el("small", "animation-number", `播放编号 #${medal.number}`));
  header.append(medalImage(arts.find(art => art.id === medal.icon)), info);
  card.append(header, el("p", "medal-rule", medalRule(medal)));
  if (medal.description) card.append(el("p", "muted", medal.description));
  const actions = el("div", "actions");
  actions.append(
    button(medalActions.update, "secondary", () => openMedal("update", medal, arts)),
    button("动画", "secondary", () => openMedalAnimation(medal, templates)),
    button("单人管理", "", () => openMedalUsers(medal)),
  );
  for (const [action, style] of [["grant", "secondary"], ["revoke", "secondary"], ["delete", "danger"]]) {
    actions.append(button(medalActions[action], style, () => openMedal(action, medal, arts)));
  }
  card.append(actions);
  return card;
}

async function loadMedals(message = "") {
  if (medalsBusy) return;
  medalsBusy = true;
  newMedal.disabled = medalList.inert = true;
  notice("正在读取勋章…", false, "medals-notice");
  try {
    const { items, arts, animation_templates } = await api("medals");
    if (items.length) {
      browseMedals(medalList, items, (content, page) => {
        const cards = el("div", "medal-cards");
        cards.append(...page.map(medal => medalCard(medal, arts, animation_templates)));
        content.append(cards);
      }, catalogView);
    } else {
      catalogView = {};
      medalList.replaceChildren(el("p", "empty", "暂无勋章，点击「新建勋章」添加第一枚。"));
    }
    $("medal-count").textContent = `${items.length} 枚`;
    $("medal-count").hidden = false;
    newMedal.onclick = () => openMedal("create", {}, arts);
    newMedal.disabled = medalList.inert = false;
    notice(message, false, "medals-notice");
  } catch (error) {
    medalList.replaceChildren();
    $("medal-count").hidden = true;
    notice(message + (error.message || "读取勋章失败，请刷新重试。"), true, "medals-notice");
  } finally {
    medalList.inert = false;
    medalsBusy = false;
  }
}

function updateMedalFields() {
  const { kind, threshold, enabled } = medalForm.elements;
  const rating = kind.value === "rating", sync = kind.value === "sync";
  threshold.parentElement.hidden = threshold.disabled = !rating && !sync;
  $("threshold-label").textContent = rating ? "最低 Rating" : "至少成功同步几次";
  threshold.min = threshold.step = rating ? "0.01" : "1";
  enabled.parentElement.hidden = kind.value === "event";
  $("medal-help").textContent = {
    bound: "启用后，新绑定用户可自动获得勋章。已有绑定也会补发。",
    rating: "任一已绑定来源的 Rating 达标即可获得。可用「批量发放」为已达标用户补发。",
    sync: "从启用勋章系统起，合计各来源成功同步次数，包含定时同步。读取缓存不计入。",
    event: "保存后，可为单个用户发放，也可批量发给当时已绑定的用户。",
  }[kind.value];
}

function openMedal(action, medal, arts) {
  const editing = action === "create" || action === "update";
  const submit = $("medal-submit"), fields = $("medal-fields"), cancel = $("medal-cancel");
  const { kind, threshold, enabled } = medalForm.elements;
  medalForm.reset();
  notice("", false, "medal-error");
  $("medal-title").textContent = action === "create" ? medalActions[action] : `${medalActions[action]}「${medal.name}」`;
  submit.textContent = editing ? "保存" : `确认${medalActions[action]}`;
  submit.className = ["delete", "revoke"].includes(action) ? "danger" : "";
  fields.hidden = fields.disabled = !editing;
  $("medal-confirm").hidden = editing;
  if (editing) {
    medalForm.elements.name.value = medal.name || "";
    medalForm.elements.description.value = medal.description || "";
    kind.value = medal.kind || "event";
    threshold.value = medal.threshold || "";
    enabled.checked = medal.enabled ?? true;
    $("medal-options").replaceChildren();
    for (const art of arts) {
      const label = el("label"), radio = el("input");
      radio.type = "radio";
      radio.name = "icon";
      radio.value = art.id;
      radio.required = true;
      radio.checked = art.id === (medal.icon || kind.value);
      label.append(radio, medalImage(art), el("span", "", art.name));
      $("medal-options").append(label);
    }
    let followRule = action === "create";
    $("medal-options").onchange = () => { followRule = false; };
    kind.onchange = () => {
      if (followRule) medalForm.elements.icon.value = kind.value;
      updateMedalFields();
    };
    updateMedalFields();
  } else {
    const event = medal.kind === "event";
    $("medal-confirm").textContent = {
      grant: `批量发给符合条件的已绑定用户（${medalRule(medal)}），跳过已单独收回的用户。${!event && !medal.enabled ? "本次发放将恢复自动发放。" : ""}`,
      revoke: `将从全部 ${medal.holder_count} 名持有者的档案中收回这枚勋章。${event ? "" : "同时暂停自动发放。"}保留勋章定义。`,
      delete: `将永久删除勋章和全部 ${medal.holder_count} 名持有者的获得记录。此操作无法撤销。`,
    }[action];
  }
  medalForm.onsubmit = async event => {
    event.preventDefault();
    if (medalsBusy) return;
    const body = { action };
    if (medal.id) body.id = medal.id;
    if (editing) Object.assign(body, {
      name: medalForm.elements.name.value.trim(),
      description: medalForm.elements.description.value.trim(),
      icon: medalForm.elements.icon.value,
      kind: kind.value,
      threshold: threshold.disabled ? 0 : threshold.valueAsNumber,
      enabled: kind.value !== "event" && enabled.checked,
    });
    medalsBusy = fields.disabled = cancel.disabled = submit.disabled = true;
    try {
      const result = await bridge.apiPost("admin/medals/change", body);
      if (action === "create") catalogView = { page: Infinity };
      medalDialog.close();
      medalsBusy = false;
      await loadMedals(result.message);
    } catch (error) {
      notice(error.message || "勋章操作失败，请重试。", true, "medal-error");
    } finally {
      medalsBusy = cancel.disabled = submit.disabled = false;
      fields.disabled = !editing;
    }
  };
  medalDialog.showModal();
}
$("medal-cancel").onclick = () => medalDialog.close();
medalDialog.oncancel = event => { if (medalsBusy) event.preventDefault(); };

const medalUsersDialog = $("medal-users-dialog");
const medalUsersControls = $("medal-users-controls");
const medalUsersSearch = $("medal-users-search");
const medalUserForm = $("medal-user-form");
const medalUsersNotice = "medal-users-notice";

function openMedalUsers(medal) {
  const picker = medalUserForm.elements.owner_id;
  const submit = $("medal-user-submit"), pager = $("medal-users-pager");
  const previous = $("medal-users-prev"), next = $("medal-users-next");
  let users = [], query = "", page = 1, lastChange = "";
  const selected = () => users.find(user => user.owner_id === picker.value);

  function updateSelection() {
    const user = selected();
    submit.disabled = !user;
    submit.textContent = user?.owns_medal ? "确认收回" : "确认发放";
    submit.classList.toggle("danger", Boolean(user?.owns_medal));
    $("medal-user-effect").hidden = !user?.owns_medal;
  }

  function renderOptions() {
    picker.replaceChildren(new Option(users.length ? "请选择用户" : "暂无匹配用户", ""));
    for (const { owner_id, name, owns_medal } of users) {
      const label = name && name !== owner_id ? `${name}（${owner_id}）` : owner_id;
      picker.add(new Option(`${label} · ${owns_medal ? "已持有" : "未持有"}`, owner_id));
    }
    picker.disabled = !users.length;
    updateSelection();
  }

  async function loadPage(search, requestedPage) {
    if (medalUsersControls.disabled) return;
    medalUsersControls.disabled = true;
    notice("正在查找用户…", false, medalUsersNotice);
    try {
      const result = await api("medals/users", { id: medal.id, q: search, page: requestedPage });
      users = result.items;
      query = search;
      page = result.page;
      const pages = Math.max(1, Math.ceil(result.total / result.page_size));
      previous.disabled = page <= 1;
      next.disabled = page >= pages;
      pager.hidden = pages === 1;
      $("medal-users-page").textContent = `第 ${page} / ${pages} 页`;
      renderOptions();
      notice("", false, medalUsersNotice);
    } catch (error) {
      notice(error.message || "读取用户失败，请重试。", true, medalUsersNotice);
    } finally {
      medalUsersControls.disabled = false;
    }
  }

  $("medal-users-title").textContent = `${medal.name} · 单人管理`;
  medalUsersSearch.reset();
  picker.replaceChildren(new Option("请选择用户", ""));
  picker.disabled = pager.hidden = true;
  updateSelection();
  picker.onchange = updateSelection;
  medalUsersSearch.onsubmit = event => {
    event.preventDefault();
    return loadPage(medalUsersSearch.elements.q.value.trim(), 1);
  };
  previous.onclick = () => loadPage(query, page - 1);
  next.onclick = () => loadPage(query, page + 1);
  medalUserForm.onsubmit = async event => {
    event.preventDefault();
    const user = selected();
    if (medalUsersControls.disabled || !user) return;
    const action = user.owns_medal ? "revoke_user" : "grant_user";
    medalUsersControls.disabled = true;
    notice("正在保存…", false, medalUsersNotice);
    try {
      const { message } = await bridge.apiPost("admin/medals/change", { action, id: medal.id, owner_id: user.owner_id });
      user.owns_medal = action === "grant_user";
      lastChange = message;
      renderOptions();
      notice(message, false, medalUsersNotice);
    } catch (error) {
      notice(error.message || "勋章操作失败，请重试。", true, medalUsersNotice);
    } finally {
      medalUsersControls.disabled = false;
    }
  };
  medalUsersDialog.onclose = () => { if (lastChange) loadMedals(lastChange); };
  medalUsersDialog.showModal();
  return loadPage("", 1);
}
$("medal-users-close").onclick = () => medalUsersDialog.close();
medalUsersDialog.oncancel = event => { if (medalUsersControls.disabled) event.preventDefault(); };

const animationDialog = $("medal-animation-dialog");
const animationForm = $("medal-animation-form");
const animationFields = $("medal-animation-fields");
const animationPreview = $("medal-animation-preview");
const previewAnimation = $("preview-medal-animation");
const animationNotice = "medal-animation-notice";
function clearAnimationPreview() {
  animationPreview.hidden = true;
  animationPreview.removeAttribute("src");
}

async function updateAnimationSettings(message, action) {
  if (animationFields.disabled) return;
  animationFields.disabled = true;
  notice(message, false, animationNotice);
  try {
    await action();
  } catch (error) {
    notice(error.message || "勋章动画操作失败，请重试。", true, animationNotice);
  } finally {
    animationFields.disabled = false;
  }
}

function openMedalAnimation(medal, templates) {
  const picker = animationForm.elements.template;
  $("medal-animation-title").textContent = `${medal.name} · 动画`;
  $("medal-animation-command").textContent = `/勋章 #${medal.number}`;
  picker.replaceChildren(new Option("关闭动画", ""), ...templates.map(item => new Option(item.name, item.id)));
  picker.value = medal.animation_template || "";
  if (picker.selectedIndex === -1) picker.value = templates[0]?.id || "";
  notice("", false, animationNotice);

  function showCacheState() {
    const cached = Boolean(medal.animation_template);
    $("medal-animation-cache").textContent = cached ? "已缓存" : "未启用";
    previewAnimation.disabled = !cached;
    clearAnimationPreview();
  }

  animationForm.onsubmit = event => {
    event.preventDefault();
    const template = picker.value;
    void updateAnimationSettings("正在保存勋章动画…", async () => {
      const result = await bridge.apiPost("admin/medals/change", { action: "animation", id: medal.id, template });
      medal.animation_template = template;
      showCacheState();
      notice(result.message, false, animationNotice);
    });
  };
  previewAnimation.onclick = () => {
    void updateAnimationSettings("正在读取缓存动画…", async () => {
      const { image } = await api("medals/animation", { number: medal.number });
      if (!image?.startsWith("data:image/gif;base64,")) throw new Error("缓存动画无法预览。");
      animationPreview.src = image;
      animationPreview.hidden = false;
      notice("", false, animationNotice);
    });
  };
  showCacheState();
  animationDialog.showModal();
}

$("close-medal-animation").onclick = () => animationDialog.close();
animationDialog.oncancel = event => { if (animationFields.disabled) event.preventDefault(); };
animationDialog.addEventListener("close", clearAnimationPreview);
animationPreview.onerror = () => {
  animationPreview.hidden = true;
  notice("缓存动画无法预览。", true, animationNotice);
};

function groupChecks(plan) {
  return Array.from(plan.querySelectorAll(".group-list input"));
}

function selectedGroups(plan) {
  return groupChecks(plan).filter(input => input.checked).map(input => input.value);
}

function groupNumber(origin) {
  return origin.split(":").at(-1);
}

function manualGroups(plan) {
  return plan.elements.target.value.split(/[\s,，]+/).filter(Boolean);
}

function updateGroupPicker(plan) {
  const { search, target, enabled } = plan.elements;
  const filter = search.value.trim().toLowerCase();
  const checks = groupChecks(plan);
  const selected = checks.filter(input => input.checked);
  let visible = 0;
  for (const input of checks) {
    input.parentElement.hidden = !input.parentElement.textContent.toLowerCase().includes(filter);
    if (!input.parentElement.hidden) visible++;
  }
  plan.querySelector("[data-count]").textContent = `已选 ${selected.length} 个群`;
  plan.querySelector("[data-empty]").hidden = visible > 0;
  plan.querySelector("[data-select]").disabled = !checks.some(input =>
    !input.parentElement.hidden && !input.checked && !input.dataset.duplicate);
  plan.querySelector("[data-clear]").disabled = !selected.some(input => !input.parentElement.hidden);
  const ids = manualGroups(plan);
  let error = "";
  if (ids.some(id => !/^[1-9][0-9]{0,18}$/.test(id))) {
    error = "请填写正确的 QQ 群号，多个群号用空格分隔。";
  } else if (ids.some(id => state.groups.filter(g => g.group_id === id).length > 1) ||
             selected.some(input => input.dataset.duplicate && !input.value.includes(":"))) {
    error = "无法确定发送平台，请在白名单中勾选对应平台的群聊。";
  } else if (enabled.checked && !selected.length && !ids.length) {
    error = "请至少勾选一个群或填写群号。";
  }
  target.setCustomValidity(error);
}

function fillGroups(plan, selected = selectedGroups(plan)) {
  const list = plan.querySelector(".group-list");
  list.replaceChildren();
  const counts = new Map();
  for (const { group_id: id } of state.groups) counts.set(id, (counts.get(id) || 0) + 1);
  const remaining = new Set(selected);
  const choices = new Map();
  const selectedRows = document.createDocumentFragment();
  function add(origin, name, platform, checked) {
    const id = groupNumber(origin);
    const label = el("label");
    const input = el("input");
    input.type = "checkbox";
    input.value = origin;
    input.checked = checked;
    // Previously saved platforms may be absent from a partial refresh.
    if (choices.has(id)) {
      choices.get(id).dataset.duplicate = input.dataset.duplicate = "true";
    }
    choices.set(id, input);
    const caption = el("span", "", name);
    caption.append(el("small", "", platform ? `${id} · ${platform}` : id));
    label.append(input, caption);
    (checked ? selectedRows : list).append(label);
  }
  for (const group of state.groups) {
    const { platform_id: platform, group_id: id, group_name: name } = group;
    const origin = `${platform}:GroupMessage:${id}`;
    const bare = remaining.has(id) && counts.get(id) === 1 &&
      (!state.multiplePlatforms || state.groupsComplete);
    const value = bare ? id : origin;
    add(value, name || "未命名群", platform, remaining.delete(value));
  }
  // A partial or failed refresh must never discard saved groups or their platform.
  for (const origin of remaining) {
    const platform = origin.includes(":") ? origin.split(":")[0] : "";
    add(origin, platform ? "已保存的群" : "手填群号", platform, true);
  }
  list.prepend(selectedRows);
  list.scrollTop = 0;
  updateGroupPicker(plan);
}

function initGroupPicker(plan, initial) {
  const { target, search } = plan.elements;
  fillGroups(plan, String(initial).trim().split(/\s+/).filter(Boolean));
  target.oninput = () => updateGroupPicker(plan);
  search.oninput = () => {
    updateGroupPicker(plan);
    plan.querySelector(".group-list").scrollTop = 0;
  };
  search.onkeydown = event => { if (event.key === "Enter") event.preventDefault(); };
  plan.querySelector(".group-list").onchange = ({ target: changed }) => {
    if (changed.checked) {
      target.value = manualGroups(plan).filter(id => id !== groupNumber(changed.value)).join(" ");
      for (const input of groupChecks(plan)) {
        if (input !== changed && groupNumber(input.value) === groupNumber(changed.value)) {
          input.checked = false;
        }
      }
    }
    updateGroupPicker(plan);
  };
  function selectVisible(checked) {
    for (const input of groupChecks(plan)) {
      if (!input.parentElement.hidden && !(checked && input.dataset.duplicate)) input.checked = checked;
    }
    updateGroupPicker(plan);
  }
  plan.querySelector("[data-select]").onclick = () => selectVisible(true);
  plan.querySelector("[data-clear]").onclick = () => selectVisible(false);
  function addManual() {
    if (!target.reportValidity() || !manualGroups(plan).length) return;
    const selected = planTargets(plan);
    target.value = search.value = "";
    fillGroups(plan, selected);
  }
  plan.querySelector("[data-add]").onclick = addManual;
  target.onkeydown = event => {
    if (event.key === "Enter") {
      event.preventDefault();
      addManual();
    }
  };
}

function planTargets(plan) {
  const groups = new Map(selectedGroups(plan).map(origin => [groupNumber(origin), origin]));
  for (const id of manualGroups(plan)) {
    if (!groups.has(id)) groups.set(id, id);
  }
  return Array.from(groups.values());
}

async function loadGroups() {
  const refresh = $("refresh-groups");
  if (refresh.disabled) return;
  refresh.disabled = true;
  notice("正在读取群列表…", false, "groups-notice");
  try {
    const result = await api("groups");
    state.groups = result.items;
    state.multiplePlatforms = result.multiple;
    state.groupsComplete = result.complete;
    const message = !result.complete ? "部分群列表未能读取，可手填群号或刷新重试。"
      : state.groups.length ? "" : "未找到已加入的群，可直接填写群号。";
    notice(message, false, "groups-notice");
  } catch {
    state.groupsComplete = false;
    notice("无法读取群列表，可手填群号或刷新重试。", true, "groups-notice");
  } finally {
    refresh.disabled = false;
    for (const plan of leaderboardPlans.children) fillGroups(plan);
  }
}

function appendLeaderboardPlan(values = {}) {
  const plan = $("leaderboard-plan-template").content.firstElementChild.cloneNode(true);
  for (const field of plan.elements) {
    if (field.name === "target" || !Object.hasOwn(values, field.name)) continue;
    if (field.type === "checkbox") field.checked = values[field.name] === true;
    else field.value = values[field.name];
  }
  initGroupPicker(plan, values.target || "");
  leaderboardPlans.append(plan);
  return plan;
}

function readLeaderboardPlans() {
  return Array.from(leaderboardPlans.children, plan => {
    const { elements } = plan;
    const monthDay = elements.month_day.valueAsNumber;
    return {
      __template_key: elements.__template_key.value,
      enabled: elements.enabled.checked,
      target: planTargets(plan).join(" "),
      server: elements.server.value,
      period: elements.period.value,
      period_mode: elements.period_mode.value,
      frequency: elements.frequency.value,
      time: elements.time.value,
      weekday: elements.weekday.value || "周一",
      month_day: Number.isInteger(monthDay) && monthDay >= 1 && monthDay <= 31 ? monthDay : 1,
    };
  });
}

function renderSyncReport(run, items) {
  const report = $("sync-log-report");
  const counts = el("div", "sync-counts");
  for (const [key, label] of Object.entries({ failed: "失败", partial: "部分成功", success: "成功", skipped: "未执行" })) {
    const count = el("div", run[key] ? key : "");
    count.append(el("small", "", label), el("strong", "", run[key]));
    counts.append(count);
  }
  report.append(counts);
  const info = el("div", "muted");
  info.append(el("p", "", `${date(run.finished_at)} 结束 · 最多重试 ${run.max_retries} 次 · 重试后成功 ${run.recovered} 个`));
  if (run.interrupted) info.append(el("p", "sync-log-problem", "本轮提前中断，部分账号可能尚未完成重试。"));
  for (const [source, stats] of Object.entries(run.sources)) {
    const text = `${names[source]} · 成功 ${stats.success}，失败 ${stats.failed}，部分成功 ${stats.partial}，未执行 ${stats.skipped}`;
    info.append(el("p", stats.error ? "sync-log-problem" : "", stats.error ? `${names[source]} · ${stats.error}` : text));
  }
  report.append(info);
  for (const [result, label] of [["failed", "失败账号"], ["partial", "部分成功账号"]]) {
    const rows = items.filter(item => item.result === result);
    if (!rows.length) continue;
    const group = el("details");
    group.open = result === "failed" || !run.failed;
    const list = el("ul");
    for (const item of rows) {
      const row = el("li");
      const identity = el("div");
      identity.append(chip(names[item.source], item.source), item.account,
        el("small", "", `玩家 ID ${item.player_id || "未知"} · ${item.server || "未知服"}`));
      const reason = el("div", "", item.detail || "未返回原因");
      reason.append(el("small", "", `${date(item.attempted_at)} · 已重试 ${item.attempt - 1} 次`));
      row.append(identity, reason);
      list.append(row);
    }
    group.append(el("summary", "", `${label}（${rows.length}）`), list);
    report.append(group);
  }
}

let logVersion = 0;
let syncPoll, startingBatch = false, batchRunning = false;
const triggerName = data => data.trigger === "manual" ? "手动" : "定时";

function updateSyncButton() {
  syncAll.disabled = state.settingsBusy || !state.settingsReady || startingBatch || batchRunning || $("refresh-sync-logs").disabled;
  syncAll.textContent = startingBatch ? "正在启动…" : batchRunning ? "全员同步中…" : "立即同步所有玩家";
}

function showBatchStatus(data) {
  clearTimeout(syncPoll);
  const finished = batchRunning && !data.running_since;
  batchRunning = Boolean(data.running_since);
  updateSyncButton();
  if (batchRunning) {
    const progress = data.total ? `首轮已处理 ${data.processed} / ${data.total} 个绑定，已重试 ${data.retries} 次` : "正在读取绑定";
    const pause = data.sakura_retry_at ? `Sakura 上游维护中，预计北京时间 ${date(data.sakura_retry_at)} 重试。菌菌同步不受影响。` : "";
    notice(`${triggerName(data)}全员同步中。${progress}。${pause}关闭页面后会继续执行。`, false, "sync-all-notice");
    notice(`${date(data.running_since)} 开始的同步正在进行。${pause}结束后将自动刷新日志。`, false, "sync-log-notice");
    if (state.tab === "settings") syncPoll = setTimeout(checkBatchStatus, 5000);
  } else if (data.sync_error) {
    notice(data.sync_error, true, "sync-all-notice");
  } else if (finished && data.runs?.length) {
    const run = data.runs[0];
    const incomplete = run.interrupted || Object.values(run.sources).some(s => s.error);
    const outcome = incomplete ? "未完整执行" : "已结束";
    notice(`${triggerName(run)}全员同步${outcome}，成功 ${run.success}，失败 ${run.failed}，部分成功 ${run.partial}，未执行 ${run.skipped}。详见同步日志。`, incomplete, "sync-all-notice");
  } else {
    notice("", false, "sync-all-notice");
  }
}

async function checkBatchStatus() {
  const version = logVersion;
  try {
    const data = await api("sync-logs", { status_only: "1" });
    if (version !== logVersion || state.tab !== "settings") return;
    if (data.running_since) showBatchStatus(data);
    else await loadSyncLogs();
  } catch {
    if (version !== logVersion || state.tab !== "settings") return;
    notice("暂时无法读取进度，正在重试。", true, "sync-all-notice");
    syncPoll = setTimeout(checkBatchStatus, 10000);
  }
}

syncAll.onclick = async () => {
  if (syncAll.disabled) return;
  startingBatch = true;
  updateSyncButton();
  try {
    const data = await bridge.apiPost("admin/sync-all", {});
    showBatchStatus(data);
  } catch (error) {
    notice(error.message || "启动失败，请刷新日志确认任务状态。", true, "sync-all-notice");
  } finally {
    startingBatch = false;
    updateSyncButton();
  }
};

async function loadSyncLogs(id) {
  const version = ++logVersion;
  clearTimeout(syncPoll);
  const picker = $("sync-run"), refresh = $("refresh-sync-logs");
  picker.disabled = refresh.disabled = true;
  updateSyncButton();
  $("sync-log-report").replaceChildren();
  notice("正在读取同步日志…", false, "sync-log-notice");
  try {
    const data = await api("sync-logs", id ? { run_id: id } : {});
    if (version !== logVersion) return;
    const run = data.runs.find(item => item.id === data.selected_id);
    $("sync-run-field").hidden = !run;
    picker.replaceChildren(...data.runs.map(item => {
      const status = item.interrupted || Object.values(item.sources).some(source => source.error) ? " · 未完成" : "";
      return new Option(`${triggerName(item)} · ${date(item.started_at)} · 失败 ${item.failed} · 部分成功 ${item.partial}${status}`, item.id);
    }));
    notice(run ? "" : "暂无全员同步日志。可点击「立即同步所有玩家」开始。", false, "sync-log-notice");
    showBatchStatus(data);
    if (run) {
      picker.value = run.id;
      renderSyncReport(run, data.items);
    }
  } catch (error) {
    if (version !== logVersion) return;
    notice(error.message || "日志读取失败，请刷新日志。", true, "sync-log-notice");
    if (batchRunning && state.tab === "settings") syncPoll = setTimeout(checkBatchStatus, 10000);
  } finally {
    if (version === logVersion) {
      picker.disabled = refresh.disabled = false;
      updateSyncButton();
    }
  }
}
$("sync-run").onchange = event => loadSyncLogs(event.target.value);
$("refresh-sync-logs").onclick = () => loadSyncLogs();

function updateSettingsControls() {
  updateSyncButton();
  const disabled = state.settingsBusy || !state.settingsReady;
  const weekly = syncFrequency.value === "weekly";
  const monthly = syncFrequency.value === "monthly";
  $("sync-weekday-field").hidden = !weekly;
  $("sync-month-day-field").hidden = !monthly;
  syncWeekday.disabled = disabled || !weekly;
  syncMonthDay.disabled = disabled || !monthly;
  for (const field of [settingsLimit, saveSettings, syncEnabled, syncFrequency, syncTime, syncInterval, syncMaxRetries, saveSyncSettings, leaderboardEnabled, progressPeriod, saveLeaderboardSettings, addLeaderboardPlan]) {
    field.disabled = disabled;
  }
  $("leaderboard-empty").hidden = !state.settingsReady || leaderboardPlans.childElementCount > 0;
  Array.from(leaderboardPlans.children).forEach((plan, index) => {
    const fields = plan.elements;
    const weekly = fields.frequency.value === "weekly";
    const monthly = fields.frequency.value === "monthly";
    const labels = {
      day: ["昨天", "今天"], week: ["上周", "本周"], month: ["上月", "本月"],
    }[fields.period.value] || ["上期", "本期"];
    fields.period_mode.options[0].textContent = labels[0];
    fields.period_mode.options[1].textContent = labels[1];
    plan.firstElementChild.textContent = `发送计划 ${index + 1}`;
    plan.disabled = disabled;
    updateGroupPicker(plan);
    fields.weekday.closest("label").hidden = fields.weekday.disabled = !weekly;
    fields.month_day.closest("label").hidden = fields.month_day.disabled = !monthly;
  });
}

async function syncSettings(section) {
  if (state.settingsBusy || (section && !state.settingsReady)) return;
  const limit = settingsLimit.valueAsNumber;
  if (section === "ai" && (!Number.isSafeInteger(limit) || limit < 0 || limit > 100)) {
    notice("请输入 0 到 100 的整数。", true, "settings-notice");
    return;
  }
  const notices = {
    ai: "settings-notice",
    sync: "sync-settings-notice",
    leaderboard: "leaderboard-settings-notice",
  };
  const id = notices[section] || notices.sync;
  if (!section) {
    void loadGroups();
    for (const status of Object.values(notices)) notice("", false, status);
  }
  const monthDay = syncMonthDay.valueAsNumber;
  const data = {
    ai: { ai_query_limit_per_message: limit },
    sync: {
      auto_sync_enabled: syncEnabled.checked,
      auto_sync_frequency: syncFrequency.value,
      auto_sync_time: syncTime.value,
      auto_sync_interval_seconds: syncInterval.valueAsNumber,
      auto_sync_max_retries: syncMaxRetries.valueAsNumber,
      auto_sync_weekday: syncWeekday.value || "周一",
      auto_sync_month_day: Number.isInteger(monthDay) && monthDay >= 1 && monthDay <= 31 ? monthDay : 1,
    },
    leaderboard: {
      leaderboard_enabled: leaderboardEnabled.checked,
      leaderboard_progress_period: progressPeriod.value,
      leaderboard_schedules: readLeaderboardPlans(),
    },
  }[section];
  state.settingsBusy = true;
  updateSettingsControls();
  notice(section ? "正在保存配置…" : "正在读取配置…", false, id);
  try {
    const result = section
      ? await bridge.apiPost("admin/settings/save", data)
      : await api("settings");
    if (!section || section === "ai") settingsLimit.value = result.ai_query_limit_per_message;
    if (!section || section === "sync") {
      syncEnabled.checked = result.auto_sync_enabled === true;
      syncFrequency.value = result.auto_sync_frequency;
      syncTime.value = result.auto_sync_time;
      syncInterval.value = result.auto_sync_interval_seconds ?? 10;
      syncMaxRetries.value = result.auto_sync_max_retries ?? 3;
      syncWeekday.value = result.auto_sync_weekday;
      syncMonthDay.value = result.auto_sync_month_day;
    }
    if (!section || section === "leaderboard") {
      progressPeriod.value = result.leaderboard_progress_period;
      leaderboardEnabled.checked = result.leaderboard_enabled === true;
      leaderboardPlans.replaceChildren();
      result.leaderboard_schedules.forEach(appendLeaderboardPlan);
    }
    state.settingsReady = true;
    const message = {
      ai: "已保存，新查询将使用这个上限。",
      sync: syncEnabled.checked ? "已保存，自动同步计划已更新。" : "已保存，自动同步已关闭。",
      leaderboard: leaderboardEnabled.checked
        ? "已保存，榜单计划已更新。"
        : "已保存，定时发榜已暂停。",
    }[section];
    notice(message || "", false, id);
  } catch (error) {
    if (!section) state.settingsReady = false;
    notice(error.message || "操作失败，请重试。", true, id);
  } finally {
    state.settingsBusy = false;
    updateSettingsControls();
  }
}

const tabs = ["users", "bot", "medals", "queries", "query-debug", "settings"];
async function tab(name, historyOwner, force = false) {
  state.tab = name;
  clearTimeout(syncPoll);
  if (name !== "users") state.accountVersion++;
  for (const key of tabs) {
    $(`${key}-panel`).hidden = key !== name;
    if (key === name) $(`tab-${key}`).setAttribute("aria-current", "page"); else $(`tab-${key}`).removeAttribute("aria-current");
  }
  $("account-footnote").hidden = name !== "users" && name !== "bot";
  $("refresh").textContent = {
    settings: "刷新配置", medals: "刷新勋章", queries: "刷新查询", "query-debug": "刷新定义",
  }[name] || "刷新记录";
  if ($("account-footnote").hidden) notice("", false, "notice");
  const load = {
    users: loadUsers, bot: loadBot, medals: loadMedals,
    queries: loadQueries, "query-debug": loadDebugger,
    settings: () => (force || !state.settingsReady ? syncSettings() : Promise.resolve()),
  }[name];
  if (name === "settings") {
    ratingHistory.open(historyOwner);
    void loadSyncLogs();
  }
  await load();
}
for (const name of tabs) {
  $("tab-" + name).onclick = () => run(() => tab(name));
}
$("refresh-groups").onclick = loadGroups;
$("refresh").onclick = () => run(() => tab(state.tab, undefined, true), $("refresh"));
$("settings-form").onsubmit = (event) => {
  event.preventDefault();
  void syncSettings("ai");
};
syncFrequency.onchange = updateSettingsControls;
$("sync-settings-form").onsubmit = (event) => {
  event.preventDefault();
  void syncSettings("sync");
};
$("leaderboard-settings-form").onsubmit = (event) => {
  event.preventDefault();
  void syncSettings("leaderboard");
};
addLeaderboardPlan.onclick = () => {
  if (!progressPeriod.reportValidity()) return;
  const plan = appendLeaderboardPlan({ period: progressPeriod.value });
  updateSettingsControls();
  plan.elements.search.focus();
};
leaderboardPlans.onchange = event => {
  if (["enabled", "period", "frequency"].includes(event.target.name)) updateSettingsControls();
};
leaderboardPlans.onclick = (event) => {
  const remove = event.target.closest("[data-remove-plan]");
  if (!remove) return;
  const plan = remove.closest("fieldset");
  const next = plan.nextElementSibling || plan.previousElementSibling;
  plan.remove();
  updateSettingsControls();
  (next?.querySelector("[data-remove-plan]") || addLeaderboardPlan).focus();
};
$("filters").onsubmit = (event) => {
  event.preventDefault();
  const filters = { q: $("search").value.trim(), source: $("source").value, status: $("status").value };
  void loadUsers(1, filters);
};
$("previous").onclick = () => loadUsers(state.users.page - 1);
$("next").onclick = () => loadUsers(state.users.page + 1);
$("close-dialog").onclick = () => dialog.close();
dialog.addEventListener("close", () => {
  state.owner = null;
  $("dialog-content").replaceChildren();
  notice("", false, "dialog-notice");
});
for (const [value, label] of Object.entries(names)) {
  $("source").append(new Option(label, value));
}
if (!bridge) notice("请从 AstrBot WebUI 的 RTLink 插件详情打开此管理页。", true);
else await run(async () => {
  const context = await bridge.ready();
  const theme = (value) => { document.documentElement.dataset.theme = value.isDark ? "dark" : "light"; };
  theme(context);
  const detach = bridge.onContext?.(theme);
  if (typeof detach === "function") window.addEventListener("beforeunload", detach, { once: true });
  await loadUsers();
});
