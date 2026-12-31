// Project memory view. Split from app.js along the section seams; loaded after inbox.js, shares its globals.
// Shared globals owned by app.js / loopspec.js — bare `var` declares them here for the
// per-file analysis (Sonar javascript:S2703) without resetting the value; a `let` would collide.
var detailRenderSeq;
var loopSpecCache;
// ---- Project memory (ADR 0079): approved facts, decisions, goals, conventions and gotchas that runs recall ----
// A top-level view beside projects and approvals, readable by every signed-in user. Hash routes:
// #/memory[?project=&status=&kind=] = the list (the current version of each memory), #/memory/<mem_id> = one memory
// with its version history and open requests. Memories are written only through memory_change requests (the inbox);
// expiring one is a memory_change request as well (deleting follows in a step of its own).
const MEMORY_ROUTE = "#/memory";
const MEMORY_API = "/api/memories";
const MEMORY_STATUSES = ["active", "expired", "all"];
const MEMORY_KINDS = ["decision", "goal", "convention", "fact", "gotcha"];
const MEMORY_PAGE = 50;
const memoryView = { route: null, listHash: MEMORY_ROUTE, items: null, cursor: null, key: "", error: "", detail: null, detailError: "", seq: 0 };
const memoryKindLabel = (kind) => tOr(`memory.kind.${kind}`, kind);
const isMemoryId = (id) => /^mem_[0-9a-f]+$/.test(id);

function memoryHash({ project = "", status = "", kind = "", id = "" } = {}) {
  if (id) return `${MEMORY_ROUTE}/${encodeURIComponent(id)}`;
  const qs = new URLSearchParams();
  if (project) qs.set("project", project);
  if (status && status !== "active") qs.set("status", status);
  if (kind) qs.set("kind", kind);
  const q = qs.toString();
  return q ? `${MEMORY_ROUTE}?${q}` : MEMORY_ROUTE;
}

// Memory route of `hash` ({id, project, status, kind}; id "" = the list) or null.
function parseMemoryRoute(hash) {
  const [path, query = ""] = hash.split("?");
  if (path !== MEMORY_ROUTE && !path.startsWith(`${MEMORY_ROUTE}/`)) return null;
  const qs = new URLSearchParams(query);
  let id = "";
  try {
    id = decodeURIComponent(path.slice(MEMORY_ROUTE.length + 1));
  } catch {
    id = "";
  }
  const status = MEMORY_STATUSES.includes(qs.get("status")) ? qs.get("status") : "active";
  const kind = MEMORY_KINDS.includes(qs.get("kind")) ? qs.get("kind") : "";
  return { id, project: qs.get("project") || "", status, kind };
}

function loadMemoryRoute(r) {
  if (r.id) {
    void loadMemoryDetail(r.id);
  } else {
    memoryView.listHash = location.hash;
    void loadMemoryList(true);
  }
}

// The list of the current filter; `reset` starts at the first page, else the next page is appended.
async function loadMemoryList(reset) {
  const r = memoryView.route;
  const key = `${r.project}|${r.status}|${r.kind}`;
  if (reset || memoryView.key !== key) Object.assign(memoryView, { items: null, cursor: null, key, error: "" });
  renderMemory();
  const qs = new URLSearchParams({ status: r.status, limit: String(MEMORY_PAGE) });
  if (r.project) qs.set("project", r.project);
  if (r.kind) qs.set("kind", r.kind);
  if (memoryView.cursor) qs.set("cursor", memoryView.cursor);
  try {
    const data = await api(`${MEMORY_API}?${qs}`);
    if (memoryView.key !== key) return; // the filter changed meanwhile
    memoryView.items = (memoryView.items || []).concat(data.items || []);
    memoryView.cursor = data.next_cursor || null;
  } catch (e) {
    memoryView.error = e.detail || e.message;
  }
  renderMemory();
}

async function loadMemoryDetail(id) {
  Object.assign(memoryView, { detail: null, detailError: "" });
  const seq = ++memoryView.seq;
  renderMemory();
  try {
    if (!isMemoryId(id)) throw new Error(t("memory.badId", { id }));
    const data = await api(`${MEMORY_API}/${encodeURIComponent(id)}`);
    if (seq === memoryView.seq) memoryView.detail = data;
  } catch (e) {
    if (seq === memoryView.seq) memoryView.detailError = e.detail || e.message;
  }
  if (seq === memoryView.seq) renderMemory();
}

