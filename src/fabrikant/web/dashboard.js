// Dashboard view (top-level, #/dashboard): charts and a searchable per-loop table over GET /api/kpis/dashboard.
// Loaded before app.js and only defines names; app.js routes to it and provides $, esc, t, api and the formatters.
// Charts: vendored Chart.js (vendor/chart.umd.min.js).

const DASH_ROUTE = "#/dashboard";
const DASH_API = "/api/kpis/dashboard";
const DASH_RANGES = { "7d": 7, "30d": 30, "90d": 90, "365d": 365, all: 0 };
const DASH_DEFAULT_RANGE = "30d";
const MS_DAY = 864e5;
// Chart colors, validated for the dark panel surface. Status colors are reserved for run/decision states;
// the legends and the numbers beside them carry identity too, so it never rests on color alone.
const DASH_COLORS = {
  passed: "#0aac23",
  failed: "#dc3c3d",
  error: "#f18a59",
  rejected: "#9887ef",
  canceled: "#d4a72c",
  open: "#6b7280",
  series1: "#338ced",
  series2: "#00a888",
};
const DASH_STATUSES = ["passed", "open", "rejected", "canceled", "failed", "error"]; // keeps green and red apart in stacks
const DASH_COLUMNS = [
  { key: "project", text: (r) => r.project },
  { key: "loop", text: (r) => r.loop },
  { key: "runs", num: (r) => r.runs },
  { key: "success", num: (r) => dashSuccess(r), show: (r) => dashPercent(dashSuccess(r)) },
  { key: "failed", num: (r) => r.failed },
  { key: "runtime", num: (r) => r.runtime_s.avg, show: (r) => dashDuration(r.runtime_s.avg) },
  { key: "cost", num: (r) => r.cost.cost_usd, show: (r) => dashUsd(r.cost) },
  { key: "tokens", num: (r) => r.cost.total_tokens, show: (r) => fmtTokens(r.cost.total_tokens) },
  { key: "commits", num: (r) => r.shipped_commits },
  { key: "veto", num: (r) => r.judge_veto_rate, show: (r) => dashPercent(r.judge_veto_rate) },
  { key: "escape", num: (r) => r.defect_escape_rate, show: (r) => dashPercent(r.defect_escape_rate) },
];

const dash = { route: null, data: null, error: "", search: "", sort: "runs", desc: true, charts: [], seq: 0 };

const dashPercent = (rate) => (rate === null || rate === undefined ? "—" : `${Math.round(rate * 100)} %`);
const dashDuration = (s) => (s === null || s === undefined ? "—" : fmtDur(Math.round(s)));
// Short cost: "$4.12", "≥ $4.12" if steps have no price; "—" without usage. The tile's hint names the part that is
// only a subscription's list price equivalent.
const dashUsd = (c) => (c.total_tokens ? `${c.unpriced_steps ? "≥ " : ""}$${c.cost_usd.toFixed(2)}` : "—");
// Passed share of the finished runs (passed + failed/error); null without one.
const dashSuccess = (r) => (r.passed + r.failed ? r.passed / (r.passed + r.failed) : null);

function dashHash({ project = "", range = DASH_DEFAULT_RANGE } = {}) {
  const qs = new URLSearchParams();
  if (project) qs.set("project", project);
  if (range !== DASH_DEFAULT_RANGE) qs.set("range", range);
  const q = qs.toString();
  return q ? `${DASH_ROUTE}?${q}` : DASH_ROUTE;
}

// {project, range} of a dashboard hash, else null.
function parseDashRoute(hash) {
  const [path, query = ""] = hash.split("?");
  if (path !== DASH_ROUTE) return null;
  const qs = new URLSearchParams(query);
  const range = Object.hasOwn(DASH_RANGES, qs.get("range")) ? qs.get("range") : DASH_DEFAULT_RANGE;
  return { project: qs.get("project") || "", range };
}

// Query of the API for a route; the range ends today (UTC, as the server buckets).
function dashQuery(route, now = Date.now()) {
  const qs = new URLSearchParams();
  if (route.project) qs.set("project", route.project);
  const days = DASH_RANGES[route.range];
  if (days) {
    qs.set("from", new Date(now - (days - 1) * MS_DAY).toISOString().slice(0, 10));
    qs.set("to", new Date(now).toISOString().slice(0, 10));
  }
  return qs.toString();
}

