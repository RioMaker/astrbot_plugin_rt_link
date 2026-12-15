/* Isolated browser smoke test. Synthetic data only; no upstream API or AstrBot session. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const http = require("node:http");
const { chromium } = require(process.argv[2] || "playwright");
const root = path.resolve(__dirname, "../pages/manage");
const output = path.resolve(process.env.RTLINK_UI_TEST_OUTPUT || path.join(__dirname, "tmp/account-admin-ui"));
// Pass JSON from medal_art.art_choices() for screenshots with production artwork.
const medalArts = process.env.RTLINK_UI_MEDAL_ART
  ? JSON.parse(fs.readFileSync(process.env.RTLINK_UI_MEDAL_ART, "utf8"))
  : ["bound", "rating", "sync", "event"].map((id, i) => ({
    id, name: ["绑定", "目标", "任务", "活动"][i],
    image: "data:image/png;base64," + fs.readFileSync(path.resolve(root, "../../resource/profile/" + ["ok", "crown-ap", "crown-clear", "crown-fc"][i] + ".png")).toString("base64"),
  }));
const animationGif = "data:image/gif;base64," + (process.env.RTLINK_UI_MEDAL_GIF
  ? fs.readFileSync(process.env.RTLINK_UI_MEDAL_GIF).toString("base64")
  : "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7");

async function main() {
  fs.mkdirSync(output, { recursive: true });
  const server = http.createServer((req, res) => {
    const file = {
      "/": "index.html", "/app.js": "app.js", "/style.css": "style.css",
      "/rating-history.js": "rating-history.js",
      "/queries.js": "queries.js", "/query-debug.js": "query-debug.js",
    }[req.url];
    if (!file) { res.writeHead(204); res.end(); return; }
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : "text/html; charset=utf-8");
    res.end(fs.readFileSync(path.join(root, file)));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true, executablePath: process.env.RTLINK_CHROMIUM });
    const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.addInitScript(({ arts, animationGif }) => {
      const BOT = "__rtlink_ai__";
      const source = (key, bound, rating) => ({ source: key, label: key, bound, ever_bound: bound, player_id: bound ? "001234" : "", server: bound ? "cn" : "", last_sync_at: bound && rating !== null ? "2026-10-30T02:32:00Z" : null, rating_at: bound && rating !== null ? "2026-10-30T02:32:00Z" : null, rating: bound ? rating : null, rating_state: !bound ? "unbound" : rating === null ? "needs_sync" : "available", score_count: bound ? 250 : null });
      const derive = (row) => {
        const active = row.sources.find((s) => s.source === row.current_source);
        return { ...row, bound_sources: row.sources.filter((s) => s.bound).map((s) => s.source), last_sync_at: row.sources.find((s) => s.last_sync_at)?.last_sync_at || null, rating: active.rating, rating_at: active.rating_at, rating_state: active.rating_state };
      };
      const rows = Array.from({ length: 26 }, (_, i) => derive({ owner_id: String(33000001 + i), name: String(33000001 + i), is_bot: false, current_source: i % 2 ? "sakura" : "kinoko", sources: [source("kinoko", i % 3 !== 0, 9.30678), source("sakura", i % 3 !== 2, i === 1 ? 0 : 8.72)] }));
      rows[0].name = "太鼓玩家";
      rows[0].sources[1].last_success_at = "2026-10-30T02:32:00Z";
      rows[0].sources[1].auto_sync = { result: "failed", attempt: 4, attempted_at: "2026-11-02T16:01:00Z", detail: "sakura HTTP 429" };
      rows[1].sources[0].auto_sync = { result: "partial", attempt: 1, attempted_at: "2026-11-02T16:02:00Z", detail: "hiroba HTTP 503" };
      rows[0].sources[1].binding_origin = { kind: "private", group_id: "44556677", group_name: "太鼓练习群" };
      rows[1].sources[0].binding_origin = { kind: "dashboard" };
      Object.assign(rows[3].sources[1], { rating: null, rating_at: null, rating_state: "no_ratable_scores" });
      rows[3] = derive(rows[3]);
      rows[25].name = '<img src="x" onerror="window.injected=true">';
      rows[25].sources[1].binding_origin = { kind: "private", group_id: "44556699", group_name: rows[25].name };
      const items = [
        { id: "bound", name: "初次连结", description: "首次成功绑定 RTLink 账号。", kind: "bound", threshold: 0, icon: "bound", enabled: true, holder_count: 26 },
        { id: "rating", name: "更上一层", description: "首次达成 Rating 9.00。", kind: "rating", threshold: 9, icon: "rating", enabled: true, holder_count: 12 },
        { id: "sync", name: "坚持练习", description: "累计同步 20 次成绩。", kind: "sync", threshold: 20, icon: "sync", enabled: false, holder_count: 0 },
      ].map((item, index) => ({ ...item, number: String(index + 1), animation_template: "" }));
      rows[0].medals = [ { ...items[0], serial: 1, awarded_at: "2026-10-30T02:32:00Z" } ];
      rows[1].medals = [ { ...items[1], serial: 1, awarded_at: "2026-10-30T03:32:00Z" } ];
      const collection = Array.from({length: 101}, (_, i) => {
        const kind = ["event", "rating", "sync"][i % 3];
        const name = ["鼓友祭", "突破目标", "坚持练习"][i % 3];
        return {id: `demo-${i}`, name: i === 99 ? "冬日祭特别纪念勋章与全勤奖励" : `${name} ${i + 1}`,
          kind, icon: kind, description: `纪念活动第${i + 1}期`, threshold: kind === "event" ? 0 : i + 1,
          enabled: true, serial: i === 100 ? 1000 : i + 1, holder_count: 1000,
          awarded_at: new Date(Date.UTC(2026, 6, i + 1, 17)).toISOString()};
      });
      rows[0].arts = arts.filter(art => art.id === "bound");
      window.medalAudit = [];
      let bot = derive({ owner_id: BOT, name: "可可子", is_bot: true, current_source: "kinoko", sources: [source("kinoko", false, null), source("sakura", false, null)] });
      const settings = {
        ai_query_limit_per_message: 2,
        auto_sync_enabled: false,
        auto_sync_frequency: "daily",
        auto_sync_time: "04:00",
        auto_sync_weekday: "周一",
        auto_sync_month_day: 1,
        auto_sync_interval_seconds: 10,
        auto_sync_max_retries: 3,
        leaderboard_enabled: true,
        leaderboard_progress_period: "month",
        leaderboard_schedules: [],
      };
      window.audit = []; window.failNext = false;
      window.batchRequests = [];
      const progress = () => window.logRunning ? {
        running_since: "2026-12-14T16:00:00Z", trigger: window.batchRequests.length ? "manual" : "scheduled",
        sakura_retry_at: window.maintenance ? "2026-12-14T16:15:00Z" : null,
        processed: 12, total: 40, retries: 0,
      } : { running_since: null, sync_error: "" };
      const clone = (data) => JSON.parse(JSON.stringify(data));
      window.AstrBotPluginPage = {
        ready: async () => ({ isDark: false }),
        onContext: (handler) => { window.setTestTheme = handler; },
        apiGet: async (endpoint, query = {}) => {
          if (endpoint === "admin/medals") {
            if (window.medalsOffline) throw new Error("读取勋章失败");
            return clone({ items: window.largeWall ? collection : items, arts,
              animation_templates: [{ id: "gold_toss", name: "三维抛落" }] });
          }
          if (endpoint === "admin/rating-history") {
            const series = [
              { source: "kinoko", player_id: "001234", server: "cn" },
              { source: "sakura", player_id: "001234", server: "cn" },
            ];
            const selected = series.find(item => item.source === query.source) || series[0];
            if (selected.source === "sakura") return { series, selected, items: [], next_before: null };
            const point = (day, rating, delta, legacy = false) => ({
              captured_at: `2026-12-${day}T16:20:10Z`, rating, delta, legacy,
            });
            const items = query.before ? [point("01", 9.03, null, true)] : [
              point("06", 9.15456, -0.04519), point("05", 9.19975, -0.00025), point("04", 9.20, 0.10),
              point("03", 9.10, null), point("02", null, null),
            ];
            return { series, selected, items, next_before: query.before ? null : "42" };
          }
          if (endpoint === "admin/medals/animation") {
            const medal = items.find(item => item.number === query.number);
            if (!medal?.animation_template) throw new Error("尚未配置动画");
            return { image: animationGif };
          }
          if (endpoint === "admin/medals/users") {
            const matching = rows.filter(row => [row.name, row.owner_id, "001234"].some(v => v.includes(query.q)));
            const pageSize = 10, page = Math.min(query.page, Math.max(1, Math.ceil(matching.length / pageSize)));
            const users = matching.slice((page - 1) * pageSize, page * pageSize);
            return clone({ items: users.map(row => ({
              owner_id: row.owner_id, name: row.name,
              owns_medal: Boolean(row.medals?.some(medal => medal.id === query.id)),
            })), total: matching.length, page, page_size: pageSize });
          }
          if (endpoint === "admin/settings") return clone(settings);
          if (endpoint === "admin/sync-logs") {
            if (window.logError) throw new Error("读取同步日志失败");
            if (query.status_only === "1") return progress();
            if (window.logEmpty) return { runs: [], selected_id: null, items: [] };
            const clean = { failed: 0, success: 2, partial: 0, skipped: 0, recovered: 1, error: "" };
            const run = {
              id: 2, started_at: "2026-12-13T16:00:00Z", finished_at: "2026-12-13T16:09:00Z",
              ...clean, failed: 1, partial: 1, max_retries: 3, interrupted: false,
              sources: {
                kinoko: { ...clean, partial: 1 },
                sakura: { ...clean, success: 0, recovered: 0, failed: 1 },
              },
            };
            const previous = { ...run, ...clean, id: 1, started_at: "2026-12-12T16:00:00Z",
              finished_at: "2026-12-12T16:02:00Z", max_retries: 0, recovered: 0, sources: { kinoko: clean } };
            const selected = Number(query.run_id || 2);
            if (window.batchRequests.length && !window.logRunning) run.trigger = "manual";
            return clone({ runs: [run, previous], selected_id: selected, ...progress(),
              items: selected === 2 ? [
                { result: "partial", source: "kinoko", account: "可可子", server: "cn", player_id: "001234",
                  detail: "hiroba HTTP 503", attempt: 1, attempted_at: run.started_at },
                { result: "failed", source: "sakura", account: "33000001", server: "jp", player_id: "008765",
                  detail: "sakura HTTP 429", attempt: 4, attempted_at: run.finished_at },
              ] : [] });
          }
          if (endpoint === "admin/groups") {
            if (window.groupsOffline) throw new Error("offline");
            if (window.groupsPartial) return { complete: false, multiple: true, items: [
              { group_id: "99887766", group_name: "太鼓练习群", platform_id: "qq2" },
              { group_id: "789456", group_name: "新群", platform_id: "qq2" },
            ] };
            return { complete: true, multiple: true, items: [
              { group_id: "99887766", group_name: "太鼓练习群", platform_id: "onebot" },
              { group_id: "99887766", group_name: "太鼓练习群", platform_id: "qq2" },
              { group_id: "22334456", group_name: "周末练习群", platform_id: "onebot" },
              { group_id: "22334455", group_name: rows[25].name, platform_id: "onebot" },
            ] };
          }
          if (endpoint === "admin/account") {
            const account = clone(query.owner_id ? rows.find((r) => r.owner_id === query.owner_id) : bot);
            if (window.largeWall && query.owner_id) {
              account.medals = clone(collection);
              account.arts = arts;
            }
            if (window.failMedalRead) {
              window.failMedalRead = false;
              account.medals = [];
              account.medals_error = "勋章暂时无法加载，请稍后重试。";
            }
            if (window.holdNextAccountRead) {
              window.holdNextAccountRead = false;
              await new Promise((resolve) => { window.finishAccountRead = resolve; });
            }
            return account;
          }
          if (endpoint === "admin/users" && window.failNextUsers) {
            window.failNextUsers = false;
            throw new Error("读取用户记录失败，请重试。");
          }
          let filtered = rows.filter((row) => (!query.q || [row.owner_id, row.name, "001234"].some((v) => v.includes(query.q))) && (!query.source || row.bound_sources.includes(query.source)) && (query.status !== "bound" || row.bound_sources.length) && (query.status !== "unbound" || !row.bound_sources.length));
          const size = Number(query.page_size || 20), p = Math.min(Number(query.page || 1), Math.max(1, Math.ceil(filtered.length / size)));
          let players = filtered.slice((p - 1) * size, p * size);
          if (endpoint === "admin/rating-history/users") {
            players = players.map(({ owner_id, name }) => ({ owner_id, name }));
          }
          return clone({ items: players, total: filtered.length, page: p, page_size: size, stats: { total: 26, bound: 26, unbound: 0 } });
        },
        apiPost: async (endpoint, data) => {
          if (endpoint === "admin/sync-all") {
            if (window.rejectBatch) throw new Error("启动失败，请刷新日志。");
            window.batchRequests.push(data);
            window.logRunning = true;
            return { started: true, ...progress() };
          }
          if (endpoint === "admin/medals/change") {
            window.medalAudit.push(data);
            if (window.failMedalChange) {
              window.failMedalChange = false;
              throw new Error("勋章保存失败");
            }
            const { action, ...fields } = data;
            const item = items.find(m => m.id === data.id);
            if (action === "create") items.push({ ...fields, id: "created", number: "4", animation_template: "", holder_count: 0 });
            if (action === "update") Object.assign(item, fields);
            if (action === "animation") item.animation_template = fields.template;
            if (action === "grant" || action === "revoke") {
              item.holder_count = action === "grant" ? 26 : 0;
              item.enabled = action === "grant";
            }
            if (action === "grant_user" || action === "revoke_user") {
              const row = rows.find(user => user.owner_id === data.owner_id);
              const prior = row.medals || [];
              const owned = prior.find(medal => medal.id === item.id);
              if (action === "grant_user" && !owned) {
                item.holder_count += 1;
                row.medals = [...prior, { ...item, serial: item.holder_count, awarded_at: "2026-11-01T02:32:00Z" }];
              } else if (action === "revoke_user" && owned) {
                item.holder_count -= 1;
                row.medals = prior.filter(medal => medal.id !== item.id);
              }
              return { message: action === "grant_user" ? "已向该用户发放勋章。" : "已收回该用户的勋章。" };
            }
            if (action === "delete") items.splice(items.indexOf(item), 1);
            return { message: "勋章操作完成" };
          }
          if (endpoint === "admin/settings/save") {
            if (window.failSettingsSave) {
              window.failSettingsSave = false;
              throw new Error("配置保存失败，请重试。");
            }
            assertSettingsBody(data);
            Object.assign(settings, data);
            return clone(data);
          }
          window.audit.push({ endpoint, ...data });
          if (window.failNext) { window.failNext = false; throw new Error(`绑定验证失败：${data.token}`); }
          const row = data.owner_id === BOT ? bot : rows.find((r) => r.owner_id === data.owner_id);
          const item = row.sources.find((s) => s.source === data.source);
          if (data.action === "bind") { Object.assign(item, source(item.source, true, null), { player_id: data.player_id || "001234" }); row.current_source = item.source; }
          if (data.action === "select") row.current_source = item.source;
          if (data.action === "sync") Object.assign(item, source(item.source, true, 9.38));
          if (data.action === "unbind") Object.assign(item, { bound: false, rating: null, rating_at: null, rating_state: "unbound" });
          const updated = derive(row);
          if (data.owner_id === BOT) bot = updated; else rows[rows.findIndex((r) => r.owner_id === row.owner_id)] = updated;
          return clone({ message: "操作完成", account: updated });
        },
      };
      function assertSettingsBody(data) {
        const keys = Object.keys(data).sort().join();
        if (keys === "ai_query_limit_per_message" && Number.isInteger(data.ai_query_limit_per_message)) return;
        if (keys === "leaderboard_enabled,leaderboard_progress_period,leaderboard_schedules" &&
            ["day", "week", "month"].includes(data.leaderboard_progress_period) &&
            typeof data.leaderboard_enabled === "boolean" &&
            Array.isArray(data.leaderboard_schedules) &&
            data.leaderboard_schedules.every((plan) => plan.__template_key === "progress" &&
              typeof plan.enabled === "boolean" &&
              ["previous", "current"].includes(plan.period_mode) &&
              ["day", "week", "month"].includes(plan.period) && Number.isInteger(plan.month_day))) return;
        if (keys === "auto_sync_enabled,auto_sync_frequency,auto_sync_interval_seconds,auto_sync_max_retries,auto_sync_month_day,auto_sync_time,auto_sync_weekday" &&
            Number.isInteger(data.auto_sync_max_retries) && data.auto_sync_max_retries >= 0 && data.auto_sync_max_retries <= 10 &&
            Number.isInteger(data.auto_sync_interval_seconds) && data.auto_sync_interval_seconds >= 1 && data.auto_sync_interval_seconds <= 300 &&
            typeof data.auto_sync_enabled === "boolean" && /^\d\d:\d\d$/.test(data.auto_sync_time) &&
            Number.isInteger(data.auto_sync_month_day) && data.auto_sync_weekday.startsWith("周")) return;
        throw new Error("无效的配置请求。");
      }
    }, { arts: medalArts, animationGif });
    const url = `http://127.0.0.1:${server.address().port}/`;
    await page.goto(url);
    await page.waitForFunction(() => document.getElementById("stat-total").textContent === "26");
    assert.equal(await page.locator("tbody tr").count(), 20);
    assert.match(await page.locator("tbody tr").first().innerText(), /太鼓玩家\s+33000001/);
    assert.match(await page.locator("tbody tr").first().innerText(), /太鼓练习群\s+群号 44556677 · 私聊绑定/);
    assert.match(await page.locator("tbody tr").nth(1).innerText(), /管理页绑定/);
    assert.match(await page.locator("tbody tr").first().innerText(), /全员同步失败（重试 3 次）.*2026\/11\/03 00:01\s+sakura HTTP 429/);
    assert.match(await page.locator("tbody tr").nth(1).innerText(), /部分成功.*\s+hiroba HTTP 503/);
    assert.match(await page.locator("tbody tr").nth(2).innerText(), /未记录/);
    const accountRatings = await page.locator("tbody .rating").allTextContents();
    assert(accountRatings.includes("0.00") && accountRatings.includes("9.31"));
    assert.match(await page.locator("#users-body").innerText(), /暂无可评级成绩/);
    assert.match(await page.locator("#users-body").innerText(), /2026\/10\/30 10:32/);
    await page.screenshot({ path: path.join(output, "users.png"), fullPage: true });
    await page.evaluate(() => { window.failNextUsers = true; });
    await page.getByRole("button", { name: "下一页", exact: true }).click();
    await page.locator("#users-notice").waitFor();
    assert.match(await page.locator("#page-info").innerText(), /第 1 \/ 2 页/);
    assert.equal(await page.locator("tbody tr").count(), 20);
    await page.getByRole("button", { name: "下一页", exact: true }).click();
    await page.waitForFunction(() => document.querySelectorAll("tbody tr").length === 6);
    assert.equal(await page.locator("tbody img").count(), 0);
    assert.equal(await page.evaluate(() => window.injected), undefined);
    await page.locator("#search").fill("太鼓玩家");
    await page.getByRole("button", { name: "上一页", exact: true }).click();
    await page.waitForFunction(() => document.querySelectorAll("tbody tr").length === 20);
    await page.getByRole("button", { name: "搜索", exact: true }).click();
    await page.waitForFunction(() => document.querySelectorAll("tbody tr").length === 1);
    await page.getByRole("button", { name: "个人档案", exact: true }).click();
    assert.equal(await page.locator("dialog[open] .source-card").count(), 2);
    assert.equal(await page.locator("#dialog-title").innerText(), "太鼓玩家（33000001）");
    assert.match(await page.locator("#dialog-content").innerText(), /最近成功\s+2026\/10\/30 10:32/);
    assert.match(await page.locator("#dialog-content").innerText(), /异常原因\s+sakura HTTP 429/);
    const owned = page.locator("#account-dialog .owned-medals");
    assert.match(await owned.innerText(), /初次连结/);
    assert.match(await owned.innerText(), /No\.001/);
    assert.equal(await owned.locator(".detail-badge img + .tile-date").innerText(), "2026.10.30");
    assert.equal(await owned.locator(".detail-badge").getAttribute("title"), "2026/10/30 10:32 获得");
    assert.equal(await owned.getByRole("button").count(), 0);
    assert.equal(await owned.locator("img").count(), 1);
    await page.evaluate(() => { window.failNextUsers = true; });
    await page.getByRole("button", { name: "设为当前来源", exact: true }).click();
    await page.waitForFunction(() => document.getElementById("dialog-notice").textContent === "操作完成");
    await page.locator("#users-notice").waitFor();
    assert.match(await owned.innerText(), /初次连结/);
    await page.getByRole("button", { name: "关闭", exact: true }).click();
    await page.waitForFunction(() => document.getElementById("dialog-content").childElementCount === 0);
    await page.locator("#refresh").click();
    await page.locator("#users-notice").waitFor({ state: "hidden" });
    await page.getByRole("button", { name: "个人档案", exact: true }).click();
    await owned.waitFor();
    assert.equal(await page.locator("#dialog-content .account-summary strong").innerText(), "8.72");
    await page.screenshot({ path: path.join(output, "profile.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    assert(await page.locator("#account-dialog").evaluate(node => node.scrollWidth <= node.clientWidth));
    await page.screenshot({ path: path.join(output, "profile-mobile.png") });
    await page.locator("#close-dialog").click();
    await page.evaluate(() => { window.largeWall = true; });
    await page.getByRole("button", { name: "个人档案", exact: true }).click();
    const tiles = owned.locator(".medal-tile");
    await tiles.first().waitFor();
    assert.equal(await tiles.count(), 12);
    assert.equal(await tiles.first().locator(".tile-serial").innerText(), "No.1000");
    assert.equal(await tiles.first().locator(".tile-date").innerText(), "2026.10.10");
    assert.equal(await owned.locator(".medal-detail").isVisible(), false);
    assert(await page.locator("#account-dialog").evaluate(node => node.scrollWidth <= node.clientWidth));
    await page.screenshot({ path: path.join(output, "wall-mobile.png") });
    await tiles.nth(1).click();
    assert.match(await owned.locator(".medal-detail").innerText(), /冬日祭特别纪念勋章与全勤奖励/);
    await tiles.nth(1).click();
    assert.equal(await owned.locator(".medal-detail").isVisible(), false);
    await owned.getByText("下一页").click();
    assert.equal(await tiles.first().locator(".tile-serial").innerText(), "No.089");
    await owned.getByLabel("勋章类型").selectOption("sync");
    assert.match(await owned.locator(".medal-pager").innerText(), /33 枚 · 1 \/ 3/);
    await owned.getByLabel("搜索勋章").fill("No.003");
    assert.equal(await tiles.count(), 1);
    await owned.getByLabel("搜索勋章").fill("未获得");
    await owned.getByText("清除筛选").click();
    assert.equal(await tiles.count(), 12);
    await page.setViewportSize({ width: 1280, height: 1000 });
    await page.locator("#account-dialog").evaluate(n => { n.scrollTop = 0; });
    await page.screenshot({ path: path.join(output, "wall-desktop.png") });
    await page.locator("#close-dialog").click();
    await page.evaluate(() => { window.largeWall = false; });
    await page.evaluate(() => { window.failMedalRead = true; });
    await page.getByRole("button", { name: "个人档案", exact: true }).click();
    assert.match(await owned.innerText(), /勋章暂时无法加载/);
    assert.doesNotMatch(await owned.innerText(), /暂未获得/);
    assert.equal(await page.locator("#dialog-content .source-card").count(), 2);
    await page.locator("#close-dialog").click();

    await page.evaluate(() => { window.holdNextAccountRead = true; });
    await page.getByRole("button", { name: "太鼓玩家", exact: true }).click();
    await page.waitForFunction(() => typeof window.finishAccountRead === "function");

    await page.getByRole("button", { name: "可可子账号", exact: true }).click();
    const kinoko = page.locator("#bot-account .source-card").filter({ has: page.getByRole("heading", { name: "菌菌", exact: true }) });
    const sakura = page.locator("#bot-account .source-card").filter({ has: page.getByRole("heading", { name: "Sakura", exact: true }) });
    await kinoko.waitFor();
    await page.evaluate(() => { window.finishAccountRead(); });
    assert.equal(await page.locator("dialog[open]").count(), 0);
    await kinoko.getByLabel("菌菌 API Key", { exact: true }).fill("tk_synthetic_browser");
    const playerId = kinoko.getByLabel("玩家 ID", { exact: true });
    await playerId.fill("bad/id");
    assert.equal(await playerId.evaluate((input) => input.checkValidity()), false);
    await playerId.fill("001234_-id");
    assert.equal(await playerId.evaluate((input) => input.checkValidity()), true);
    await kinoko.getByRole("button", { name: "验证并保存" }).click();
    await kinoko.getByRole("button", { name: "同步成绩" }).waitFor();
    assert.equal(await kinoko.locator("input[type=password]").inputValue(), "");
    assert(!((await page.locator("body").innerText()).includes("tk_synthetic_browser")));
    await kinoko.getByRole("button", { name: "同步成绩" }).click();
    await page.waitForFunction(() => document.querySelector("#bot-account .account-summary strong").textContent === "9.38");
    await page.evaluate(() => { window.finishAccountRead = null; window.holdNextAccountRead = true; });
    await page.getByRole("button", { name: "刷新记录", exact: true }).click();
    await page.waitForFunction(() => typeof window.finishAccountRead === "function");
    await sakura.getByLabel("Sakura Token", { exact: true }).fill("b".repeat(48));
    await sakura.getByRole("button", { name: "验证并保存" }).click();
    await sakura.getByRole("button", { name: "同步成绩" }).waitFor();
    await page.evaluate(() => { window.finishAccountRead(); });
    await page.waitForFunction(() => !document.getElementById("refresh").disabled);
    assert.match(await page.locator("#bot-account .account-summary").innerText(), /Sakura · 当前来源/);
    await sakura.getByRole("button", { name: "同步成绩" }).click();
    await page.waitForFunction(() => document.querySelector("#bot-account .account-summary strong").textContent === "9.38");
    await page.screenshot({ path: path.join(output, "bot.png"), fullPage: true });
    await kinoko.getByRole("button", { name: "设为当前来源" }).click();
    await page.waitForFunction(() => document.querySelector("#bot-account .account-summary").textContent.includes("菌菌 · 当前来源"));
    await sakura.locator("summary").click();
    await sakura.getByLabel("Sakura Token", { exact: true }).fill("c".repeat(48));
    await page.evaluate(() => { window.failNext = true; });
    await sakura.getByRole("button", { name: "验证并保存" }).click();
    await page.locator("#notice.error").waitFor();
    assert(!(await page.locator("#notice").innerText()).includes("c".repeat(48)));
    assert.equal(await sakura.locator("input[type=password]").inputValue(), "");
    assert.equal(await sakura.getByRole("button", { name: "验证并保存" }).isEnabled(), true);
    await kinoko.getByRole("button", { name: "解绑", exact: true }).click();
    await page.locator("#confirm-dialog").getByRole("button", { name: "确认解绑", exact: true }).click();
    await page.waitForFunction(() => document.querySelector("#bot-account .account-summary strong").textContent === "当前来源未绑定");
    assert.equal(await sakura.getByRole("button", { name: "同步成绩" }).count(), 1);
    const [playerAction, ...botActions] = await page.evaluate(() => window.audit);
    assert.equal(playerAction.owner_id, "33000001");
    assert(botActions.every((entry) => entry.owner_id === "__rtlink_ai__"));
    await page.evaluate(() => window.setTestTheme({ isDark: true }));
    await page.setViewportSize({ width: 390, height: 844 });
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.screenshot({ path: path.join(output, "bot-mobile-dark.png"), fullPage: true });
    await page.getByRole("button", { name: "勋章管理" }).click();
    const cards = page.locator(".medal-card");
    await cards.first().waitFor();
    assert.equal(await cards.count(), 3);
    assert.match(await cards.nth(1).innerText(), /Rating ≥ 9.00/);
    assert.match(await cards.nth(2).innerText(), /已暂停/);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.screenshot({ path: path.join(output, "medals-mobile-dark.png"), fullPage: true });
    const editor = page.locator("#medal-dialog");
    const submitMedal = editor.locator("#medal-submit");
    await page.locator("#new-medal").click();
    const medalName = editor.getByLabel("勋章名称");
    const medalKind = editor.getByLabel("发放条件");
    const threshold = editor.locator('[name="threshold"]');
    assert.equal(await medalKind.inputValue(), "event");
    assert.equal(await threshold.isVisible(), false);
    await medalKind.selectOption("bound");
    assert.equal(await editor.locator("input[name=icon]:checked").inputValue(), "bound");
    await medalKind.selectOption("event");
    await medalName.fill("冬日祭");
    await editor.getByLabel("勋章说明").fill('<img src="x" onerror="window.injected=true">');
    await page.evaluate(() => { window.failMedalChange = true; });
    await submitMedal.click();
    await editor.locator("#medal-error").waitFor();
    assert.equal(await medalName.inputValue(), "冬日祭");
    await submitMedal.click();
    const created = cards.filter({ hasText: "冬日祭" });
    await created.waitFor();
    assert.equal(await created.locator("img").count(), 1);
    assert.equal(await page.evaluate(() => window.injected), undefined);
    assert.deepEqual(await page.evaluate(() => window.medalAudit.at(-1)), {
      action: "create", name: "冬日祭", description: '<img src="x" onerror="window.injected=true">',
      icon: "event", kind: "event", threshold: 0, enabled: false,
    });
    const actionButton = name => created.getByRole("button", { name, exact: true });
    await actionButton("修改").click();
    await editor.getByLabel("勋章说明").fill("活动期间达成目标。");
    await medalKind.selectOption("sync");
    await threshold.fill("9.25");
    assert.equal(await threshold.evaluate(input => input.checkValidity()), false);
    await medalKind.selectOption("rating");
    assert.equal(await threshold.evaluate(input => input.checkValidity()), true);
    await editor.locator("input[name=icon][value=rating]").check();
    await editor.getByRole("switch").check();
    assert(await editor.evaluate(node => node.scrollWidth <= node.clientWidth));
    await page.screenshot({ path: path.join(output, "medal-editor-mobile-dark.png") });
    await submitMedal.click();
    await created.getByText(/Rating ≥ 9.25/).waitFor();
    assert.deepEqual(await page.evaluate(() => window.medalAudit.at(-1)), {
      action: "update", id: "created", name: "冬日祭", description: "活动期间达成目标。",
      icon: "rating", kind: "rating", threshold: 9.25, enabled: true,
    });
    await actionButton("批量发放").click();
    await submitMedal.click();
    await created.getByText("26 人持有").waitFor();
    await actionButton("全部收回").click();
    assert.match(await editor.innerText(), /全部 26 名持有者/);
    await submitMedal.click();
    await created.getByText("已暂停").waitFor();
    await actionButton("删除").click();
    await editor.getByRole("button", { name: "取消" }).click();
    assert.equal(await created.count(), 1);
    await actionButton("删除").click();
    await submitMedal.click();
    await created.waitFor({ state: "detached" });
    assert.deepEqual(await page.evaluate(() => window.medalAudit.slice(3)), [
      { action: "grant", id: "created" }, { action: "revoke", id: "created" }, { action: "delete", id: "created" },
    ]);

    const ratingCard = cards.filter({ has: page.getByRole("heading", { name: "更上一层", exact: true }) });
    const openUsers = () => ratingCard.getByRole("button", { name: "单人管理", exact: true }).click();
    const medalUsers = page.locator("#medal-users-dialog");
    const userPicker = medalUsers.getByLabel("用户", { exact: true });
    const userSearch = medalUsers.getByLabel("搜索用户", { exact: true });
    const doSearch = medalUsers.getByRole("button", { name: "搜索", exact: true });
    const closeUsers = medalUsers.getByRole("button", { name: "关闭", exact: true });
    const grantUser = medalUsers.getByRole("button", { name: "确认发放", exact: true });
    const revokeUser = medalUsers.getByRole("button", { name: "确认收回", exact: true });
    const playerOption = userPicker.locator('option[value="33000001"]');
    await openUsers();
    await medalUsers.getByText("第 1 / 3 页").waitFor();
    assert.equal(await grantUser.isEnabled(), false);
    await medalUsers.getByRole("button", { name: "下一页", exact: true }).click();
    await medalUsers.getByText("第 2 / 3 页").waitFor();
    await userSearch.fill("不存在的用户");
    await doSearch.click();
    await userPicker.locator("option").filter({ hasText: "暂无匹配用户" }).waitFor({ state: "attached" });
    assert.equal(await userPicker.isEnabled(), false);
    await userSearch.fill("太鼓玩家");
    await doSearch.click();
    await playerOption.waitFor({ state: "attached" });
    assert.match(await playerOption.textContent(), /太鼓玩家（33000001） · 未持有/);
    assert.equal(await userPicker.locator("option").count(), 2);
    await userPicker.selectOption("33000001");
    assert(await medalUsers.evaluate(node => node.scrollWidth <= node.clientWidth));
    await medalUsers.screenshot({ path: path.join(output, "medal-users-mobile-dark.png") });
    await page.evaluate(() => { window.failMedalChange = true; });
    await grantUser.click();
    await medalUsers.getByText("勋章保存失败").waitFor();
    assert.equal(await userPicker.inputValue(), "33000001");
    await grantUser.click();
    await medalUsers.getByText("已向该用户发放勋章。").waitFor();
    assert.match(await playerOption.textContent(), /已持有$/);
    assert.equal(await grantUser.isEnabled(), false);
    assert.deepEqual(await page.evaluate(() => window.medalAudit.at(-1)), {
      action: "grant_user", id: "rating", owner_id: "33000001",
    });
    await closeUsers.click();
    await ratingCard.getByText("13 人持有").waitFor();
    await openUsers();
    await userPicker.selectOption("33000001");
    await medalUsers.getByText("收回后需再次单独发放。").waitFor();
    await revokeUser.click();
    await medalUsers.getByText("已收回该用户的勋章。").waitFor();
    assert.match(await playerOption.textContent(), /未持有$/);
    assert.match(await userPicker.locator('option[value="33000002"]').textContent(), /已持有$/);
    assert.deepEqual(await page.evaluate(() => window.medalAudit.at(-1)), {
      action: "revoke_user", id: "rating", owner_id: "33000001",
    });
    await closeUsers.click();
    await ratingCard.getByText("12 人持有").waitFor();

    const openAnimation = name => cards.filter({ has: page.getByRole("heading", { name, exact: true }) })
      .getByRole("button", { name: "动画", exact: true }).click();
    const animations = page.locator("#medal-animation-dialog");
    const template = animations.getByLabel("动画模板");
    const saveAnimation = animations.getByRole("button", { name: "保存动画" });
    const previewAnimation = animations.getByRole("button", { name: "预览缓存动画" });
    const closeAnimation = animations.getByRole("button", { name: "关闭", exact: true });
    await openAnimation("更上一层");
    assert.equal(await animations.getByRole("heading").textContent(), "更上一层 · 动画");
    assert.equal(await animations.locator("code").innerText(), "/勋章 #2");
    assert.equal(await previewAnimation.isEnabled(), false);
    await template.selectOption({ label: "三维抛落" });
    await saveAnimation.click();
    await animations.getByText("已缓存", { exact: true }).waitFor();
    assert.deepEqual(await page.evaluate(() => window.medalAudit.at(-1)), {
      action: "animation", id: "rating", template: "gold_toss",
    });
    await previewAnimation.click();
    const previewImage = animations.getByRole("img", { name: "勋章动画预览" });
    await previewImage.waitFor();
    await page.waitForFunction(() => document.getElementById("medal-animation-preview").naturalWidth > 0);
    assert(await animations.evaluate(node => node.scrollWidth <= node.clientWidth));
    await animations.screenshot({ path: path.join(output, "medal-animation-mobile-dark.png") });
    await closeAnimation.click();
    await page.getByRole("button", { name: "刷新勋章", exact: true }).click();
    await page.waitForFunction(() => !document.getElementById("refresh").disabled);
    await openAnimation("初次连结");
    assert.equal(await animations.locator("code").innerText(), "/勋章 #1");
    assert.equal(await template.inputValue(), "");
    await closeAnimation.click();
    await openAnimation("更上一层");
    assert.equal(await template.inputValue(), "gold_toss");
    await template.selectOption("");
    await saveAnimation.click();
    await animations.getByText("未启用", { exact: true }).waitFor();
    assert.equal(await previewAnimation.isEnabled(), false);
    await closeAnimation.click();

    await page.evaluate(() => { window.medalsOffline = true; });
    await page.locator("#refresh").click();
    await page.locator("#medals-notice.error").waitFor();
    assert.equal(await page.locator("#new-medal").isEnabled(), false);
    await page.evaluate(() => { window.medalsOffline = false; window.setTestTheme({ isDark: false }); });
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.locator("#refresh").click();
    await cards.first().waitFor();
    await page.screenshot({ path: path.join(output, "medals.png"), fullPage: true });
    await page.evaluate(() => { window.largeWall = true; });
    await page.locator("#refresh").click();
    const catalog = page.locator("#medal-list");
    await catalog.getByLabel("搜索勋章").waitFor();
    assert.equal(await cards.count(), 12);
    await catalog.getByText("下一页").click();
    assert.match(await cards.first().innerText(), /鼓友祭 13/);
    await catalog.getByLabel("搜索勋章").fill("冬日祭");
    assert.equal(await cards.count(), 1);
    await page.evaluate(() => { window.largeWall = false; });
    await page.evaluate(() => window.setTestTheme({ isDark: true }));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole("button", { name: "配置", exact: true }).click();
    assert.equal(await page.locator("#settings-panel #medal-animation-form").count(), 0);
    const logs = page.locator("#sync-logs");
    const logRun = logs.locator("#sync-run");
    const refreshLogs = logs.getByRole("button", { name: "刷新日志" });
    await logs.getByText("失败账号（1）", { exact: true }).waitFor();
    assert.deepEqual(await logs.locator(".sync-counts strong").allTextContents(), ["1", "1", "2", "0"]);
    const failure = await logs.locator("li").first().innerText();
    for (const item of ["Sakura", "33000001", "008765", "sakura HTTP 429", "已重试 3 次", "2026/12/14 00:09"]) assert(failure.includes(item));
    await logs.getByText("部分成功账号（1）", { exact: true }).click();
    assert.match(await logs.innerText(), /可可子/);
    assert.match(await logs.innerText(), /hiroba HTTP 503/);
    assert(await logs.evaluate(node => node.scrollWidth <= node.clientWidth));
    await logs.screenshot({ path: path.join(output, "sync-logs-mobile-dark.png") });
    await logRun.selectOption("1");
    assert.equal(await logs.locator("details").count(), 0);
    assert.match(await logs.innerText(), /最多重试 0 次/);
    await page.evaluate(() => { window.logError = true; });
    await refreshLogs.click();
    await logs.locator("#sync-log-notice.error").waitFor();
    await page.evaluate(() => { window.logError = false; window.logEmpty = true; });
    await refreshLogs.click();
    assert.match(await logs.innerText(), /暂无全员同步日志/);
    assert.equal(await logRun.isVisible(), false);
    await page.evaluate(() => { window.logEmpty = false; window.logRunning = true; window.maintenance = true; });
    await refreshLogs.click();
    assert.match(await logs.innerText(), /同步正在进行/);
    assert.equal(await logRun.inputValue(), "2");
    const syncAll = page.locator("#sync-all");
    const batchNotice = page.locator("#sync-all-notice");
    assert.equal(await syncAll.isEnabled(), false);
    assert.match(await batchNotice.innerText(), /定时全员同步中/);
    assert.match(await batchNotice.innerText(), /Sakura 上游维护中.*2026\/12\/15 00:15.*重试/);
    assert.match(await logs.innerText(), /菌菌同步不受影响/);
    await page.evaluate(() => { window.logRunning = false; window.rejectBatch = true; window.maintenance = false; });
    await refreshLogs.click();
    assert.equal(await syncAll.innerText(), "立即同步所有玩家");
    assert.equal(await page.locator("#auto-sync-enabled").isChecked(), false);
    await syncAll.click();
    assert.match(await batchNotice.innerText(), /启动失败/);
    await page.evaluate(() => { window.rejectBatch = false; });
    await page.locator("#auto-sync-interval").fill("12");
    await syncAll.evaluate(button => { button.click(); button.click(); });
    assert.equal(await syncAll.isEnabled(), false);
    assert.match(await batchNotice.innerText(), /手动全员同步中.*12 \/ 40/);
    assert.doesNotMatch(await batchNotice.innerText(), /维护/);
    assert.deepEqual(await page.evaluate(() => window.batchRequests), [{}]);
    const syncPanel = page.locator('[aria-labelledby="sync-settings-title"]');
    await syncPanel.screenshot({ path: path.join(output, "sync-all-mobile-dark.png") });
    await page.evaluate(() => { window.logRunning = false; });
    await page.getByText(/手动全员同步已结束，成功 2，失败 1/).waitFor({ timeout: 12000 });
    assert.equal(await syncAll.isEnabled(), true);
    assert.match(await logRun.locator("option:checked").innerText(), /手动/);
    assert.equal(await page.locator("#auto-sync-interval").inputValue(), "12");
    assert.equal(await page.locator("#auto-sync-enabled").isChecked(), false);

    const history = page.locator("#rating-history");
    await history.getByText("1 / 2", { exact: true }).waitFor();
    await history.getByRole("button", { name: "下一页" }).click();
    await history.getByText("2 / 2", { exact: true }).waitFor();
    await history.getByLabel("查找玩家").fill("太鼓玩家");
    await history.getByRole("button", { name: "搜索", exact: true }).click();
    await page.locator("#history-owner option[value='33000001']").waitFor({ state: "attached" });
    await history.getByRole("combobox", { name: "玩家", exact: true }).selectOption("33000001");
    const historyRows = history.locator("tbody tr");
    await history.getByRole("img", { name: "历史 RTLink 综合 Rating 曲线" }).waitFor();
    assert.equal(await history.locator("svg circle").count(), 4);
    assert.match((await historyRows.first().innerText()).replace(/\s+/g, " "), /2026\/12\/07 00:20:10 9\.15/);
    assert.deepEqual(await historyRows.locator("td:nth-child(2)").allTextContents(), ["9.15", "9.20", "9.20", "9.10", "暂无可评级成绩"]);
    assert.deepEqual(await historyRows.locator("td:nth-child(3)").allTextContents(), ["-0.05", "0.00", "+0.10", "基线", "—"]);
    assert.equal(await historyRows.nth(1).locator("td:nth-child(3)").getAttribute("class"), null);
    assert.match(await history.locator("svg circle title").last().textContent(), / · 9\.15 · -0\.05$/);
    assert(await history.evaluate(node => node.scrollWidth <= node.clientWidth));
    assert(await history.locator(".rating-history-table").evaluate(node => node.scrollWidth <= node.clientWidth));
    await history.screenshot({ path: path.join(output, "rating-history-mobile-dark.png") });
    await history.getByRole("button", { name: "较早记录" }).click();
    await history.getByText("早期快照", { exact: true }).waitFor();
    await history.getByRole("button", { name: "较新记录" }).click();
    await history.getByText("-0.05", { exact: true }).waitFor();
    const historySeries = history.getByLabel("来源、玩家 ID 和服务器");
    await historySeries.selectOption({ label: "Sakura · 001234 · cn" });
    await history.getByText("该玩家在此来源暂无 RTLink 同步记录。", { exact: true }).waitFor();
    assert.equal(await history.getByRole("img").isVisible(), false);
    await page.locator("#tab-users").click();
    await page.locator("#search").fill("太鼓玩家");
    await page.locator("#filters").getByRole("button", { name: "搜索", exact: true }).click();
    await page.getByRole("button", { name: "太鼓玩家", exact: true }).click();
    await page.getByRole("button", { name: "查看 RTLink 历史", exact: true }).click();
    await history.getByRole("img", { name: "历史 RTLink 综合 Rating 曲线" }).waitFor();
    assert.equal(await page.locator("#account-dialog").isVisible(), false);
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => window.setTestTheme({ isDark: false }));
    await history.screenshot({ path: path.join(output, "rating-history-desktop.png") });
    await logs.screenshot({ path: path.join(output, "sync-logs-desktop.png") });
    await syncPanel.screenshot({ path: path.join(output, "sync-all-desktop.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => window.setTestTheme({ isDark: true }));

    const limit = page.getByRole("spinbutton", { name: "每条消息的查询次数上限" });
    const save = page.getByRole("button", { name: "保存配置", exact: true });
    await limit.waitFor();
    await page.waitForFunction(() => document.getElementById("ai-query-limit").value === "2");
    await limit.fill("-1");
    assert.equal(await limit.evaluate((input) => input.checkValidity()), false);
    await limit.fill("4");
    await page.evaluate(() => { window.failSettingsSave = true; });
    await save.click();
    await page.locator("#settings-notice.error").waitFor();
    assert.equal(await limit.inputValue(), "4");
    await save.click();
    await page.waitForFunction(() => document.getElementById("settings-notice").textContent.startsWith("已保存"));
    await limit.fill("0");
    await save.click();
    await page.waitForFunction(() => document.getElementById("settings-notice").textContent.startsWith("已保存"));
    await page.getByRole("button", { name: "刷新配置", exact: true }).click();
    await page.waitForFunction(() => !document.getElementById("refresh").disabled);
    assert.equal(await limit.inputValue(), "0");

    const enabled = page.getByRole("switch", { name: "启用成绩自动同步" });
    const frequency = page.getByLabel("自动同步频率");
    const time = page.getByLabel("自动同步时间（北京时间）");
    const interval = page.locator("#auto-sync-interval");
    const retries = page.locator("#auto-sync-max-retries");
    const weekday = page.getByLabel("每周同步日");
    const monthDay = page.getByRole("spinbutton", { name: "每月同步日" });
    const saveSync = page.getByRole("button", { name: "保存同步设置" });
    const savedSchedule = page.getByText("已保存，自动同步计划已更新。", { exact: true });
    assert.equal(await enabled.isChecked(), false);
    assert.equal(await time.inputValue(), "04:00");
    assert.equal(await interval.inputValue(), "10");
    assert.equal(await retries.inputValue(), "3");
    for (const invalid of ["-1", "11", "1.5"]) {
      await retries.fill(invalid);
      assert.equal(await retries.evaluate(input => input.checkValidity()), false);
    }
    await retries.fill("0");
    await refreshLogs.click();
    assert.equal(await retries.inputValue(), "0");
    await interval.fill("0");
    assert.equal(await interval.evaluate(input => input.checkValidity()), false);
    await interval.fill("15");
    assert.equal(await weekday.isVisible(), false);
    assert.equal(await monthDay.isVisible(), false);
    await enabled.check();
    await time.fill("06:35");
    await frequency.selectOption("weekly");
    await weekday.selectOption("周五");
    await saveSync.click();
    await savedSchedule.waitFor();
    await page.getByRole("button", { name: "刷新配置", exact: true }).click();
    await page.waitForFunction(() => !document.getElementById("refresh").disabled);
    assert.equal(await frequency.inputValue(), "weekly");
    assert.equal(await weekday.inputValue(), "周五");
    assert.equal(await time.inputValue(), "06:35");
    assert.equal(await interval.inputValue(), "15");
    assert.equal(await retries.inputValue(), "0");
    assert.equal(await limit.inputValue(), "0");
    await frequency.selectOption("monthly");
    assert.equal(await weekday.isVisible(), false);
    await monthDay.fill("32");
    assert.equal(await monthDay.evaluate((input) => input.checkValidity()), false);
    await monthDay.fill("31");
    await saveSync.click();
    await savedSchedule.waitFor();
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.screenshot({ path: path.join(output, "settings-mobile-dark.png"), fullPage: true });
    await enabled.uncheck();
    await saveSync.click();
    await page.getByText("已保存，自动同步已关闭。", { exact: true }).waitFor();
    await page.getByRole("button", { name: "刷新配置", exact: true }).click();
    await page.waitForFunction(() => !document.getElementById("refresh").disabled);
    assert.equal(await enabled.isChecked(), false);
    assert.equal(await monthDay.inputValue(), "31");
    const leaderboard = page.getByRole("switch", { name: "启用定时榜单" });
    const saveLeaderboard = page.getByRole("button", { name: "保存榜单设置" });
    const addPlan = page.getByRole("button", { name: "添加发送计划" });
    assert.equal(await leaderboard.isChecked(), true);
    const defaultPeriod = page.locator("#leaderboard-progress-period");
    assert.equal(await defaultPeriod.inputValue(), "month");
    assert.deepEqual(await defaultPeriod.locator("option").allTextContents(), ["月榜", "周榜", "日榜"]);
    await defaultPeriod.selectOption("week");
    await addPlan.click();
    const firstPlan = page.getByRole("group", { name: "发送计划 1" });
    assert.equal(await firstPlan.getByLabel("发送榜单").inputValue(), "week");
    const periodMode = firstPlan.getByLabel("统计时段");
    const modeLabels = () => periodMode.locator("option").allTextContents();
    assert.deepEqual(await modeLabels(), ["上周", "本周"]);
    assert.equal(await periodMode.inputValue(), "previous");
    await periodMode.selectOption("current");
    await firstPlan.getByLabel("发送榜单").selectOption("month");
    assert.deepEqual(await modeLabels(), ["上月", "本月"]);
    assert.equal(await periodMode.inputValue(), "current");
    const target = firstPlan.locator('[name="target"]');
    const planFrequency = firstPlan.getByLabel("发送频率");
    const planWeekday = firstPlan.getByLabel("每周发送日");
    const planDay = firstPlan.locator('[name="month_day"]');
    await firstPlan.getByRole("switch", { name: "启用此计划" }).check();
    assert.equal(await target.evaluate((input) => input.checkValidity()), false);
    const group = (plan, origin) => plan.locator(`.group-list input[value="${origin}"]`);
    const practice = group(firstPlan, "onebot:GroupMessage:99887766");
    const other = group(firstPlan, "qq2:GroupMessage:99887766");
    const filterGroups = firstPlan.getByLabel("筛选群聊");
    const selectGroups = firstPlan.getByRole("button", { name: "全选筛选结果" });
    await selectGroups.click();
    assert.equal(await firstPlan.locator(".group-list :checked").count(), 2);
    assert.equal(await practice.isChecked(), false);
    await filterGroups.fill("周末");
    await firstPlan.locator("[data-clear]").click();
    assert.equal(await firstPlan.locator(".group-list :checked").count(), 1);
    await filterGroups.fill("22334");
    await selectGroups.click();
    await filterGroups.fill("");
    await target.fill("99887766");
    assert.equal(await target.evaluate((input) => input.checkValidity()), false);
    await other.check();
    await practice.check();
    assert.equal(await other.isChecked(), false);
    assert.equal(await firstPlan.locator(".group-list :checked").count(), 3);
    assert.equal(await target.inputValue(), "");
    assert.equal(await target.evaluate((input) => input.checkValidity()), true);
    await firstPlan.getByLabel("菌菌服务器").selectOption("jp");
    await firstPlan.getByLabel("发送榜单").selectOption("day");
    assert.deepEqual(await modeLabels(), ["昨天", "今天"]);
    assert.equal(await planWeekday.isVisible(), true);
    await planWeekday.selectOption("周五");
    await planFrequency.selectOption("monthly");
    assert.equal(await planWeekday.isVisible(), false);
    await planDay.fill("31");
    await firstPlan.getByLabel("发送时间（北京时间）").fill("21:35");
    await addPlan.click();
    const secondPlan = page.getByRole("group", { name: "发送计划 2" });
    await page.evaluate(() => { window.groupsPartial = true; });
    await page.getByRole("button", { name: "刷新群列表" }).click();
    await firstPlan.getByText("新群", { exact: false }).waitFor();
    await selectGroups.click();
    assert.equal(await practice.isChecked(), true);
    assert.equal(await other.isChecked(), false);
    await group(firstPlan, "qq2:GroupMessage:789456").uncheck();
    await page.evaluate(() => { window.groupsPartial = false; window.groupsOffline = true; });
    await page.getByRole("button", { name: "刷新群列表" }).click();
    await page.locator("#groups-notice.error").waitFor();
    assert.equal(await practice.isChecked(), true);
    assert.equal(await firstPlan.locator(".group-list :checked").count(), 3);
    await secondPlan.locator('[name="target"]').fill("123456789 56789 56789");
    await secondPlan.locator("[data-add]").click();
    assert.equal(await secondPlan.locator(".group-list :checked").count(), 2);
    await page.evaluate(() => { window.groupsOffline = false; });
    await secondPlan.getByLabel("发送频率").selectOption("monthly");
    await secondPlan.locator('[name="month_day"]').fill("32");
    await secondPlan.getByLabel("发送频率").selectOption("daily");
    await leaderboard.uncheck();
    await saveLeaderboard.click();
    await page.getByText("已保存，定时发榜已暂停。", { exact: true }).waitFor();
    await page.getByRole("button", { name: "刷新配置", exact: true }).click();
    await page.waitForFunction(() => !document.getElementById("refresh").disabled);
    assert.equal(await leaderboard.isChecked(), false);
    assert.equal(await defaultPeriod.inputValue(), "week");
    assert.equal(await limit.inputValue(), "0");
    assert.equal(await monthDay.inputValue(), "31");
    assert.equal(await practice.isChecked(), true);
    assert.equal(await other.isChecked(), false);
    assert.equal(await firstPlan.locator(".group-list :checked").count(), 3);
    assert.equal(await group(secondPlan, "123456789").isChecked(), true);
    assert.equal(await group(secondPlan, "56789").isChecked(), true);
    assert.equal(await secondPlan.locator(".group-list :checked").count(), 2);
    assert.equal(await page.evaluate(() => Boolean(window.injected)), false);
    assert.equal(await firstPlan.getByLabel("菌菌服务器").inputValue(), "jp");
    assert.equal(await firstPlan.getByLabel("发送榜单").inputValue(), "day");
    assert.deepEqual(await modeLabels(), ["昨天", "今天"]);
    assert.equal(await periodMode.inputValue(), "current");
    assert.equal(await secondPlan.getByLabel("统计时段").inputValue(), "previous");
    assert.equal(await secondPlan.getByLabel("统计时段").locator("option:checked").textContent(), "上周");
    assert.equal(await firstPlan.getByLabel("发送时间（北京时间）").inputValue(), "21:35");
    assert.equal(await planFrequency.inputValue(), "monthly");
    assert.equal(await planDay.inputValue(), "31");
    assert.equal(await secondPlan.getByLabel("发送频率").inputValue(), "daily");
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.screenshot({ path: path.join(output, "leaderboard-plans-mobile-dark.png"), fullPage: true });
    await planFrequency.selectOption("weekly");
    assert.equal(await planWeekday.inputValue(), "周五");
    await secondPlan.getByRole("button", { name: "删除此计划" }).click();
    await leaderboard.check();
    await saveLeaderboard.click();
    await page.getByText("已保存，榜单计划已更新。", { exact: true }).waitFor();
    assert.equal(await page.locator(".leaderboard-plan").count(), 1);
    await page.setViewportSize({ width: 1280, height: 1000 });
    await firstPlan.screenshot({ path: path.join(output, "leaderboard-whitelist.png") });
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    assert.equal(await planFrequency.inputValue(), "weekly");
    assert.deepEqual(errors, []);
    console.log("PASS: account flows, profiles, Rating history, medals, animation cache settings, query limit, sync-all button, progress, logs, retries, leaderboard settings, mobile and dark theme.");
    console.log(`Screenshots: ${output}`);
  } finally { await browser?.close(); await new Promise((resolve) => server.close(resolve)); }
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