function renderMemory() {
  const r = memoryView.route;
  if (!r) return;
  $("#memory").innerHTML = r.id ? memoryDetailPageHtml() : memoryListPageHtml(r);
}

function memoryListPageHtml(r) {
  const names = new Set(state.projects.filter((p) => !p.error).map((p) => p.name));
  if (r.project) names.add(r.project);
  const all = [["", t("inbox.all")]];
  const head = `<div class="inboxhead"><h2>${esc(t("memory.title"))}</h2><p class="inboxdim">${esc(t("memory.intro"))}</p></div>
    <div class="histfilters inboxfilters">
      ${inboxSelect("memory-status", t("inbox.filter.status"), r.status, MEMORY_STATUSES.map((s) => [s, t(`memory.status.${s}`)]))}
      ${inboxSelect("memory-project", t("inbox.filter.project"), r.project, all.concat([...names].sort(byText).map((n) => [n, n])))}
      ${inboxSelect("memory-kind", t("inbox.filter.kind"), r.kind, all.concat(MEMORY_KINDS.map((k) => [k, memoryKindLabel(k)])))}
    </div>`;
  let body;
  if (memoryView.error) body = `<div class="proposal-err">${esc(memoryView.error)}</div>`;
  else if (memoryView.items === null) body = `<div class="histempty">${esc(t("inbox.loading"))}</div>`;
  else if (!memoryView.items.length) body = `<div class="histempty">${esc(t("memory.empty"))}</div>`;
  else {
    const rows = memoryView.items.map((m) => {
      const href = memoryHash({ id: m.memory_id });
      return `<tr class="inboxrow memoryrow" data-act="memory-open" data-href="${esc(href)}">
        <td><a class="inboxkind memkind ${esc(m.kind)}" href="${esc(href)}">${esc(memoryKindLabel(m.kind))}</a></td>
        <td>${esc(m.project || t("inbox.global"))}</td>
        <td class="inboxwhat memtitle">${esc(m.title)}</td>
        <td>v${esc(m.version)}</td>
        <td>${badge(t(`memory.status.${m.status}`), `mem${m.status}`)}</td>
        <td class="inboxby">${esc(m.approved_by)}</td>
        <td class="inboxage">${esc(fmtDateTime(m.created_at))}</td>
      </tr>`;
    }).join("");
    const cols = ["kind", "project", "title", "version", "status", "approvedBy", "updated"];
    body = `<table class="inboxtable memorytable"><thead><tr>${cols.map((c) => `<th>${esc(t(`memory.col.${c}`))}</th>`).join("")}</tr></thead>
      <tbody>${rows}</tbody></table>${memoryView.cursor ? `<button class="ghost" data-act="memory-more">${esc(t("inbox.more"))}</button>` : ""}`;
  }
  return `${head}<div id="memory-rows">${body}</div>`;
}

// One version's content: kind, title, body, scope bindings, tags and valid_until — all of it data, escaped.
// A project memory without scope bindings covers the whole project; a global memory (no project) covers every project.
function memoryContentHtml(v, project) {
  const scopes = (v.scopes || []).map((s) => `<code>${esc(s.value ? `${s.type}: ${s.value}` : s.type)}</code>`).join(" ");
  const tags = (v.tags || []).map((tag) => badge(tag, "memtag")).join(" ");
  const fallback = project ? t("memory.wholeProject") : t("memory.everyProject");
  return `<div class="memcontent">
      <div class="memhead">${badge(memoryKindLabel(v.kind), `memkind ${esc(v.kind)}`)} <span class="memtitle">${esc(v.title)}</span></div>
      <pre class="membody">${esc(v.body)}</pre>
      ${apprRow(t("memory.scopes"), scopes || `<span class="inboxdim">${esc(fallback)}</span>`)}
      ${tags ? apprRow(t("memory.tags"), tags) : ""}
      ${v.valid_until ? apprRow(t("memory.validUntil"), esc(v.valid_until)) : ""}
    </div>`;
}