// Sum of the series per calendar month (the API delivers days for short ranges).
function dashByMonth(series) {
  const months = new Map();
  for (const b of series) {
    const key = b.start.slice(0, 7);
    const m = months.get(key) || { start: key, apiUsd: 0, subscriptionUsd: 0, tokens: 0 };
    m.apiUsd += b.cost.cost_usd - b.cost.subscription_cost_usd;
    m.subscriptionUsd += b.cost.subscription_cost_usd;
    m.tokens += b.cost.total_tokens;
    months.set(key, m);
  }
  return [...months.values()];
}

// Table rows matching the search, sorted; rows without a value sort last in both directions.
function dashRows(loops, { search, sort, desc }) {
  const column = DASH_COLUMNS.find((c) => c.key === sort) || DASH_COLUMNS[0];
  const value = column.num || column.text;
  const needle = search.trim().toLowerCase();
  const dir = desc ? -1 : 1;
  return loops
    .filter((r) => `${r.project}/${r.loop}`.toLowerCase().includes(needle))
    .sort((a, b) => {
      const x = value(a);
      const y = value(b);
      if (x === y) return `${a.project}/${a.loop}`.localeCompare(`${b.project}/${b.loop}`);
      if (x === null || x === undefined) return 1;
      if (y === null || y === undefined) return -1;
      return x < y ? -dir : dir;
    });
}

function openDashboard(route) {
  const changed = !dash.route || dash.route.project !== route.project || dash.route.range !== route.range;
  dash.route = route;
  if (changed) dash.data = null;
  renderDashboard();
  void loadDashboard();
}

function closeDashboard() {
  dash.route = null;
  dashDestroyCharts();
}

async function loadDashboard() {
  const seq = ++dash.seq;
  let data = null;
  let error = "";
  try {
    data = await api(`${DASH_API}?${dashQuery(dash.route)}`);
  } catch (e) {
    error = e.detail || e.message;
  }
  if (seq !== dash.seq || !dash.route) return; // a newer request or another view won
  dash.data = data;
  dash.error = error;
  renderDashboard();
}

function dashDestroyCharts() {
  for (const chart of dash.charts) chart.destroy();
  dash.charts = [];
}

function dashFilters() {
  const names = (state.projects || []).map((p) => p.name);
  const selected = dash.route.project;
  if (selected && !names.includes(selected)) names.push(selected);
  const option = (value, label, current) =>
    `<option value="${esc(value)}"${value === current ? " selected" : ""}>${esc(label)}</option>`;
  return `<div class="dashhead">
    <h2>${esc(t("dash.title"))}</h2>
    <select id="dash-project" aria-label="${esc(t("dash.project"))}">
      ${option("", t("dash.allProjects"), selected)}${names.map((n) => option(n, n, selected)).join("")}
    </select>
    <select id="dash-range" aria-label="${esc(t("dash.range"))}">
      ${Object.keys(DASH_RANGES).map((r) => option(r, t(`dash.range.${r}`), dash.route.range)).join("")}
    </select>
    <button class="ghost" data-act="dash-reload">${esc(t("dash.reload"))}</button>
  </div>`;
}

function dashTile(label, value, hint) {
  return `<div class="dashtile"><div class="dashtile-k">${esc(label)}</div>
    <div class="dashtile-v">${esc(value)}</div><div class="dashtile-h">${esc(hint)}</div></div>`;
}

function dashTiles(d) {
  const { total, approvals } = d;
  const { cost } = total;
  const costHint = [
    cost.subscription_cost_usd ? t("dash.tile.subscription", { usd: `$${cost.subscription_cost_usd.toFixed(2)}` }) : "",
    cost.unpriced_steps ? t("dash.tile.unpriced", { n: cost.unpriced_steps }) : "",
  ].filter(Boolean).join(" · ");
  return `<div class="dashtiles">
    ${dashTile(t("dash.tile.runs"), total.runs, t("dash.tile.runsHint", { passed: total.passed, failed: total.failed }))}
    ${dashTile(t("dash.tile.success"), dashPercent(dashSuccess(total)), t("dash.tile.successHint"))}
    ${dashTile(t("dash.tile.commits"), d.shipped_commits, t("dash.tile.commitsHint"))}
    ${dashTile(t("dash.tile.approval"), dashPercent(approvals.rate),
      t("dash.tile.approvalHint", { approved: approvals.approved, rejected: approvals.rejected, pending: approvals.pending }))}
    ${dashTile(t("dash.tile.cost"), dashUsd(cost), costHint || `${fmtTokens(cost.total_tokens)} ${t("run.tokens")}`)}
    ${dashTile(t("dash.tile.cycle"), dashDuration(total.cycle_time_s.median), t("dash.tile.cycleHint"))}
  </div>`;
}

