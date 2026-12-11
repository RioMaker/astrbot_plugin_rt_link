const historyTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const chartDate = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
});
const chartTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit",
  hourCycle: "h23",
});

const rtDigits = { minimumFractionDigits: 2, maximumFractionDigits: 2 };
const rtNumber = new Intl.NumberFormat("zh-CN", rtDigits);
const rtChange = new Intl.NumberFormat("zh-CN", { ...rtDigits, signDisplay: "exceptZero" });
export function formatTotalRt(value) { return rtNumber.format(value); }

function deltaText(point) {
  if (point.rating === null) return "—";
  if (point.delta === null) return "基线";
  return rtChange.format(point.delta);
}

function svgNode(tag, attributes, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function renderChart(container, items) {
  container.replaceChildren();
  const ratings = items.flatMap(point => point.rating === null ? [] : [point.rating]);
  if (!ratings.length) {
    const note = document.createElement("p");
    note.textContent = "这段时间暂无可评级成绩。";
    note.className = "muted";
    container.append(note);
    return;
  }
  const points = [...items].reverse();
  const times = points.map(point => Date.parse(point.captured_at));
  const validTimes = times.filter(Number.isFinite);
  const start = validTimes.length ? Math.min(...validTimes) : NaN;
  const end = validTimes.length ? Math.max(...validTimes) : NaN;
  const dateFormat = Number.isFinite(start) && end - start < 86400000 ? chartTime : chartDate;
  const min = Math.min(...ratings);
  const max = Math.max(...ratings);
  const pad = Math.max(0.02, (max - min) * 0.14);
  const low = Math.max(0, min - pad);
  const high = max + pad;
  const narrow = container.clientWidth < 500;
  const width = narrow ? 360 : 680;
  const left = 54, right = width - 15, top = 18, bottom = 155;
  const svg = svgNode("svg", {
    viewBox: `0 0 ${width} 186`, role: "img", "aria-label": "历史 RTLink 综合 Rating 曲线",
  });
  for (const fraction of [0, 0.5, 1]) {
    const y = bottom - fraction * (bottom - top);
    svg.append(
      svgNode("line", { x1: left, x2: right, y1: y, y2: y, class: "history-gridline" }),
      svgNode("text", { x: left - 9, y: y + 4, "text-anchor": "end" },
        formatTotalRt(low + fraction * (high - low))),
    );
  }
  if (Number.isFinite(start)) {
    const ticks = start === end ? [0.5] : narrow ? [0, 1] : [0, 0.5, 1];
    for (const fraction of ticks) {
      svg.append(svgNode("text", {
        x: left + fraction * (right - left), y: bottom + 23,
        "text-anchor": ["start", "middle", "end"][fraction * 2],
      }, dateFormat.format(start + fraction * (end - start))));
    }
  }
  let path = "";
  let connected = false;
  const markers = [];
  points.forEach((point, i) => {
    if (point.rating === null) {
      connected = false;
      return;
    }
    const fraction = Number.isFinite(times[i]) && end > start ? (times[i] - start) / (end - start)
      : points.length === 1 ? 0.5 : i / (points.length - 1);
    const x = left + fraction * (right - left);
    const y = bottom - (point.rating - low) / (high - low) * (bottom - top);
    path += `${connected && point.delta !== null ? "L" : "M"}${x},${y} `;
    connected = true;
    const dot = svgNode("circle", {
      cx: x, cy: y, r: i === points.length - 1 ? 4.6 : 3.3, class: "history-point",
    });
    dot.append(svgNode("title", {}, `${formatHistoryTime(point)} · ${formatTotalRt(point.rating)} · ${deltaText(point)}`));
    markers.push(dot);
  });
  svg.append(svgNode("path", { d: path, class: "history-line" }), ...markers);
  container.append(svg);
}

function formatHistoryTime(point) {
  const time = Date.parse(point.captured_at);
  return Number.isFinite(time) ? historyTime.format(time) : "—";
}

function renderRows(body, items) {
  body.replaceChildren();
  for (const point of items) {
    const row = body.insertRow();
    row.insertCell().textContent = formatHistoryTime(point);
    row.insertCell().textContent = point.rating === null ? "暂无可评级成绩" : formatTotalRt(point.rating);
    const change = row.insertCell();
    change.textContent = deltaText(point);
    const rounded = point.rating !== null && typeof point.delta === "number" ? Math.round(point.delta * 100) : 0;
    if (rounded > 0) change.className = "history-up";
    else if (rounded < 0) change.className = "history-down";
    row.insertCell().textContent = point.legacy ? "早期快照" : "同步";
  }
}

export function setupRatingHistory(api, sourceNames) {
  const byId = id => document.getElementById(id);
  const query = byId("history-query"), owner = byId("history-owner"), series = byId("history-series");
  const ownerPager = byId("history-owner-pager"), seriesField = byId("history-series-field");
  const ownerPrevious = byId("history-owner-previous"), ownerNext = byId("history-owner-next");
  const result = byId("history-result"), chart = byId("history-chart");
  const newer = byId("history-newer"), older = byId("history-older");
  let ownersRequest = 0, recordsRequest = 0;
  let ownersLoaded = false, ownerPage = 1, ownerQuery = "";
  let identities = [], selected = null, pages = [null], nextBefore = null;
  let shown = [], chartNarrow = null;

  new ResizeObserver(([entry]) => {
    const width = Math.round(entry.contentRect.width);
    if (!width || !shown.length) return;
    const narrow = width < 500;
    if (narrow !== chartNarrow) {
      chartNarrow = narrow;
      renderChart(chart, shown);
    }
  }).observe(chart);

  function status(id, message = "", error = false) {
    const node = byId(id);
    node.textContent = message;
    node.hidden = !message;
    node.classList.toggle("error", error);
  }

  async function loadOwners(page, search) {
    const request = ++ownersRequest;
    ownerPrevious.disabled = ownerNext.disabled = true;
    status("history-owner-status", "正在读取玩家…");
    try {
      const data = await api("rating-history/users", { q: search, page });
      if (request !== ownersRequest) return;
      const current = owner.selectedOptions[0];
      owner.replaceChildren(new Option("选择玩家", ""));
      if (current?.value && !data.items.some(player => player.owner_id === current.value)) {
        owner.append(current);
      }
      for (const player of data.items) {
        const label = player.name === player.owner_id ? player.name : `${player.name}（${player.owner_id}）`;
        owner.append(new Option(label, player.owner_id));
      }
      owner.value = current?.value || "";
      const totalPages = Math.max(1, Math.ceil(data.total / data.page_size));
      ownerPage = data.page;
      ownerQuery = search;
      ownerPager.hidden = totalPages === 1;
      ownerPrevious.disabled = ownerPage === 1;
      ownerNext.disabled = ownerPage >= totalPages;
      byId("history-owner-page").textContent = `${ownerPage} / ${totalPages}`;
      ownersLoaded = true;
      status("history-owner-status", data.items.length ? "" : "没有找到符合条件的玩家。");
    } catch (error) {
      if (request !== ownersRequest) return;
      ownerPager.hidden = true;
      ownersLoaded = false;
      status("history-owner-status", error.message || "读取玩家失败，请重试。", true);
    }
  }

  async function loadRecords(identity = null, cursors = [null]) {
    const request = ++recordsRequest;
    shown = [];
    result.hidden = true;
    if (!identity) seriesField.hidden = true;
    if (!owner.value) {
      status("history-status");
      return;
    }
    status("history-status", "正在读取同步历史…");
    const params = { owner_id: owner.value, ...identity };
    const before = cursors[cursors.length - 1];
    if (before !== null) params.before = before;
    try {
      const data = await api("rating-history", params);
      if (request !== recordsRequest) return;
      identities = data.series;
      selected = data.selected;
      if (selected) {
        series.replaceChildren(...identities.map((value, i) =>
          new Option(`${sourceNames[value.source]} · ${value.player_id} · ${value.server}`, String(i))));
        series.value = String(identities.findIndex(value =>
          value.source === selected.source && value.player_id === selected.player_id && value.server === selected.server));
        seriesField.hidden = false;
      }
      pages = cursors;
      nextBefore = data.next_before;
      shown = data.items;
      status("history-status", shown.length ? "" : "该玩家在此来源暂无 RTLink 同步记录。");
      if (!shown.length) return;
      result.hidden = false;
      result.querySelector(".table-wrap").scrollTop = 0;
      chartNarrow = chart.clientWidth < 500;
      renderChart(chart, shown);
      renderRows(byId("history-rows"), shown);
      older.disabled = nextBefore === null;
      newer.disabled = pages.length === 1;
      byId("history-record-pager").hidden = older.disabled && newer.disabled;
    } catch (error) {
      if (request === recordsRequest) {
        status("history-status", error.message || "读取同步历史失败，请重试。", true);
      }
    }
  }

  byId("history-search").onsubmit = event => {
    event.preventDefault();
    void loadOwners(1, query.value.trim());
  };
  ownerPrevious.onclick = () => loadOwners(ownerPage - 1, ownerQuery);
  ownerNext.onclick = () => loadOwners(ownerPage + 1, ownerQuery);
  owner.onchange = () => {
    selected = null;
    void loadRecords();
  };
  series.onchange = () => {
    selected = identities[Number(series.value)];
    void loadRecords(selected);
  };
  newer.onclick = () => loadRecords(selected, pages.slice(0, -1));
  older.onclick = () => loadRecords(selected, [...pages, nextBefore]);

  return {
    open(account) {
      if (account) {
        if (![...owner.options].some(option => option.value === account.owner_id)) {
          const label = account.name && account.name !== account.owner_id
            ? `${account.name}（${account.owner_id}）` : account.owner_id;
          owner.add(new Option(label, account.owner_id));
        }
        owner.value = account.owner_id;
        selected = null;
      }
      if (!ownersLoaded) void loadOwners(1, query.value.trim());
      if (owner.value) void loadRecords(selected);
    },
  };
}