function memoryDetailPageHtml() {
  const back = `<a class="inboxback" href="${esc(memoryView.listHash)}">← ${esc(t("memory.back"))}</a>`;
  if (memoryView.detailError) return `<div class="inboxdetail">${back}<div class="proposal-err">${esc(memoryView.detailError)}</div></div>`;
  const d = memoryView.detail;
  if (!d) return `<div class="inboxdetail">${back}<div class="histempty">${esc(t("inbox.loading"))}</div></div>`;
  const m = d.memory;
  const reqLink = (id) => (id ? `<a href="${esc(inboxHash({ id }))}">${esc(id)}</a>` : "—");
  const history = d.history.map((v) => `<details class="memversion" data-version="${esc(v.version)}"${v.version === m.version ? " open" : ""}>
      <summary>v${esc(v.version)} ${badge(t(`memory.status.${v.status}`), `mem${v.status}`)} · ${esc(fmtDateTime(v.created_at))} · ${esc(t("memory.approvedByShort", { by: v.approved_by }))}</summary>
      ${memoryContentHtml(v, m.project)}
      ${apprRow(t("memory.createdBy"), esc(v.created_by))}
      ${apprRow(t("memory.request"), reqLink(v.request_id))}
      ${v.source_run_id ? apprRow(t("memory.sourceRun"), `<code>${esc(v.source_run_id)}</code>`) : ""}
      ${v.expired_at ? apprRow(t("memory.expiredAt"), `${esc(fmtDateTime(v.expired_at))} · ${esc(v.expired_by || "")} · ${reqLink(v.expire_request_id)}`) : ""}
      ${apprRow(t("memory.contentHash"), `<code>${esc(v.content_hash.slice(0, 16))}</code>`)}
    </details>`).join("");
  const open = d.open_requests.length
    ? `<div class="runapproval memopen"><div class="appr-title">${esc(t("memory.openRequests"))}</div>
        ${d.open_requests.map((q) => `<div><a href="${esc(inboxHash({ id: q.id }))}">${esc(q.summary)}</a> <span class="inboxdim">(${esc(q.requested_by)})</span></div>`).join("")}</div>` : "";
  return `<div class="inboxdetail">${back}
    <h2>${esc(t("memory.detailTitle"))} · ${esc(m.project || t("inbox.global"))}</h2>
    <div class="runmeta">${esc(m.memory_id)} · v${esc(m.version)} · ${badge(t(`memory.status.${m.status}`), `mem${m.status}`)}</div>
    <p class="inboxdim">${esc(t("memory.writeHint"))}</p>
    ${open}
    <h3 class="memhisthead">${esc(t("memory.history"))}</h3>${history}</div>`;
}

function onMemoryClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  switch (el.dataset.act) {
    case "memory-open": location.hash = el.dataset.href; break;
    case "memory-more": void loadMemoryList(false); break;
  }
}

function onMemoryChange(e) {
  if (["memory-project", "memory-status", "memory-kind"].includes(e.target.id)) {
    location.hash = memoryHash({ project: $("#memory-project").value, status: $("#memory-status").value, kind: $("#memory-kind").value });
  }
}

// Exhausted retry chains ("shelved", ADR 0036, decision 6): like
// approvals — badge with count, expandable list with class, last error,
// attempt count and the actions *retry now* (exhausted → immediate run)
// and *discard* (chain dismissed).
function shelvedBadge(p) {
  const n = (p.shelved || []).length;
  if (!n) return "";
  return `<span class="shelvedbadge" title="${esc(t("shelved.badgeTitle", { n }))}"
      data-act="toggle-shelved" data-name="${esc(p.name)}">📦 ${n}</span>`;
}