const dashPanel = (title, id, wide = false, extra = "") => `<div class="dashpanel${wide ? " wide" : ""}">
  <h3>${esc(title)}</h3>
  <div class="dashchart"><canvas id="${id}" role="img" aria-label="${esc(title)}"></canvas></div>${extra}
</div>`;

// Legend with the numbers: readable without hovering and without telling colors apart.
function dashLegend(entries) {
  const sum = entries.reduce((n, e) => n + e.value, 0);
  return `<ul class="dashlegend">${entries.map((e) => `<li><span class="dashdot ${e.key}"></span>
    ${esc(e.label)} <b>${e.value}</b> <span class="dashshare">${sum ? dashPercent(e.value / sum) : "—"}</span></li>`).join("")}</ul>`;
}

function dashStatusEntries(d) {
  return DASH_STATUSES.map((s) => ({ key: s, label: t(`dash.status.${s}`), value: d.statuses[s] }));
}

function dashApprovalEntries(d) {
  return [["passed", "approved"], ["open", "pending"], ["failed", "rejected"]].map(([key, name]) => (
    { key, label: t(`dash.approval.${name}`), value: d.approvals[name] }));
}

function dashTable() {
  const head = DASH_COLUMNS.map((c) => {
    const arrow = dash.sort === c.key ? (dash.desc ? " ▼" : " ▲") : "";
    return `<th class="${c.num ? "num" : ""}"><button data-act="dash-sort" data-key="${c.key}">${esc(t(`dash.col.${c.key}`))}${arrow}</button></th>`;
  }).join("");
  const rows = dashRows(dash.data.loops, dash).map((r) => `<tr>${DASH_COLUMNS.map((c) => {
    const value = c.show ? c.show(r) : (c.num || c.text)(r);
    return `<td class="${c.num ? "num" : ""}">${esc(value)}</td>`;
  }).join("")}</tr>`).join("");
  return `<table class="inboxtable dashtable"><thead><tr>${head}</tr></thead>
    <tbody>${rows || `<tr><td colspan="${DASH_COLUMNS.length}">${esc(t("dash.noMatch"))}</td></tr>`}</tbody></table>`;
}

function dashBody() {
  if (dash.error) return `<div class="sched-err">${esc(t("dash.loadFailed", { error: dash.error }))}</div>`;
  if (!dash.data) return `<div class="sched-empty">${esc(t("dash.loading"))}</div>`;
  const d = dash.data;
  if (!d.total.runs && !d.approvals.pending) return `<div class="sched-empty">${esc(t("dash.empty"))}</div>`;
  const per = t(`dash.per.${d.granularity}`);
  return `${dashTiles(d)}
    <div class="dashgrid">
      ${dashPanel(t("dash.panel.status"), "dash-status", false, dashLegend(dashStatusEntries(d)))}
      ${dashPanel(t("dash.panel.runs", { per }), "dash-runs", true)}
      ${dashPanel(t("dash.panel.approvals"), "dash-approvals", false, dashLegend(dashApprovalEntries(d)))}
      ${dashPanel(t("dash.panel.commits", { per }), "dash-commits", true)}
      ${dashPanel(t("dash.panel.cost"), "dash-cost")}
      ${dashPanel(t("dash.panel.tokens"), "dash-tokens")}
      ${dashPanel(t("dash.panel.failures"), "dash-failures")}
    </div>
    <div class="dashpanel">
      <div class="dashtablehead"><h3>${esc(t("dash.panel.loops"))}</h3>
        <input id="dash-search" type="search" value="${esc(dash.search)}" placeholder="${esc(t("dash.search"))}"
          aria-label="${esc(t("dash.search"))}"></div>
      <div id="dash-tablebox">${dashTable()}</div>
    </div>`;
}

function renderDashboard() {
  if (!dash.route) return;
  dashDestroyCharts();
  $("#dashboard").innerHTML = dashFilters() + dashBody();
  if (dash.data && $("#dash-status")) dashDrawCharts(dash.data);
}

