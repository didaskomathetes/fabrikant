// Start page (#/) and the project routes (#/project/<name>). Loaded after history.js, shares its globals.
// ---- Routes: the URL names the project, its tab and the open run, so all three survive a reload and can be linked ----
const PROJECT_ROUTE = "#/project";
const START_ROUTE = "#/";

function projectHash({ project, tab = "", run = "" }) {
  const qs = new URLSearchParams();
  if (tab && tab !== "list") qs.set("tab", tab);
  if (run) qs.set("run", run);
  const q = qs.toString();
  return `${PROJECT_ROUTE}/${encodeURIComponent(project)}${q ? `?${q}` : ""}`;
}

// {project, tab, run} of a project hash, else null. The flow map has a route of its own (flowmap.js).
function parseProjectRoute(hash) {
  const [path, query = ""] = hash.split("?");
  if (!path.startsWith(`${PROJECT_ROUTE}/`)) return null;
  let project = "";
  try {
    project = decodeURIComponent(path.slice(PROJECT_ROUTE.length + 1));
  } catch {
    return null;
  }
  if (!project) return null;
  const qs = new URLSearchParams(query);
  const tab = DETAIL_TABS.includes(qs.get("tab")) && qs.get("tab") !== "flow" ? qs.get("tab") : "list";
  return { project, tab, run: qs.get("run") || "" };
}

// Show what the URL says. Without a route in the hash that is the start page.
function applyProjectRoute(route) {
  if (runPanelRec && runPanelRec.id !== route?.run) closeRun(); // "back" from a run closes it
  if (!route) {
    if (state.selected) deselectProject();
    renderStart();
    void loadStart();
    return;
  }
  if (state.selected !== route.project) selectProject(route.project);
  if (detailMode(route.project) !== route.tab) setViewMode(route.project, route.tab);
  if (route.run && runPanelRec?.id !== route.run) openRun(route.run, route.project);
}

// Write the page's state into the URL without a new history entry (tab switch, run modal). Other views (inbox, flow
// map, …) keep theirs: a run opened there is not part of the URL.
function syncProjectHash() {
  const route = parseProjectRoute(location.hash);
  if (!route || route.project !== state.selected) return;
  const run = runPanelRec?.project === state.selected ? runPanelRec.id : "";
  history.replaceState(null, "", projectHash({ project: state.selected, tab: detailMode(state.selected), run }));
}

// ---- Start page: what needs a decision, what runs, what failed and is still open, what comes next ----
const START_API = "/api/start";
const START_DECISIONS = 5;
const startView = { data: null, error: "", html: "" };

const startVisible = () => !state.selected && !$("#detail").classList.contains("hidden");

async function loadStart() {
  try {
    startView.data = await api(START_API);
    startView.error = "";
  } catch (e) {
    startView.error = e.detail || e.message;
  }
  renderStart();
}

function startRunRow(r) {
  const headline = runHeadline(r);
  const status = runStatusKey(r);
  const details = [esc(r.project), runDetailsHtml(r, headline)].filter(Boolean).join(" · ");
  return `<a class="startrow" href="${esc(projectHash({ project: r.project, run: r.id }))}" title="${esc(r.id)}">
      <span class="histline"><span class="histtitle">${esc(headline)}</span>${badge(statusLabel(status), status)}${kindBadge(r)}</span>
      <span class="histtime">${esc(fmtAge(r.finished || r.started))}</span>
      <span class="histmeta">${details}</span>
    </a>`;
}

function startPlannedRow(l) {
  return `<a class="startrow" href="${esc(projectHash({ project: l.project }))}">
      <span class="histtitle">${esc(l.loop)}</span><span class="histtime">${esc(fmtDateTime(l.next_due))}</span>
      <span class="histmeta">${esc(l.project)}</span>
    </a>`;
}

function startDecisionsHtml(items) {
  if (!items.length) return "";
  const rows = items.slice(0, START_DECISIONS).map((i) => `
    <a class="needrow" href="${esc(inboxHash({ id: i.id, project: i.project || "" }))}">
      <b>${esc(i.summary)}</b><span>${esc(t("start.view"))} →</span>
      <small>${esc([i.project || t("inbox.global"), inboxKindLabel(i.kind), fmtAge(i.requested_at)].filter(Boolean).join(" · "))}</small>
    </a>`).join("");
  const rest = items.length - START_DECISIONS;
  return `<div class="needlist">${rows}${rest > 0 ? `<a class="needrow" href="${INBOX_ROUTE}"><span>${esc(t("start.moreDecisions", { n: rest }))} →</span></a>` : ""}</div>`;
}

function startSection(key, rows, vars) {
  return `<section><h2 class="sectionhead">${esc(t(`start.${key}`))}</h2><div class="startlist">${rows.join("") || `<div class="histempty">${esc(t(`start.${key}Empty`, vars))}</div>`}</div></section>`;
}

function renderStart() {
  if (!startVisible()) return;
  const d = startView.data;
  const items = (inbox.items || []).filter((i) => !inbox.decided.has(i.id));
  const title = inbox.items === null ? t("start.title")
    : items.length === 1 ? t("start.oneDecision") : items.length ? t("start.decisions", { n: items.length }) : t("start.noDecisions");
  const sections = d ? `<div class="startgrid">
      <div>${startSection("active", d.active.map(startRunRow))}${startSection("failed", d.failed.map(startRunRow), { n: d.window_days })}</div>
      <div>${startSection("planned", d.planned.map(startPlannedRow))}${startSection("finished", d.finished.map(startRunRow), { n: d.window_days })}</div>
    </div>` : "";
  const html = `<div class="detailhead"><h1>${esc(title)}</h1></div>${startDecisionsHtml(items)}
    ${startView.error ? `<div class="runerr">✖ ${esc(startView.error)}</div>` : ""}${sections}`;
  const el = $("#startpage");
  if (el && html === startView.html) return; // unchanged: keep focus, selection and scroll position
  startView.html = html;
  if (el) el.innerHTML = html;
  else $("#detail").innerHTML = `<div id="startpage">${html}</div>`;
}