function shelvedList(p) {
  const sh = p.shelved || [];
  if (!sh.length || state.openShelved !== p.name) return "";
  return `<div class="shelvedlist">` + sh.map((c) => {
    const kind = FAILURE_KINDS.includes(c.failure_kind) ? c.failure_kind : (c.failure_kind || "unknown");
    const attempt = c.attempt != null ? esc(t("shelved.attempt", { n: c.attempt })) : "";
    return `<div class="shelvedline">
      <span class="shelvedloop">${esc(c.loop)}</span>
      ${kindBadgeHtml(kind)}
      <span class="shelvedmeta">${esc(c.trigger_key)}${attempt}</span>
      <span class="shelvederr" title="${esc(c.error)}">${esc(c.error)}</span>
      <span class="shelvedactions">
        <button class="run" title="${esc(t("shelved.retryTitle"))}"
          data-act="shelved-retry" data-name="${esc(p.name)}" data-loop="${esc(c.loop)}" data-key="${esc(c.trigger_key)}">${esc(t("shelved.retry"))}</button>
        <button class="ghost" title="${esc(t("shelved.dismissTitle"))}"
          data-act="shelved-dismiss" data-name="${esc(p.name)}" data-loop="${esc(c.loop)}" data-key="${esc(c.trigger_key)}">${esc(t("shelved.dismiss"))}</button>
      </span>
    </div>`;
  }).join("") + `</div>`;
}

function toggleShelved(name) {
  state.openShelved = state.openShelved === name ? null : name;
  renderProjects();
}