function dashChart(id, type, data, options) {
  const base = { responsive: true, maintainAspectRatio: false, animation: false, plugins: { legend: { display: false } } };
  dash.charts.push(new Chart($(`#${id}`), { type, data, options: { ...base, ...options } }));
}

function dashDoughnut(id, entries) {
  dashChart(id, "doughnut", {
    labels: entries.map((e) => e.label),
    datasets: [{ data: entries.map((e) => e.value), backgroundColor: entries.map((e) => DASH_COLORS[e.key]),
      borderColor: dashCss("--panel"), borderWidth: 2 }],
  }, { cutout: "62%" });
}

const dashCss = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

// Bar chart over categories; several datasets are stacked. A legend only where there is something to tell apart.
function dashBars(id, labels, datasets, { horizontal = false, format } = {}) {
  const grid = { color: dashCss("--line") };
  const ticks = { color: dashCss("--dim") };
  const value = { stacked: true, beginAtZero: true, grid, ticks: { ...ticks, ...(format ? { callback: format } : { precision: 0 }) } };
  const category = { stacked: true, grid: { display: false }, ticks };
  dashChart(id, "bar", {
    labels,
    datasets: datasets.map((d) => ({ maxBarThickness: 28, borderRadius: 3, borderColor: dashCss("--panel"), borderWidth: 1, ...d })),
  }, {
    indexAxis: horizontal ? "y" : "x",
    interaction: { mode: "index", intersect: false, axis: horizontal ? "y" : "x" },
    scales: horizontal ? { x: value, y: category } : { x: category, y: value },
    plugins: {
      legend: { display: datasets.length > 1, position: "bottom", labels: { color: dashCss("--text"), boxWidth: 12 } },
      tooltip: format
        ? { callbacks: { label: (c) => `${c.dataset.label}: ${format(horizontal ? c.parsed.x : c.parsed.y)}` } }
        : {},
    },
  });
}

function dashDrawCharts(d) {
  const labels = d.series.map((b) => b.start);
  const months = dashByMonth(d.series);
  const monthLabels = months.map((m) => m.start);
  dashDoughnut("dash-status", dashStatusEntries(d));
  dashDoughnut("dash-approvals", dashApprovalEntries(d));
  dashBars("dash-runs", labels, DASH_STATUSES.map((s) => (
    { label: t(`dash.status.${s}`), data: d.series.map((b) => b[s]), backgroundColor: DASH_COLORS[s] })));
  dashBars("dash-commits", labels, [
    { label: t("dash.tile.commits"), data: d.series.map((b) => b.shipped_commits), backgroundColor: DASH_COLORS.series1 },
  ]);
  dashBars("dash-cost", monthLabels, [
    { label: t("dash.cost.api"), data: months.map((m) => m.apiUsd), backgroundColor: DASH_COLORS.series1 },
    { label: t("dash.cost.subscription"), data: months.map((m) => m.subscriptionUsd), backgroundColor: DASH_COLORS.series2 },
  ], { format: (v) => `$${Number(v).toFixed(2)}` });
  dashBars("dash-tokens", monthLabels, [
    { label: t("run.tokens"), data: months.map((m) => m.tokens), backgroundColor: DASH_COLORS.series1 },
  ], { format: (v) => fmtTokens(Number(v)) });
  const kinds = Object.entries(d.failure_kinds).sort((a, b) => b[1] - a[1]);
  dashBars("dash-failures", kinds.map(([k]) => kindLabel(k)), [
    { label: t("dash.col.failed"), data: kinds.map(([, n]) => n), backgroundColor: DASH_COLORS.failed },
  ], { horizontal: true });
}

// Search and sort redraw only the table: the search field keeps the focus, the charts stay.
function dashRedrawTable() {
  $("#dash-tablebox").innerHTML = dashTable();
}

function onDashboardClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  if (el.dataset.act === "dash-reload") void loadDashboard();
  if (el.dataset.act === "dash-sort") {
    dash.desc = dash.sort === el.dataset.key ? !dash.desc : true;
    dash.sort = el.dataset.key;
    dashRedrawTable();
  }
}

function onDashboardChange(e) {
  if (e.target.id !== "dash-project" && e.target.id !== "dash-range") return;
  location.hash = dashHash({ project: $("#dash-project").value, range: $("#dash-range").value });
}

function onDashboardInput(e) {
  if (e.target.id !== "dash-search") return;
  dash.search = e.target.value;
  dashRedrawTable();
}
