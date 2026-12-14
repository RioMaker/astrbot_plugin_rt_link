/* Actual WebUI tabs and plugin handlers, via an isolated local Dashboard bridge. */
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { createInterface } = require("node:readline");
const path = require("node:path");
const { chromium } = require(process.argv[2] || "playwright");

async function exercise(base, browser) {
  const page = await browser.newPage({ viewport: { width: 1050, height: 900 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.addInitScript(() => {
    const request = async (endpoint, params, data) => {
      const url = new URL("/api/rt_link/" + endpoint, location.origin);
      if (params) url.search = new URLSearchParams(params);
      const headers = { "X-Test-User": window.testViewer || "admin" };
      if (data) headers["Content-Type"] = "application/json";
      const reply = await fetch(url, { method: data ? "POST" : "GET", headers, body: data ? JSON.stringify(data) : undefined });
      const value = await reply.json();
      if (!reply.ok) throw new Error(value.message);
      return value;
    };
    window.testViewer = new URLSearchParams(location.search).get("viewer");
    window.AstrBotPluginView = {
      ready: async () => ({ isDark: false }),
      onContext: (handler) => { window.testTheme = handler; },
      apiGet: (endpoint, params) => endpoint === "admin/users"
        ? { items: [], stats: { total: 0, bound: 0, unbound: 0 }, page: 1, page_size: 20, total: 0 }
        : request(endpoint, params),
      apiPost: (endpoint, data) => request(endpoint, null, data),
    };
  });

  await page.goto(base + "/manage/?viewer=other");
  await page.locator("#tab-queries").click();
  await page.waitForFunction(() => document.querySelector("#queries-notice").textContent.includes("仅限"));
  assert.equal(await page.locator("#new").isDisabled(), true);
  await page.goto(base + "/manage/");
  assert.equal(await page.locator("#users-panel").isVisible(), true);
  assert.equal(await page.evaluate(() => {
    const ids = Array.from(document.querySelectorAll("[id]"), el => el.id);
    return new Set(ids).size === ids.length;
  }), true);
  await page.getByRole("button", { name: "查询管理", exact: true }).click();
  const builtin = page.locator('[data-query-id="find_configuration"]');
  await builtin.waitFor();
  await builtin.getByRole("button", { name: "停用" }).click();
  await builtin.getByText(/已停用 · v2/).waitFor();

  await page.locator("#new").click();
  await page.locator("#query-id").fill("my_config");
  await page.locator("#name").fill("跨小节配置");
  await page.locator("#description").fill("从当前公共曲库查找跨小节配置。");
  await page.locator("#example").fill('{"pattern":"12122121","bpm":120}');
  await page.locator("#tab-query-debug").click();
  await page.waitForFunction(() => !document.querySelector("#submit").disabled);
  await page.locator("#args").fill('{"bpm":125}');
  await page.locator("#tab-queries").click();
  await page.locator("#tab-query-debug").click();
  assert.equal(await page.locator("#args").inputValue(), '{"bpm":125}');
  await page.locator("#tab-queries").click();
  assert.equal(await page.locator("#name").inputValue(), "跨小节配置");
  await page.locator("#save").click();
  const manual = page.locator('[data-query-id="my_config"]');
  await manual.getByText(/草稿 · v1/).waitFor();
  await manual.getByRole("button", { name: "编辑" }).click();
  await page.locator("#name").fill("人工修订配置");
  await page.locator("#save").click();
  await manual.getByText(/草稿 · v2/).waitFor();
  await manual.getByRole("button", { name: "启用" }).click();
  await manual.getByText(/已启用 · v3/).waitFor();
  await manual.getByRole("button", { name: "版本" }).click();
  await page.locator("#history summary").first().waitFor();
  assert.equal(await page.locator("#history summary").count(), 3);
  await manual.getByRole("button", { name: "删除" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "删除查询" }).click();
  await manual.getByText(/已删除 · v4/).waitFor();
  await manual.getByRole("button", { name: "恢复" }).click();
  await manual.getByText(/已停用 · v5/).waitFor();

  await page.getByRole("button", { name: "查询调试", exact: true }).click();
  await page.waitForFunction(() => document.querySelector('#definition option[value="my_config"]'));
  assert.equal(await page.locator("#queries-panel").isHidden(), true);
  assert.equal(await page.locator("#tab-query-debug").getAttribute("aria-current"), "page");
  await page.waitForFunction(() => !document.querySelector("#submit").disabled);
  await page.locator("#args").fill('{"pattern":"12122121","bpm":120}');
  await page.locator("#submit").click();
  await page.locator("#output").waitFor();
  assert.match(await page.locator("#meta").innerText(), /v2 · 已停用 · [\d.]+ ms/);
  const result = JSON.parse(await page.locator("#json").textContent());
  assert.equal(result.results[0].status, "ok");
  assert.equal(result.results[0].items.length, 3);
  assert.match(await page.locator("#results").innerText(), /第 1–2 小节/);
  await page.locator("#definition").selectOption("my_config");
  await page.locator("#use-example").click();
  assert.match(await page.locator("#args").inputValue(), /12122121/);
  await page.locator("#submit").click();
  await page.locator("#output").waitFor();
  assert.match(await page.locator("#meta").innerText(), /v5 · 已停用/);

  await page.locator("#try-draft").click();
  await page.locator("#submit").click();
  await page.locator("#output").waitFor();
  assert.match(await page.locator("#meta").innerText(), /未保存/);
  await page.locator("#args").fill('{"pattern":"12122121","owner_id":"123"}');
  await page.locator("#submit").click();
  await page.locator("#debug-notice").waitFor();
  assert.match(await page.locator("#debug-notice").innerText(), /越权/);
  await page.setViewportSize({ width: 390, height: 800 });
  await page.evaluate(() => window.testTheme({ isDark: true }));
  assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.locator("#tab-queries").click();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.locator("#tab-query-debug").click();
  assert.match(await page.locator("#args").inputValue(), /owner_id/);
  await page.locator("#tab-users").click();
  assert.equal(await page.locator("#query-debug-panel").isHidden(), true);
  assert.deepEqual(errors, []);
  const endpoint = base + "/api/rt_link/admin/queries/run";
  const body = {id: "find_configuration", args: {pattern: "12122121", bpm: 120}};
  const admin = {"X-Test-User": "admin"};
  for (const [url, headers, data, expected] of [
    [endpoint, {}, body, 401],
    [endpoint, {"X-Test-User": "other"}, body, 403],
    [endpoint, {"X-Test-User": "api_key:fake"}, body, 403],
    [endpoint, admin, {...body, args: {...body.args, group_id: "other"}}, 400],
    [endpoint, admin, {...body, owner_id: "other"}, 400],
    [endpoint + "?group_id=other", admin, body, 400],
    [endpoint + "?owner_id=other", admin, body, 400],
  ]) {
    assert.equal((await page.request.post(url, {headers, data})).status(), expected);
  }
  const audit = await (await page.request.get(base + "/test-audit")).json();
  assert.equal(audit.model_requests, 0);
  assert.equal(audit.qq_sends, 0);
  assert.deepEqual(audit.service_calls, []);
  assert.equal(audit.calls.filter(([verb, endpoint]) => verb === "POST" && endpoint.endsWith("/run")).length, 11);
  console.log("WebUI management, version history, permissions and debugger passed with actual handlers (0 model, 0 QQ, 0 account/sync).");
}

async function main() {
  const child = spawn(process.env.RTLINK_PYTHON || "python", [path.join(__dirname, "registered_query_page_server.py")], { stdio: ["ignore", "pipe", "inherit"] });
  const lines = createInterface({ input: child.stdout });
  let browser;
  try {
    const base = await new Promise((resolve, reject) => {
      child.once("error", reject);
      child.once("exit", (code) => reject(new Error(`fixture server exited with code ${code}`)));
      lines.on("line", (line) => {
        const value = JSON.parse(line);
        if (value.url) resolve(value.url);
      });
    });
    browser = await chromium.launch({ headless: true, executablePath: process.env.RTLINK_CHROMIUM });
    await exercise(base, browser);
  } finally {
    if (browser) await browser.close();
    child.kill();
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