async function shelvedAction(project, loop, triggerKey, action) {
  const label = t(`shelved.action.${action}`);
  if (!confirm(t("shelved.confirm", { loop, triggerKey, action: label }))) return;
  try {
    await api(`/api/retry-chains/${action === "retry" ? "retry-now" : "dismiss"}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project, loop, trigger_key: triggerKey }),
    });
  } catch (e) {
    alert(t("shelved.failed", { error: e.message }));
  }
  void refresh({ force: true });
}

// Pause/Disable (ADR 0019): badge + buttons per project/loop.
function stateBadge(st) {
  if (!st || st.state === "active") return "";
  const until = st.until ? esc(t("state.until", { until: fmtDateTime(st.until) })) : "";
  return ` <span class="statebadge ${esc(st.state)}">${esc(stateLabel(st.state))}${until}</span>`;
}

// Degraded polling trigger (e.g. expired GitHub token, 401/403): the project
// keeps running but its on_issue/on_pr triggers are blind.
function degradedBadge(p) {
  if (!p.degraded) return "";
  const detail = (p.trigger_health || []).map((h) => `${h.trigger} ${h.repo} HTTP ${h.status}`).join(", ");
  return ` <span class="statebadge degraded" title="${esc(detail)}">${esc(t("health.degraded"))}</span>`;
}

// State buttons (pause/resume/disable): values in data-*, action via delegation
// (onDetailClick resp. onGraphCtxClick — the latter closes the menu first).
function stateButtons(project, loop, st) {
  const cur = (st && st.state) || "active";
  const btn = (to, label) => cur === to ? "" :
    `<button class="ghost" data-act="set-state" data-to="${to}" data-name="${esc(project)}"${loop ? ` data-loop="${esc(loop)}"` : ""}>${label}</button>`;
  return btn("active", t("state.resume")) + btn("paused", t("state.pause")) + btn("disabled", t("state.disable"));
}

// Hint on the locked ▶ run: where to lift the effective `disabled` state.
// A disabled project overrides the loop state (pause.effective_state)
// — then the loop card has no matching resume button, only the header does.
function runLockReason(p) {
  return (p.state || {}).state === "disabled" ? t("state.lockProject") : t("state.lockLoop");
}

async function setRunState(project, loop, to) {
  let until;
  if (to !== "active") {
    until = prompt(t("state.promptUntil"), "") || undefined;
  }
  try {
    await api(`/api/projects/${encodeURIComponent(project)}/state`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ loop: loop || undefined, state: to, until }),
    });
    await refresh({ force: true });
  } catch (e) {
    alert(t("state.changeFailed", { error: e.message }));
  }
}

// Close what is open on the project page. Flow mode goes with its URL: the flow route names the old project.
function resetDetailState() {
  if (state.flowOpen) {
    closeFlow();
    history.replaceState(null, "", "#/");
  }
  state.openLoop = null;
  state.graphOpen = null;
  state.flowOpen = null;
  state.detailTab = "list";
  state.specOpen = false;
}

// A click on the selected project in the sidebar: back to the page without a project.
function deselectProject() {
  resetDetailState();
  state.selected = null;
  ++detailRenderSeq; // a loop spec still loading must not write into the page
  renderProjects();
  $("#detail").innerHTML = `<div id="placeholder" class="placeholder" data-i18n="placeholder.selectProject">${esc(t("placeholder.selectProject"))}</div>`;
}

function selectProject(name) {
  if (state.selected !== name) resetDetailState();
  state.selected = name;
  renderProjects();
  renderDetail(name);
  void prefetchLoopSpecs(name);
}

// Loads the complete spec and fills loopSpecCache so loop specs can be opened
// (without their own fetch) immediately. Important: the auto-refresh must
// restore the open spec *synchronously* — its own fetch per
// re-render would keep getting aborted under parallel renders.
async function prefetchLoopSpecs(name) {
  try {
    const spec = await api(`/api/projects/${encodeURIComponent(name)}/spec`);
    for (const [loopName, ldef] of Object.entries(spec.loops || {})) {
      loopSpecCache[name + "/" + loopName] = renderLoopSpec(ldef);
    }
  } catch (e) { /* ignore */ }
}

// Model outcome statistics table (issue #939), sorted client-side by any column.
const MODEL_STATS_COLUMNS = [
  { key: "loop", text: (r) => r.loop, sort: (r) => r.loop },
  { key: "backend", text: (r) => r.backend, sort: (r) => r.backend },
  { key: "model", text: (r) => r.model, sort: (r) => r.model },
  { key: "runs", text: (r) => r.runs, sort: (r) => r.runs },
  { key: "passed", text: (r) => r.passed, sort: (r) => r.passed },
  { key: "passRate", text: (r) => (r.pass_rate === null ? "—" : `${Math.round(r.pass_rate * 100)} %`), sort: (r) => r.pass_rate },
  { key: "env", text: (r) => r.environment_failures, sort: (r) => r.environment_failures },
  { key: "transient", text: (r) => r.transient_failures, sort: (r) => r.transient_failures },
  { key: "failures", text: (r) => Object.entries(r.failures_by_step).flatMap(([s, ks]) => Object.entries(ks).map(([k, n]) => `${s}:${k}=${n}`)).join(", ") || "—", sort: (r) => Object.values(r.failures_by_step).reduce((n, ks) => n + Object.values(ks).reduce((a, b) => a + b, 0), 0) },
  { key: "reviewRounds", text: (r) => fmtRounds(r.review_rounds, r.review_rounds_avg), sort: (r) => r.review_rounds_avg },
  { key: "reviewers", text: (r) => (r.reviewers || []).map((v) => `${v.backend}/${v.model} (${v.review_rounds})`).join(", ") || "—", sort: (r) => (r.reviewers || []).reduce((n, v) => n + v.review_rounds, 0) },
  { key: "fixRounds", text: (r) => fmtRounds(r.fix_rounds, r.fix_rounds_avg), sort: (r) => r.fix_rounds_avg },
  { key: "costPerRun", text: (r) => fmtMetricUsd(r.cost_usd_per_run), sort: (r) => r.cost_usd_per_run },
  { key: "costPerPassed", text: (r) => fmtMetricUsd(r.cost_usd_per_passed_run), sort: (r) => r.cost_usd_per_passed_run },
  { key: "tokensPerRun", text: (r) => fmtMetricNum(r.tokens_per_run), sort: (r) => r.tokens_per_run },
  { key: "tokensPerPassed", text: (r) => fmtMetricNum(r.tokens_per_passed_run), sort: (r) => r.tokens_per_passed_run },
  { key: "builderDur", text: (r) => fmtPercentiles(r.builder_duration_s), sort: (r) => r.builder_duration_s.median },
  { key: "runDur", text: (r) => fmtPercentiles(r.run_duration_s), sort: (r) => r.run_duration_s.median },
];
const MODEL_STATS_REFRESH_MS = 60000;
const modelStatsState = { project: "", rows: [], error: "", sort: "runs", desc: true, since: "", loadedAt: 0, seq: 0 };

const fmtRounds = (total, avg) => (total ? `${total} (${avg === null ? "—" : avg.toFixed(2)})` : "0");
const fmtMetricNum = (n) => (n === null || n === undefined ? "—" : fmtTokens(Math.round(n)));
const fmtMetricUsd = (n) => (n === null || n === undefined ? "—" : `$${n.toFixed(4)}`);
const fmtPercentiles = (d) => (d.median === null ? "—" : `${d.median.toFixed(1)} / ${d.p95.toFixed(1)} s`);

function restoreStatsScroll(el, left) {
  const wrap = el.querySelector(".tablewrap");
  if (wrap) wrap.scrollLeft = left;
}

function renderModelStats() {
  const el = $("#modelstats");
  if (!el) return;
  const left = el.querySelector(".tablewrap")?.scrollLeft || 0;
  const active = el.contains(document.activeElement) ? document.activeElement : null;
  const activeId = active?.id || "";
  const activeSort = active?.dataset?.msSort || "";
  const s = modelStatsState;
  const col = MODEL_STATS_COLUMNS.find((c) => c.key === s.sort) || MODEL_STATS_COLUMNS[0];
  const rows = [...s.rows].sort((a, b) => {
    const av = col.sort(a);
    const bv = col.sort(b);
    const cmp = typeof av === "string" ? av.localeCompare(String(bv)) : (av ?? -1) - (bv ?? -1);
    return s.desc ? -cmp : cmp;
  });
  const head = MODEL_STATS_COLUMNS.map((c) => `<th><button class="ghost" data-ms-sort="${esc(c.key)}">${esc(t(`modelStats.${c.key}`))}${c.key === s.sort ? (s.desc ? " ▾" : " ▴") : ""}</button></th>`).join("");
  const body = rows.map((r) => `<tr>${MODEL_STATS_COLUMNS.map((c) => `<td>${esc(String(c.text(r)))}</td>`).join("")}</tr>`).join("");
  el.innerHTML = `<h2 class="sectionhead">${esc(t("modelStats.title"))}</h2>
    <div class="histfilters"><label>${esc(t("modelStats.since"))} <input id="ms-since" type="date" value="${esc(s.since)}"></label></div>
    ${s.error ? `<div class="proposal-err">${esc(s.error)}</div>` : ""}
    <div class="tablewrap"><table class="conntable"><thead><tr>${head}</tr></thead>
    <tbody>${body || `<tr><td colspan="${MODEL_STATS_COLUMNS.length}">${esc(t("modelStats.empty"))}</td></tr>`}</tbody></table></div>`;
  restoreStatsScroll(el, left);
  if (activeId) document.getElementById(activeId)?.focus();
  else if (activeSort) el.querySelector(`[data-ms-sort="${activeSort}"]`)?.focus({ preventScroll: true });
}

async function loadModelStats(name) {
  const seq = ++modelStatsState.seq;
  const since = modelStatsState.since;
  const query = since ? `?since=${encodeURIComponent(since)}` : "";
  modelStatsState.loadedAt = Date.now();
  try {
    const data = await api(`/api/projects/${encodeURIComponent(name)}/model-stats${query}`);
    if (modelStatsState.project !== name || modelStatsState.seq !== seq) return;
    modelStatsState.rows = data.rows || [];
    modelStatsState.error = "";
  } catch (e) {
    if (modelStatsState.project !== name || modelStatsState.seq !== seq) return;
    modelStatsState.rows = [];
    modelStatsState.error = e.detail || e.message;
  }
  modelStatsState.loadedAt = Date.now();
  renderModelStats();
}

// Tabs of the project page. "list" (runs and loops), "setup" and "models" are kept in state.detailTab; the spec graph
// and the flow map (#/flow/<project>, flowmap.js) have a state of their own.
const DETAIL_TABS = ["list", "setup", "models", "graph", "flow"];

function detailMode(name) {
  if (state.flowOpen === name) return "flow";
  if (state.graphOpen === name) return "graph";
  return state.detailTab;
}

// Something the user has open that an auto-refresh render would close or scroll back.
function detailInUse() {
  return Boolean(state.openLoop || state.graphOpen || state.flowOpen || state.specOpen || $("#detail details.menu[open]"));
}

// "⋯" menu for the actions that are not needed at a glance.
function actionMenu(label, itemsHtml) {
  return `<details class="menu"><summary class="ghost" title="${esc(label)}" aria-label="${esc(label)}">⋯</summary><div class="menuitems">${itemsHtml}</div></details>`;
}

function closeMenus(except) {
  document.querySelectorAll("details.menu[open]").forEach((m) => { if (m !== except) m.open = false; });
}

function detailHeadHtml(p, mode) {
  const tab = (m) =>
    `<button class="${m === mode ? "active" : ""}" data-act="view-mode" data-mode="${m}" data-name="${esc(p.name)}" aria-pressed="${m === mode}"${m === "flow" ? ` title="${esc(t("detail.flowTitle"))}"` : ""}>${esc(t(`detail.${m}`))}</button>`;
  const waiting = (p.pending_approvals || []).length;
  const need = waiting && mode === "list"
    ? `<a class="needbar" href="${esc(inboxHash({ project: p.name, kind: "" }))}"><b>${esc(t("detail.waiting", { n: waiting }))}</b><span>${esc(t("run.decideInInbox"))} →</span></a>`
    : "";
  return `<div class="detailhead">
      <div>
        <h1>${esc(p.name)}${stateBadge(p.state)}</h1>
        <div class="detailsub">${esc(p.description)}<span data-project-repo="${esc(p.name)}">${projectRepoHtml(p.name)}</span></div>
      </div>
      ${actionMenu(t("detail.more"), stateButtons(p.name, null, p.state))}
    </div>
    <div class="detailtabs" role="group" aria-label="${esc(t("detail.viewMode"))}">${DETAIL_TABS.map(tab).join("")}</div>${need}`;
}

function detailBodyHtml(p, mode) {
  switch (mode) {
    case "setup":
      return `<div id="project-overview" class="projectoverview" data-project="${esc(p.name)}">${overviewOr(p.name, projectOverviewHtml)}</div>
        <button class="ghost" data-act="toggle-spec" data-name="${esc(p.name)}">${esc(t("detail.spec"))}</button>
        <div id="specview" class="specview hidden"></div>`;
    case "models":
      return `<div id="modelstats" class="modelstats"></div>`;
    case "flow":
      return `<div id="flowhost" class="flowhost"></div>`;
    case "graph":
      return `<div id="graphview" class="graphview cardcanvas">
          <div id="graphcanvas" class="graphcanvas"></div>
          <div id="graphnode" class="graphnode hidden" role="dialog" aria-labelledby="graphnode-title"></div>
          <div id="graphbar" class="graphbar hidden" role="status">
            <span class="graphnode-dirty">${esc(t("graph.dirty"))}</span>
            <span class="graphnode-err" id="graphbar-err"></span>
            <button class="ghost" title="${esc(t("graph.discardTitle"))}" data-act="graph-discard">${esc(t("graph.discard"))}</button>
            <button class="run" data-act="graph-save">${esc(t("graph.save"))}</button>
          </div>
        </div>`;
    default:
      return "";
  }
}

// One loop as a compact row; a click expands its spec (steps, triggers, settings).
function loopRowHtml(p, l) {
  const disabled = l.effective_state === "disabled";
  const status = l.last ? runStatusKey(l.last) : "";
  const last = l.last
    ? `${badge(statusLabel(status), status)}${kindBadge(l.last)}${verdictBadge(l.last)}<span class="looptime">${esc(fmtDateTime(l.last.finished))}</span>`
    : `<span class="looptime">${esc(t("detail.neverRun"))}</span>`;
  const run = disabled
    ? `<span class="runlock" title="${esc(runLockReason(p))}" data-stop><button class="run quiet" disabled>${esc(t("detail.run"))}</button></span>`
    : `<button class="run quiet" data-act="start-run" data-name="${esc(p.name)}" data-loop="${esc(l.name)}">${esc(t("detail.run"))}</button>`;
  return `
      <div class="loop ${disabled ? "disabled" : ""}" id="loop-${esc(l.name)}" data-act="toggle-loop-spec" data-name="${esc(p.name)}" data-loop="${esc(l.name)}" title="${esc(t("detail.loopSpecHint"))}">
        <div class="looprow">
          <div class="loopmain">
            <h3>${esc(l.name)}${stateBadge({ state: l.effective_state, until: l.effective_until })}<span class="looptrig">${esc(l.triggers.join(" · "))}</span></h3>
            <div class="ldesc">${esc(l.description)}</div>
          </div>
          <div class="looplast">${last}</div>
          ${run}
          ${actionMenu(t("detail.more"), stateButtons(p.name, l.name, l.state))}
        </div>
        <div class="loopspec hidden" id="loopspec-${esc(l.name)}"></div>
      </div>`;
}

// Detail view = re-rendered header and tab content (#detail-main), run history (#histview) and loops (#detail-loops).
// The history is only rebuilt on project switch, so that auto-refresh renders neither discard the filter focus nor
// the loaded pages; the other tabs hide it.
function renderDetail(name) {
  ++detailRenderSeq;
  const p = state.projects.find((x) => x.name === name);
  const el = $("#detail");
  if (!p || p.error) { el.innerHTML = `<div class="placeholder">${esc(p ? p.error : t("detail.notFound"))}</div>`; return; }
  const sameProject = Boolean($("#detail-main") && $("#histview")?.dataset.project === name);
  const mode = detailMode(name);
  const oldStats = mode === "models" && sameProject && modelStatsState.project === name ? $("#modelstats") : null;
  const statsLeft = oldStats?.querySelector(".tablewrap")?.scrollLeft || 0; // lost while the node is detached
  const statsFocus = oldStats?.contains(document.activeElement)
    ? { id: document.activeElement.id || "", sort: document.activeElement.dataset?.msSort || "" }
    : null;
  if (!sameProject) {
    el.innerHTML = `<div id="detail-main"></div><div id="histview" class="histview"></div><div id="detail-loops"></div>`;
    openHistory(name);
  }
  const graphMode = mode === "graph";
  const flowMode = mode === "flow";
  $("#detail-main").innerHTML = detailHeadHtml(p, mode) + detailBodyHtml(p, mode);
  $("#histview").classList.toggle("hidden", mode !== "list");
  $("#detail-loops").innerHTML = mode === "list"
    ? `<h2 class="sectionhead">${esc(t("detail.loops"))}</h2>${p.loops.map((l) => loopRowHtml(p, l)).join("")}`
    : "";
  ensureProjectOverview(name);
  // Keep the model stats table (and its focus/filter state) across auto-refresh renders.
  if (oldStats) {
    const slot = $("#modelstats");
    if (slot) slot.replaceWith(oldStats);
    restoreStatsScroll(oldStats, statsLeft);
    if (statsFocus?.id) document.getElementById(statsFocus.id)?.focus();
    else if (statsFocus?.sort) oldStats.querySelector(`[data-ms-sort="${statsFocus.sort}"]`)?.focus({ preventScroll: true });
  }
  // Restore the kept-open loop spec after a re-render (auto-refresh).
  if (state.openLoop) void openLoopSpec(name, state.openLoop);
  if (state.specOpen && mode === "setup") void showSpec(name);
  // Restore the open graph after a (forced) re-render
  // (from graphDrafts — no own fetch, so parallel renders don't race).
  if (graphMode) void loadGraph(name);
  if (flowMode) renderFlow();
  // Graph card: delegated input handler (field change → draft update).
  // #graphnode is re-created on every renderDetail → exactly one listener.
  const gn = $("#graphnode");
  if (gn) gn.addEventListener("input", graphNodeInput);
  const projectChanged = modelStatsState.project !== name;
  if (projectChanged) {
    modelStatsState.project = name;
    modelStatsState.rows = [];
    modelStatsState.error = "";
    modelStatsState.sort = "runs";
    modelStatsState.desc = true;
    modelStatsState.since = "";
    modelStatsState.loadedAt = 0;
    modelStatsState.seq++;
  }
  if (mode !== "models") return;
  if (projectChanged || !oldStats) {
    renderModelStats();
    const ms = $("#modelstats");
    if (ms) {
      ms.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-ms-sort]");
        if (!btn) return;
        const key = btn.dataset.msSort;
        if (modelStatsState.sort === key) modelStatsState.desc = !modelStatsState.desc;
        else { modelStatsState.sort = key; modelStatsState.desc = true; }
        renderModelStats();
      });
      ms.addEventListener("change", (e) => {
        if (e.target.id !== "ms-since") return;
        modelStatsState.since = e.target.value;
        modelStatsState.loadedAt = 0;
        void loadModelStats(name);
      });
    }
  }
  if (projectChanged || Date.now() - modelStatsState.loadedAt > MODEL_STATS_REFRESH_MS) void loadModelStats(name);
}

