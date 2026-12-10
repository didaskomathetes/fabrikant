// fabrikant UI — vanilla JS, no build
const $ = (s) => document.querySelector(s);
let state = { projects: [], selected: null, runTimer: null, openLoop: null, graphOpen: null, openShelved: null, schedOpen: false, schedTimer: null };
// Last loaded run record of the open panel — basis for the log toggle
// (formatted view ↔ raw log) and for the refresh after approve/reject.
let runPanelRec = null;
// Re-render guard: counts renderDetail calls. Stale (outdated) renders
// must no longer overwrite the detail view, otherwise a parallel
// auto-refresh would discard a just-opened loop spec.
let detailRenderSeq = 0;

// Auth (ADR 0030): mode "local" → session cookie + CSRF header on write requests.
const auth = { mode: "none", user: null, role: null, csrf: "" };

// ---- i18n (ADR 0049): de/en message catalogs, no framework, no build ----
// Translates ONLY the UI chrome strings. User content (specs, prompts, logs,
// chat answers, run records) stays in the language it was created in.
// Language choice: localStorage > browser language > Fallback "en".
const I18N_LANGS = ["de", "en"];
const I18N_DEFAULT = "en";
const I18N_STORAGE_KEY = "fabrikant.lang";
const i18n = { lang: I18N_DEFAULT, catalogs: {}, ready: false };

// t(key, vars): translation with {placeholders}; fallback en → the key itself.
function t(key, vars) {
  let s = i18n.catalogs[i18n.lang]?.[key] ?? i18n.catalogs.en?.[key] ?? key;
  if (vars) for (const [k, v] of Object.entries(vars)) s = s.split(`{${k}}`).join(String(v));
  return s;
}

// tOr(key, fallback): the translation or — for open values (unknown trigger
// type, status, failure class) — the raw value instead of the catalog key.
function tOr(key, fallback) {
  return i18n.catalogs[i18n.lang]?.[key] ?? i18n.catalogs.en?.[key] ?? fallback;
}

// Locale for Intl (clock, date/time) — the chosen UI language.
function i18nLocale() {
  return i18n.lang;
}

// Format a date/time (ISO string) via Intl with the chosen locale.
// Invalid/empty input → unchanged (no UI strings, only raw data).
function fmtDateTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(i18nLocale(), {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

// Stored choice > browser language > Fallback "en".
function i18nResolve() {
  let lang = null;
  try { lang = localStorage.getItem(I18N_STORAGE_KEY); } catch (e) { /* private mode */ }
  if (!lang || !I18N_LANGS.includes(lang)) {
    const nav = (navigator.language || "").toLowerCase();
    lang = I18N_LANGS.includes(nav.slice(0, 2)) ? nav.slice(0, 2) : I18N_DEFAULT;
  }
  return lang;
}

async function i18nLoad() {
  i18n.catalogs = {};
  await Promise.all(I18N_LANGS.map(async (l) => {
    try { i18n.catalogs[l] = await (await fetch(`/i18n/${l}.json`)).json(); }
    catch (e) { i18n.catalogs[l] = {}; }
  }));
  i18n.ready = true;
}

// Render static elements (index.html) + dynamic views in the new language.
function i18nApply() {
  document.documentElement.lang = i18n.lang;
  document.title = t("app.title");
  document.querySelectorAll("[data-i18n]").forEach((el) => { el.textContent = t(el.dataset.i18n); });
  document.querySelectorAll("[data-i18n-ph]").forEach((el) => { el.placeholder = t(el.dataset.i18nPh); });
  document.querySelectorAll("[data-i18n-title]").forEach((el) => {
    el.title = t(el.dataset.i18nTitle);
    if (el.hasAttribute("aria-label")) el.setAttribute("aria-label", el.title); // controls named only by their title
  });
  $("#langtoggle").textContent = i18n.lang.toUpperCase();
  renderProjects();
  if (state.selected) {
    // Rebuild the history too (filter labels) — a language switch is a
    // deliberate action, a filter reset is acceptable.
    const hv = $("#histview");
    if (hv) delete hv.dataset.project;
    renderDetail(state.selected);
  }
  if (state.online !== undefined) setHealth(state.online);
  renderInboxCount();
  renderDashboard();
  if (inbox.route && inbox.route.id) renderInboxDetail();
  else if (inbox.route) renderInbox();
  if (memoryView.route) renderMemory();
  if (runPanelRec) {
    // Re-label status badge + actions; log/transcript tab (live stream,
    // content) stays untouched — only the overview gets re-rendered.
    const st = $("#runstatus").dataset.status;
    setRunStatus(st);
    renderRunActions(st);
    if (runTab === "overview") $("#runlog").innerHTML = formatRun(runPanelRec);
  }
}

function setLang(lang) {
  if (!I18N_LANGS.includes(lang) || lang === i18n.lang) return;
  i18n.lang = lang;
  try { localStorage.setItem(I18N_STORAGE_KEY, lang); } catch (e) { /* private mode */ }
  i18nApply();
}

// Toggle in the header (base view): de ↔ en.
function toggleLang() {
  setLang(i18n.lang === "de" ? "en" : "de");
}

async function api(path, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  if (auth.csrf && method !== "GET") {
    opts = { ...opts, headers: { ...opts.headers, "X-CSRF-Token": auth.csrf } };
  }
  const r = await fetch(path, opts);
  if (r.status === 401 && auth.mode !== "none") showLogin();
  if (!r.ok) {
    // Carry over the server's reason (`{"error": …}`) so messages can display it.
    const detail = await r.json().then((b) => (b && typeof b.error === "string" ? b.error : ""), () => "");
    const err = new Error(detail ? `${path} → ${r.status}: ${detail}` : `${path} → ${r.status}`);
    err.status = r.status; // e.g. 409 = optimistic lock (spec changed externally)
    err.detail = detail;
    throw err;
  }
  return r.json();
}

function applySession(s) {
  Object.assign(auth, { mode: s.mode, user: s.user, role: s.role, csrf: s.csrf || "" });
  const who = $("#whoami");
  who.classList.toggle("hidden", !auth.user);
  $("#whoami-name").textContent = auth.user ? `${auth.user} (${auth.role})` : "";
  $("#loginview").classList.toggle("hidden", sessionReady());
  $("#loginform").classList.toggle("hidden", auth.mode !== "local");
  $("#oidclogin").classList.toggle("hidden", auth.mode !== "oidc");
}

// No login needed (mode none) or already signed in.
function sessionReady() {
  return auth.mode === "none" || !!auth.user;
}

// OIDC: at most once per page load redirect automatically to the IdP (no redirect loop).
let oidcRedirected = false;

function showLogin() {
  applySession({ mode: auth.mode, user: null, role: null, csrf: "" });
  clearLlm(); // signed out: the previous user's model list must not stay visible
  // OIDC: no form, straight to the IdP (ADR 0046); on failure the callback shows an error page.
  if (auth.mode === "oidc" && !oidcRedirected) {
    oidcRedirected = true;
    location.assign("/api/login/oidc");
  }
}

async function initSession() {
  try {
    applySession(await (await fetch("/api/session")).json());
  } catch (e) {
    /* server offline — the health indicator shows that */
  }
  if (sessionReady()) {
    refresh();
    refreshLlm(); // here, not only at page load: after a login the chat's model list is readable only now
    applyRoute(); // also after a login: a deep link opened before it is loaded now
  } else {
    showLogin();
  }
}

async function doLogin(ev) {
  ev.preventDefault();
  const r = await fetch("/api/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user: $("#login-user").value, password: $("#login-pass").value }),
  });
  $("#login-error").textContent = r.ok ? "" : t("login.error");
  if (!r.ok) return;
  // Clear the password only once initSession has hidden the form: Chrome treats a login
  // form that disappears after a successful fetch as a submitted login and offers to save
  // what was typed; a form whose password is emptied while still visible looks abandoned.
  try {
    await initSession();
  } finally {
    $("#login-pass").value = "";
  }
}

async function doLogout() {
  await api("/api/logout", { method: "POST" }).catch(() => {});
  // OIDC: not straight back to the IdP — its SSO session would sign right back in.
  oidcRedirected = true;
  showLogin();
}

// HTML escape for text AND attribute values (including quotes). The UI uses
// no inline JS handlers anymore (issue #268): values live in data-* attributes,
// handlers are bound via addEventListener/delegation — there,
// entity-masked values are safe.
const ESC_MAP = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ESC_MAP[c]);
}

// ---- Delegated click handlers (issue #268): no inline JS, values in data-* ----
// The INNERMOST [data-act] parent of the click target wins — this replaces
// the former event.stopPropagation() calls (button in a clickable row).
// [data-stop] swallows clicks without action (e.g. the locked ▶ run in the
// clickable loop card).

// Project list: selection, approval/shelve badges, approval list, shelve actions.
function onProjectsClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  const d = el.dataset;
  switch (d.act) {
    case "select-project": selectProject(d.name); break;
    case "nav": break; // a link (badge → approvals inbox): the browser follows it
    case "toggle-shelved": toggleShelved(d.name); break;
    case "shelved-retry":
    case "shelved-dismiss":
      shelvedAction(d.name, d.loop, d.key, d.act === "shelved-retry" ? "retry" : "dismiss");
      break;
  }
}

// Detail view: header (spec/graph), loop cards, run buttons, state buttons
// and the graph editor (card + save bar).
function onDetailClick(e) {
  if (e.target.closest("[data-stop]")) return;
  const el = e.target.closest("[data-act]");
  if (!el || !el.closest("#detail-main")) return;
  const d = el.dataset;
  switch (d.act) {
    case "toggle-spec": toggleSpec(d.name); break;
    case "toggle-graph": toggleGraph(d.name); break;
    case "toggle-loop-spec": toggleLoopSpec(d.name, d.loop); break;
    case "start-run": startRun(d.name, d.loop); break;
    case "set-state": setRunState(d.name, d.loop || null, d.to); break;
    case "graph-save": graphDraftSave(); break;
    case "graph-discard": graphDraftDiscard(); break;
    case "close-card": closeGraphCard(); break;
    case "card-add-step": graphCardAddStep(); break;
    case "card-add-trigger": graphCardAddTrigger(); break;
    case "card-remove-loop": graphCardRemoveLoop(); break;
    case "card-move-step": graphCardMoveStep(parseInt(d.dir, 10)); break;
    case "card-remove-step": graphCardRemoveStep(); break;
    case "step-move": graphCardMoveStepInLoop(parseInt(d.idx, 10), parseInt(d.dir, 10)); break;
    case "step-remove": graphCardRemoveStepInLoop(parseInt(d.idx, 10)); break;
    case "trigger-remove": graphCardRemoveTriggerInLoop(parseInt(d.idx, 10)); break;
  }
}

// Context menu of the graph: closes before every action (replaces the former
// `before` argument of the state buttons). ctx-run/ctx-edit close themselves
// (they read graphCtxTarget, which hideGraphCtx() sets to null).
function onGraphCtxClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  const d = el.dataset;
  if (d.act === "ctx-run") graphCtxRun();
  else if (d.act === "ctx-edit") graphCtxEdit();
  else if (d.act === "set-state") { hideGraphCtx(); setRunState(d.name, d.loop || null, d.to); }
}

// Schedule panel: run now, one-time form (⏱ open, set, close)
// and pending (✕). Values in data-*.
function onSchedClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  const d = el.dataset;
  switch (d.act) {
    case "sched-run-now": startRun(d.project, d.loop); break;
    case "sched-ot-open": schedOtOpen(d.project, d.loop); break;
    case "sched-ot-cancel": schedOnetimeCancel(d.project, d.loop); break;
    case "sched-ot-submit": schedOnetimeSubmit(); break;
    case "sched-ot-close": schedOtClose(); break;
  }
}

// Enter/Escape in the one-time field (#sched-when is re-created on every open).
function onSchedKeydown(e) {
  if (e.target.id !== "sched-when") return;
  if (e.key === "Enter") schedOnetimeSubmit();
  else if (e.key === "Escape") schedOtClose();
}

function badge(text, cls) {
  return `<span class="badge ${cls || ""}">${esc(text)}</span>`;
}

// Failure class of failed runs/steps (ADR 0035); legacy records without the field = unknown.
// Mirror of runmodel.FAILED_RUN_STATUSES / FAILED_STEP_STATUSES (parity is checked by tests/test_web_constants.py).
const FAILED_RUN_STATUSES = ["error", "fail"];
const FAILED_STEP_STATUSES = ["error", "fail", "timeout"];
// Failure-class hints from the i18n catalog (keys `kind.<class>`).
const FAILURE_KINDS = ["interrupted", "transient", "environment", "outcome", "unknown"];
const kindHint = (kind) => tOr(`kind.${kind}`, kind);
const kindLabel = (kind) => tOr(`kind.label.${kind}`, kind);
const stateLabel = (st) => tOr(`state.label.${st}`, st);
// Failure-class badge (label + hint tooltip) for a class; unknown
// classes are shown raw (tOr fallback).
function kindBadgeHtml(kind) {
  return `<span class="badge kind ${esc(kind)}" title="${esc(t("kind.title", { kind: kindHint(kind) }))}">${esc(kindLabel(kind))}</span>`;
}
function kindBadge(rec, failedStatuses = FAILED_RUN_STATUSES) {
  if (!rec || !failedStatuses.includes(rec.status)) return "";
  const kind = FAILURE_KINDS.includes(rec.failure_kind) ? rec.failure_kind : "unknown";
  return kindBadgeHtml(kind);
}

// Verdict badge (business outcome, e.g. relay-audit `fail`) — independent of run status: a
// green run may have published a negative verdict. Run: verdict of the last step that
// reported one (mirror of runmodel.Run.verdict); step: its own.
const VERDICT_TONES = { pass: "good", done: "good", merged: "good", fail: "bad", blocked: "bad", removed: "bad" };
function runVerdict(rec) {
  if (!rec) return "";
  if (rec.verdict) return rec.verdict;
  const steps = Array.isArray(rec.steps) ? rec.steps : [];
  for (let i = steps.length - 1; i >= 0; i--) if (steps[i] && steps[i].verdict) return steps[i].verdict;
  return "";
}
function verdictBadge(rec) {
  const v = runVerdict(rec);
  if (!v) return "";
  const tone = VERDICT_TONES[v] || "neutral";
  return `<span class="badge verdict ${tone}" title="${esc(t("verdict.title"))}">${esc(t("verdict.label", { verdict: tOr(`verdict.value.${v}`, v) }))}</span>`;
}

// Health display; remember the state so a language switch can re-label it.
function setHealth(online) {
  state.online = online;
  $("#health").textContent = t(online ? "health.online" : "health.offline");
}

// opts.force: after an explicit user action (pause/resume) re-render the
// detail view in any case — the guards below apply only to the
// auto-refresh. renderDetail restores the open loop spec and history itself.
async function refresh(opts = {}) {
  try {
    state.projects = await api("/api/projects");
  } catch (e) {
    setHealth(false);
    return;
  }
  setHealth(true);
  renderProjects();
  refreshInbox();
  // Re-render the detail view only if no loop spec is open and no graph is open
  // — otherwise
  // the auto-refresh (5 s) would discard the open spec. The
  // run history lies outside the re-rendered part and is always
  // updated in place (loaded pages + scroll position are preserved).
  if (!state.selected) return;
  if (opts.force || (!state.openLoop && !state.graphOpen)) renderDetail(state.selected);
  loadHistory(state.selected, "refresh");
}

function renderProjects() {
  const el = $("#projects");
  el.innerHTML = state.projects.map((p) => {
    if (p.error) {
      return `<div class="project"><div class="pname">✖ ${esc(p.name)}</div>
        <div class="pdesc">${esc(p.error)}</div></div>`;
    }
    return `<div class="project ${p.name === state.selected ? "active" : ""}"
        data-act="select-project" data-name="${esc(p.name)}">
      <div class="pname">${esc(p.name)}${stateBadge(p.state)}${degradedBadge(p)}${approvalBadge(p)}${queuedResumeBadge(p)}${specChangeBadge(p)}${shelvedBadge(p)}</div>
      <div class="pdesc">${esc(p.description)}</div>
      ${p.branch && p.branch !== "-" ? `<div class="pbranch">⎇ ${esc(p.branch)}</div>` : ""}
      ${loopSummary(p)}
      ${shelvedList(p)}
    </div>`;
  }).join("");
}

// Accordion (no nested scroll): only the selected project shows
// its loops, all others only the count. The state follows state.selected
// and thereby survives every re-render (5-s refresh).
function loopSummary(p) {
  const loops = p.loops || [];
  const head = `<div class="ploopcount">${esc(t("loops.count", { n: loops.length, s: loops.length === 1 ? "" : "s" }))}</div>`;
  if (p.name !== state.selected || !loops.length) return head;
  return head + `<div class="ploops">` + loops.map((l) => {
    const st = l.last ? runStatusKey(l.last) : "–";
    return `<div class="ploop"><span class="ploopname">${esc(l.name)}${stateBadge({ state: l.effective_state, until: l.effective_until })}</span>
      <span class="ploopstatus ${esc(st)}">${esc(statusLabel(st))}</span></div>`;
  }).join("") + `</div>`;
}

// Open decisions in the project view: badges with counts. They are secondary entries into the
// approvals inbox (top-level page, see below), filtered by the project — the inbox replaced the
// per-project lists and the spec-proposal modal (spec changes are spec_change requests since ADR 0078 stage 3).
function inboxBadge(p, n, cls, title, icon, kind) {
  if (!n) return "";
  return `<a class="apprbadge ${cls}" href="${esc(inboxHash({ project: p.name, kind }))}" data-act="nav"
      title="${esc(title)}">${icon} ${n}</a>`;
}

// Only runs that await a human (the server lists them with runs.awaits_human): approved runs waiting for a slot
// are not counted here, they get their own badge (issue #397).
function approvalBadge(p) {
  const n = (p.pending_approvals || []).length;
  return inboxBadge(p, n, "", t("approvals.badgeTitle", { n }), "⏸", "");
}

// Approved runs waiting for a project or loop slot: nothing to decide, so no link to the inbox; the title says
// what each one waits for and its place in line.
function queuedResumeBadge(p) {
  const qs = p.queued_resumes || [];
  if (!qs.length) return "";
  const lines = qs.map((q) => `${q.loop}: ${queuedResumeWaitText(q)}`);
  const title = [t("approvals.queuedBadgeTitle", { n: qs.length }), ...lines].join("\n");
  return `<span class="apprbadge queuedbadge" title="${esc(title)}">⏳ ${qs.length}</span>`;
}

// What an approved, queued run waits for (runs.QueuedResume): "trace-run 1/1, #2 of 2 in line".
function queuedResumeWaitText(q) {
  const args = { loop: q.loop, project: q.project, running: q.running, limit: q.limit, pos: q.position, n: q.waiting };
  if (q.waits_for === "loop") return t("queue.waitsLoop", args);
  return t(q.waits_for === "project" ? "queue.waitsProject" : "queue.waitsRun", args);
}

// Who approved it and when ("approved by anna · 08.12. 14:02").
function queuedResumeApprovedText(q, approver) {
  const by = q?.approved_by || approver || "";
  const at = fmtDateTime(q?.approved_at || "");
  return by ? t("queue.approvedBy", { by, at }) : t("queue.approvedAt", { at });
}

// Run view / inbox detail: an approved run waiting for a slot (rec.queued_resume from /api/run/<id>).
function queuedResumeHtml(rec) {
  const q = rec.queued_resume;
  const approver = rec.approved_by || rec.decision?.decided_by;
  return `<div class="runapproval queuedresume"><div class="appr-title">${esc(t("run.approvalQueued"))}</div>
    ${apprRow(t("queue.approved"), esc(queuedResumeApprovedText(q || { approved_at: rec.approval_queued }, approver)))}
    ${q ? apprRow(t("queue.waitsFor"), esc(queuedResumeWaitText(q))) : ""}</div>`;
}

function specChangeBadge(p) {
  const n = (p.pending_spec_changes || []).length;
  return inboxBadge(p, n, "propbadge", t("specChange.badgeTitle", { n }), "✎", SPEC_CHANGE);
}

// One labelled row of a review or a detail page: the label is text (escaped), the value already-built HTML.
function apprRow(k, vHtml) {
  return `<div class="appr-row"><span class="appr-k">${esc(k)}</span><span class="appr-v">${vHtml}</span></div>`;
}

// Line diff (unified) in red/green; `@@` headers dimmed.
function diffHtml(lines) {
  return `<pre class="propdiff">` + lines.map((ln) => {
    const cls = ln.startsWith("+") ? "add" : ln.startsWith("-") ? "del" : ln.startsWith("@@") ? "hunk" : "";
    return `<span class="${cls}">${esc(ln)}\n</span>`;
  }).join("") + `</pre>`;
}

// ---- Approvals inbox (ADR proposal 0078): every decision of the instance on one page ----
// A top-level view next to the project view (header nav "Approvals (n)"). Hash routes:
// #/requests[?project=&kind=&status=] = list, #/requests/<id>[?project=] = one item; ids are namespaced:
// dr_… (a decision request) and run:<id> (a run gate). #/approvals… (older links) still work. The list
// (GET /api/approvals) is compact; the detail loads the request with its rendered review, or the run. Past decisions (status ≠ open) exist for decision requests and page by
// cursor ("load more").
const INBOX_API = "/api/approvals";
const DECISIONS_API = "/api/decision-requests";
const INBOX_ROUTE = "#/requests";
const INBOX_LEGACY_ROUTE = "#/approvals";
const SPEC_CHANGE = "spec_change";
const INBOX_RUN_GATE = "run_gate";
const RUN_PREFIX = "run:";
const HUMAN_INPUT = "human_input";
const STEP_RUN = "step_run";
const MEMORY_CHANGE = "memory_change";
const INBOX_KINDS = ["git_push", HUMAN_INPUT, STEP_RUN, SPEC_CHANGE, MEMORY_CHANGE, INBOX_RUN_GATE];
const INBOX_OPEN = "open";
const INBOX_STATUSES = [INBOX_OPEN, "approved", "rejected", "applied", "failed", "stale", "withdrawn", "all"];
const INBOX_COLUMNS = ["kind", "project", "source", "step", "what", "by", "age"];
const INBOX_PAST_COLUMNS = ["kind", "project", "what", "status", "decidedBy", "decidedAt", "note"];
const INBOX_PAGE = 50;
const RUN_PENDING = "needs_approval";
// Mirror of runs.awaits_human / runs.display_status (issue #397): an approved run whose resume waits for a project or
// loop slot keeps the status needs_approval with `approval_queued` set. It is decided: never show or count it as
// awaiting approval.
const APPROVAL_QUEUED = "approval_queued";
const awaitsHuman = (r) => !!r && r.status === RUN_PENDING && !r.approval_queued;
const isQueuedResume = (r) => !!r && r.status === RUN_PENDING && !!r.approval_queued;
const runStatusKey = (r) => (isQueuedResume(r) ? APPROVAL_QUEUED : r.status);
const MS_MIN = 60e3;
const MS_HOUR = 60 * MS_MIN;
const AGE_HOURS_MAX = 48; // up to 48 h the age reads in hours, then in days
const tsOf = (iso) => Date.parse(iso) || 0;
const byAge = (a, b) => tsOf(a.requested_at) - tsOf(b.requested_at);
const byText = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
const INBOX_SORTS = {
  oldest: byAge,
  newest: (a, b) => byAge(b, a),
  project: (a, b) => byText(a.project || "", b.project || "") || byAge(a, b),
  kind: (a, b) => INBOX_KINDS.indexOf(a.kind) - INBOX_KINDS.indexOf(b.kind) || byAge(a, b),
};
// items: open items (null = not loaded yet). past: decided requests of the current filter, with next cursor.
// decided: ids decided here — hidden until the server stops listing them (a resumed run leaves needs_approval
// only shortly after the POST).
const inbox = {
  items: null, error: "", sort: "oldest", route: null, listHash: INBOX_ROUTE,
  past: null, pastCursor: null, pastKey: "", pastError: "",
  detail: null, detailError: "", actionError: "", detailSeq: 0, decided: new Set(), files: {},
};

// Viewers see decisions but cannot take them (the server enforces it too).
const canDecideApprovals = () => auth.role !== "viewer";
const inboxKindLabel = (kind) => tOr(`inbox.kind.${kind}`, kind);
const isRequestId = (id) => /^dr_[0-9a-f]+$/.test(id);

function inboxHash({ project = "", kind = "", id = "", status = "" } = {}) {
  const qs = new URLSearchParams();
  if (project) qs.set("project", project);
  if (kind && !id) qs.set("kind", kind);
  if (status && status !== INBOX_OPEN && !id) qs.set("status", status);
  // The namespace colon (run:…) stays readable; everything else is escaped.
  const path = id ? `${INBOX_ROUTE}/${encodeURIComponent(id).replace(/%3A/g, ":")}` : INBOX_ROUTE;
  const q = qs.toString();
  return q ? `${path}?${q}` : path;
}

// Inbox route of `hash` ({id, project, kind, status}; id "" = the list) or null (project view).
function parseRoute(hash) {
  const [path, query = ""] = hash.split("?");
  const base = [INBOX_ROUTE, INBOX_LEGACY_ROUTE].find((b) => path === b || path.startsWith(`${b}/`));
  if (!base) return null;
  const qs = new URLSearchParams(query);
  let parts;
  try {
    parts = path.slice(base.length + 1).split("/").filter(Boolean).map(decodeURIComponent);
  } catch {
    parts = []; // malformed escape → the list
  }
  // Older links: #/approvals/<kind>/<id> (an old spec proposal is a spec_change request now: the list).
  let id = parts.length > 1 ? (parts[0] === "spec_proposal" ? "" : RUN_PREFIX + parts[1]) : parts[0] || "";
  if (base === INBOX_LEGACY_ROUTE && parts.length === 1) id = "";
  const status = INBOX_STATUSES.includes(qs.get("status")) ? qs.get("status") : INBOX_OPEN;
  return { id, project: qs.get("project") || "", kind: id ? "" : qs.get("kind") || "", status };
}

// "12 min" / "5 h" / "3 d" since `iso`.
function fmtAge(iso) {
  const ms = Date.now() - tsOf(iso);
  if (!tsOf(iso) || ms < 0) return "";
  if (ms < MS_HOUR) return t("inbox.age.min", { n: Math.floor(ms / MS_MIN) });
  const h = Math.floor(ms / MS_HOUR);
  return h < AGE_HOURS_MAX ? t("inbox.age.hours", { n: h }) : t("inbox.age.days", { n: Math.floor(h / 24) });
}

function applyRoute() {
  const r = parseRoute(location.hash);
  const mr = parseMemoryRoute(location.hash);
  inbox.route = r;
  memoryView.route = mr;
  inbox.actionError = "";
  const dashRoute = parseDashRoute(location.hash);
  const projectView = !r && !mr && !dashRoute;
  $("#inbox").classList.toggle("hidden", !r);
  $("#memory").classList.toggle("hidden", !mr);
  $("#dashboard").classList.toggle("hidden", !dashRoute);
  $("#projects").classList.toggle("hidden", !projectView);
  $("#detail").classList.toggle("hidden", !projectView);
  $("#navprojects").classList.toggle("active", projectView);
  $("#inboxlink").classList.toggle("active", !!r);
  $("#navmemory").classList.toggle("active", !!mr);
  $("#navdashboard").classList.toggle("active", !!dashRoute);
  if (mr) loadMemoryRoute(mr);
  if (dashRoute) openDashboard(dashRoute);
  else closeDashboard();
  if (!r) return;
  if (r.id) {
    loadInboxDetail(r);
  } else {
    inbox.listHash = location.hash;
    renderInbox();
    if (r.status === INBOX_OPEN) refreshInbox();
    else loadPast(true);
  }
}

async function refreshInbox() {
  try {
    const data = await api(INBOX_API);
    inbox.items = data.items || [];
    inbox.error = "";
    const listed = new Set(inbox.items.map((i) => i.id));
    for (const k of inbox.decided) if (!listed.has(k)) inbox.decided.delete(k);
  } catch (e) {
    inbox.error = e.detail || e.message;
  }
  renderInboxCount();
  if (inbox.route && !inbox.route.id && inbox.route.status === INBOX_OPEN) {
    syncInboxKindSelect();
    renderInboxRows();
  }
}

// Past decisions of the current filter; `reset` starts at the first page, else the next page is appended.
async function loadPast(reset) {
  const r = inbox.route;
  const key = `${r.status}|${r.project}|${r.kind}`;
  if (reset || inbox.pastKey !== key) Object.assign(inbox, { past: null, pastCursor: null, pastKey: key, pastError: "" });
  const qs = new URLSearchParams({ status: r.status, limit: String(INBOX_PAGE) });
  if (r.project) qs.set("project", r.project);
  if (r.kind) qs.set("kind", r.kind);
  if (inbox.pastCursor) qs.set("cursor", inbox.pastCursor);
  try {
    const data = await api(`${INBOX_API}?${qs}`);
    if (inbox.pastKey !== key) return; // the filter changed meanwhile
    inbox.past = (inbox.past || []).concat(data.items || []);
    inbox.pastCursor = data.next_cursor || null;
  } catch (e) {
    inbox.pastError = e.detail || e.message;
  }
  syncInboxKindSelect();
  renderInboxRows();
}

const visibleInboxItems = () => (inbox.items || []).filter((i) => !inbox.decided.has(i.id));

function renderInboxCount() {
  const n = visibleInboxItems().length;
  const el = $("#inboxcount");
  el.textContent = String(n);
  el.classList.toggle("hidden", !n);
  $("#inboxlink").title = t("inbox.navTitle", { n });
}

// options: [value, text, title?]; a title becomes the option's tooltip.
function inboxSelectOptions(value, options) {
  return options
    .map(([v, text, title]) => `<option value="${esc(v)}"${title ? ` title="${esc(title)}"` : ""}${v === value ? " selected" : ""}>${esc(text)}</option>`)
    .join("");
}

function inboxSelect(id, label, value, options) {
  return `<label>${esc(label)} <select id="${id}">${inboxSelectOptions(value, options)}</select></label>`;
}

// Kind filter options: every request kind, plus the legacy run_gate pseudo-kind (a run paused before gates
// became decision requests) only while such an item is listed or it is the selected filter (#395). Kinds
// the server lists that the UI does not know are offered too. No two options share a label: a duplicate
// label gets its kind appended.
function inboxKindOptions(r) {
  const list = r.status === INBOX_OPEN ? visibleInboxItems() : inbox.past || [];
  const listed = new Set(list.map((i) => i.kind));
  const kinds = new Set(INBOX_KINDS.filter((k) => k !== INBOX_RUN_GATE || listed.has(k) || r.kind === k));
  for (const k of listed) kinds.add(k);
  if (r.kind) kinds.add(r.kind);
  const seen = new Set();
  const options = [["", t("inbox.all")]];
  for (const k of kinds) {
    let label = inboxKindLabel(k);
    if (seen.has(label)) label = `${label} (${k})`;
    seen.add(label);
    options.push([k, label, tOr(`inbox.kindHint.${k}`, "")]);
  }
  return options;
}

// After a refresh: update the kind filter's options in place, but only when they change (rewriting an
// open select would close it).
function syncInboxKindSelect() {
  const sel = $("#inbox-kind");
  if (!sel || !inbox.route) return;
  const html = inboxSelectOptions(inbox.route.kind, inboxKindOptions(inbox.route));
  if (sel.dataset.opts !== html) {
    sel.innerHTML = html;
    sel.dataset.opts = html;
  }
}

// List page: the filter bar is rendered per route (an auto-refresh must not close an open
// select), the rows on every refresh.
function renderInbox() {
  const r = inbox.route;
  const names = new Set(state.projects.filter((p) => !p.error).map((p) => p.name));
  for (const i of inbox.items || []) if (i.project) names.add(i.project);
  if (r.project) names.add(r.project);
  const all = [["", t("inbox.all")]];
  const open = r.status === INBOX_OPEN;
  $("#inbox").innerHTML = `<div class="inboxhead"><h2>${esc(t(open ? "inbox.title" : "inbox.titlePast"))}</h2></div>
    <div class="histfilters inboxfilters">
      ${inboxSelect("inbox-status", t("inbox.filter.status"), r.status, INBOX_STATUSES.map((s) => [s, t(`inbox.status.${s}`)]))}
      ${inboxSelect("inbox-project", t("inbox.filter.project"), r.project, all.concat([...names].sort().map((n) => [n, n])))}
      ${inboxSelect("inbox-kind", t("inbox.filter.kind"), r.kind, inboxKindOptions(r))}
      ${open ? inboxSelect("inbox-sort", t("inbox.sort"), inbox.sort, Object.keys(INBOX_SORTS).map((s) => [s, t(`inbox.sortBy.${s}`)])) : ""}
    </div>
    <div id="inbox-rows"></div>`;
  syncInboxKindSelect();
  renderInboxRows();
}

function renderInboxRows() {
  const el = $("#inbox-rows");
  if (!el) return;
  const r = inbox.route;
  if (r.status !== INBOX_OPEN) {
    el.innerHTML = pastRowsHtml();
    return;
  }
  const items = visibleInboxItems()
    .filter((i) => (!r.project || i.project === r.project) && (!r.kind || i.kind === r.kind))
    .sort(INBOX_SORTS[inbox.sort]);
  if (inbox.error) el.innerHTML = `<div class="proposal-err">${esc(inbox.error)}</div>`;
  else if (inbox.items === null) el.innerHTML = `<div class="histempty">${esc(t("inbox.loading"))}</div>`;
  else if (!items.length) el.innerHTML = `<div class="histempty">${esc(t("inbox.empty"))}</div>`;
  else el.innerHTML = `<table class="inboxtable"><thead><tr>${INBOX_COLUMNS.map((c) => `<th>${esc(t(`inbox.col.${c}`))}</th>`).join("")}</tr></thead>
    <tbody>${items.map(inboxRowHtml).join("")}</tbody></table>`;
}

function inboxRowHtml(i) {
  const source = i.run_id ? `${i.loop ? `${i.loop} · ` : ""}${i.run_id}` : i.id;
  const flags = i.stale ? badge(t("inbox.stale"), "stale") : "";
  const href = inboxHash({ id: i.id, project: i.project || "" });
  return `<tr class="inboxrow" data-act="inbox-open" data-href="${esc(href)}" data-kind="${esc(i.kind)}" data-id="${esc(i.id)}">
    <td><a class="inboxkind ${esc(i.kind)}" href="${esc(href)}">${esc(inboxKindLabel(i.kind))}</a></td>
    <td>${esc(i.project || t("inbox.global"))}</td>
    <td class="inboxsrc">${esc(source)}</td>
    <td>${esc(i.step)}${i.reason ? ` <span class="inboxdim">(${esc(i.reason)})</span>` : ""}</td>
    <td class="inboxwhat">${esc(i.summary)} ${flags}</td>
    <td>${esc(i.requested_by)}</td>
    <td class="inboxage" title="${esc(fmtDateTime(i.requested_at))}">${esc(fmtAge(i.requested_at))}</td>
  </tr>`;
}

function pastRowsHtml() {
  if (inbox.pastError) return `<div class="proposal-err">${esc(inbox.pastError)}</div>`;
  if (inbox.past === null) return `<div class="histempty">${esc(t("inbox.loading"))}</div>`;
  if (!inbox.past.length) return `<div class="histempty">${esc(t("inbox.emptyPast"))}</div>`;
  const rows = inbox.past.map((i) => {
    const href = inboxHash({ id: i.id, project: i.project || "" });
    const why = [i.note, i.result].filter(Boolean).join(" — ");
    return `<tr class="inboxrow" data-act="inbox-open" data-href="${esc(href)}" data-id="${esc(i.id)}">
      <td><a class="inboxkind ${esc(i.kind)}" href="${esc(href)}">${esc(inboxKindLabel(i.kind))}</a></td>
      <td>${esc(i.project || t("inbox.global"))}</td>
      <td class="inboxwhat">${esc(i.summary)}</td>
      <td>${badge(requestStatusLabel(i), i.status)}</td>
      <td class="inboxby">${esc(i.decided_by || "")}</td>
      <td class="inboxage">${esc(i.decided_at ? fmtDateTime(i.decided_at) : "")}</td>
      <td class="inboxnote">${esc(why)}</td>
    </tr>`;
  }).join("");
  const more = inbox.pastCursor ? `<button class="ghost" data-act="inbox-more">${esc(t("inbox.more"))}</button>` : "";
  return `<table class="inboxtable inboxpast"><thead><tr>${INBOX_PAST_COLUMNS.map((c) => `<th>${esc(t(`inbox.col.${c}`))}</th>`).join("")}</tr></thead>
    <tbody>${rows}</tbody></table>${more}`;
}

async function loadInboxDetail(r) {
  Object.assign(inbox, { detail: null, detailError: "", files: {} });
  const seq = ++inbox.detailSeq;
  renderInboxDetail();
  try {
    let data;
    if (isRequestId(r.id)) data = await api(`${DECISIONS_API}/${encodeURIComponent(r.id)}`);
    else if (r.id.startsWith(RUN_PREFIX)) {
      const qs = r.project ? `?project=${encodeURIComponent(r.project)}` : "";
      data = await api(`/api/run/${encodeURIComponent(r.id.slice(RUN_PREFIX.length))}${qs}`);
    } else throw new Error(t("inbox.unknownKind", { kind: r.id }));
    if (seq === inbox.detailSeq) inbox.detail = data;
  } catch (e) {
    if (seq === inbox.detailSeq) inbox.detailError = e.detail || e.message;
  }
  if (seq === inbox.detailSeq) renderInboxDetail();
}

// Run gate: the run's approval context, its issue/PR, approve/reject and a way into the full run log.
function runDecisionHtml(rec) {
  const pending = awaitsHuman(rec);
  const step = rec.waiting_step ? ` · ${esc(t("inbox.col.step"))}: ${esc(rec.waiting_step)}` : "";
  const waitsOn = rec.approval?.decision_request;
  // A run gate without a request (JSON run store): the same note box as a request — a rejection needs it.
  const decide = pending && !waitsOn && canDecideApprovals();
  const noteBox = decide ? `<div class="drrespond">
      <label for="dr-note">${esc(t("inbox.noteLabel"))}</label>
      <textarea id="dr-note" rows="3" placeholder="${esc(t("inbox.notePlaceholder"))}"></textarea></div>` : "";
  const buttons = decide
    ? `<button class="run" data-act="inbox-approve" data-decision="${esc(rec.id)}">${esc(t("history.approve"))}</button>
       <button class="ghost" data-act="inbox-reject" data-decision="${esc(rec.id)}">${esc(t("history.reject"))}</button>` : "";
  const waits = pending && waitsOn
    ? `<div class="appr-inbox"><a href="${esc(inboxHash({ project: rec.project, id: waitsOn }))}">${esc(t("run.decideInInbox"))} →</a></div>` : "";
  return `<h2>${esc(inboxKindLabel(INBOX_RUN_GATE))} · ${esc(rec.project)} / ${esc(rec.loop)}</h2>
    <div class="runmeta">${esc(rec.id)} · ${badge(statusLabel(runStatusKey(rec)), runStatusKey(rec))} · ${esc(rec.trigger)} · ${esc(fmtDateTime(rec.started))}${step}</div>
    ${pending ? "" : `<div class="proposal-warn">${esc(t("inbox.decided"))}</div>`}
    ${isQueuedResume(rec) ? queuedResumeHtml(rec) : ""}
    ${formatRunMeta(rec.meta)}${pending ? formatApproval(rec.approval, rec.decision) : ""}${waits}
    <div class="proposal-err">${esc(inbox.actionError)}</div>${noteBox}
    <div class="propactions">${buttons}<button class="ghost" data-act="inbox-run" data-run="${esc(rec.id)}" data-project="${esc(rec.project)}">${esc(t("inbox.openRun"))}</button></div>`;
}

// A decision request: what is decided (rendered by the server from the subject), its decision once taken, and —
// while pending — approve/reject with a note (required to reject).
function requestDecisionHtml(d) {
  const pending = d.status === "pending";
  const meta = [
    apprRow(t("inbox.col.by"), esc(d.requested_by)),
    apprRow(t("inbox.requestedAt"), esc(fmtDateTime(d.requested_at))),
  ];
  if (d.run_id) {
    meta.push(apprRow(t("inbox.run"), `<a href="javascript:void 0" data-act="inbox-run" data-run="${esc(d.run_id)}" data-project="${esc(d.project || "")}">${esc(d.run_id)}</a>`));
  }
  const decision = pending ? "" : `<div class="runapproval drdecision"><div class="appr-title">${esc(t("inbox.decision"))}</div>
      ${[
        apprRow(t("inbox.col.status"), badge(requestStatusLabel(d), d.status)),
        d.decided_by ? apprRow(t("inbox.col.decidedBy"), esc(d.decided_by)) : "",
        d.decided_at ? apprRow(t("inbox.col.decidedAt"), esc(fmtDateTime(d.decided_at))) : "",
        d.kind === HUMAN_INPUT && d.status === "applied" ? apprRow(t("inbox.answer"), `<span class="dranswer">${esc(d.response || "")}</span>`) : "",
        d.note ? apprRow(t("inbox.col.note"), `<span class="drnote">${esc(d.note)}</span>`) : "",
        d.result ? apprRow(t("inbox.result"), `<span class="drresult">${esc(d.result)}</span>`) : "",
      ].join("")}</div>`;
  const review = d.kind === "git_push" ? gitPushReviewHtml(d.review || {})
    : d.kind === HUMAN_INPUT ? humanInputReviewHtml(d.review || {})
    : d.kind === SPEC_CHANGE ? specChangeReviewHtml(d.review || {})
    : d.kind === MEMORY_CHANGE ? memoryChangeReviewHtml(d.review || {})
    : d.kind === STEP_RUN ? stepRunReviewHtml(d.review || {}, d)
    : `<pre class="pdhead">${esc(JSON.stringify(d.review, null, 1))}</pre>`;
  // A spec in a target repository is decided by merging its pull request: the inbox only mirrors it.
  const canAct = pending && canDecideApprovals() && !d.response_refused;
  const actions = canAct && d.kind === HUMAN_INPUT ? humanInputActionsHtml(d) : canAct ? `<div class="drrespond">
      <label for="dr-note">${esc(t("inbox.noteLabel"))}</label>
      <textarea id="dr-note" rows="3" placeholder="${esc(t("inbox.notePlaceholder"))}"></textarea>
      <div class="propactions">
        <button class="run" data-act="dr-approve" data-decision="${esc(d.id)}"${d.stale_reason ? " disabled" : ""}>${esc(t("history.approve"))}</button>
        <button class="ghost" data-act="dr-reject" data-decision="${esc(d.id)}">${esc(t("history.reject"))}</button>
      </div></div>` : "";
  // Decided, but its run still waits (the wake was dropped: loop disabled, worker not started): wake it.
  const resume = d.run_waits && canDecideApprovals() ? `<div class="propactions drresume">
      <span class="inboxdim">${esc(t("run.decidedStillWaiting"))}</span>
      <button class="run" data-act="run-resume" data-decision="${esc(d.run_id)}" data-run="${esc(d.run_id)}" data-project="${esc(d.project || "")}">${esc(t("run.resume"))}</button></div>` : "";
  return `<h2>${esc(inboxKindLabel(d.kind))} · ${esc(d.project || t("inbox.global"))}</h2>
    <div class="runmeta">${esc(d.id)} · ${badge(requestStatusLabel(d), d.status)} · ${esc(d.summary || "")}</div>${resume}
    ${d.stale_reason ? `<div class="proposal-warn">${esc(t("inbox.staleReason", { reason: d.stale_reason }))}</div>` : ""}
    ${pending && d.response_refused ? `<div class="proposal-warn drelsewhere">${esc(d.response_refused)}</div>` : ""}
    <div class="runapproval">${meta.join("")}</div>
    ${decision}${review}
    <div class="proposal-err">${esc(inbox.actionError)}</div>${actions}`;
}

// step_run review (ADR 0078 stage 2): the gate the run waits at — loop, step, why it pauses (approval: true, the
// approval_when expression and the values that matched it, a gate the step set, human_gate's critical reasons, the
// tier gate), the step's permissions and the run's issue/PR. `why` and a dynamic gate's `what` can be agent-made:
// every value is escaped, links only as http(s).
function stepRunReviewHtml(rv, d) {
  const link = (u, text = u) => (/^https?:\/\//.test(u) ? `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>` : esc(text));
  const when = rv.when ? Object.entries(rv.when).map(([k, v]) => `${k} ∈ ${Array.isArray(v) ? v.join(" | ") : v}`).join(", ") : "";
  const values = rv.values ? Object.entries(rv.values).map(([k, v]) => `${k} = ${v}`).join(", ") : "";
  const step = `${esc(rv.step || "")}${rv.step_index ? ` <span class="inboxdim">(#${esc(rv.step_index)})</span>` : ""}`;
  return `<div class="runapproval srgate">
      <div class="appr-title">${esc(t("inbox.gateTitle", { loop: rv.loop || "", step: rv.step || "" }))}</div>
      ${apprRow(t("inbox.gate"), badge(rv.gate_label || rv.gate || "", "srgatekind"))}
      ${apprRow(t("inbox.col.step"), step)}
      ${apprRow(t("inbox.run"), `<a href="javascript:void 0" data-act="inbox-run" data-run="${esc(rv.run_id || "")}" data-project="${esc(d.project || "")}">${esc(rv.run_id || "")}</a>`)}
      ${when ? apprRow(t("inbox.gateWhen"), `<code>${esc(when)}</code>`) : ""}
      ${values ? apprRow(t("inbox.gateValues"), `<code>${esc(values)}</code>`) : ""}
      ${rv.condition && !values ? apprRow(t("approval.condition"), esc(rv.condition)) : ""}
      ${rv.why ? apprRow(t("approval.why"), `<span class="srwhy">${esc(rv.why)}</span>`) : ""}
      ${rv.what ? apprRow(t("approval.what"), `<span class="srwhat">${esc(rv.what)}</span>`) : ""}
      ${(rv.permissions || []).map((p) => apprRow(t("approval.permissions"), esc(p))).join("")}
      ${rv.tier != null ? apprRow(t("approval.tier"), esc(rv.tier)) : ""}
      ${rv.trigger ? apprRow(t("inbox.trigger"), esc(rv.trigger)) : ""}
      ${rv.issue ? apprRow(t("approval.issue"), link(rv.issue)) : ""}
      ${rv.pr ? apprRow(t("approval.pr"), link(rv.pr, rv.pr_title || rv.pr)) : ""}
    </div>`;
}

// A request's status as its kind names it (human_input: "answered" for applied, "given up" for rejected).
const requestStatusLabel = (r) => tOr(`inbox.status.${r.kind}.${r.status}`, t(`inbox.status.${r.status}`));

// human_input review (ADR 0078 stage 2): the question, why it is asked, the options, the item and links. The
// subject is partly agent-made (the escalation's reason): every value is escaped, links only as http(s).
function humanInputReviewHtml(rv) {
  const link = (u, text = u) => (/^https?:\/\//.test(u) ? `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>` : esc(text));
  const item = rv.item || {};
  const itemText = `${item.type === "pr" ? "PR" : t("inbox.issue")} #${item.number ?? ""}${item.title ? ` — ${item.title}` : ""}`;
  return `<div class="runapproval hiquestion">
      <div class="appr-title hiq">${esc(rv.question || "")}</div>
      ${apprRow(t("approval.kind"), badge(rv.kind || "", "hikind"))}
      ${apprRow(t("inbox.item"), link(item.url || "", itemText))}
      ${rv.repo ? apprRow(t("inbox.repo"), `<code>${esc(rv.repo)}</code>`) : ""}
      ${rv.why ? apprRow(t("approval.why"), `<span class="hiwhy">${esc(rv.why)}</span>`) : ""}
      ${rv.what ? apprRow(t("approval.what"), `<span class="hiwhat">${esc(rv.what)}</span>`) : ""}
      ${(rv.links || []).length ? apprRow(t("inbox.links"), (rv.links || []).map((u) => link(u)).join("<br>")) : ""}
    </div>`;
}

// Answer controls of a human_input request: one button per choice, a free-text answer, a note, and give up
// (reject with a note). The answer is sent as {response, note}; the server checks everything again.
function humanInputActionsHtml(d) {
  const choices = (d.review?.choices || []).map((c) =>
    `<button class="run hichoice" data-act="dr-choice" data-decision="${esc(d.id)}" data-choice="${esc(c)}"${d.stale_reason ? " disabled" : ""}>${esc(c)}</button>`).join("");
  return `<div class="drrespond hirespond">
      ${choices ? `<div class="propactions hichoices"><span class="appr-k">${esc(t("inbox.choices"))}</span>${choices}</div>` : ""}
      <label for="dr-answer">${esc(t("inbox.answerLabel"))}</label>
      ${d.review?.posted ? `<p class="hipublic">${esc(t("inbox.answerPublic"))}</p>` : ""}
      <textarea id="dr-answer" rows="3" placeholder="${esc(t(d.review?.posted ? "inbox.answerPlaceholderPosted" : "inbox.answerPlaceholder"))}"></textarea>
      <label for="dr-note">${esc(t("inbox.answerNoteLabel"))}</label>
      <textarea id="dr-note" rows="2" placeholder="${esc(t("inbox.notePlaceholder"))}"></textarea>
      <div class="propactions">
        <button class="run" data-act="dr-answer" data-decision="${esc(d.id)}"${d.stale_reason ? " disabled" : ""}>${esc(t("inbox.answerSend"))}</button>
        <button class="ghost" data-act="dr-reject" data-decision="${esc(d.id)}">${esc(t("inbox.giveUp"))}</button>
      </div></div>`;
}

// spec_change review (ADR 0078 stage 3): the spec and its source, the reason (agent-written), the whole diff of
// the file and the complete new spec beside it; secret values the change keeps or removes are masked by the server.
// A target-repository spec links its pull request, where the decision happens.
function specChangeReviewHtml(rv) {
  const spec = rv.spec || {};
  const pr = rv.pull_request || {};
  const prLink = /^https?:\/\//.test(pr.url || "")
    ? `<a class="scpr" href="${esc(pr.url)}" target="_blank" rel="noopener noreferrer">#${esc(pr.number ?? "")}</a>` : esc(t("specChange.prPending"));
  return `<div class="runapproval scmeta">
      ${apprRow(t("specChange.spec"), `<code>${esc(spec.path || "")}</code> · ${esc(t(`specChange.source.${spec.source}`))}`)}
      ${spec.repo ? apprRow(t("inbox.repo"), `<code>${esc(spec.repo)}</code>`) : ""}
      ${rv.decided_on_host ? apprRow(t("specChange.pullRequest"), prLink) : ""}
      ${apprRow(t("specChange.changes"), esc((rv.changes || []).join(", ")))}
      ${rv.reason ? apprRow(t("specChange.reason"), `<span class="screason">${esc(rv.reason)}</span>`) : ""}
      ${apprRow(t("specChange.base"), `<code>${esc((rv.base_hash || "").slice(0, 12))}</code>${rv.source_revision ? ` · <code>${esc(rv.source_revision.slice(0, 12))}</code>` : ""}`)}
    </div>
    <div class="scgrid">
      <div class="scdiff"><div class="appr-k">${esc(t("specChange.diff"))}</div>${diffHtml(rv.diff || [])}</div>
      <div class="scfull"><div class="appr-k">${esc(t("specChange.newSpec"))}</div><pre class="propdiff scnew">${esc(rv.content || "")}</pre></div>
    </div>`;
}

// memory_change review (ADR 0079): the operation, the entry as it would be stored (for an update the current version
// beside it and the changed fields), the body diff, the requester's reason and similar active entries of the project —
// a near-duplicate should become an update. Everything is agent-written text: escaped.
function memoryChangeReviewHtml(rv) {
  const shown = rv.new || rv.base || {};
  const link = rv.op === "create" ? `<code>${esc(rv.memory_id || "")}</code>`
    : `<a class="mcmemory" href="${esc(memoryHash({ id: rv.memory_id }))}">${esc(rv.memory_id || "")}</a>`;
  const similar = (rv.similar || []).length
    ? `<ul class="mcsimilar">${rv.similar.map((m) => `<li><a href="${esc(memoryHash({ id: m.memory_id }))}">${esc(m.title)}</a>
        <span class="inboxdim">(${esc(memoryKindLabel(m.kind))} · v${esc(m.version)} · ${esc((m.shared_words || []).join(", "))})</span></li>`).join("")}</ul>
       <div class="inboxdim">${esc(t("memoryChange.similarHint"))}</div>`
    : `<span class="inboxdim">${esc(rv.similar_error || t("memoryChange.noSimilar"))}</span>`;
  const base = rv.op === "update" && rv.base
    ? `<div class="mcbase"><div class="appr-k">${esc(t("memoryChange.current", { n: rv.base.version }))}</div>${memoryContentHtml(rv.base)}</div>` : "";
  return `<div class="runapproval mcmeta">
      ${apprRow(t("memoryChange.op"), badge(t(`memoryChange.op.${rv.op}`), `mcop ${esc(rv.op)}`))}
      ${apprRow(t("memoryChange.memory"), link)}
      ${rv.changes?.length ? apprRow(t("memoryChange.changes"), esc(rv.changes.join(", "))) : ""}
      ${rv.reason ? apprRow(t("memoryChange.reason"), `<span class="mcreason">${esc(rv.reason)}</span>`) : ""}
      ${rv.source_run_id ? apprRow(t("memoryChange.sourceRun"), `<code>${esc(rv.source_run_id)}</code>`) : ""}
    </div>
    <div class="mcgrid">
      <div class="mcnew"><div class="appr-k">${esc(t(rv.op === "expire" ? "memoryChange.expiring" : "memoryChange.proposed"))}</div>${memoryContentHtml(shown)}</div>
      ${base}
    </div>
    ${rv.op === "update" && (rv.body_diff || []).length ? `<div class="mcdiff"><div class="appr-k">${esc(t("memoryChange.bodyDiff"))}</div>${diffHtml(rv.body_diff)}</div>` : ""}
    <div class="runapproval mcsimilarwrap"><div class="appr-title">${esc(t("memoryChange.similar"))}</div>${similar}</div>`;
}

// git_push review: branch and base, the commit message, a file overview (protected files marked) and one section
// per file — protected ones open, the rest closed — each expandable to the full file (base + patch, changed lines
// marked). All of it is agent-made text: escaped by esc/diffHtml.
function gitPushReviewHtml(rv) {
  const files = rv.files || [];
  const anyProtected = files.some((f) => f.protected);
  const mark = (f) => (f.protected ? `<span class="pdprot">${esc(t("approval.protected"))}</span> ` : "");
  const stat = (f) => `<span class="pdadd">+${f.additions}</span> <span class="pddel">−${f.deletions}</span>`;
  const overview = files.length > 1 ? `<ul class="pdlist">${files.map((f, i) =>
    `<li><a href="javascript:void 0" data-act="pd-jump" data-i="${i}">${mark(f)}<code>${esc(f.path)}</code></a> ${stat(f)}</li>`).join("")}</ul>` : "";
  const body = (f) => {
    const full = inbox.files[f.path];
    if (!full) return diffHtml(f.patch.split("\n").filter((ln) => !/^(diff --git|index |--- |\+\+\+ )/.test(ln)));
    if (full.error) return `<div class="proposal-err">${esc(full.error)}</div>`;
    if (full.loading) return `<div class="histempty">${esc(t("inbox.loading"))}</div>`;
    return fullFileHtml(full);
  };
  const sections = files.map((f, i) => `<details class="pdfile" data-i="${i}" data-path="${esc(f.path)}"${!anyProtected || f.protected ? " open" : ""}>
      <summary>${mark(f)}<code>${esc(f.path)}</code> ${stat(f)}
        ${f.deleted ? "" : `<button type="button" class="ghost pdexpand" data-act="pd-file" data-path="${esc(f.path)}">${esc(t(inbox.files[f.path] ? "inbox.showDiff" : "inbox.fullFile"))}</button>`}</summary>
      ${body(f)}</details>`).join("");
  const branch = `${esc(rv.branch || "")}${rv.new_branch ? ` <span class="inboxdim">(${esc(t("inbox.newBranch"))})</span>` : ""}`;
  return `<div class="appr-diffwrap"><div class="pdbar"><span class="appr-k">${esc(t("approval.diff"))} · ${esc(t("approval.files", { n: files.length }))}</span>
      <button type="button" class="pdfull" data-act="appr-diff-full" title="${esc(t("approval.diffFull"))}">⤢</button></div>
    <div class="appr-row"><span class="appr-k">${esc(t("inbox.branch"))}</span><span class="appr-v">${branch} · ${esc(t("inbox.base"))} <code>${esc((rv.base_sha || "").slice(0, 12))}</code></span></div>
    <pre class="pdhead drmessage">${esc(rv.message || "")}</pre>${overview}${sections}</div>`;
}

// Full file with the changed lines marked (line numbers 1-based).
function fullFileHtml(full) {
  const changed = new Set(full.changed_lines || []);
  const lines = full.content.split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  return `<pre class="propdiff pdfullfile">${lines.map((ln, i) =>
    `<span class="${changed.has(i + 1) ? "add" : ""}"><span class="lineno">${i + 1}</span>${esc(ln)}\n</span>`).join("")}</pre>`;
}

async function toggleFullFile(path) {
  const d = inbox.detail;
  if (!d) return;
  if (inbox.files[path]) {
    delete inbox.files[path];
    renderInboxDetail();
    return;
  }
  inbox.files[path] = { loading: true };
  renderInboxDetail();
  try {
    inbox.files[path] = await api(`${DECISIONS_API}/${encodeURIComponent(d.id)}/file?path=${encodeURIComponent(path)}`);
  } catch (e) {
    inbox.files[path] = { error: e.detail || e.message };
  }
  renderInboxDetail();
}

function renderInboxDetail() {
  const r = inbox.route;
  const d = inbox.detail;
  let body;
  if (inbox.detailError) body = `<div class="proposal-err">${esc(inbox.detailError)}</div>`;
  else if (!d) body = `<div class="histempty">${esc(t("inbox.loading"))}</div>`;
  else if (isRequestId(r.id)) body = requestDecisionHtml(d);
  else body = runDecisionHtml(d);
  const note = $("#dr-note")?.value || ""; // keep a note (and an answer) being typed across re-renders
  const answer = $("#dr-answer")?.value || "";
  $("#inbox").innerHTML = `<div class="inboxdetail"><a class="inboxback" href="${esc(inbox.listHash)}">← ${esc(t("inbox.back"))}</a>${body}</div>`;
  if (note && $("#dr-note")) $("#dr-note").value = note;
  if (answer && $("#dr-answer")) $("#dr-answer").value = answer;
  applyDecisionBusy();
}

const postJson = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

// Decisions being sent (issue #377), keyed by request id or run id → {act, choice, label}. Every decision control
// carries data-decision="<key>": while its key is in flight, all of them are disabled and the clicked one (its act
// and choice) shows the busy label with aria-busy. Each render of the inbox page and the run modal re-applies this,
// so a refresh() during the request cannot re-enable a control; the map is also the re-entry guard.
const decisionsInFlight = new Map();

function applyDecisionBusy() {
  for (const el of document.querySelectorAll("button[data-decision]")) {
    const f = decisionsInFlight.get(el.dataset.decision);
    const marked = "idle" in el.dataset; // its state before the request: {disabled, text}
    if (f && !marked) {
      el.dataset.idle = JSON.stringify({ disabled: el.disabled, text: el.textContent });
      el.disabled = true;
      if (el.dataset.act === f.act && (el.dataset.choice ?? "") === f.choice) {
        el.setAttribute("aria-busy", "true");
        el.textContent = f.label;
      }
    } else if (!f && marked) {
      const idle = JSON.parse(el.dataset.idle);
      delete el.dataset.idle;
      el.disabled = idle.disabled;
      el.textContent = idle.text;
      el.removeAttribute("aria-busy");
    }
  }
}

const decisionBusy = (key) => decisionsInFlight.has(key);

// Send one decision: `send` runs at most once at a time per key (a second click sends nothing), with the controls
// of that key disabled and the clicked one busy until it settles. git_push approve says what takes the time.
async function sendDecision(key, { act, choice = "", push = false }, send) {
  if (decisionBusy(key)) return;
  decisionsInFlight.set(key, { act, choice, label: t(push ? "decision.pushing" : "decision.sending") });
  applyDecisionBusy();
  try {
    await send();
  } finally {
    decisionsInFlight.delete(key);
    applyDecisionBusy();
  }
}

// Answer a decision request: reject needs a note (the server checks it too), approve may carry one.
async function respondRequest(approve) {
  const d = inbox.detail;
  if (!d || decisionBusy(d.id)) return;
  const note = ($("#dr-note")?.value || "").trim();
  if (!approve && !note) {
    inbox.actionError = t("inbox.noteRequired");
    renderInboxDetail();
    $("#dr-note")?.focus();
    return;
  }
  const giveUp = !approve && d.kind === HUMAN_INPUT;
  const question = giveUp ? t("inbox.confirmGiveUp", { id: d.id })
    : approve ? t("inbox.confirmApprove", { id: d.id }) : t("inbox.confirmReject", { id: d.id });
  if (!confirm(question)) return;
  // Give up is an explicit action: a human_input response is always an answer (the text "reject" too).
  const act = { act: approve ? "dr-approve" : "dr-reject", push: approve && d.kind === "git_push" };
  await sendResponse(d, act, giveUp ? { action: "give_up", note } : { response: approve ? "approve" : "reject", note });
}

// Answer a human_input request with a choice (button) or the free text; the note is optional.
async function answerRequest(choice) {
  const d = inbox.detail;
  if (!d || decisionBusy(d.id)) return;
  const answer = (choice ?? $("#dr-answer")?.value ?? "").trim();
  if (!answer) {
    inbox.actionError = t("inbox.answerRequired");
    renderInboxDetail();
    $("#dr-answer")?.focus();
    return;
  }
  if (!confirm(t("inbox.confirmAnswer", { id: d.id, answer }))) return;
  const act = choice == null ? { act: "dr-answer" } : { act: "dr-choice", choice };
  await sendResponse(d, act, { response: answer, note: ($("#dr-note")?.value || "").trim() });
}

async function sendResponse(d, act, body) {
  await sendDecision(d.id, act, async () => {
    try {
      const res = await postJson(`${DECISIONS_API}/${encodeURIComponent(d.id)}/respond`, body);
      inbox.decided.add(d.id);
      inbox.actionError = "";
      inbox.detail = await api(`${DECISIONS_API}/${encodeURIComponent(d.id)}`).catch(() => ({ ...d, ...res.request }));
    } catch (e) {
      inbox.actionError = e.detail || e.message;
    }
  });
  renderInboxDetail();
  refresh();
}

// Approve or reject a run gate via its endpoints, then back to the list.
async function inboxDecide(ok) {
  const r = inbox.route;
  const d = inbox.detail;
  if (!r?.id || !d || decisionBusy(d.id)) return;
  const note = ($("#dr-note")?.value || "").trim();
  if (!ok && !note) {
    inbox.actionError = t("inbox.noteRequired");
    renderInboxDetail();
    $("#dr-note")?.focus();
    return;
  }
  if (!confirm(t("history.confirm", { runId: d.id, action: t(ok ? "history.approve" : "history.reject") }))) return;
  let sent = false;
  await sendDecision(d.id, { act: ok ? "inbox-approve" : "inbox-reject" }, async () => {
    try {
      await postJson(ok ? "/api/approve" : "/api/reject", { project: d.project, run_id: d.id, note });
      sent = true;
    } catch (e) {
      inbox.actionError = e.detail || e.message;
    }
  });
  if (!sent) {
    renderInboxDetail();
    return;
  }
  inbox.actionError = "";
  inbox.decided.add(r.id);
  location.hash = inbox.listHash; // hashchange → the list is rendered and reloaded
  refresh();
}

function onInboxClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  switch (el.dataset.act) {
    case "inbox-open": location.hash = el.dataset.href; break;
    case "inbox-more": loadPast(false); break;
    case "inbox-approve": inboxDecide(true); break;
    case "inbox-reject": inboxDecide(false); break;
    case "dr-approve": respondRequest(true); break;
    case "dr-reject": respondRequest(false); break;
    case "dr-answer": answerRequest(null); break;
    case "dr-choice": answerRequest(el.dataset.choice); break;
    case "pd-file": e.preventDefault(); toggleFullFile(el.dataset.path); break;
    case "inbox-run": openRun(el.dataset.run, el.dataset.project || undefined); break;
    case "run-resume": resumeDecidedRun(el.dataset.project, el.dataset.run); break;
  }
}

// A run whose request is decided but whose wake was dropped: POST /api/approve wakes it into the decision (operators
// only; the request's response stays the decision — no new approval is recorded).
async function resumeDecidedRun(project, runId) {
  if (decisionBusy(runId)) return;
  let message = "";
  await sendDecision(runId, { act: "run-resume" }, async () => {
    try {
      message = (await postJson("/api/approve", { project, run_id: runId })).reply || "";
      inbox.actionError = "";
    } catch (e) {
      message = inbox.actionError = e.detail || e.message;
    }
  });
  if (message) alert(message);
  if (inbox.detail?.id) inbox.detail = await api(`${DECISIONS_API}/${encodeURIComponent(inbox.detail.id)}`).catch(() => inbox.detail);
  if (runPanelRec?.id === runId) {
    const rec = await api(`/api/run/${encodeURIComponent(runId)}?project=${encodeURIComponent(project)}`).catch(() => null);
    if (rec) setRunRecord(rec);
  }
  if (location.hash.startsWith("#/requests")) renderInboxDetail();
  refresh();
}

function onInboxChange(e) {
  const id = e.target.id;
  if (id === "inbox-sort") {
    inbox.sort = e.target.value;
    renderInboxRows();
  } else if (["inbox-project", "inbox-kind", "inbox-status"].includes(id)) {
    location.hash = inboxHash({ project: $("#inbox-project").value, kind: $("#inbox-kind").value, status: $("#inbox-status").value });
  }
}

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
    loadMemoryDetail(r.id);
  } else {
    memoryView.listHash = location.hash;
    loadMemoryList(true);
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
      ${inboxSelect("memory-project", t("inbox.filter.project"), r.project, all.concat([...names].sort().map((n) => [n, n])))}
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
function memoryContentHtml(v) {
  const scopes = (v.scopes || []).map((s) => `<code>${esc(s.value ? `${s.type}: ${s.value}` : s.type)}</code>`).join(" ");
  const tags = (v.tags || []).map((tag) => badge(tag, "memtag")).join(" ");
  return `<div class="memcontent">
      <div class="memhead">${badge(memoryKindLabel(v.kind), `memkind ${esc(v.kind)}`)} <span class="memtitle">${esc(v.title)}</span></div>
      <pre class="membody">${esc(v.body)}</pre>
      ${apprRow(t("memory.scopes"), scopes || `<span class="inboxdim">${esc(t("memory.wholeProject"))}</span>`)}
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
      ${memoryContentHtml(v)}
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
    case "memory-more": loadMemoryList(false); break;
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
  refresh({ force: true });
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

function selectProject(name) {
  if (state.selected !== name) { state.openLoop = null; state.graphOpen = null; }
  state.selected = name;
  renderProjects();
  renderDetail(name);
  prefetchLoopSpecs(name);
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

// Detail view = re-rendered header/loops (#detail-main) + run history
// (#histview). The history is only rebuilt on project switch, so that
// auto-refresh renders neither discard the filter focus nor the loaded pages.
function renderDetail(name) {
  ++detailRenderSeq;
  const p = state.projects.find((x) => x.name === name);
  const el = $("#detail");
  if (!p || p.error) { el.innerHTML = `<div class="placeholder">${esc(p ? p.error : t("detail.notFound"))}</div>`; return; }
  if (!$("#detail-main") || $("#histview").dataset.project !== name) {
    el.innerHTML = `<div id="detail-main"></div><div id="histview" class="histview"></div>`;
    openHistory(name);
  }
  // Graph view mode: the graph replaces the loop list (no extra panel).
  const graphMode = state.graphOpen === name;
  $("#detail-main").innerHTML = `
    <div class="row" style="margin-bottom:14px">
      <div>
        <div style="font-family:var(--mono);font-size:17px;font-weight:700">${esc(p.name)}</div>
        <div style="color:var(--dim);font-size:12px">${esc(p.description)} · ${esc(p.root)}</div>
      </div>
      <span class="row" style="margin-left:auto">${stateBadge(p.state)}${stateButtons(p.name, null, p.state)}</span>
      <button class="ghost" data-act="toggle-spec" data-name="${esc(p.name)}">${esc(t("detail.spec"))}</button>
      <button class="ghost" data-act="toggle-graph" data-name="${esc(p.name)}">${esc(t(graphMode ? "detail.list" : "detail.graph"))}</button>
    </div>
    <div id="specview" class="specview hidden"></div>
    ${graphMode
      ? `<div id="graphview" class="graphview">
          <div id="graphcanvas" class="graphcanvas"></div>
          <div id="graphnode" class="graphnode hidden"></div>
          <div id="graphbar" class="graphbar hidden">
            <span class="graphnode-dirty">${esc(t("graph.dirty"))}</span>
            <span class="graphnode-err" id="graphbar-err"></span>
            <button class="ghost" title="${esc(t("graph.discardTitle"))}" data-act="graph-discard">${esc(t("graph.discard"))}</button>
            <button class="run" data-act="graph-save">${esc(t("graph.save"))}</button>
          </div>
        </div>`
      : p.loops.map((l) => `
      <div class="loop ${l.effective_state === "disabled" ? "disabled" : ""}" id="loop-${esc(l.name)}" data-act="toggle-loop-spec" data-name="${esc(p.name)}" data-loop="${esc(l.name)}" title="${esc(t("detail.loopSpecHint"))}">
        <div class="row" style="margin-bottom:4px">
          <h3 style="margin:0">${esc(l.name)}<span class="loophint">▸ spec</span>${stateBadge({ state: l.effective_state, until: l.effective_until })}</h3>
          <span style="margin-left:auto">${l.triggers.map((tr) => badge(tr, "trig")).join("")}</span>
        </div>
        <div class="ldesc">${esc(l.description)}</div>
        <div class="row">
          ${l.steps.map((s) => `<span class="stepchip">${esc(s)}</span>`).join("")}
          ${l.last ? badge(statusLabel(runStatusKey(l.last)) + " · " + fmtDateTime(l.last.finished), runStatusKey(l.last)) + kindBadge(l.last) + verdictBadge(l.last) : badge(t("detail.neverRun"))}
          ${stateButtons(p.name, l.name, l.state)}
          ${l.effective_state === "disabled"
            ? `<span class="runlock" title="${esc(runLockReason(p))}" data-stop><button class="run" disabled>${esc(t("detail.run"))}</button></span>`
            : `<button class="run" data-act="start-run" data-name="${esc(p.name)}" data-loop="${esc(l.name)}">${esc(t("detail.run"))}</button>`}
        </div>
        <div class="loopspec hidden" id="loopspec-${esc(l.name)}"></div>
      </div>`).join("")}`;
  // Restore the kept-open loop spec after a re-render (auto-refresh).
  if (state.openLoop) openLoopSpec(name, state.openLoop);
  // Restore the open graph after a (forced) re-render
  // (from graphDrafts — no own fetch, so parallel renders don't race).
  if (state.graphOpen === name) loadGraph(name);
  // Graph card: delegated input handler (field change → draft update).
  // #graphnode is re-created on every renderDetail → exactly one listener.
  const gn = $("#graphnode");
  if (gn) gn.addEventListener("input", graphNodeInput);
}

// ---- History: searchable, paginated run list (issue #163) ----
const HISTORY_STATUSES = ["running", "queued", "needs_approval", "approval_queued", "pass", "fail", "error", "rejected"];
const HISTORY_PAGE_SIZE = 20;
const HISTORY_MAX_PAGE_SIZE = 200; // = runsearch.MAX_PAGE_SIZE (server truncates above this)
const HISTORY_EMPTY_FILTER = { q: "", from: "", to: "", status: "", failure_kind: "", loop: "" };
let histFilter = { ...HISTORY_EMPTY_FILTER };
let histRuns = [];
let histCursor = null;
let histHtml = "";
let histSeq = 0; // only reset/more count up → discard outdated responses
let histBusy = false; // reset/more in flight → suspend refresh (would overwrite the new page)
let histTimer = null;

// Build a project's history (filters reset) and load the first page.
// Only called on project switch — see renderDetail.
function openHistory(name) {
  const p = state.projects.find((x) => x.name === name);
  const el = $("#histview");
  if (!p || !el) return;
  el.dataset.project = name;
  histFilter = { ...HISTORY_EMPTY_FILTER };
  histRuns = [];
  histCursor = null;
  histHtml = "";
  const opt = (label) => (v) => `<option value="${esc(v)}">${esc(v ? label(v) : t("history.all"))}</option>`;
  el.innerHTML = `
    <h4>${esc(t("history.title"))}</h4>
    <div class="histfilters">
      <input id="h-q" type="search" placeholder="${esc(t("history.search"))}">
      <label>${esc(t("history.from"))} <input id="h-from" type="date"></label>
      <label>${esc(t("history.to"))} <input id="h-to" type="date"></label>
      <select id="h-status" title="${esc(t("history.status"))}">${["", ...HISTORY_STATUSES].map(opt(statusLabel)).join("")}</select>
      <select id="h-kind" title="${esc(t("history.kind"))}">${["", ...FAILURE_KINDS].map(opt(kindLabel)).join("")}</select>
      <select id="h-loop" title="${esc(t("history.loop"))}">${["", ...p.loops.map((l) => l.name)].map(opt((n) => n)).join("")}</select>
    </div>
    <div id="h-list"></div>
    <button id="h-more" class="ghost hidden">${esc(t("history.more"))}</button>`;
  const onChange = () => { clearTimeout(histTimer); histTimer = setTimeout(() => loadHistory(name, "reset"), 250); };
  for (const [id, key] of [["h-q", "q"], ["h-from", "from"], ["h-to", "to"], ["h-status", "status"], ["h-kind", "failure_kind"], ["h-loop", "loop"]]) {
    $("#" + id).addEventListener("input", (e) => { histFilter[key] = e.target.value; onChange(); });
  }
  $("#h-list").addEventListener("click", onHistoryClick);
  $("#h-more").addEventListener("click", () => loadHistory(name, "more"));
  loadHistory(name, "reset");
}

// Load a page. mode:
// - "reset":   new search from the start (filters changed / project opened)
// - "more":    append the next page via cursor
// - "refresh": update already-loaded runs in place (auto-refresh,
//              after actions). Loads as many as are already shown, so the
//              list doesn't shrink to page 1 and the scroll doesn't jump.
async function loadHistory(name, mode) {
  if (!$("#h-list") || $("#histview").dataset.project !== name) return;
  const isRefresh = mode === "refresh";
  if (isRefresh && histBusy) return;
  const seq = isRefresh ? histSeq : ++histSeq;
  if (!isRefresh) histBusy = true;
  const loaded = histRuns.length;
  const limit = isRefresh ? Math.min(Math.max(loaded, HISTORY_PAGE_SIZE), HISTORY_MAX_PAGE_SIZE) : HISTORY_PAGE_SIZE;
  const qs = new URLSearchParams({ project: name, ...histFilter, limit });
  if (mode === "more" && histCursor) qs.set("cursor", histCursor);
  // Drop empty filters, but always send "q": switches the API into search mode.
  for (const [k, v] of [...qs]) if (!v && k !== "q") qs.delete(k);
  let data;
  try {
    data = await api(`/api/runs?${qs}`);
  } catch (e) {
    if (isRefresh || seq !== histSeq) return; // refresh error (briefly offline): keep the list
    histBusy = false;
    histHtml = "";
    if ($("#h-list")) $("#h-list").innerHTML = `<div class="runerr">✖ ${esc(e.message)}</div>`;
    return;
  }
  if (seq !== histSeq || !$("#h-list")) return;
  histBusy = false;
  if (mode === "more") {
    histRuns = histRuns.concat(data.runs);
    histCursor = data.next_cursor;
  } else if (isRefresh && loaded > limit) {
    // More loaded than a single request may deliver: replace the head, keep rest + cursor.
    const ids = new Set(data.runs.map((r) => r.id));
    histRuns = data.runs.concat(histRuns.slice(limit).filter((r) => !ids.has(r.id)));
  } else {
    histRuns = data.runs;
    histCursor = data.next_cursor;
  }
  renderHistoryList();
}

function renderHistoryList() {
  const html = histRuns.length ? histRuns.map((r) => `
    <div class="histrow" data-run="${esc(r.id)}" data-project="${esc(r.project)}">
      <span class="histmain" data-act="open">
        <span class="histid">${esc(r.id)}</span> ${badge(statusLabel(runStatusKey(r)), runStatusKey(r))}${kindBadge(r)}${verdictBadge(r)}
        <span class="histmeta">${esc(r.loop)} · ${esc(r.trigger)} · ${esc(fmtDateTime(r.started))}</span>
        ${fmtCost(r.cost) ? `<span class="histcost">${esc(fmtCost(r.cost))}</span>` : ""}
        ${r.note ? `<span class="histnote">${esc(r.note)}</span>` : ""}
      </span>
      ${awaitsHuman(r) ? `<span class="histactions">
        <a class="histdecide" href="${esc(decideHash(r))}" data-act="decide">${esc(t("run.decideInInbox"))} →</a>
      </span>` : ""}
    </div>`).join("") : `<div class="histempty">${esc(t("history.empty"))}</div>`;
  // Don't rewrite an unchanged list (no flicker / hover loss on auto-refresh).
  if (html !== histHtml) $("#h-list").innerHTML = histHtml = html;
  $("#h-more").classList.toggle("hidden", !histCursor);
}

// Delegated click handler of the history list: values come from data-* (no inline JS).
function onHistoryClick(e) {
  const act = e.target.closest("[data-act]");
  const row = act && act.closest(".histrow");
  if (!row) return;
  const { run, project } = row.dataset;
  if (act.dataset.act === "open") openRun(run, project);
  // "decide" is a plain link into the inbox: the browser follows it.
}

// Where a waiting run is decided (ADR 0078 stage 2): the page of the request it waits on, else (JSON run store)
// its run gate in the inbox. No list, modal or chat button decides by itself: approve and reject (with a note)
// happen on that page.
function decideHash(rec) {
  const request = rec.approval?.decision_request || rec.decision_request; // run record or run list row
  return inboxHash({ project: rec.project || "", id: request || `${RUN_PREFIX}${rec.id}` });
}

// Optional initial variables (K=V, one per line) for manual runs —
// e.g. issue_number=42 for issue-driven loops (like CLI --var).
// null = the user cancelled.
function promptVars() {
  const raw = prompt(t("run.varsPrompt"));
  if (raw === null) return null;
  const vars = {};
  for (const line of raw.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const i = trimmed.indexOf("=");
    if (i <= 0) {
      alert(t("run.invalidVar", { var: trimmed }));
      return null;
    }
    vars[trimmed.slice(0, i).trim()] = trimmed.slice(i + 1).trim();
  }
  return vars;
}

async function startRun(project, loop) {
  const vars = promptVars();
  if (vars === null) return;
  try {
    const r = await api("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project, loop, vars }),
    });
    // The server returns the run id in the response (BEFORE the worker writes the record
    // to disk) → the panel follows exactly this run by id.
    // (Formerly: search for the "newest run of the loop" — in the race the panel found the
    // OLD run, whose terminal status stopped the polling immediately.)
    if (r.run_id) {
      openRunPanel(`${project} / ${loop} · ${r.run_id}`, r.queued ? "queued" : "running");
      pollRunById(project, r.run_id);
    } else {
      openRunPanel(`${project} / ${loop}`, "running");
    }
  } catch (e) {
    alert(t("run.startFailed", { error: e.message }));
  }
}

// Polls a specific run by id (robust against the start race) until it leaves running/queued; a run that pauses at
// a gate stops the polling: it waits for a human.
async function pollRunById(project, runId) {
  clearTimeout(state.runTimer);
  try {
    const rec = await api(`/api/run/${encodeURIComponent(runId)}?project=${encodeURIComponent(project)}`);
    openRunPanel(`${project} / ${rec.loop} · ${runId}`, rec.status);
    setRunRecord(rec);
    if (runTab === "overview") $("#runlog").scrollTop = $("#runlog").scrollHeight;
  } catch (e) { /* ignore */ }
  const st = $("#runstatus").dataset.status;
  // queued: a manual run waits with priority for the project lock (ADR 0015).
  if (st === "running" || st === "queued") state.runTimer = setTimeout(() => pollRunById(project, runId), 1500);
  refresh();
}

const specCache = {};

async function toggleSpec(name) {
  const el = $("#specview");
  if (!el) return;
  if (!el.classList.contains("hidden")) { el.classList.add("hidden"); return; }
  el.classList.remove("hidden");
  if (!specCache[name]) {
    el.textContent = t("spec.loading");
    try {
      const r = await fetch(`/api/projects/${encodeURIComponent(name)}/spec.yaml`);
      specCache[name] = r.ok ? await r.text() : t("spec.loadFailed", { status: r.status });
    } catch (e) {
      specCache[name] = `✖ ${e.message}`;
    }
  }
  el.textContent = specCache[name];
}

// ---- Spec graph (Cytoscape) — view mode that replaces the loop list ----
// The graph is a DRAFT editor: it renders from an in-memory working copy
// (graphDrafts) of the spec, not from the server payload. Adding/changing/
// removing/reordering loops & steps only changes the draft (dry-run) and
// is written into the spec only via "💾 save". Details/editor of a node
// appear as a floating card (#graphnode) IN the graph, not in the bottom panel.
//
// Layers: top = project + loops (edges colored by trigger type); click on
// a loop → drill-down to its steps as a directed chain from the loop root
// (loop → s1 → s2 → …; only the first step has an edge to the loop).
// Step/loop/project click → card (details + edit). Gray ghost nodes
// ("+ New Loop" / "+ New Step") add nodes.

let graphRenderSeq = 0;
const graphDrafts = {}; // project → working copy of the spec (draft)
const graphSaved = {};  // project → JSON of the last saved draft
const graphBaseHash = {}; // project → _hash of the spec at draft load (optimistic lock)
const graphInherited = {}; // project → { loop → {triggers, steps} } of the `use:` loops (expanded, read-only)
// project → { loop → {triggers, steps, description} }: loops that only come into being on expansion
// (e.g. from the `relay:` block) — read-only, never part of the draft (save doesn't write them).
const graphGenerated = {};
const graphTplParams = {}; // template → params block (null = unknown) — cache for the with: editor
let graphDrill = null;  // { project, loop } — current drill-down layer
let graphCtxTarget = null; // node for which the context menu is open
let graphCtxClose = null;  // document listener that closes the menu
let graphSel = null;     // { kind, id, loop?, index? } — node with an open card

// Trigger type → edge color (literal hex: Cytoscape does not resolve CSS var()).
// Keys = config.TRIGGER_TYPES (manual, cron, on_file, on_issue, on_pr, on_webhook).
const TRIGGER_EDGE_COLORS = {
  manual: "#7d8899", cron: "#d9a441", on_file: "#50b867",
  on_issue: "#9b59b6", on_pr: "#56b6c2", on_webhook: "#e05561",
};
const EDGE_DEFAULT_COLOR = "#56b6c2";
// Display name of a trigger type (i18n `trig.<type>`); unknown → raw type.
const trigLabel = (type) => (type ? tOr(`trig.${type}`, type) : "?");
// Display name of a run/step status (i18n `run.status.<status>`); unknown →
// raw status (closed enum, fallback for old/new statuses).
const statusLabel = (st) => (st ? tOr(`run.status.${st}`, st) : st);

// ---- Draft (in-memory working copy of the spec) ----
// Deep copy of the spec so edits don't touch the fetched spec.
function draftFromSpec(spec) {
  const loops = {};
  for (const [ln, ldef] of Object.entries(spec.loops || {})) {
    if (!ldef || typeof ldef !== "object") continue;
    // Keep ALL keys of the loop definition (worktree, retry, tier,
    // use, with, insert, …) — only triggers/steps get deep-copied. The
    // draft source is the RAW spec (?raw=1): vars stay literal,
    // use:/insert: loops un-inlined. triggers/steps only if the spec has
    // them: an injected `steps: []`/`triggers: []` would overwrite template
    // values in `use:` loops (→ loopList creates them on demand only).
    loops[ln] = { ...ldef };
    for (const key of ["triggers", "steps"]) {
      if (Array.isArray(ldef[key])) loops[ln][key] = ldef[key].map((x) => ({ ...(x || {}) }));
    }
  }
  return {
    description: spec.description || "",
    max_parallel: spec.max_parallel ?? "",
    loops,
  };
}

// Get the steps/triggers list of a draft loop for editing — creates it
// only now, so untouched loops don't write empty lists into the spec.
function loopList(ldef, key) {
  if (!Array.isArray(ldef[key])) ldef[key] = [];
  return ldef[key];
}

// After a removal: drop an empty list of a `use:` loop again — then
// the template values apply again, instead of being overwritten by `[]`.
function pruneEmptyList(ldef, key) {
  if (ldef.use && Array.isArray(ldef[key]) && !ldef[key].length) delete ldef[key];
}

// Own steps editable? `use:` loops inherit their steps from the template; own
// `steps` would replace them entirely (and collide with `insert:`) — there
// only if the raw spec already has own steps.
function loopStepsEditable(ldef) {
  return !ldef.use || Array.isArray(ldef.steps);
}

// Does the draft have unsaved changes? (Comparison with the last save state.)
function draftDirty(name) {
  const d = graphDrafts[name];
  if (!d) return false;
  return JSON.stringify(d) !== (graphSaved[name] ?? "");
}

// Draft → nodes/edges (client-side, so the graph renders from the draft,
// not from a server payload — the graph is the single source of truth).
function draftGraph(name, draft) {
  const nodes = [{ id: `proj:${name}`, kind: "project", label: name }];
  const edges = [];
  const seenTpl = new Set();
  for (const [lname, ldef] of Object.entries(draft.loops || {})) {
    const loopId = `loop:${name}:${lname}`;
    // `use:` loops without own triggers/steps: show the inherited ones
    // (from the expanded spec) — read-only, not part of the draft.
    const inh = ldef.use ? (graphInherited[name] || {})[lname] || {} : {};
    const trigTypes = (Array.isArray(ldef.triggers) ? ldef.triggers : inh.triggers || [])
      .filter((t) => t && t.type).map((t) => String(t.type));
    const stepNames = (ldef.steps || []).map((s, i) => String(s.name || s.type || `step ${i}`));
    nodes.push({ id: loopId, kind: "loop", label: lname, triggers: trigTypes, description: ldef.description || "", steps: stepNames });
    edges.push({ source: `proj:${name}`, target: loopId, kind: "has_loop" });
    (ldef.triggers || []).forEach((t, ti) => {
      const trigId = `trig:${name}:${lname}:${ti}`;
      nodes.push({ id: trigId, kind: "trigger", label: trigLabel(t.type) });
      edges.push({ source: loopId, target: trigId, kind: "has_trigger" });
    });
    if (ldef.use) {
      const tplId = `tpl:${ldef.use}`;
      if (!seenTpl.has(tplId)) { seenTpl.add(tplId); nodes.push({ id: tplId, kind: "template", label: String(ldef.use) }); }
      edges.push({ source: loopId, target: tplId, kind: "uses_template" });
    }
    // Step chain: only the FIRST step hangs off the loop (has_step), the
    // rest follow via next_step — the drill-down shows the execution
    // as a directed chain from the loop root (loop → s1 → s2 → …).
    let prev = null;
    (ldef.steps || []).forEach((s, si) => {
      const stepId = `step:${name}:${lname}:${si}`;
      nodes.push({ id: stepId, kind: "step", label: String(s.name || s.type || `step ${si}`), type: s.type || null, params: Object.fromEntries(Object.entries(s).filter(([k]) => k !== "type")) });
      if (!prev) edges.push({ source: loopId, target: stepId, kind: "has_step" });
      if (prev) edges.push({ source: prev, target: stepId, kind: "next_step" });
      prev = stepId;
    });
    if (!Array.isArray(ldef.steps)) pushReadonlySteps(nodes, edges, name, lname, inh.steps || [], prev);
  }
  // Generated loops (e.g. relay-dispatch/-session/-audit from `relay:`): read-only.
  for (const [lname, gdef] of Object.entries(graphGenerated[name] || {})) {
    if (lname in (draft.loops || {})) continue; // a draft loop of the same name takes precedence
    const loopId = `loop:${name}:${lname}`;
    const trigTypes = gdef.triggers.filter((t) => t && t.type).map((t) => String(t.type));
    const stepNames = gdef.steps.map((s, i) => String(s.name || s.type || `step ${i}`));
    nodes.push({ id: loopId, kind: "gloop", label: lname, triggers: trigTypes, description: gdef.description, steps: stepNames });
    edges.push({ source: `proj:${name}`, target: loopId, kind: "has_loop" });
    pushReadonlySteps(nodes, edges, name, lname, gdef.steps, null);
  }
  return { nodes, edges };
}

// Graph button: toggle view mode (graph ↔ loop list).
function toggleGraph(name) {
  if (state.graphOpen === name) {
    const el = $("#graphcanvas");
    if (el && el._cy) { el._cy.destroy(); el._cy = null; }
    state.graphOpen = null;
    graphDrill = null;
    graphSel = null;
    hideGraphCtx();
    closeGraphCard();
    renderDetail(name);
    return;
  }
  state.graphOpen = name;
  graphDrill = null;
  closeGraphCard();
  renderDetail(name); // whose restore logic calls loadGraph(name)
}

// Load the draft (from the spec) and render it.
async function loadGraph(name) {
  const el = $("#graphcanvas");
  if (!el) return;
  const seq = ++graphRenderSeq;
  if (!graphDrafts[name] || !graphInherited[name]) {
    el.innerHTML = `<div class="graphmsg">${esc(t("graph.loading"))}</div>`;
    try {
      const base = `/api/projects/${encodeURIComponent(name)}/spec`;
      // ?raw=1 → raw (not expanded) spec: draft source with all
      // loop keys, vars literal, use:/insert: un-inlined. _hash for
      // the optimistic lock on save. The expanded spec only provides
      // the (read-only) template steps/triggers of use: loops.
      const [raw, expanded] = await Promise.all([
        graphDrafts[name] ? null : api(`${base}?raw=1`),
        api(base),
      ]);
      if (seq !== graphRenderSeq) return; // project switched
      if (raw) {
        graphDrafts[name] = draftFromSpec(raw);
        graphSaved[name] = JSON.stringify(graphDrafts[name]);
        graphBaseHash[name] = raw._hash || "";
      }
      graphInherited[name] = {};
      const generated = {};
      const rawLoops = raw ? raw.loops || {} : null;
      for (const [ln, ldef] of Object.entries(expanded.loops || {})) {
        if (!ldef || typeof ldef !== "object") continue;
        graphInherited[name][ln] = { triggers: ldef.triggers || [], steps: ldef.steps || [] };
        if (rawLoops && !(ln in rawLoops)) generated[ln] = { ...graphInherited[name][ln], description: ldef.description || "" };
      }
      // Without a fresh raw spec (draft already exists) the known list stays valid.
      if (rawLoops) graphGenerated[name] = generated;
    } catch (e) {
      if (seq === graphRenderSeq) el.innerHTML = `<div class="graphmsg err">${esc(e.message)}</div>`;
      return;
    }
  }
  if (seq !== graphRenderSeq) return; // stale render (project switch)
  renderGraph(name);
}

// Attach a read-only step chain (`tstep`) to a loop: template or generated steps.
function pushReadonlySteps(nodes, edges, name, lname, steps, prev) {
  const loopId = `loop:${name}:${lname}`;
  steps.forEach((s, si) => {
    const stepId = `tstep:${name}:${lname}:${si}`;
    nodes.push({ id: stepId, kind: "tstep", label: String(s.name || s.type || `step ${si}`) });
    if (!prev) edges.push({ source: loopId, target: stepId, kind: "has_step" }); // only the first step hangs off the loop
    if (prev) edges.push({ source: prev, target: stepId, kind: "next_step" });
    prev = stepId;
  });
}

// Loop node (editable or generated)?
function isLoopKind(kind) {
  return kind === "loop" || kind === "gloop";
}

// has_loop edge: label = trigger types of the target loop, color from the first.
function loopEdge(e, byId) {
  const triggers = (byId[e.target] || {}).triggers || [];
  return { ...e, label: triggers.map(trigLabel).join(", "), colorKey: triggers[0] };
}

// Elements of the current layer + ghost nodes:
// Top: project + loops + "+ New Loop";
// Drill-down: project + loop + steps + templates + "+ New Step".
function graphElements(name, g) {
  const byId = {};
  for (const n of g.nodes) byId[n.id] = n;
  if (graphDrill && graphDrill.project === name) {
    const loopId = `loop:${name}:${graphDrill.loop}`;
    const projId = `proj:${name}`;
    // Children exactly via the loop's edges (no ID prefix: loop `a` would
    // otherwise also collect the steps of `a:b`). Only the first step hangs
    // directly off the loop (has_step) — the rest follow via the next_step chain.
    const childIds = new Set(g.edges
      .filter((e) => (e.kind === "uses_template" || e.kind === "has_step") && e.source === loopId)
      .map((e) => e.target));
    for (const e of g.edges) {
      if (e.kind === "next_step" && childIds.has(e.source)) childIds.add(e.target);
    }
    const nodes = g.nodes.filter((n) => n.id === loopId || n.id === projId || childIds.has(n.id));
    const ids = new Set(nodes.map((n) => n.id));
    const edges = g.edges
      .filter((e) => (e.kind === "has_step" || e.kind === "next_step" || e.kind === "uses_template" || (e.kind === "has_loop" && e.target === loopId)) && ids.has(e.source) && ids.has(e.target))
      .map((e) => (e.kind === "has_loop" ? loopEdge(e, byId) : e));
    // Ghost node: append a new step to the chain — not for template loops
    // without own steps (one step would replace all template steps). The
    // ghost hangs at the CHAIN END (new steps are appended to the end),
    // for a loop without steps at the loop itself.
    const ldef = (graphDrafts[name] || { loops: {} }).loops[graphDrill.loop];
    if (ldef && loopStepsEditable(ldef)) {
      const n = (ldef.steps || []).length;
      const lastStepId = n ? `step:${name}:${graphDrill.loop}:${n - 1}` : loopId;
      nodes.push({ id: "ghost:step", kind: "ghost", label: t("graph.ghostStep"), ghost: "step" });
      edges.push({ source: lastStepId, target: "ghost:step", kind: "ghost_edge" });
    }
    return { nodes, edges };
  }
  const nodes = g.nodes.filter((n) => n.kind === "project" || isLoopKind(n.kind));
  const ids = new Set(nodes.map((n) => n.id));
  const edges = g.edges
    .filter((e) => e.kind === "has_loop" && ids.has(e.source) && ids.has(e.target))
    .map((e) => loopEdge(e, byId));
  // Ghost node: create a new loop.
  nodes.push({ id: "ghost:loop", kind: "ghost", label: t("graph.ghostLoop"), ghost: "loop" });
  edges.push({ source: `proj:${name}`, target: "ghost:loop", kind: "ghost_edge" });
  return { nodes, edges };
}

// Cytoscape stylesheet: literal hex (Cytoscape does not resolve CSS var()).
const GRAPH_STYLE = [
  { selector: "node", style: { "label": "data(label)", "color": "#d8dee7", "font-size": 11, "text-valign": "bottom", "text-halign": "center", "text-margin-y": 4, "text-background-color": "#15181d", "text-background-opacity": 0.85, "text-background-padding": 3, "text-wrap": "ellipsis", "text-max-width": "140px" } },
  { selector: 'node[kind="project"]', style: { "background-color": "#4a90d9", "shape": "ellipse", "width": 46, "height": 46, "font-size": 13, "font-weight": "bold" } },
  { selector: 'node[kind="loop"]', style: { "background-color": "#50b867", "shape": "round-rectangle", "width": 36, "height": 36 } },
  // Generated loops (e.g. from `relay:`): read-only, faded + dashed.
  { selector: 'node[kind="gloop"]', style: { "background-color": "#50b867", "background-opacity": 0.35, "border-color": "#50b867", "border-width": 1.5, "border-style": "dashed", "shape": "round-rectangle", "width": 36, "height": 36 } },
  { selector: 'node[kind="step"]', style: { "background-color": "#e0a030", "shape": "rectangle", "width": 28, "height": 28, "font-size": 10 } },
  { selector: 'node[kind="trigger"]', style: { "background-color": "#9b59b6", "shape": "diamond", "width": 20, "height": 20, "font-size": 9 } },
  { selector: 'node[kind="template"]', style: { "background-color": "#e05561", "shape": "hexagon", "width": 30, "height": 30 } },
  // Steps inherited from the template (read-only): faded + dashed.
  { selector: 'node[kind="tstep"]', style: { "background-color": "#e0a030", "background-opacity": 0.35, "border-color": "#e0a030", "border-width": 1.5, "border-style": "dashed", "shape": "rectangle", "width": 28, "height": 28, "font-size": 10, "color": "#7d8899" } },
  { selector: 'node[kind="ghost"]', style: { "background-opacity": 0, "border-color": "#5a6472", "border-width": 1.5, "border-style": "dashed", "color": "#7d8899", "shape": "round-rectangle", "width": 40, "height": 30, "font-size": 10, "cursor": "pointer" } },
  { selector: "node:selected", style: { "border-color": "#ffb454", "border-width": 2.5 } },
  { selector: "edge", style: { "width": 1.5, "line-color": "#3a4250", "curve-style": "straight", "label": "data(label)", "font-size": 9, "color": "#7d8899", "text-background-color": "#15181d", "text-background-opacity": 0.85, "text-background-padding": 2 } },
  { selector: 'edge[kind="has_loop"]', style: { "width": 2 } },
  // Step chain (has_step = entry at the loop, next_step = chain): both
  // with arrows so the execution direction is visible (loop → s1 → s2 → …).
  { selector: 'edge[kind="has_step"]', style: { "line-color": "#e0a030", "target-arrow-shape": "triangle", "target-arrow-color": "#e0a030", "arrow-scale": 0.7 } },
  { selector: 'edge[kind="next_step"]', style: { "line-color": "#e0a030", "target-arrow-shape": "triangle", "target-arrow-color": "#e0a030", "arrow-scale": 0.7 } },
  { selector: 'edge[kind="uses_template"]', style: { "line-color": "#e05561", "line-style": "dashed" } },
  { selector: 'edge[kind="ghost_edge"]', style: { "line-color": "#5a6472", "line-style": "dashed", "width": 1 } },
];

function renderGraph(name) {
  const el = $("#graphcanvas");
  if (!el) return;
  const draft = graphDrafts[name];
  if (!draft) return;
  if (el._cy) { el._cy.destroy(); el._cy = null; }
  el.innerHTML = "";
  if (!window.cytoscape) { el.innerHTML = `<div class="graphmsg err">${esc(t("graph.cytoscapeMissing"))}</div>`; return; }
  const g = draftGraph(name, draft);
  const { nodes, edges } = graphElements(name, g);
  if (!nodes.length) { el.innerHTML = `<div class="graphmsg">${esc(t("graph.empty"))}</div>`; return; }
  const els = [
    ...nodes.map((n) => ({
      data: { id: n.id, label: n.label, kind: n.kind, type: n.type || null, ghost: n.ghost || null },
    })),
    ...edges.map((e) => ({
      data: { id: `${e.source}→${e.target}:${e.kind}`, source: e.source, target: e.target, kind: e.kind, label: e.label || "" },
      // Color the has_loop edge after the loop's (first) trigger type (raw type as key).
      style: e.kind === "has_loop" ? { "line-color": TRIGGER_EDGE_COLORS[e.colorKey] || EDGE_DEFAULT_COLOR } : undefined,
    })),
  ];
  const cy = cytoscape({
    container: el,
    elements: els,
    style: GRAPH_STYLE,
    layout: { name: "breadthfirst", directed: true, padding: 16, spacingFactor: 1.15 },
    minZoom: 0.2,
  });
  el._cy = cy;
  wireGraphEvents(cy, name);
  updateGraphDirtyBadge(name);
  // Re-position the open card after the (re-)render.
  if (graphSel && graphSel.project === name) positionGraphCard(name);
}

// Loop name from a loop node ID (`loop:<project>:<loop>`) — exact by
// prefix, since project/loop names may themselves contain ":".
function loopNameFromId(name, id) {
  return id.slice(`loop:${name}:`.length);
}

// Step node ID (`step:<project>:<loop>:<i>`) → { loop, index }.
function stepInfoFromId(name, id) {
  const rest = id.slice(id.indexOf(":") + 1 + name.length + 1); // `step:` or `tstep:`
  const i = rest.lastIndexOf(":");
  return { loop: rest.slice(0, i), index: parseInt(rest.slice(i + 1), 10) };
}

// Click: loop → drill-down; step/loop/project → card (details+edit);
// Ghost → create node; project (in drill-down) → back. Right-click: menu.
function wireGraphEvents(cy, name) {
  cy.on("tap", "node", (ev) => {
    hideGraphCtx();
    const n = ev.target;
    const kind = n.data("kind");
    const id = n.data("id");
    if (kind === "ghost") {
      graphGhostAdd(name, n.data("ghost"));
      return;
    }
    if (isLoopKind(kind)) {
      // Loop click: drill-down only (the card would cover the navigation).
      // Edit a loop = right-click → "✎ edit".
      graphDrill = { project: name, loop: loopNameFromId(name, id) };
      graphSel = null;
      closeGraphCard();
      renderGraph(name);
      return;
    }
    if (kind === "project") {
      if (graphDrill) { graphDrill = null; graphSel = null; closeGraphCard(); renderGraph(name); return; }
      graphSel = { project: name, kind: "project", id };
      openGraphCard(name);
      return;
    }
    if (kind === "step" || kind === "tstep") {
      const info = stepInfoFromId(name, id);
      graphSel = { project: name, kind, id, loop: info.loop, index: info.index };
      openGraphCard(name);
    }
  });
  // cxttap = right-click in Cytoscape 3.30.x (there is no "cxtadd" event).
  cy.on("cxttap", "node", (ev) => {
    ev.originalEvent.preventDefault();
    showGraphCtx(ev.originalEvent.clientX, ev.originalEvent.clientY, ev.target);
  });
  // Card follows the node on pan/zoom.
  cy.on("pan zoom", () => { if (graphSel && graphSel.project === name) positionGraphCard(name); });
}

// Ghost node clicked → put a default node into the draft (dry-run) + open the card.
function graphGhostAdd(name, ghost) {
  const draft = graphDrafts[name];
  if (!draft) return;
  if (ghost === "loop") {
    let ln = "new-loop";
    let i = 2;
    while (draft.loops[ln]) ln = `new-loop-${i++}`;
    draft.loops[ln] = { description: "", triggers: [{ type: "manual" }], steps: [{ type: "shell", name: "new-step", cmd: "echo TODO" }] };
    graphSel = { project: name, kind: "loop", id: `loop:${name}:${ln}`, loop: ln };
    renderGraph(name);
    openGraphCard(name);
  } else if (ghost === "step") {
    if (!graphDrill || graphDrill.project !== name) return;
    const ldef = draft.loops[graphDrill.loop];
    if (!ldef || !loopStepsEditable(ldef)) return;
    const steps = loopList(ldef, "steps");
    steps.push({ type: "shell", name: "new-step", cmd: "echo TODO" });
    const idx = steps.length - 1;
    graphSel = { project: name, kind: "step", id: `step:${name}:${graphDrill.loop}:${idx}`, loop: graphDrill.loop, index: idx };
    renderGraph(name);
    openGraphCard(name);
  }
}

// ---- Floating node card (#graphnode) — details + edit IN the graph ----
// Absolute card in #graphview, anchored at the clicked node (renderedPosition),
// follows on pan/zoom. Edits the draft (dry-run); save writes the spec.
function cardHead(title) {
  // `title` is already HTML (callers escape dynamic values themselves), e.g.
  // the step card with <span class="dim">…</span> — do NOT escape here.
  return `<div class="graphnode-head"><b>${title}</b><button class="ghost" title="${esc(t("graph.cardClose"))}" data-act="close-card">✕</button></div>`;
}

function cardFoot(name) {
  return `<div class="graphnode-foot">
    <span class="graphnode-dirty" id="graphnode-dirty"></span>
    <span class="graphnode-err" id="graphnode-err"></span>
    <button class="ghost" title="${esc(t("graph.discardTitle"))}" data-act="graph-discard">${esc(t("graph.discard"))}</button>
    <button class="run" data-act="graph-save">${esc(t("graph.save"))}</button>
  </div>`;
}

function openGraphCard(name) {
  renderGraphCard(name);
  positionGraphCard(name);
}

function closeGraphCard() {
  const el = $("#graphnode");
  if (el) { el.classList.add("hidden"); el.innerHTML = ""; }
  graphSel = null;
  if (state.selected) updateGraphDirtyBadge(state.selected); // show the save bar again if needed
}

// Loop definition that the card edits (step/loop card) — from draft + graphSel.
function graphCardLoop(name) {
  const draft = graphDrafts[name];
  if (!draft || !graphSel) return null;
  return draft.loops[graphSel.loop] || null;
}

function renderGraphCard(name) {
  const el = $("#graphnode");
  if (!el || !graphSel) return;
  const draft = graphDrafts[name];
  if (!draft) return;
  let html = "";
  if (graphSel.kind === "project") {
    html = cardHead(`✎ ${esc(name)}`) + `
      <div class="graphnode-body">
        <div class="ge-field"><label>${esc(t("graph.field.description"))}</label><input data-gn="description" value="${esc(draft.description)}"></div>
        <div class="ge-field"><label>${esc(t("graph.field.max_parallel"))}</label><input type="number" min="1" data-gn="max_parallel" value="${esc(draft.max_parallel)}"></div>
      </div>` + cardFoot(name);
  } else if (graphSel.kind === "loop") {
    const ldef = graphCardLoop(name);
    if (!ldef) { closeGraphCard(); return; }
    const trigs = (ldef.triggers || []).map((t, i) => geTriggerRow(t, i)).join("");
    const steps = (ldef.steps || []).map((s, i) => geStepCard(s, i)).join("");
    // Template loops (`use:`): show inherited triggers/steps as a hint only.
    const inh = (graphInherited[name] || {})[graphSel.loop] || {};
    const tpl = esc(ldef.use || "");
    const inhList = (xs, f) => xs.map((x) => esc(String(f(x)))).join(", ") || "—";
    const trigsEmpty = ldef.use && !Array.isArray(ldef.triggers)
      ? `<div class="ge-empty">${t("graph.inheritedTriggers", { tpl, list: inhList(inh.triggers || [], (tr) => trigLabel(tr.type)) })}</div>`
      : `<div class="ge-empty">${esc(t("graph.noTriggers"))}</div>`;
    const stepsBlock = loopStepsEditable(ldef)
      ? `<div id="ge-steps">${steps || `<div class="ge-empty">${esc(t("graph.noSteps"))}</div>`}</div>
        <button class="ghost" data-act="card-add-step">${esc(t("graph.addStep"))}</button>`
      : `<div id="ge-steps"><div class="ge-empty">${t("graph.inheritedSteps", { tpl, list: inhList(inh.steps || [], (s) => s.name || s.type || "step") })}</div></div>`;
    // Template loops (`use:`): with: parameters editable (fields are
    // loaded asynchronously from /api/templates/<tpl>/params → renderGraphWithFields).
    const withBlock = ldef.use
      ? `<div class="ge-sec">${esc(t("graph.withSection", { tpl: ldef.use }))}</div>
        <div id="ge-with">${esc(t("graph.withLoading"))}</div>`
      : "";
    html = cardHead(`✎ ${esc(graphSel.loop)}`) + `
      <div class="graphnode-body">
        <div class="ge-field"><label>${esc(t("graph.field.name"))}</label><input data-gn="name" value="${esc(graphSel.name || graphSel.loop)}"></div>
        <div class="ge-field"><label>${esc(t("graph.field.description"))}</label><input data-gn="description" value="${esc(ldef.description || "")}"></div>
        ${withBlock}
        <div class="ge-sec">${esc(t("graph.triggers"))}</div>
        <div id="ge-triggers">${trigs || trigsEmpty}</div>
        <button class="ghost" data-act="card-add-trigger">${esc(t("graph.addTrigger"))}</button>
        <div class="ge-sec">${esc(t("graph.steps"))}</div>
        ${stepsBlock}
        <div class="ge-step-actions" style="margin-top:8px">
          <button class="ghost" title="${esc(t("graph.removeLoopTitle"))}" data-act="card-remove-loop">${esc(t("graph.removeLoop"))}</button>
        </div>
      </div>` + cardFoot(name);
  } else if (graphSel.kind === "gloop") {
    html = generatedLoopCard(name, graphSel.loop);
    if (!html) { closeGraphCard(); return; }
  } else if (graphSel.kind === "tstep") {
    html = readonlyStepCard(name, graphSel.loop, graphSel.index);
    if (!html) { closeGraphCard(); return; }
  } else if (graphSel.kind === "step") {
    const ldef = graphCardLoop(name);
    const s = ldef && (ldef.steps || [])[graphSel.index];
    if (!s) { closeGraphCard(); return; }
    const type = s.type || "shell";
    const fields = geSchemaFor("step", type).map((d) => geFieldHtml("step", type, d, s, graphSel.index)).join("");
    const extra = geExtraHtml("step", type, s, graphSel.index);
    html = cardHead(`✎ ${esc(s.name || s.type || "step")} <span class="dim">(${graphSel.index + 1}/${ldef.steps.length} · ${esc(graphSel.loop)})</span>`) + `
      <div class="graphnode-body">
        <div class="ge-field"><label>${esc(t("graph.field.type"))}</label><select data-ge="type" data-ge-kind="step" data-ge-idx="${graphSel.index}">${GE_STEP_TYPES.map((t) => `<option value="${esc(t)}"${t === type ? " selected" : ""}>${esc(t)}</option>`).join("")}</select></div>
        <div class="ge-field"><label>${esc(t("graph.field.name"))}</label><input data-ge="name" data-ge-kind="step" data-ge-idx="${graphSel.index}" value="${esc(s.name || "")}"></div>
        ${fields}${extra}
        <div class="ge-step-actions" style="margin-top:8px">
          <button class="ghost" title="${esc(t("graph.moveUp"))}" data-act="card-move-step" data-dir="-1">↑</button>
          <button class="ghost" title="${esc(t("graph.moveDown"))}" data-act="card-move-step" data-dir="1">↓</button>
          <button class="ghost" title="${esc(t("graph.remove"))}" data-act="card-remove-step">${esc(t("graph.remove"))}</button>
        </div>
      </div>` + cardFoot(name);
  }
  el.innerHTML = html;
  el.classList.remove("hidden");
  updateGraphDirtyBadge(name);
  // Load the with: fields of the `use:` loop asynchronously (template params).
  if (graphSel.kind === "loop") {
    const ldef = graphCardLoop(name);
    if (ldef && ldef.use) renderGraphWithFields(name);
  }
}

// with: values ↔ input text: edited as JSON literals (3, true, [1,2]);
// anything that is not JSON stays a string.
function withToText(v) {
  return typeof v === "string" ? v : JSON.stringify(v);
}
function withFromText(text) {
  const s = text.trim();
  if (s === "") return undefined;
  try {
    return JSON.parse(s);
  } catch (e) {
    return text;
  }
}

// Load the template parameters (with:) of a `use:` loop (cached) and render them
// as edit fields in the loop card. Default = template default;
// a `null` default = required field (marked with *).
async function renderGraphWithFields(name) {
  const ldef = graphCardLoop(name);
  if (!ldef || !ldef.use) return;
  const tpl = ldef.use;
  // Cache per project+template (project-local templates take precedence);
  // errors (null = with: not editable) are not cached.
  const ckey = `${name}/${tpl}`;
  let params = graphTplParams[ckey];
  if (params === undefined) {
    try {
      const data = await api(`/api/templates/${encodeURIComponent(tpl)}/params?project=${encodeURIComponent(name)}`);
      params = graphTplParams[ckey] = data.params || {};
    } catch (e) {
      params = null;
    }
  }
  // Card closed/changed in the meantime → don't render anymore.
  const cur = graphCardLoop(name);
  const box = $("#ge-with");
  if (!cur || cur.use !== tpl || !box) return;
  if (params === null) {
    box.innerHTML = `<div class="ge-empty">${esc(t("graph.withUnknown", { tpl }))}</div>`;
    return;
  }
  const keys = Object.keys(params);
  if (!keys.length) {
    box.innerHTML = `<div class="ge-empty">${esc(t("graph.withNone"))}</div>`;
    return;
  }
  const withVals = cur.with || {};
  box.innerHTML = keys
    .map((k) => {
      const val = withVals[k] !== undefined ? withVals[k] : params[k] ?? "";
      const req = params[k] === null ? " *" : "";
      return `<div class="ge-field"><label>${esc(k)}${req}</label><input data-gw="${esc(k)}" value="${esc(withToText(val))}"></div>`;
    })
    .join("");
}

// ---- Read-only cards: generated loops (e.g. `relay:`) and their/template steps ----
// Value for display: strings literal (prompts, cmd), everything else as JSON.
function roValue(v) {
  return typeof v === "string" ? v : JSON.stringify(v, null, 2);
}

function roFields(obj, skip) {
  return Object.entries(obj || {})
    .filter(([k]) => !skip.includes(k))
    .map(([k, v]) => `<div class="ge-field"><label>${esc(k)}</label><pre class="ge-ro">${esc(roValue(v))}</pre></div>`)
    .join("");
}

function roSourceNote(name, loop) {
  const generated = loop in (graphGenerated[name] || {});
  const use = ((graphDrafts[name] || { loops: {} }).loops[loop] || {}).use;
  const src = generated ? t("graph.roGenerated") : t("graph.roTemplate", { use: `<b>${esc(use || "?")}</b>` });
  return `<div class="ge-empty">${t("graph.roNote", { src })}</div>`;
}

function generatedLoopCard(name, loop) {
  const gdef = (graphGenerated[name] || {})[loop];
  if (!gdef) return "";
  const trigs = gdef.triggers.map((t) => `<div class="ge-field"><label>${esc(t.type || "?")}</label><pre class="ge-ro">${esc(roValue(Object.fromEntries(Object.entries(t).filter(([k]) => k !== "type"))))}</pre></div>`).join("");
  const steps = gdef.steps.map((st, i) => `<div class="ge-field"><label>${i + 1}. ${esc(st.name || st.type || "step")}</label><pre class="ge-ro">${esc(st.type || "")}</pre></div>`).join("");
  return cardHead(`ⓘ ${esc(loop)}`) + `
    <div class="graphnode-body">
      ${roSourceNote(name, loop)}
      ${gdef.description ? `<div class="ge-field"><label>description</label><pre class="ge-ro">${esc(gdef.description)}</pre></div>` : ""}
      <div class="ge-sec">Triggers</div>${trigs || '<div class="ge-empty">no triggers</div>'}
      <div class="ge-sec">Steps</div>${steps || '<div class="ge-empty">no steps</div>'}
    </div>`;
}

function readonlyStepCard(name, loop, index) {
  const steps = ((graphInherited[name] || {})[loop] || {}).steps || [];
  const st = steps[index];
  if (!st) return "";
  return cardHead(`ⓘ ${esc(st.name || st.type || "step")} <span class="dim">(${index + 1}/${steps.length} · ${esc(loop)})</span>`) + `
    <div class="graphnode-body">
      ${roSourceNote(name, loop)}
      <div class="ge-field"><label>type</label><pre class="ge-ro">${esc(st.type || "shell")}</pre></div>
      ${roFields(st, ["name", "type"])}
    </div>`;
}

// Anchor the card at the node (renderedPosition → canvas coordinates).
function positionGraphCard(name) {
  const el = $("#graphnode");
  const view = $("#graphview");
  const canvas = $("#graphcanvas");
  const cy = canvas && canvas._cy;
  if (!el || !cy || !graphSel) return;
  const node = cy.getElementById(graphSel.id);
  if (!node || node.removed()) return;
  const p = node.renderedPosition();
  const w = el.offsetWidth || 320;
  const h = el.offsetHeight || 200;
  const vw = view.clientWidth;
  const vh = view.clientHeight;
  // Right of the node; on overflow mirror to the left/top.
  let x = p.x + 24;
  let y = p.y - 12;
  if (x + w > vw - 8) x = p.x - w - 24;
  if (x < 8) x = 8;
  if (y + h > vh - 8) y = vh - h - 8;
  if (y < 8) y = 8;
  el.style.left = `${x}px`;
  el.style.top = `${y}px`;
}

// Update the dirty badge in the card footer.
// Show the dirty state: badge in the card resp. save bar in the graph. The
// bar appears only with a closed card (that one has its own save/discard
// in the footer; so the two never overlap) — otherwise after
// "✕ remove loop" (which closes the card) there would be no way left to save.
function updateGraphDirtyBadge(name) {
  const dirty = draftDirty(name);
  const el = $("#graphnode-dirty");
  if (el) el.textContent = dirty ? t("graph.dirtyShort") : "";
  const card = $("#graphnode");
  const cardOpen = card && !card.classList.contains("hidden");
  const bar = $("#graphbar");
  if (bar) bar.classList.toggle("hidden", !dirty || cardOpen);
}

// Show draft-editor errors in the card AND the save bar ("" = clear).
function graphError(msg) {
  for (const id of ["#graphnode-err", "#graphbar-err"]) {
    const el = $(id);
    if (el) el.textContent = msg;
  }
}

// Delegated input handler of the card: field change → draft update (dry-run).
function graphNodeInput(e) {
  const el = e.target;
  const name = state.selected;
  const draft = graphDrafts[name];
  if (!draft || !graphSel) return;
  graphError("");
  // Project fields (description / max_parallel).
  if (el.dataset.gn !== undefined) {
    if (graphSel.kind === "project") {
      if (el.dataset.gn === "description") draft.description = el.value;
      else if (el.dataset.gn === "max_parallel") draft.max_parallel = el.value === "" ? "" : parseInt(el.value, 10);
    } else if (graphSel.kind === "loop") {
      const ldef = graphCardLoop(name);
      if (!ldef) return;
      if (el.dataset.gn === "description") ldef.description = el.value;
      // Name: only remember it (graphSel.name); the draft key is only renamed on save
      // (no re-render per keystroke → focus/cursor stays).
      else if (el.dataset.gn === "name") graphSel.name = el.value.trim();
    }
    updateGraphDirtyBadge(name);
    return;
  }
  // Template parameters (with:) of a `use:` loop (data-gw).
  if (el.dataset.gw !== undefined) {
    const ldef = graphCardLoop(name);
    if (!ldef) return;
    const key = el.dataset.gw;
    ldef.with = ldef.with || {};
    const parsed = withFromText(el.value);
    // Empty → remove the key (template default applies / required field stays missing).
    if (parsed === undefined) delete ldef.with[key];
    else ldef.with[key] = parsed;
    if (!Object.keys(ldef.with).length) delete ldef.with;
    updateGraphDirtyBadge(name);
    return;
  }
  // Step/trigger fields (data-ge).
  if (el.dataset.ge === undefined) return;
  const loop = graphCardLoop(name);
  if (!loop) return;
  const key = el.dataset.ge;
  const kind = el.dataset.geKind;
  const idx = parseInt(el.dataset.geIdx, 10);
  const arr = (kind === "step" ? loop.steps : loop.triggers) || [];
  const obj = arr[idx];
  if (!obj) return;
  // Type switch (step/trigger): the schema changes → re-render (values stay).
  if (key === "type") {
    obj.type = el.value;
    renderGraphCard(name);
    return;
  }
  if (key === "name") { obj.name = el.value; updateGraphDirtyBadge(name); return; }
  if (key === "__extra__") {
    const txt = el.value.trim();
    if (txt === "") return;
    let parsed;
    try { parsed = JSON.parse(txt); } catch (err) { graphError(t("graph.extraError", { error: err.message })); return; }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) { graphError(t("graph.extraNotObject")); return; }
    const schemaKeys = new Set(geSchemaFor(kind, obj.type).map((d) => d[0]));
    for (const k of Object.keys(obj)) if (!schemaKeys.has(k) && k !== "type" && k !== "name") delete obj[k];
    Object.assign(obj, parsed);
    updateGraphDirtyBadge(name);
    return;
  }
  const schema = geSchemaFor(kind, obj.type);
  const def = schema.find((d) => d[0] === key);
  if (!def) return;
  try {
    geSetField(obj, key, def, geReadField(el, def));
    updateGraphDirtyBadge(name);
  } catch (err) {
    graphError(t("graph.fieldError", { key, error: err.message }));
  }
}

// ---- Structural actions of the card (add/move/remove) — edit the draft ----
function graphCardAddStep() {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !loopStepsEditable(ldef)) return;
  loopList(ldef, "steps").push({ type: "shell", name: "new-step", cmd: "echo TODO" });
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardAddTrigger() {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  loopList(ldef, "triggers").push({ type: "manual" });
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardMoveStep(dir) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  const i = graphSel.index;
  const j = i + dir;
  if (!Array.isArray(ldef.steps) || j < 0 || j >= ldef.steps.length) return;
  const tmp = ldef.steps[i];
  ldef.steps[i] = ldef.steps[j];
  ldef.steps[j] = tmp;
  graphSel.index = j;
  graphSel.id = `step:${name}:${graphSel.loop}:${j}`;
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardRemoveStep() {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !Array.isArray(ldef.steps)) return;
  ldef.steps.splice(graphSel.index, 1);
  pruneEmptyList(ldef, "steps");
  closeGraphCard();
  renderGraph(name);
}

// Remove a loop from the draft (dry-run — only effective with save, discard
// brings it back). The drill-down into the loop is reset along with it.
function graphCardRemoveLoop() {
  const name = state.selected;
  const draft = graphDrafts[name];
  if (!draft || !graphSel || graphSel.kind !== "loop") return;
  delete draft.loops[graphSel.loop];
  if (graphDrill && graphDrill.project === name && graphDrill.loop === graphSel.loop) graphDrill = null;
  closeGraphCard();
  renderGraph(name);
}

// ---- Save / discard (the single commit point of the draft editor) ----
// Diff draft vs. last save state → only changed loops + deleted names +
// changed top-level fields. This way a save doesn't overwrite foreign,
// interim changes to other loops (in addition to the optimistic lock via
// base_hash), and untouched fields stay out of the payload.
function draftDelta(name) {
  const draft = graphDrafts[name];
  const saved = graphSaved[name] ? JSON.parse(graphSaved[name]) : { loops: {}, description: "", max_parallel: "" };
  const loops = {};
  const remove_loops = [];
  for (const [ln, ldef] of Object.entries(draft.loops)) {
    if (JSON.stringify(ldef) !== JSON.stringify(saved.loops[ln])) loops[ln] = ldef;
  }
  for (const ln of Object.keys(saved.loops)) {
    if (!(ln in draft.loops)) remove_loops.push(ln);
  }
  const delta = { loops, remove_loops };
  if (draft.description !== (saved.description ?? "")) delta.description = draft.description;
  if (draft.max_parallel !== (saved.max_parallel ?? "")) delta.max_parallel = draft.max_parallel;
  return delta;
}

// Save: PUT the changed loops + deleted names + top-level fields as a spec update
// (base_hash = optimistic lock). The server merges per loop.
async function graphDraftSave() {
  const name = state.selected;
  const draft = graphDrafts[name];
  if (!draft) return;
  graphError("");
  // Rename a loop (name field of the loop card) → switch the draft key only now.
  if (graphSel && graphSel.kind === "loop" && graphSel.name && graphSel.name !== graphSel.loop) {
    const nn = graphSel.name;
    if (draft.loops[nn]) { graphError(t("graph.loopExists", { name: nn })); return; }
    draft.loops[nn] = draft.loops[graphSel.loop];
    delete draft.loops[graphSel.loop];
    const inh = graphInherited[name];
    if (inh && inh[graphSel.loop]) { inh[nn] = inh[graphSel.loop]; delete inh[graphSel.loop]; }
    graphSel.loop = nn;
    graphSel.id = `loop:${name}:${nn}`;
    if (graphDrill && graphDrill.project === name) graphDrill.loop = nn;
  }
  // Validation: every loop needs at least one step — except template loops
  // (`use:`) without own steps, whose steps come from the template.
  for (const [ln, ldef] of Object.entries(draft.loops)) {
    if (loopStepsEditable(ldef) && !(ldef.steps || []).length) { graphError(t("graph.loopNeedsStep", { name: ln })); return; }
  }
  const delta = draftDelta(name);
  const body = { loops: delta.loops };
  // Send top-level fields only if they changed — otherwise e.g.
  // `description: ''` would be written into specs that had no description.
  if (delta.description !== undefined) body.description = delta.description;
  if (delta.max_parallel !== "" && delta.max_parallel != null) body.max_parallel = delta.max_parallel;
  if (delta.remove_loops.length) body.remove_loops = delta.remove_loops;
  if (graphBaseHash[name]) body.base_hash = graphBaseHash[name];
  try {
    const resp = await api(`/api/projects/${encodeURIComponent(name)}/spec`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    graphBaseHash[name] = (resp.spec && resp.spec._hash) || graphBaseHash[name];
  } catch (e) {
    if (e.status === 409) {
      // External change since draft load → draft outdated, reload it.
      delete graphDrafts[name];
      graphError(t("graph.specChanged"));
      await loadGraph(name);
    } else {
      graphError(e.message);
    }
    return;
  }
  graphSaved[name] = JSON.stringify(draft);
  delete graphInherited[name]; // reload the template expansion (loadGraph on re-render)
  // Invalidate all caches of the project (loopSpecCache is keyed per project/loop,
  // specCache per project) — the old no-op `name + "/"` never hit.
  for (const k of Object.keys(loopSpecCache)) if (k.startsWith(name + "/")) delete loopSpecCache[k];
  delete specCache[name];
  // refresh(force) re-renders the detail view; renderDetail calls loadGraph.
  await refresh({ force: true });
  closeGraphCard();
}

// Discard: reset the draft to the last save state.
function graphDraftDiscard() {
  const name = state.selected;
  if (graphSaved[name] == null) return;
  graphDrafts[name] = JSON.parse(graphSaved[name]);
  if (graphSel) graphSel.name = undefined; // discard a pending loop rename as well
  renderGraphCard(name);
  renderGraph(name);
}

// Context menu (right-click): run + stateButtons + "✎ edit" (opens the card).
// State buttons in the menu close it before the status switch (onGraphCtxClick).
function showGraphCtx(x, y, node) {
  const menu = $("#graphctx");
  const name = state.selected;
  const p = state.projects.find((x) => x.name === name);
  if (!menu || !p) return;
  const kind = node.data("kind");
  const id = node.data("id");
  let html = "";
  if (isLoopKind(kind)) {
    const loop = loopNameFromId(name, id);
    const l = (p.loops || []).find((x) => x.name === loop);
    html = (l && l.effective_state === "disabled"
      ? `<button class="ghost" disabled title="${esc(t("graph.ctxRunDisabled"))}">${esc(t("detail.run"))}</button>`
      : `<button class="ghost" data-act="ctx-run">${esc(t("detail.run"))}</button>`)
      + stateButtons(name, loop, l && l.state)
      // Generated loops: details only (the source is e.g. the `relay:` block in the YAML).
      + (kind === "loop"
        ? `<button class="ghost" data-act="ctx-edit">${esc(t("graph.edit"))}</button>`
        : `<button class="ghost" data-act="ctx-edit">${esc(t("graph.details"))}</button>`);
  } else if (kind === "tstep") {
    html = `<button class="ghost" data-act="ctx-edit">${esc(t("graph.details"))}</button>`;
  } else if (kind === "step") {
    html = `<button class="ghost" data-act="ctx-edit">${esc(t("graph.edit"))}</button>`;
  } else if (kind === "project") {
    html = stateButtons(name, null, p.state) + `<button class="ghost" data-act="ctx-edit">${esc(t("graph.edit"))}</button>`;
  }
  if (!html) { hideGraphCtx(); return; }
  graphCtxTarget = { kind, id };
  menu.innerHTML = html;
  menu.classList.remove("hidden");
  const r = menu.getBoundingClientRect();
  menu.style.left = `${Math.max(4, Math.min(x, innerWidth - r.width - 8))}px`;
  menu.style.top = `${Math.max(4, Math.min(y, innerHeight - r.height - 8))}px`;
  if (graphCtxClose) document.removeEventListener("pointerdown", graphCtxClose);
  graphCtxClose = (e) => { if (!menu.contains(e.target)) hideGraphCtx(); };
  document.addEventListener("pointerdown", graphCtxClose);
}

function hideGraphCtx() {
  const menu = $("#graphctx");
  if (menu) menu.classList.add("hidden");
  if (graphCtxClose) { document.removeEventListener("pointerdown", graphCtxClose); graphCtxClose = null; }
  graphCtxTarget = null;
}

function graphCtxRun() {
  const t = graphCtxTarget;
  hideGraphCtx();
  if (t && isLoopKind(t.kind)) startRun(state.selected, loopNameFromId(state.selected, t.id));
}

// "✎ edit" → open the floating card for the node.
function graphCtxEdit() {
  const t = graphCtxTarget;
  hideGraphCtx();
  if (!t) return;
  const name = state.selected;
  if (isLoopKind(t.kind)) {
    graphSel = { project: name, kind: t.kind, id: t.id, loop: loopNameFromId(name, t.id) };
    openGraphCard(name);
  } else if (t.kind === "step" || t.kind === "tstep") {
    const info = stepInfoFromId(name, t.id);
    graphSel = { project: name, kind: t.kind, id: t.id, loop: info.loop, index: info.index };
    openGraphCard(name);
  } else if (t.kind === "project") {
    graphSel = { project: name, kind: "project", id: t.id };
    openGraphCard(name);
  }
}

// ---- Form schema (step/trigger type → fields) — as in the YAML spec ----
// Field definition: [key, label, type, opts?]. Types:
//   text  single line · area  multi line · num  integer · float  decimal
//   bool  checkbox · sel   select (opts.options) · list  comma list
//   json  JSON-Textarea
// Absence = field not set (deleted on save). bool with
// opts.default: checkbox state = value (or default); to default → deleted.
const GE_FIELD = { text: "text", area: "area", num: "num", float: "float", bool: "bool", sel: "sel", list: "list", json: "json" };
const GE_STEP_TYPES = ["shell", "git", "pr", "agent", "report", "http", "llm", "notify", "state", "verify", "review", "pr_review", "pr_merge", "issue", "human_gate"];
const GE_TRIGGER_TYPES = ["manual", "cron", "on_file", "on_issue", "on_pr", "on_webhook"];

// reconcile (on_pr): true/false/"head" — as a select with conversion.
const GE_RECONCILE_TO_STORED = (v) => (v === "" ? undefined : v === "true" ? true : v === "false" ? false : v);
const GE_RECONCILE_TO_DISPLAY = (v) => (v === true ? "true" : v === false ? "false" : v == null ? "" : String(v));

const GE_STEP_SCHEMAS = {
  shell: [
    ["cmd", "cmd", GE_FIELD.area, { required: true }],
    ["workdir", "workdir", GE_FIELD.text],
    ["env", "env (JSON: K → V)", GE_FIELD.json],
    ["timeout", "timeout (s)", GE_FIELD.num],
    ["failure_kind", "failure_kind", GE_FIELD.sel, { options: ["transient", "environment", "outcome", "interrupted"] }],
  ],
  git: [
    ["fetch", "fetch", GE_FIELD.bool],
    ["branch", "branch", GE_FIELD.text],
    ["track", "track", GE_FIELD.bool, { default: true }],
    ["commit", "commit (JSON: {add, message})", GE_FIELD.json],
    ["push", "push", GE_FIELD.bool],
    ["protected", "protected (Liste)", GE_FIELD.list],
  ],
  pr: [
    ["repo", "repo (owner/name)", GE_FIELD.text, { required: true }],
    ["base", "base", GE_FIELD.text],
    ["head", "head", GE_FIELD.text],
    ["title", "title", GE_FIELD.text],
    ["body", "body", GE_FIELD.area],
    ["labels", "labels (Liste)", GE_FIELD.list],
  ],
  agent: [
    ["prompt", "prompt", GE_FIELD.area],
    ["prompt_file", "prompt_file", GE_FIELD.text],
    ["backend", "backend", GE_FIELD.text],
    ["model", "model", GE_FIELD.text],
    ["endpoint", "endpoint", GE_FIELD.text],
    ["github_identity", "github_identity", GE_FIELD.text],
    ["workdir", "workdir", GE_FIELD.text],
    ["timeout", "timeout (s)", GE_FIELD.num],
    ["retries", "retries", GE_FIELD.num],
    ["permissions", "permissions (JSON)", GE_FIELD.json],
  ],
  report: [
    ["text", "text", GE_FIELD.area],
    ["write", "write (path)", GE_FIELD.text],
  ],
  http: [
    ["url", "url", GE_FIELD.text, { required: true }],
    ["method", "method", GE_FIELD.sel, { options: ["GET", "POST", "PUT", "PATCH", "DELETE"] }],
    ["headers", "headers (JSON)", GE_FIELD.json],
    ["body", "body", GE_FIELD.area],
    ["expect", "expect (HTTP status)", GE_FIELD.num],
    ["timeout", "timeout (s)", GE_FIELD.num],
    ["emit", "emit", GE_FIELD.bool],
  ],
  llm: [
    ["prompt", "prompt", GE_FIELD.area, { required: true }],
    ["system", "system", GE_FIELD.area],
    ["model", "model", GE_FIELD.text],
    ["provider", "provider", GE_FIELD.text],
    ["temperature", "temperature", GE_FIELD.float],
    ["max_tokens", "max_tokens", GE_FIELD.num],
    ["schema", "schema (JSON)", GE_FIELD.json],
    ["untrusted", "untrusted", GE_FIELD.bool],
    ["timeout", "timeout (s)", GE_FIELD.num],
  ],
  notify: [
    ["message", "message", GE_FIELD.area],
    ["slack", "slack (JSON)", GE_FIELD.json],
    ["webhooks", "webhooks (JSON)", GE_FIELD.json],
  ],
  state: [
    ["action", "action", GE_FIELD.sel, { options: ["get", "set", "add"], required: true }],
    ["key", "key", GE_FIELD.text, { required: true }],
    ["value", "value", GE_FIELD.text],
    ["file", "file", GE_FIELD.text],
  ],
  verify: [
    ["checks", "checks (Liste von Steps, JSON)", GE_FIELD.json],
  ],
  review: [
    ["model", "model", GE_FIELD.text, { required: true }],
    ["backend", "backend", GE_FIELD.text],
    ["target", "target", GE_FIELD.text],
    ["prompt_file", "prompt_file", GE_FIELD.text],
  ],
  pr_review: [
    ["repo", "repo (owner/name)", GE_FIELD.text, { required: true }],
    ["pr", "pr", GE_FIELD.text],
    ["model", "model", GE_FIELD.text, { required: true }],
    ["backend", "backend", GE_FIELD.text],
    ["fix_backend", "fix_backend", GE_FIELD.text],
    ["fix_model", "fix_model", GE_FIELD.text],
    ["fix_commit", "fix_commit", GE_FIELD.bool],
    ["max_rounds", "max_rounds", GE_FIELD.num],
    ["max_findings", "max_findings", GE_FIELD.num],
    ["protected", "protected (Liste)", GE_FIELD.list],
  ],
  pr_merge: [
    ["repo", "repo (owner/name)", GE_FIELD.text, { required: true }],
    ["pr", "pr", GE_FIELD.text],
    ["method", "method", GE_FIELD.sel, { options: ["squash", "merge", "rebase"] }],
  ],
  issue: [
    ["repo", "repo (owner/name)", GE_FIELD.text],
    ["number", "number", GE_FIELD.text],
    ["action", "action", GE_FIELD.text],
    ["labels", "labels (Liste)", GE_FIELD.list],
    ["remove_labels", "remove_labels (Liste)", GE_FIELD.list],
    ["inherit_labels", "inherit_labels", GE_FIELD.bool],
    ["limit", "limit", GE_FIELD.num],
    ["only_if", "only_if", GE_FIELD.text],
    ["append", "append", GE_FIELD.area],
    ["skip_if_empty", "skip_if_empty", GE_FIELD.bool],
    ["emit", "emit", GE_FIELD.bool],
  ],
  human_gate: [
    ["repo", "repo", GE_FIELD.text],
    ["keywords", "keywords (Liste)", GE_FIELD.list],
    ["adr_paths", "adr_paths (Liste)", GE_FIELD.list],
    ["max_files", "max_files", GE_FIELD.num],
    ["max_lines", "max_lines", GE_FIELD.num],
    ["llm", "llm", GE_FIELD.bool],
  ],
};

// Fields that apply to EVERY step (approval + gate) — appended to the type schema.
const GE_STEP_COMMON = [
  ["gate", "gate (error aborts the run)", GE_FIELD.bool, { default: true }],
  ["approval", "approval (always pause)", GE_FIELD.bool],
  ["approval_reason", "approval_reason", GE_FIELD.text],
  ["approval_when", "approval_when (JSON: var → value)", GE_FIELD.json],
];

const GE_TRIGGER_SCHEMAS = {
  manual: [],
  cron: [["cron", "cron (z. B. 0 9 * * *)", GE_FIELD.text, { required: true }]],
  on_file: [
    ["glob", "glob", GE_FIELD.text],
    ["debounce", "debounce (s)", GE_FIELD.num],
  ],
  on_issue: [
    ["repo", "repo (owner/name)", GE_FIELD.text],
    ["labels", "labels (Liste)", GE_FIELD.list],
    ["priority_labels", "priority_labels (Liste)", GE_FIELD.list],
    ["poll", "poll (s)", GE_FIELD.num],
    ["reconcile", "reconcile", GE_FIELD.bool],
    ["skip_blocked", "skip_blocked", GE_FIELD.bool],
    ["max_per_poll", "max_per_poll", GE_FIELD.num],
  ],
  on_pr: [
    ["repo", "repo (owner/name)", GE_FIELD.text],
    ["labels", "labels (Liste)", GE_FIELD.list],
    ["states", "states (Liste)", GE_FIELD.list],
    ["poll", "poll (s)", GE_FIELD.num],
    ["reconcile", "reconcile", GE_FIELD.sel, { options: ["", "true", "false", "head"], toStored: GE_RECONCILE_TO_STORED, toDisplay: GE_RECONCILE_TO_DISPLAY }],
  ],
  on_webhook: [
    ["secret_env", "secret_env", GE_FIELD.text, { required: true }],
    ["map", "map (JSON)", GE_FIELD.json],
  ],
};

function geSchemaFor(kind, type) {
  const base = kind === "step" ? (GE_STEP_SCHEMAS[type] || []) : (GE_TRIGGER_SCHEMAS[type] || []);
  return kind === "step" ? base.concat(GE_STEP_COMMON) : base;
}

function geFieldHtml(kind, type, def, obj, idx) {
  const [key, label, ftype, opts] = def;
  const val = obj[key];
  const data = `data-ge="${esc(key)}" data-ge-kind="${kind}" data-ge-idx="${idx}"`;
  const req = opts && opts.required ? ' data-ge-req="1"' : "";
  const inner = (() => {
    if (ftype === GE_FIELD.bool) {
      const defval = (opts && opts.default) ?? false;
      const checked = (val === undefined ? defval : val) ? "checked" : "";
      return `<input type="checkbox" ${data}${req} ${checked}>`;
    }
    if (ftype === GE_FIELD.sel) {
      const opts_ = (opts && opts.options) || [];
      const disp = opts && opts.toDisplay ? opts.toDisplay(val) : (val == null ? "" : String(val));
      const options = [`<option value="">—</option>`, ...opts_.map((o) => `<option value="${esc(o)}"${String(o) === String(disp) ? " selected" : ""}>${esc(o)}</option>`)];
      return `<select ${data}${req}>${options.join("")}</select>`;
    }
    if (ftype === GE_FIELD.json) {
      const txt = val === undefined ? "" : JSON.stringify(val, null, 2);
      return `<textarea rows="3" spellcheck="false" ${data}${req}>${esc(txt)}</textarea>`;
    }
    if (ftype === GE_FIELD.area) {
      return `<textarea rows="3" spellcheck="false" ${data}${req}>${esc(val == null ? "" : String(val))}</textarea>`;
    }
    if (ftype === GE_FIELD.num || ftype === GE_FIELD.float) {
      const step = ftype === GE_FIELD.float ? ' step="any"' : "";
      return `<input type="number"${step} ${data}${req} value="${esc(val == null ? "" : String(val))}">`;
    }
    if (ftype === GE_FIELD.list) {
      const txt = Array.isArray(val) ? val.join(", ") : (val == null ? "" : String(val));
      return `<input ${data}${req} value="${esc(txt)}">`;
    }
    return `<input ${data}${req} value="${esc(val == null ? "" : String(val))}">`;
  })();
  return `<div class="ge-field"><label>${esc(label)}</label>${inner}</div>`;
}

// Non-schema fields of an object as JSON (so nothing is hidden/lost).
function geExtraHtml(kind, type, obj, idx) {
  const schemaKeys = new Set(geSchemaFor(kind, type).map((d) => d[0]));
  const skip = new Set(["type", "name", ...schemaKeys]);
  const extra = {};
  for (const [k, v] of Object.entries(obj)) if (!skip.has(k)) extra[k] = v;
  if (!Object.keys(extra).length) return "";
  const data = `data-ge="__extra__" data-ge-kind="${kind}" data-ge-idx="${idx}"`;
  return `<div class="ge-field ge-extra"><label>${esc(t("graph.extra"))}</label><textarea rows="3" spellcheck="false" ${data}>${esc(JSON.stringify(extra, null, 2))}</textarea></div>`;
}

function geStepCard(s, i) {
  const type = s.type || "shell";
  const fields = geSchemaFor("step", type).map((d) => geFieldHtml("step", type, d, s, i)).join("");
  const extra = geExtraHtml("step", type, s, i);
  const typeOpts = GE_STEP_TYPES.map((t) => `<option value="${esc(t)}"${t === type ? " selected" : ""}>${esc(t)}</option>`).join("");
  return `<div class="ge-step" data-ge-step="${i}">
    <div class="ge-step-head">
      <span class="ge-step-no">${i + 1}</span>
      <select data-ge="type" data-ge-kind="step" data-ge-idx="${i}">${typeOpts}</select>
      <input data-ge="name" data-ge-kind="step" data-ge-idx="${i}" placeholder="${esc(t("graph.namePlaceholder"))}" value="${esc(s.name || "")}">
      <span class="ge-step-actions">
        <button class="ghost" title="${esc(t("graph.moveUp"))}" data-act="step-move" data-idx="${i}" data-dir="-1">↑</button>
        <button class="ghost" title="${esc(t("graph.moveDown"))}" data-act="step-move" data-idx="${i}" data-dir="1">↓</button>
        <button class="ghost" title="${esc(t("graph.remove"))}" data-act="step-remove" data-idx="${i}">✕</button>
      </span>
    </div>
    <div class="ge-step-body">${fields}${extra}</div>
  </div>`;
}

function geTriggerRow(trig, i) {
  const type = trig.type || "manual";
  const fields = geSchemaFor("trigger", type).map((d) => geFieldHtml("trigger", type, d, trig, i)).join("");
  const extra = geExtraHtml("trigger", type, trig, i);
  const typeOpts = GE_TRIGGER_TYPES.map((tt) => `<option value="${esc(tt)}"${tt === type ? " selected" : ""}>${esc(trigLabel(tt))}</option>`).join("");
  return `<div class="ge-trig" data-ge-trig="${i}">
    <div class="ge-trig-head">
      <select data-ge="type" data-ge-kind="trigger" data-ge-idx="${i}">${typeOpts}</select>
      <span class="ge-step-actions">
        <button class="ghost" title="${esc(t("graph.remove"))}" data-act="trigger-remove" data-idx="${i}">✕</button>
      </span>
    </div>
    <div class="ge-trig-body">${fields}${extra}</div>
  </div>`;
}

// Structural actions inside the loop card (index-based, not graphSel).
function graphCardMoveStepInLoop(i, dir) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  const j = i + dir;
  if (!Array.isArray(ldef.steps) || j < 0 || j >= ldef.steps.length) return;
  const tmp = ldef.steps[i];
  ldef.steps[i] = ldef.steps[j];
  ldef.steps[j] = tmp;
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardRemoveStepInLoop(i) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !Array.isArray(ldef.steps)) return;
  ldef.steps.splice(i, 1);
  pruneEmptyList(ldef, "steps");
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardRemoveTriggerInLoop(i) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !Array.isArray(ldef.triggers)) return;
  ldef.triggers.splice(i, 1);
  pruneEmptyList(ldef, "triggers");
  renderGraphCard(name);
  renderGraph(name);
}

// ---- Read/write field values (draft update without re-render) ----
function geReadField(el, def) {
  const ftype = def[2];
  const opts = def[3] || {};
  if (ftype === GE_FIELD.bool) return el.checked;
  if (ftype === GE_FIELD.num) {
    const v = el.value.trim();
    return v === "" ? undefined : parseInt(v, 10);
  }
  if (ftype === GE_FIELD.float) {
    const v = el.value.trim();
    return v === "" ? undefined : parseFloat(v);
  }
  if (ftype === GE_FIELD.list) return el.value.split(",").map((x) => x.trim()).filter((x) => x);
  if (ftype === GE_FIELD.json) {
    const v = el.value.trim();
    if (v === "") return undefined;
    return JSON.parse(v); // throws on invalid JSON
  }
  if (ftype === GE_FIELD.sel) {
    const v = el.value;
    if (v === "") return undefined;
    return opts.toStored ? opts.toStored(v) : v;
  }
  const v = el.value;
  return v === "" ? undefined : v; // text / area
}

function geSetField(obj, key, def, raw) {
  const ftype = def[2];
  const opts = def[3] || {};
  if (ftype === GE_FIELD.bool) {
    const defval = opts.default ?? false;
    if (raw === defval) delete obj[key];
    else obj[key] = raw;
  } else if (raw === undefined) {
    delete obj[key];
  } else {
    obj[key] = raw;
  }
}

// ---- Loop spec (clickable loops) ----
const loopSpecCache = {};

function toggleLoopSpec(project, loop) {
  const el = $(`#loopspec-${CSS.escape(loop)}`);
  if (!el) return;
  if (el.classList.contains("hidden")) {
    openLoopSpec(project, loop);
  } else {
    state.openLoop = null;
    el.classList.add("hidden");
    const card = $(`#loop-${CSS.escape(loop)}`);
    if (card) card.classList.remove("open");
  }
}

// Open a loop spec (accordion: closes the previous one). Also called by the auto-refresh
// to restore the open spec after a re-render.
async function openLoopSpec(project, loop) {
  const seq = detailRenderSeq;
  const el = $(`#loopspec-${CSS.escape(loop)}`);
  if (!el) return;
  const card = $(`#loop-${CSS.escape(loop)}`);
  state.openLoop = loop;
  document.querySelectorAll(".loop.open").forEach((c) => {
    if (c === card) return;
    c.classList.remove("open");
    const spec = c.querySelector(".loopspec");
    if (spec) spec.classList.add("hidden");
  });
  el.classList.remove("hidden");
  if (card) card.classList.add("open");
  if (!loopSpecCache[project + "/" + loop]) {
    el.innerHTML = `<div class="loopspec-loading">${esc(t("spec.loading"))}</div>`;
    try {
      const spec = await api(`/api/projects/${encodeURIComponent(project)}/spec`);
      loopSpecCache[project + "/" + loop] = renderLoopSpec((spec.loops || {})[loop]);
    } catch (e) {
      loopSpecCache[project + "/" + loop] = `<div class="runerr">✖ ${esc(e.message)}</div>`;
    }
    // Guard: the DOM may have been re-rendered during the fetch (el detached)
    // or a newer render has started → then don't write anymore.
    if (seq !== detailRenderSeq) return;
  }
  // Write the content — both on cache hit (pre-fetch) and after the fetch.
  const cur = $(`#loopspec-${CSS.escape(loop)}`);
  if (cur) cur.innerHTML = loopSpecCache[project + "/" + loop];
}

function renderLoopSpec(ldef) {
  if (!ldef || !Array.isArray(ldef.steps)) return `<div class="runerr">${esc(t("spec.loopNotFound"))}</div>`;
  let out = "";
  if (ldef.description) out += `<div class="loopspec-desc">${esc(ldef.description)}</div>`;
  const trigs = ldef.triggers || [];
  if (trigs.length) {
    out += `<div class="loopspec-sec">${esc(t("spec.triggers"))}</div>` + trigs.map((tr) => {
      const extra = Object.entries(tr).filter(([k]) => k !== "type")
        .map(([k, v]) => `${esc(k)}=${esc(formatSpecVal(v))}`).join("  ");
      return `<div class="loopspec-trig">${badge(tr.type || "?", "trig")}${extra ? ` <span class="loopspec-trigextra">${extra}</span>` : ""}</div>`;
    }).join("");
  }
  out += `<div class="loopspec-sec">${esc(t("spec.steps"))}</div>` + ldef.steps.map((s, i) => renderStepSpec(i, s)).join("");
  return out;
}

function renderStepSpec(i, s) {
  const type = s.type || "?";
  const name = s.name || type;
  let out = `<div class="loopspec-step">
    <div class="loopspec-stephead"><span class="loopspec-stepno">${i + 1}.</span> <b>${esc(name)}</b> <span class="loopspec-steptype">[${esc(type)}]</span></div>`;
  const entries = Object.entries(s).filter(([k]) => !["type", "name"].includes(k));
  if (entries.length) {
    out += `<div class="loopspec-kv">` + entries.map(([k, v]) =>
      `<div class="loopspec-kvrow"><span class="loopspec-k">${esc(k)}</span><span class="loopspec-v">${esc(formatSpecVal(v))}</span></div>`
    ).join("") + `</div>`;
  }
  return out + `</div>`;
}

function formatSpecVal(v) {
  if (v == null) return "";
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

// Approval context in the run modal — same order as engine.approval_lines.
function formatApproval(ctx, decision) {
  if (!ctx) return "";
  const rows = [];
  for (const key of ["kind", "condition", "why", "what"]) {
    if (ctx[key]) rows.push(apprRow(t(`approval.${key}`), esc(ctx[key])));
  }
  for (const p of ctx.permissions || []) rows.push(apprRow(t("approval.permissions"), esc(p)));
  const link = (href, text) => `<a href="${esc(href)}" target="_blank" rel="noopener">${esc(text)}</a>`;
  if (ctx.issue) rows.push(apprRow(t("approval.issue"), link(ctx.issue, ctx.issue)));
  if (ctx.pr) rows.push(apprRow(t("approval.pr"), `${link(ctx.pr, ctx.pr_title || ctx.pr)} · ${link(ctx.pr + "/files", t("approval.prFiles"))}`));
  if (ctx.tier != null) rows.push(apprRow(t("approval.tier"), esc(ctx.tier)));
  if (ctx.decision_request) {
    rows.push(apprRow(t("approval.decisionRequest"), `<a href="${esc(inboxHash({ id: ctx.decision_request }))}" data-act="run-to-inbox">${esc(ctx.decision_request)}</a>`));
    if (decision?.summary) rows.push(apprRow(t("approval.what"), `${esc(decision.summary)} ${badge(decision.status_label || decision.status, decision.status)}`));
  }
  if (!rows.length) return "";
  return `<div class="runapproval"><div class="appr-title">${esc(t("approval.title"))}</div>${rows.join("")}</div>`;
}

document.addEventListener("click", (e) => {
  const jump = e.target.closest("[data-act='pd-jump']");
  if (jump) {
    e.preventDefault();
    const sec = jump.closest(".appr-diffwrap").querySelector(`.pdfile[data-i="${jump.dataset.i}"]`);
    if (sec) { sec.open = true; sec.scrollIntoView({ block: "start", behavior: "smooth" }); }
  }
});

document.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-act='appr-diff-full']");
  if (btn) btn.closest(".appr-diffwrap").classList.toggle("full");
});

// Issue/PR of the run with links (rec.meta comes from the server, see runmeta.py).
function formatRunMeta(meta) {
  const rows = [];
  for (const kind of ["issue", "pr"]) {
    const m = meta && meta[kind];
    if (!m) continue;
    const label = `#${m.number || ""} ${m.title || ""}`.trim() || m.url;
    const val = m.url ? `<a href="${esc(m.url)}" target="_blank" rel="noopener">${esc(label)}</a>` : esc(label);
    const files = kind === "pr" && m.url ? ` · <a href="${esc(m.url)}/files" target="_blank" rel="noopener">${esc(t("approval.prFiles"))}</a>` : "";
    rows.push(`<div class="appr-row"><span class="appr-k">${esc(t(`approval.${kind}`))}</span><span class="appr-v">${val}${files}</span></div>`);
  }
  return rows.length ? `<div class="runmetabox">${rows.join("")}</div>` : "";
}

// Token count compact: 950, 12.3k, 1.30M.
function fmtTokens(n) {
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

// Costs/tokens compact ("$0.0123 · 1.30M tok (1.28M cached)"); "" without usage (run without LLM steps).
// Cache reads are included in total_tokens: an agent re-reads its context every turn.
// Subscription steps (billing=subscription) cost no money per token, but limits: "≈ $x" + hint.
function fmtUsd(c) {
  const sub = c.subscription_cost_usd || 0;
  const billed = c.cost_usd - sub;
  const parts = [];
  if (billed > 0 || !sub) parts.push(`${c.unpriced_steps ? "≥ " : ""}$${billed.toFixed(4)}`);
  if (sub) parts.push(`≈ $${sub.toFixed(4)} ${t("run.apiEquiv")}`);
  return parts.join(" + ");
}

function fmtCost(c) {
  if (!c || !c.total_tokens) return "";
  const usd = fmtUsd(c);
  const cached = c.cache_read_tokens ? ` (${fmtTokens(c.cache_read_tokens)} ${t("run.cached")})` : "";
  return `${usd} · ${fmtTokens(c.total_tokens)} ${t("run.tokens")}${cached}`;
}

function formatRunCost(cost) {
  const total = fmtCost(cost);
  if (!total) return "";
  const rows = (cost.steps || [])
    .map((s) => `<div class="appr-row"><span class="appr-k">${esc(s.step)}</span><span class="appr-v">${esc(s.backend)}${s.model ? ` / ${esc(s.model)}` : ""} · ${esc(fmtCost(s) || "–")}</span></div>`)
    .join("");
  return `<div class="runmetabox"><div class="appr-row"><span class="appr-k">${esc(t("run.cost"))}</span><span class="appr-v">${esc(total)}</span></div>${rows}</div>`;
}

const STEP_ICONS = { pass: "✔", skipped: "–", waiting: "⏸", running: "▶" };

function formatRun(rec) {
  if (!rec) return t("run.noRecord");
  let out = `<div class="runmeta">${esc(rec.id)} · ${badge(statusLabel(rec.status), rec.status)}${kindBadge(rec)}${verdictBadge(rec)} · ${esc(rec.trigger)} · ${esc(fmtDateTime(rec.started))}</div>`;
  // Retry chain (ADR 0036, decision 6): "attempt n/max, next at …".
  if (rec.retry) {
    const st = rec.retry.state;
    const max = rec.retry.max || 0;
    // rec.attempt is the 0-based index of this run (0 = original, 1..max = retries):
    // pending shows the upcoming attempt, exhausted the last failed one.
    const att = rec.attempt || 0;
    const next = rec.retry.next_attempt_at
      ? t("run.retryNext", { at: fmtDateTime(rec.retry.next_attempt_at) })
      : "";
    const label =
      st === "pending"
        ? t("run.retryPending", { att: att + 1, max, next })
        : st === "exhausted"
          ? t("run.retryExhausted", { att, max })
          : t("run.retryOther", { st });
    out += `<div class="runretry">${esc(label)}</div>`;
  }
  out += formatRunMeta(rec.meta);
  out += formatRunCost(rec.cost);
  if (rec.status === "queued") out += `<div class="runapproval"><div class="appr-title">${esc(t("run.queued"))}</div></div>`;
  if (isQueuedResume(rec)) out += queuedResumeHtml(rec);
  else if (rec.status === RUN_PENDING) {
    out += formatApproval(rec.approval, rec.decision);
    // The decision lives in the approvals inbox: link the run's entry there — the decision request it waits on,
    // else its run gate.
    out += `<div class="appr-inbox"><a href="${esc(decideHash(rec))}" data-act="run-to-inbox">${esc(t("run.openInInbox"))} →</a></div>`;
  }
  for (const s of rec.steps || []) {
    out += `<div class="runstep ${esc(s.status)}">
      <span class="rsicon">${STEP_ICONS[s.status] || "✖"}</span>
      <span class="rsname">${esc(s.name)}</span>
      <span class="rstype">[${esc(s.type)}]</span>${kindBadge(s, FAILED_STEP_STATUSES)}${verdictBadge(s)}
      ${s.duration_s ? `<span class="rsdur">${s.duration_s}s</span>` : ""}
      <span class="rssummary">${esc(s.summary || "")}</span>
      ${s.output ? `<pre class="rsoutput">${esc(s.output.slice(-3000))}</pre>` : ""}
    </div>`;
  }
  if (rec.error) out += `<div class="runerr">${esc(t("run.error", { error: rec.error }))}</div>`;
  return out;
}

// Show a run record in the panel (tab "overview"). Stores the record for the
// tabs. For a NEW run (different id) the modal jumps to "overview"; for the
// same run (live polling) the tab stays — log/transcript are not overwritten.
function setRunRecord(rec) {
  const isNew = !runPanelRec || runPanelRec.id !== rec.id;
  runPanelRec = rec;
  setRunStatus(rec.status);
  renderRunActions(rec.status);
  // Running runs open directly in the log tab (the step bar shows the active step).
  if (isNew) showRunTab(rec.status === "running" ? "log" : "overview");
  else if (runTab === "overview") $("#runlog").innerHTML = formatRun(runPanelRec);
}

let runTab = "overview";
let runStream = null; // EventSource of the log tab
let runLogPoll = null; // polling fallback (timer id)

function stopRunStream() {
  if (runStream) runStream.close();
  runStream = null;
  clearTimeout(runLogPoll);
  runLogPoll = null;
}

// Switch tab: overview (record), log (SSE live), transcript (agent turns).
function showRunTab(tab) {
  stopRunStream();
  runTab = tab;
  document.querySelectorAll("#runtabs button").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  $("#runfollowlabel").classList.toggle("hidden", tab !== "log");
  const box = $("#runlog");
  if (!runPanelRec) return;
  if (tab === "overview") box.innerHTML = formatRun(runPanelRec);
  else if (tab === "log") startRunLog(box);
  else if (tab === "trace") loadTrace(box);
  else loadTranscript(box);
}

function runApiPath(suffix) {
  return `/api/run/${encodeURIComponent(runPanelRec.id)}/${suffix}`;
}

// Auto-scroll only with the active "follow" toggle.
function followRunLog() {
  if ($("#runfollow").checked) $("#runlog").scrollTop = $("#runlog").scrollHeight;
}

// ---- Step-aware log view ----
// The engine writes per step `[HH:MM:SS] ▶ <name> [<type>]` and at the end `✔|✖ <name> …`.
// From that, segment live: step bar (running step highlighted) + click = only
// that step's log. Lines before the first step (run context) belong to segment 0 ("run").
const LOG_STEP_START = /^\[[\d:]{8}\] ▶ (.+) \[([^\[\]]+)\]$/;
const LOG_STEP_END = /^\[[\d:]{8}\] ([✔✖]) /;
const LOG_RUN_END = /^\[[\d:]{8}\] ■ /;

class RunLogView {
  constructor(box) {
    box.innerHTML = '<div class="logsteps"></div><div class="logbody"></div>';
    this.bar = box.firstChild;
    this.body = box.lastChild;
    this.segs = [];
    this.partial = "";
    this.filter = null; // null = all segments
    this.bar.addEventListener("click", (ev) => {
      const chip = ev.target.closest("[data-seg]");
      if (chip) this.setFilter(chip.dataset.seg === "all" ? null : Number(chip.dataset.seg));
    });
    this.addSegment(t("run.logPrelude"), "", "pass", true);
  }
  addSegment(name, type, state, prelude = false) {
    const pre = document.createElement("pre");
    pre.className = "runrawlog logseg";
    this.body.appendChild(pre);
    const seg = { name, type, state, pre, prelude, empty: true };
    this.segs.push(seg);
    pre.dataset.seg = this.segs.length - 1;
    return seg;
  }
  reset() {
    this.body.innerHTML = "";
    this.segs = [];
    this.partial = "";
    this.addSegment(t("run.logPrelude"), "", "pass", true);
  }
  get current() { return this.segs[this.segs.length - 1]; }
  // Append text (line by line; an incomplete last line is held back).
  append(text) {
    const lines = (this.partial + text).split("\n");
    this.partial = lines.pop();
    for (const line of lines) this.addLine(line + "\n");
    this.render();
  }
  addLine(line) {
    const body = line.replace(/\n$/, "");
    const start = LOG_STEP_START.exec(body);
    if (start) this.addSegment(start[1], start[2], "running");
    const seg = this.current;
    seg.pre.appendChild(document.createTextNode(line));
    seg.empty = false;
    if (!start && !seg.prelude && seg.state === "running") {
      const end = LOG_STEP_END.exec(body);
      if (end && body.slice(end[0].length).startsWith(seg.name)) seg.state = end[1] === "✔" ? "pass" : "fail";
    }
    if (LOG_RUN_END.test(body)) this.finish();
  }
  // Run finished: a still "running" step (abort/timeout without ✔/✖) is no longer active.
  finish() {
    for (const s of this.segs) if (s.state === "running") s.state = "fail";
    this.render();
  }
  flush() {
    if (this.partial) { const rest = this.partial; this.partial = ""; this.addLine(rest); }
    this.render();
  }
  setFilter(idx) {
    this.filter = idx;
    this.render();
  }
  render() {
    const chips = [`<button class="logchip ${this.filter === null ? "active" : ""}" data-seg="all">${esc(t("run.logAll"))}</button>`];
    this.segs.forEach((s, i) => {
      if (s.prelude && s.empty) return;
      const icon = s.state === "running" ? "▶" : s.state === "pass" ? "✔" : "✖";
      chips.push(`<button class="logchip ${esc(s.state)} ${this.filter === i ? "active" : ""}" data-seg="${i}" title="${esc(s.type)}">` +
        `<span class="rsicon">${s.prelude ? "" : icon}</span>${esc(s.name)}</button>`);
    });
    this.bar.innerHTML = chips.join("");
    this.segs.forEach((s, i) => {
      s.pre.classList.toggle("hidden", this.filter !== null && this.filter !== i);
    });
    followRunLog();
  }
}

// Log tab: SSE (reconnect/Last-Event-ID is handled by the browser); without EventSource or on
// a persistent connection error fall back to polling the complete log.
function startRunLog(box) {
  const view = new RunLogView(box);
  const pre = { dataset: {}, view }; // marker object for ended/fallback state
  const project = encodeURIComponent(runPanelRec.project || "");
  if (typeof EventSource === "undefined") return pollRunLog(pre, project);
  const es = new EventSource(runApiPath(`stream?project=${project}`));
  runStream = es;
  let streamErrors = 0;
  let fallbackTimer = null;
  es.onopen = () => {
    streamErrors = 0;
    clearTimeout(fallbackTimer);
    fallbackTimer = null;
  };
  es.addEventListener("log", (ev) => {
    view.append(JSON.parse(ev.data).text);
  });
  es.addEventListener("status", (ev) => {
    const st = JSON.parse(ev.data).status;
    setRunStatus(st);
  });
  es.addEventListener("end", () => {
    es.close();
    runStream = null;
    clearTimeout(fallbackTimer);
    fallbackTimer = null;
    pre.dataset.ended = "1";
    view.flush();
    // Reload the record so overview/status show the terminal state.
    api(`/api/run/${encodeURIComponent(runPanelRec.id)}?project=${project}`).then((rec) => { runPanelRec = rec; }).catch(() => {});
  });
  es.onerror = () => {
    streamErrors += 1;
    if (!pre.dataset.ended && !fallbackTimer) {
      fallbackTimer = setTimeout(() => {
        fallbackTimer = null;
        if (streamErrors && runStream === es && !pre.dataset.ended) {
          es.close();
          runStream = null;
          pollRunLog(pre, project);
        }
      }, 5000);
    }
    if (es.readyState === EventSource.CLOSED && !pre.dataset.ended) {
      runStream = null;
      pollRunLog(pre, project);
    }
  };
}

async function pollRunLog(pre, project) {
  if (runTab !== "log" || !runPanelRec) return;
  try {
    const r = await fetch(runApiPath(`log?project=${project}`));
    if (r.ok) {
      const text = await r.text();
      const keep = pre.view.filter;
      pre.view.reset();
      pre.view.append(text || t("run.logEmpty") + "\n");
      if (keep !== null && keep < pre.view.segs.length) pre.view.setFilter(keep);
    }
  } catch (e) { /* next attempt */ }
  const st = $("#runstatus").dataset.status;
  if (st === "running" || st === "queued" || st === "needs_approval") {
    runLogPoll = setTimeout(() => pollRunLog(pre, project), 2000);
  }
}

// Transcript tab: agent turns page by page (lazy) from the session log.
async function loadTranscript(box) {
  box.innerHTML = '<div class="runtranscript"></div>';
  const list = box.firstChild;
  const id = runPanelRec.id;
  let after = 0;
  let n = 0;
  for (;;) {
    let page;
    try {
      page = await api(`${runApiPath("transcript")}?project=${encodeURIComponent(runPanelRec.project || "")}&after=${after}`);
    } catch (e) {
      list.insertAdjacentHTML("beforeend", `<div class="runerr">${esc(t("run.transcriptFailed", { error: e.message }))}</div>`);
      return;
    }
    if (runTab !== "transcript" || !runPanelRec || runPanelRec.id !== id) return; // tab/run changed
    n += page.entries.length;
    list.insertAdjacentHTML("beforeend", page.entries.map(transcriptEntry).join(""));
    if (!page.entries.length || page.next_after === after) break;
    after = page.next_after;
  }
  if (!n) list.innerHTML = `<div style="color:var(--dim)">${esc(t("run.noTranscript"))}</div>`;
}

function transcriptEntry(e) {
  const tool = typeof e.tool === "string" ? e.tool : JSON.stringify(e.tool, null, 2);
  const body = e.role === "tool" ? `<pre>${esc(tool)}</pre>` : `<pre>${esc(e.text)}</pre>`;
  return `<div class="turn turn-${esc(e.role)}"><div class="turnhead">${esc(e.role)} · ${esc(e.step)} · ${esc(e.ts)}</div>${body}</div>`;
}

// ---- Trace view (Issue #128) ----
// Chronological step trace from the full session log (GET /api/run/<id>/events):
// each step shows status, duration, verdict and usage (tokens/cost); agent events
// (prompt / tool_call / message) are drill-down items; artifacts are listed at the end.
// Works for legacy JSON runs and SQL runs — the endpoint abstracts the backend.

// Parse an event's `data` field (a redacted JSON string) into an object; bad JSON → {}.
function parseEventData(data) {
  if (!data) return {};
  if (typeof data === "object") return data;
  try {
    return JSON.parse(data);
  } catch {
    return {};
  }
}

// Fold the flat, chronological event list into ordered render blocks. Steps are
// sequential, so agent events attach to the currently open step; run_start /
// run_end / approval / warning become standalone timeline entries.
function buildTraceBlocks(events) {
  const blocks = [];
  let cur = null; // currently open step block
  const openStep = (name, type) => {
    cur = { type: "step", name, stepType: type || "", status: "running", durationS: null, usage: null, events: [] };
    blocks.push(cur);
    return cur;
  };
  for (const ev of events) {
    const d = parseEventData(ev.data);
    const kind = ev.kind;
    if (kind === "run_start") {
      blocks.push({ type: "run_start", loop: d.loop, trigger: d.trigger, ts: ev.ts });
      cur = null;
    } else if (kind === "step_start") {
      openStep(ev.step_name, ev.step_type);
    } else if (kind === "step_done") {
      const b = cur && cur.name === ev.step_name ? cur : openStep(ev.step_name, ev.step_type);
      b.status = ev.status || "pass";
      b.durationS = d.duration_s ?? null;
      b.usage = d.usage ?? null;
    } else if (kind === "prompt" || kind === "tool_call" || kind === "message") {
      if (!cur || cur.name !== ev.step_name) openStep(ev.step_name, ev.step_type || "agent");
      cur.events.push({ role: kind, ts: ev.ts, text: d.text ?? "", tool: d.tool ?? null });
    } else if (kind === "approval") {
      blocks.push({ type: "approval", ts: ev.ts, data: d });
      cur = null;
    } else if (kind === "warning") {
      blocks.push({ type: "warning", ts: ev.ts, data: d });
    } else if (kind === "run_end") {
      blocks.push({ type: "run_end", status: ev.status, ts: ev.ts });
      cur = null;
    }
    // unknown kinds are ignored
  }
  return blocks;
}

// Compact per-step usage line: "model · 1.3M tok · $0.0123".
function fmtStepUsage(u) {
  const parts = [];
  if (u.model) parts.push(u.model);
  if (u.total_tokens) parts.push(`${fmtTokens(u.total_tokens)} ${t("run.tokens")}`);
  if (u.cost_usd) parts.push(`$${Number(u.cost_usd).toFixed(4)}`);
  return parts.join(" · ");
}

// One-line gist of a tool call for the trace summary: "bash: ls -la" (name + first argument).
function traceToolLabel(tool) {
  if (typeof tool === "string") return tool;
  if (!tool || typeof tool !== "object") return "";
  const name = tool.tool || tool.name || "";
  const first = Object.values(tool.input || tool.call?.input || {}).find((v) => typeof v === "string");
  const gist = first ? first.replace(/\s+/g, " ").slice(0, 80) : "";
  return gist ? `${name}: ${gist}` : name;
}

function traceAgentEvent(e) {
  const icon = e.role === "prompt" ? "👤" : e.role === "tool_call" ? "🔧" : "💬";
  const body =
    e.role === "tool_call"
      ? `<pre class="trace-tool">${esc(typeof e.tool === "string" ? e.tool : JSON.stringify(e.tool, null, 2))}</pre>`
      : `<pre class="trace-text">${esc(e.text)}</pre>`;
  // The call's own start time if the backend reports one (one-shot CLIs write all
  // tool_call events in one batch — the event timestamp is the same for every call).
  const ts = (e.role === "tool_call" && e.tool && typeof e.tool === "object" ? e.tool.ts : "") || e.ts;
  return `<details class="trace-event trace-event-${esc(e.role)}">
    <summary><span class="trace-icon">${icon}</span> ${esc(t(`run.trace.${e.role}`))}${e.role === "tool_call" ? ` <code>${esc(traceToolLabel(e.tool))}</code>` : ""} · ${esc(ts || "")}</summary>
    ${body}
  </details>`;
}

function traceBlock(b, verdicts = {}) {
  if (b.type === "run_start")
    return `<div class="trace-entry trace-runstart"><span class="trace-icon">▶</span> ${esc(t("run.trace.started"))} · ${esc(t("run.trace.loop"))}: ${esc(b.loop || "")} · ${esc(t("run.trace.trigger"))}: ${esc(b.trigger || "")}</div>`;
  if (b.type === "run_end")
    return `<div class="trace-entry trace-runend"><span class="trace-icon">■</span> ${esc(t("run.trace.ended"))} · ${badge(statusLabel(b.status), b.status)}</div>`;
  if (b.type === "approval")
    return `<div class="trace-entry trace-approval"><span class="trace-icon">⏸</span> ${esc(t("run.trace.approval"))}</div>`;
  if (b.type === "warning") {
    const msg = (b.data && (b.data.message || b.data.text || b.data.warning)) || "";
    return `<div class="trace-entry trace-warning"><span class="trace-icon">⚠</span> ${esc(t("run.trace.warning"))}${msg ? `: ${esc(msg)}` : ""}</div>`;
  }
  // step block
  const icon = STEP_ICONS[b.status] || "✖";
  const dur = b.durationS != null ? `<span class="trace-dur">${fmtDur(Math.round(b.durationS))}</span>` : "";
  const usage = b.usage ? `<span class="trace-usage">${esc(fmtStepUsage(b.usage))}</span>` : "";
  const verdict = verdicts[b.name] ? verdictBadge({ verdict: verdicts[b.name] }) : "";
  const count = b.events.length ? `<span class="trace-count">${b.events.length} ${esc(t("run.trace.events"))}</span>` : "";
  const events = b.events.map(traceAgentEvent).join("");
  return `<div class="trace-step ${esc(b.status)}">
    <div class="trace-stephead">
      <span class="trace-icon">${icon}</span>
      <span class="trace-stepname">${esc(b.name)}</span>
      <span class="trace-steptype">[${esc(b.stepType || "")}]</span>
      ${verdict}${dur}${usage}${count}
    </div>
    ${events ? `<div class="trace-events">${events}</div>` : ""}
  </div>`;
}

function traceArtifacts(artifacts) {
  const rows = artifacts
    .map(
      (a) =>
        `<div class="trace-artifact"><span class="trace-icon">📎</span> ${esc(a.path)} <span class="trace-artifactmeta">[${esc(a.kind || "")}] · ${esc(a.step_name || "")}</span></div>`,
    )
    .join("");
  return `<div class="trace-artifacts"><div class="trace-artifacts-title">${esc(t("run.trace.artifacts"))}</div>${rows}</div>`;
}

async function loadTrace(box) {
  box.innerHTML = '<div class="runtrace"></div>';
  const list = box.firstChild;
  const id = runPanelRec.id;
  let data;
  try {
    data = await api(`${runApiPath("events")}?project=${encodeURIComponent(runPanelRec.project || "")}`);
  } catch (e) {
    list.innerHTML = `<div class="runerr">${esc(t("run.traceFailed", { error: e.message }))}</div>`;
    return;
  }
  if (runTab !== "trace" || !runPanelRec || runPanelRec.id !== id) return; // Tab/Run changed
  const blocks = buildTraceBlocks(data.events || []);
  const artifacts = data.artifacts || [];
  if (!blocks.length && !artifacts.length) {
    list.innerHTML = `<div style="color:var(--dim)">${esc(t("run.noTrace"))}</div>`;
    return;
  }
  // Verdicts live in the run record (not the session log): map step name → verdict.
  const verdicts = {};
  for (const s of runPanelRec.steps || []) if (s && s.verdict) verdicts[s.name] = s.verdict;
  list.innerHTML = blocks.map((b) => traceBlock(b, verdicts)).join("") + (artifacts.length ? traceArtifacts(artifacts) : "");
}

// Status badge in the run panel: raw status in data-status (the polling logic
// compares against it), display text translated.
// dataset.status keeps the stored status (log polling); label and colour show an approved run waiting for a slot as such.
function setRunStatus(status) {
  const el = $("#runstatus");
  const view = runPanelRec && runPanelRec.status === status ? runStatusKey(runPanelRec) : status;
  el.dataset.status = status || "";
  el.textContent = statusLabel(view);
  el.className = "badge " + (view || "");
}

function openRunPanel(title, status) {
  $("#runbackdrop").classList.remove("hidden");
  $("#runpanel").classList.remove("hidden");
  $("#runtitle").textContent = title;
  setRunStatus(status);
  renderRunActions(status);
}

// A waiting run links to where it is decided (decideHash); the panel itself has no approve or reject.
function renderRunActions(status) {
  const rec = runPanelRec;
  const decided = rec?.decision && rec.decision.status === "applied"; // decided, but the run still waits on it
  $("#runactions").innerHTML = status !== RUN_PENDING || !awaitsHuman(rec) ? ""
    : decided && canDecideApprovals()
      ? `<button class="run" data-act="run-resume" data-decision="${esc(rec.id)}" data-run="${esc(rec.id)}" data-project="${esc(rec.project)}" title="${esc(t("run.decidedStillWaiting"))}">${esc(t("run.resume"))}</button>`
      : `<a class="run linkbtn" href="${esc(decideHash(rec))}" data-act="run-to-inbox">${esc(t("run.decideInInbox"))} →</a>`;
  applyDecisionBusy();
}

function openRun(id, project) {
  const qs = project ? `?project=${encodeURIComponent(project)}` : "";
  api(`/api/run/${encodeURIComponent(id)}${qs}`).then((rec) => {
    openRunPanel(`${rec.project} / ${rec.loop} · ${id}`, rec.status);
    setRunRecord(rec);
  });
}

function closeRun() {
  clearTimeout(state.runTimer);
  runPanelRec = null;
  stopRunStream();
  $("#runpanel").classList.add("hidden");
  $("#runbackdrop").classList.add("hidden");
}

// ---- Settings: connections (ADR 0052) ----
let connData = { connections: [], drivers: { agent: [], llm: [] } };

// Connection writes are admin-only (auth.required_role); without auth (mode none) everybody is admin.
const canEditConnections = () => auth.mode === "none" || auth.role === "admin";

async function openSettings() {
  $("#settingsbackdrop").classList.remove("hidden");
  $("#settingspanel").classList.remove("hidden");
  await loadConnections();
}

function closeSettings() {
  $("#settingsbackdrop").classList.add("hidden");
  $("#settingspanel").classList.add("hidden");
}

async function loadConnections() {
  try {
    connData = await api("/api/connections");
  } catch (e) {
    $("#settingsbody").innerHTML = `<div class="runerr">${esc(t("settings.loadFailed", { error: e.message }))}</div>`;
    return;
  }
  renderConnections();
}

function connRow(c) {
  const target = [c.endpoint, c.model].filter(Boolean).join(" · ");
  const flags = [
    c.is_default ? `<span class="badge pass">${esc(t("settings.default"))}</span>` : "",
    `<span class="badge trig">${esc(t(`settings.source.${c.source}`))}</span>`,
    c.secret_set ? `<span title="${esc(t("settings.secretSet"))}">🔑</span>` : "",
  ].join(" ");
  const actions = canEditConnections()
    ? `<button class="ghost" data-conn-test="${esc(c.name)}" data-conn-kind="${esc(c.kind)}">${esc(t("settings.test"))}</button> ` +
      `<button class="ghost" data-conn-edit="${esc(c.name)}">${esc(t(c.source === "env" ? "settings.override" : "settings.edit"))}</button>` +
      (c.source === "db" ? ` <button class="ghost" data-conn-del="${esc(c.name)}">${esc(t("settings.delete"))}</button>` : "") +
      ` <span class="conntestresult" data-conn-result="${esc(`${c.kind}:${c.name}`)}" role="status"></span>`
    : "";
  return `<tr><td>${esc(c.name)}</td><td>${esc(t(`settings.kind.${c.kind}`))}</td><td>${esc(c.driver)}</td>` +
    `<td>${esc(target)}</td><td>${flags}</td><td class="connactions">${actions}</td></tr>`;
}

function renderConnections() {
  const rows = connData.connections.map(connRow).join("") ||
    `<tr><td colspan="6" style="color:var(--dim)">${esc(t("settings.empty"))}</td></tr>`;
  $("#settingsbody").innerHTML =
    `<table class="conntable"><thead><tr><th>${esc(t("settings.name"))}</th><th>${esc(t("settings.kind"))}</th>` +
    `<th>${esc(t("settings.driver"))}</th><th>${esc(t("settings.target"))}</th><th></th><th></th></tr></thead>` +
    `<tbody>${rows}</tbody></table>` +
    (canEditConnections()
      ? `<button class="run" id="connadd">${esc(t("settings.add"))}</button>`
      : `<div style="color:var(--dim)">${esc(t("settings.readOnly"))}</div>`) +
    `<div id="connformbox"></div>`;
}

// Example URL for the HTTP LLM driver: the server requests the endpoint exactly as entered.
const LLM_HTTP_ENDPOINT_EXAMPLE = "http://127.0.0.1:11434/v1/chat/completions";

// A note below a form field; `data-i18n` lets a language switch retranslate it.
const connNote = (id, key, text) =>
  `<span></span><span class="connnote" id="${id}" data-i18n="${key}">${esc(text)}</span>`;

function connForm(c) {
  const isNew = !c || c.source === "env";
  const cur = c || { name: "", kind: "agent", driver: "", endpoint: "", model: "", models: [], username: "", secret_set: false, is_default: false };
  connFormBase = cur.models || []; // the stored entries: an unchanged id keeps its pricing fields
  const kindOpts = ["agent", "llm"].map((k) =>
    `<option value="${k}"${cur.kind === k ? " selected" : ""}>${esc(t(`settings.kind.${k}`))}</option>`).join("");
  const field = (id, label, val, extra = "") =>
    `<label for="cf-${id}">${esc(label)}</label><input id="cf-${id}" type="text" value="${esc(val)}" autocomplete="off" ${extra}>`;
  $("#connformbox").innerHTML =
    `<form class="connform" id="connform"><h3>${esc(t(c ? "settings.editing" : "settings.new", { name: cur.name }))}</h3>` +
    field("name", t("settings.name"), cur.name, isNew ? 'aria-describedby="cf-name-hint"' : "readonly") +
    (isNew ? connNote("cf-name-hint", "settings.nameHint", t("settings.nameHint")) : "") +
    `<label for="cf-kind">${esc(t("settings.kind"))}</label><select id="cf-kind">${kindOpts}</select>` +
    `<label for="cf-driver">${esc(t("settings.driver"))}</label><select id="cf-driver"></select>` +
    field("endpoint", t("settings.endpoint"), cur.endpoint, 'aria-describedby="cf-endpoint-hint"') +
    connNote("cf-endpoint-hint", "settings.endpointHint", t("settings.endpointHint")) +
    // Agent connections keep the free-text model field; LLM connections edit the model list below
    // instead (the checked row is the default model — no second free-text field, ADR 0052 amendment).
    `<span id="cf-model-row" style="display:contents">` +
    field("model", t("settings.model"), cur.model) +
    `</span>` +
    `<span id="cf-models-row" style="display:contents">` +
    `<label id="cf-models-label">${esc(t("settings.models"))}</label>` +
    `<span class="connmodels-cell">` +
    `<span id="cf-modelslist" role="group" aria-labelledby="cf-models-label" aria-describedby="cf-models-hint"></span>` +
    `<button type="button" class="ghost" id="cf-modeladd" data-i18n-title="settings.addModel" ` +
    `aria-label="${esc(t("settings.addModel"))}" title="${esc(t("settings.addModel"))}">+</button>` +
    connNote("cf-models-hint", "settings.modelsHint", t("settings.modelsHint")) +
    `</span>` +
    `</span>` +
    `<span id="cf-username-row" style="display:contents">${field("username", t("settings.username"), cur.username)}</span>` +
    `<label for="cf-secret">${esc(t("settings.secret"))}</label><input id="cf-secret" type="password" autocomplete="new-password" ` +
    `placeholder="${esc(cur.secret_set && !isNewOverride(c) ? t("settings.secretKeep") : "")}">` +
    `<span></span><span class="connhint" id="cf-secret-hint"></span>` +
    `<span></span><span><label class="inline"><input type="checkbox" id="cf-default"${cur.is_default ? " checked" : ""}> ${esc(t("settings.makeDefault"))}</label>` +
    (cur.secret_set && !isNewOverride(c) ? ` <label class="inline"><input type="checkbox" id="cf-clear"> ${esc(t("settings.clearSecret"))}</label>` : "") + `</span>` +
    `<div class="connbuttons"><button class="run" type="submit">${esc(t("settings.save"))}</button>` +
    `<button class="ghost" type="button" id="cf-cancel">${esc(t("settings.cancel"))}</button><span class="connerror" id="cf-error"></span></div></form>`;
  syncConnDriver(cur.driver);
  connInitModelRows(cur);
  $("#cf-secret").addEventListener("input", syncSecretHint);
  $("#cf-driver").addEventListener("change", syncEndpointHint);
}

// Short secrets are not masked by log masking (secrets.MIN_SECRET_LEN) — hint about that while typing.
function syncSecretHint() {
  const len = $("#cf-secret").value.length;
  const min = connData.min_masked_secret_len || 0;
  $("#cf-secret-hint").textContent = len > 0 && len < min ? t("settings.secretShort", { min }) : "";
}

// Env connections don't deliver a secret: an override starts without a stored secret.
const isNewOverride = (c) => !!c && c.source === "env";

// The model entries the open connection form started from (ADR 0052 amendment): an id kept
// unchanged on save keeps its stored entry (pricing fields and all); a new id becomes {"id": …}.
let connFormBase = [];

// Id of a stored model entry (older payloads carry plain strings).
const connModelId = (m) => (typeof m === "string" ? m : m.id);

// Unique per row: the radio and the remove button are named after their row's id field
// (aria-labelledby reads the field's current value: "default small", "Remove model small").
let connModelRowSeq = 0;

// One row of the LLM model-list editor: id field, default radio, remove button. A row added while
// no row is the default becomes the default, so the radio always shows what saving will store.
function connAddModelRow(id, checked) {
  const n = ++connModelRowSeq;
  const row = document.createElement("div");
  row.className = "connmodelrow";
  row.innerHTML =
    `<input type="text" class="cm-id" id="cm-id-${n}" value="${esc(id)}" autocomplete="off" aria-label="${esc(t("settings.model"))}">` +
    `<label class="inline cm-default"><input type="radio" name="cf-modeldefault" aria-labelledby="cm-def-${n} cm-id-${n}"> ` +
    `<span id="cm-def-${n}" data-i18n="settings.default">${esc(t("settings.default"))}</span></label>` +
    `<button type="button" class="ghost cm-del" id="cm-del-${n}" data-i18n-title="settings.removeModel" ` +
    `aria-label="${esc(t("settings.removeModel"))}" aria-labelledby="cm-del-${n} cm-id-${n}" ` +
    `title="${esc(t("settings.removeModel"))}">−</button>`;
  const list = $("#cf-modelslist");
  const hasDefault = !!list.querySelector("input[type=radio]:checked");
  list.appendChild(row);
  if (checked || !hasDefault) row.querySelector("input[type=radio]").checked = true;
  return row;
}

// Seed the editor from the stored list; a current default model that is not listed yet is added
// first so saving keeps it. The radio starts on the stored default, else on the first row.
function connInitModelRows(cur) {
  const ids = (cur.models || []).map(connModelId).filter(Boolean);
  if (cur.model && !ids.includes(cur.model)) ids.unshift(cur.model);
  for (const id of ids) connAddModelRow(id, id === cur.model);
}

// The editor rows → the `models` payload and the default `model`. Ids are trimmed and
// de-duplicated (first row wins); an id kept from the stored list keeps its entry (pricing
// fields and all), a new id becomes {"id": …}. The default is the checked row, else the first.
// A single-model connection (empty stored list) whose editor holds only its default model stays
// a single-model connection: the list goes back as empty (ADR 0052 amendment: existing
// connections behave as before — no one-entry model picker appears just because the form was saved).
function connModelsPayload() {
  const seen = new Set();
  const rows = [];
  for (const r of document.querySelectorAll("#cf-modelslist .connmodelrow")) {
    const id = r.querySelector(".cm-id").value.trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    rows.push({ id, def: r.querySelector("input[type=radio]").checked });
  }
  const models = rows.map(({ id }) => {
    const prev = connFormBase.find((m) => connModelId(m) === id);
    return prev && typeof prev === "object" ? prev : { id };
  });
  const model = (rows.find((r) => r.def) || rows[0])?.id || "";
  const stillSingle = !connFormBase.length && models.length === 1 && models[0].id === model
    && Object.keys(models[0]).length === 1;
  return { model, models: stillSingle ? [] : models };
}

// Driver selection, username, model field and model-list editor depend on the kind (agent/llm).
function syncConnDriver(selected) {
  const kind = $("#cf-kind").value;
  $("#cf-driver").innerHTML = (connData.drivers[kind] || []).map((d) =>
    `<option value="${esc(d)}"${d === selected ? " selected" : ""}>${esc(d)}</option>`).join("");
  $("#cf-username-row").style.display = kind === "agent" ? "contents" : "none";
  $("#cf-model-row").style.display = kind === "agent" ? "contents" : "none";
  $("#cf-models-row").style.display = kind === "llm" ? "contents" : "none";
  syncEndpointHint();
}

// Only the HTTP LLM driver expects the full chat completions URL.
function syncEndpointHint() {
  const isLlmHttp = $("#cf-kind").value === "llm" && $("#cf-driver").value === "http";
  $("#cf-endpoint").placeholder = isLlmHttp ? LLM_HTTP_ENDPOINT_EXAMPLE : "";
  const note = $("#cf-endpoint-hint");
  note.hidden = !isLlmHttp;
  note.previousElementSibling.hidden = !isLlmHttp; // the empty grid cell in front of it
}

async function saveConnection(e) {
  e.preventDefault();
  const val = (id) => $(`#cf-${id}`).value.trim();
  const body = {
    kind: val("kind"), driver: val("driver"), endpoint: val("endpoint"),
    username: val("username"), is_default: $("#cf-default").checked,
  };
  if (val("secret")) body.secret = $("#cf-secret").value;
  if ($("#cf-clear")?.checked) body.clear_secret = true;
  if (body.kind === "llm") {
    // LLM connections always send the full edited list (the form has no free-text model field
    // for them). Agent connections omit `models`, so a stored list survives (the server keeps it
    // when the payload has no `models`).
    Object.assign(body, connModelsPayload());
  } else {
    body.model = val("model");
  }
  try {
    await api(`/api/connections/${encodeURIComponent(val("name"))}`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch (err) {
    $("#cf-error").textContent = err.detail || err.message;
    return;
  }
  await loadConnections();
  refreshLlm();
}

// Settings → Test: one ping (HTTP status / CLI installed / backend health), the outcome shown beside the row.
async function testConnection(btn) {
  // Kind + name: an agent and an LLM connection may share a name (env and UI connections).
  const name = btn.dataset.connTest;
  const kind = btn.dataset.connKind;
  const out = [...document.querySelectorAll("[data-conn-result]")].find((el) => el.dataset.connResult === `${kind}:${name}`);
  btn.disabled = true;
  out.className = "conntestresult";
  out.textContent = t("settings.testing");
  try {
    const r = await api(`/api/connections/${encodeURIComponent(name)}/test?kind=${encodeURIComponent(kind)}`, { method: "POST" });
    // ok but not everything checked (the key, or a CLI in the sandbox image): "?" instead of "✓".
    const state = !r.ok ? "fail" : r.verified === false ? "unverified" : "ok";
    out.className = `conntestresult ${state}`;
    out.textContent = `${{ ok: "✓", unverified: "?", fail: "✗" }[state]} ${r.detail} (${r.elapsed_ms} ms)`;
  } catch (err) {
    out.className = "conntestresult fail";
    out.textContent = `✗ ${err.detail || err.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function deleteConnection(name) {
  if (!confirm(t("settings.confirmDelete", { name }))) return;
  try {
    await api(`/api/connections/${encodeURIComponent(name)}`, { method: "DELETE" });
  } catch (err) {
    alert(t("settings.deleteFailed", { error: err.detail || err.message }));
    return;
  }
  await loadConnections();
  refreshLlm();
}

$("#settingstoggle").addEventListener("click", openSettings);
$("#settingsclose").addEventListener("click", closeSettings);
$("#settingsbackdrop").addEventListener("click", closeSettings);
$("#settingsbody").addEventListener("click", (e) => {
  const edit = e.target.closest("[data-conn-edit]");
  const del = e.target.closest("[data-conn-del]");
  const test = e.target.closest("[data-conn-test]");
  const addModel = e.target.closest("#cf-modeladd");
  const delModel = e.target.closest(".cm-del");
  if (test) testConnection(test);
  else if (edit) connForm(connData.connections.find((c) => c.name === edit.dataset.connEdit));
  else if (del) deleteConnection(del.dataset.connDel);
  else if (e.target.id === "connadd") connForm(null);
  else if (e.target.id === "cf-cancel") $("#connformbox").innerHTML = "";
  else if (addModel) connAddModelRow("", false).querySelector(".cm-id").focus();
  else if (delModel) {
    const row = delModel.closest(".connmodelrow");
    const wasDefault = row.querySelector("input[type=radio]").checked;
    row.remove();
    // A removed default hands the radio to the first remaining row, so the default stays set.
    const rest = [...document.querySelectorAll("#cf-modelslist input[type=radio]")];
    if (wasDefault && rest.length && !rest.some((r) => r.checked)) rest[0].checked = true;
  }
});
$("#settingsbody").addEventListener("submit", saveConnection);
$("#settingsbody").addEventListener("change", (e) => { if (e.target.id === "cf-kind") syncConnDriver(""); });

// ---- Chat ----
function chatFmt(t) {
  return esc(t)
    .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\n/g, "<br>");
}

function chatAdd(who, text) {
  const log = $("#chatlog");
  log.insertAdjacentHTML("beforeend",
    `<div class="chatline ${who}"><span class="chatwho">${esc(who === "me" ? t("chat.me") : t("chat.fabrikant"))}</span><span>${chatFmt(text)}</span></div>`);
  log.scrollTop = log.scrollHeight;
}

let chatAbort = null;

function chatPending() {
  const log = $("#chatlog");
  const div = document.createElement("div");
  div.className = "chatline fabrikant pending";
  div.innerHTML =
    `<span class="chatwho">${esc(t("chat.fabrikant"))}</span>` +
    `<span class="chatpending"><span class="dots"><i></i><i></i><i></i></span>` +
    `<button class="cancel" title="${esc(t("chat.cancelTitle"))}">${esc(t("chat.cancel"))}</button></span>`;
  log.appendChild(div);
  div.querySelector(".cancel").addEventListener("click", () => chatAbort && chatAbort.abort());
  log.scrollTop = log.scrollHeight;
  return div;
}

async function chatSend(e) {
  if (e) e.preventDefault();
  const input = $("#chatinput");
  const msg = input.value.trim();
  if (!msg) return;
  input.value = "";
  chatAdd("me", msg);
  const pend = chatPending();
  const reqId = `c${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  chatAbort = new AbortController();
  // Replace the flex container (.chatpending) with a plain <span> so the text
  // flows the way it does in chatAdd() (inline-flex would lay <br>/lines side by side).
  const settle = (html, text) => {
    const span = document.createElement("span");
    if (text !== undefined) span.textContent = text;
    else span.innerHTML = html;
    pend.querySelector(".chatpending").replaceWith(span);
    pend.classList.remove("pending");
  };
  try {
    const r = await api("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: msg, project: state.selected || "", req_id: reqId }),
      signal: chatAbort.signal,
    });
    settle(chatFmt(r.reply));
  } catch (err) {
    if (err.name === "AbortError") {
      settle(null, t("chat.aborted"));
      api("/api/chat/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ req_id: reqId }),
      }).catch(() => {});
    } else {
      settle(null, `✖ ${err.message}`);
    }
  }
  $("#chatlog").scrollTop = $("#chatlog").scrollHeight;
  chatAbort = null;
  refresh();
}

// ---- LLM providers ----
/** Placeholder entry of the disabled dropdown; `data-i18n` lets a language switch retranslate it. */
function llmPlaceholder(key, text) {
  return `<option value="" data-i18n="${key}">${esc(text)}</option>`;
}

// Sequence number of the latest refreshLlm()/clearLlm(): calls overlap (chat open, setLlm, login), and a
// slower, older response must not overwrite a newer one.
let llmSeq = 0;

/** Empty, disabled dropdown without hint (signed out); also drops any refresh still in flight. */
function clearLlm() {
  llmSeq++;
  const sel = $("#llmselect");
  if (!sel) return;
  sel.innerHTML = "";
  sel.disabled = true;
  const modelSel = $("#llmmodelselect");
  if (modelSel) {
    modelSel.innerHTML = "";
    modelSel.classList.add("hidden");
  }
  $("#llmhint").hidden = true;
}

// Model picker for the chosen provider (ADR 0052 amendment): shown only when that provider
// carries a models list; the selection mirrors the persisted active model ("" = provider default).
function renderModelPicker(providers, data) {
  const sel = $("#llmmodelselect");
  if (!sel) return;
  const name = $("#llmselect").value || data.active;
  const prov = providers.find((p) => p.name === name);
  const models = (prov && prov.models) || [];
  if (!models.length) {
    sel.innerHTML = "";
    sel.classList.add("hidden");
    return;
  }
  const ids = models.map(connModelId).filter(Boolean);
  const active = data.active === name ? data.active_model || (prov && prov.model) || "" : "";
  if (active && !ids.includes(active)) ids.unshift(active); // an active model outside the list still shows
  sel.innerHTML = ids.map((id) => `<option value="${esc(id)}"${id === active ? " selected" : ""}>${esc(id)}</option>`).join("");
  sel.disabled = !data.active;
  sel.classList.remove("hidden");
}

// Lists exactly what the chat can switch between (GET /api/llm: LLM providers, not agent connections).
// Called whenever the session becomes usable, connections change and the chat opens.
async function refreshLlm() {
  const sel = $("#llmselect");
  if (!sel) return;
  const hint = $("#llmhint");
  const seq = ++llmSeq;
  try {
    const data = await api("/api/llm");
    if (seq !== llmSeq) return; // a newer call is (or was) in flight: its answer counts
    const providers = data.providers || [];
    const prev = sel.value || data.active;
    // Listed but none active (the built-in opencode connection is never active by fallback): a "choose" entry
    // first, so the dropdown does not show a provider the chat would not use and picking it fires `change`.
    const choose = providers.length && !data.active ? llmPlaceholder("llm.choose", t("llm.choose")) : "";
    sel.innerHTML = choose + providers.map((p) =>
      `<option value="${esc(p.name)}"${p.name === data.active ? " selected" : ""}>${esc(p.name)} · ${esc(p.model)}</option>`
    ).join("") || llmPlaceholder("llm.none", t("llm.none"));
    if (!sel.value && prev && data.active) sel.value = prev;
    sel.disabled = !providers.length;
    renderModelPicker(providers, data);
    // Nothing selectable: point to Settings — only for whoever can add a connection there.
    hint.hidden = providers.length > 0 || !canEditConnections();
  } catch (e) {
    if (seq !== llmSeq) return;
    sel.innerHTML = llmPlaceholder("llm.offline", t("llm.offline"));
    sel.disabled = true;
    const modelSel = $("#llmmodelselect");
    if (modelSel) {
      modelSel.innerHTML = "";
      modelSel.classList.add("hidden");
    }
    hint.hidden = true;
  }
}

// Switch the active provider (and optionally its model): one persisted active choice (ADR 0052 §5).
async function setLlm(name, model = "") {
  try {
    await api("/api/llm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(model ? { provider: name, model } : { provider: name }),
    });
    await refreshLlm();
  } catch (e) {
    alert(t("llm.switchFailed", { error: e.message }));
    refreshLlm();
  }
}

// ---- Schedule view: cron outlook + one-time overrides ----
// Shows when which loops (cron) run next; run runs now
// (startRun) or set a one-time override ("15:05", "in 10 min",
// ISO-8601) → POST/DELETE /api/schedule/onetime, the scheduler fires it.
let schedData = null;
let schedOtTarget = null; // {project, loop} of the open one-time form

function fmtDur(s) {
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

// Queue section: cron times are only the plan — here you see what is actually
// running (elapsed) / queued (submission time + start estimate) / waiting for
// approval, plus worker and slot context (concurrency limits).
function renderQueue() {
  const q = schedData.queue || {};
  const pool = q.pool || { workers: 0, queue: 0 };
  const running = q.running || [];
  const queued = q.queued || [];
  const approval = q.approval || [];
  const resumes = q.queued_resumes || [];
  const chips = (q.projects || []).map((p) =>
    `<span class="sched-chip" title="${esc(t("sched.slotsTitle", { name: p.name, used: p.slots_used, limit: p.slots_limit }))}">${esc(p.name)} ${p.slots_used}/${p.slots_limit}</span>`
  ).concat((q.loops || []).map((l) =>
    `<span class="sched-chip" title="${esc(t("sched.loopSlotsTitle", { name: `${l.project}/${l.loop}`, used: l.running, limit: l.limit, waiting: l.waiting }))}">${esc(l.project)}/${esc(l.loop)} ${l.running}/${l.limit}${l.waiting ? ` +${l.waiting}` : ""}</span>`
  )).join(" ");
  const head = `<div class="sched-sec" title="${esc(t("sched.queueTitle"))}">${esc(t("sched.queueSection"))}</div>
    <div class="sched-queue-summary">${esc(t("sched.queueSummary", { workers: pool.workers, q: pool.queue, r: running.length }))} ${chips}</div>`;
  if (!running.length && !queued.length && !approval.length && !resumes.length) {
    return head + `<div class="sched-empty">${esc(t("sched.queueEmpty"))}</div>`;
  }
  const estLabel = (e) => (e === "now" ? t("sched.estNow") : e === "worker" ? t("sched.estWorker") : t("sched.estSlot"));
  const runningRows = running.map((r) => `<div class="schedrow q-running">
    <div class="schedrow-main">
      <span class="schedname">${esc(r.project)}/${esc(r.loop)}</span>
      <span class="badge trig">${esc(r.trigger)}</span>
      <span class="q-wait q-run" title="${esc(fmtDateTime(r.started))}">${esc(t("sched.qElapsed", { d: fmtDur(r.elapsed_s) }))}</span>
    </div>
  </div>`).join("");
  const queuedRows = queued.map((e) => `<div class="schedrow q-queued">
    <div class="schedrow-main">
      <span class="schedname">${esc(e.project)}/${esc(e.loop)}</span>
      <span class="badge trig">${esc(e.trigger)}</span>
      <span class="q-wait q-waiting">⏳ ${esc(t("sched.queuedSince", { t: fmtDateTime(e.queued_at) }))} · ${esc(estLabel(e.est))}</span>
    </div>
  </div>`).join("");
  const resumeRows = resumes.map((e) => `<div class="schedrow q-resume">
    <div class="schedrow-main">
      <span class="schedname">${esc(e.project)}/${esc(e.loop)}</span>
      <span class="q-wait q-waiting" title="${esc(queuedResumeApprovedText(e))}">⏳ ${esc(t("run.status.approval_queued"))} · ${esc(queuedResumeWaitText(e))}</span>
    </div>
  </div>`).join("");
  const approvalRows = approval.map((a) => `<div class="schedrow q-approval">
    <div class="schedrow-main">
      <span class="schedname">${esc(a.project)}/${esc(a.loop)}</span>
      <span class="q-wait q-approval-wait">🔒 ${esc(t("sched.approvalWait"))}</span>
    </div>
  </div>`).join("");
  return head + runningRows + queuedRows + resumeRows + approvalRows;
}

function setSchedule(open) {
  state.schedOpen = open;
  $("#schedpanel").classList.toggle("hidden", !open);
  $("#schattoggle").classList.toggle("active", open);
  if (open) {
    refreshSchedule();
    state.schedTimer = setInterval(refreshSchedule, 5000);
  } else if (state.schedTimer) {
    clearInterval(state.schedTimer);
    state.schedTimer = null;
  }
}

async function refreshSchedule() {
  try {
    schedData = await api("/api/schedule");
  } catch (e) {
    if (state.schedOpen) {
      $("#schedbody").innerHTML = `<div class="sched-err">${esc(t("sched.loadFailed", { error: e.message }))}</div>`;
    }
    return;
  }
  if (state.schedOpen) renderSchedule();
}

// One-time form (⏱ button of a row). Rebuilt only on open/close —
// not on the 5-s refresh, otherwise input and focus would be lost.
function renderSchedForm() {
  const form = $("#schedform");
  if (schedOtTarget) {
    form.innerHTML = `<div class="schedform">
      <span class="schedname">${esc(schedOtTarget.project)}/${esc(schedOtTarget.loop)}</span>
      <input id="sched-when" placeholder="${esc(t("sched.onetimePlaceholder"))}" autocomplete="off">
      <button class="run" data-act="sched-ot-submit">${esc(t("sched.onetimeSet"))}</button>
      <button class="ghost" data-act="sched-ot-close">✕</button>
    </div>`;
    const inp = $("#sched-when");
    if (inp) inp.focus();
  } else {
    form.innerHTML = "";
  }
}

function renderSchedule() {
  if (!schedData) return;
  const rows = (schedData.loops || []).map((l) => {
    const next = (l.next || []).slice(0, 3).map((x) => esc(fmtDateTime(x))).join(" · ");
    const ot = l.onetime;
    return `<div class="schedrow">
      <div class="schedrow-main">
        <span class="schedname">${esc(l.project)}/${esc(l.loop)}</span>
        <span class="badge trig">${esc(l.cron)}</span>
        ${l.effective_state !== "active" ? stateBadge({ state: l.effective_state }) : ""}
      </div>
      <div class="schednext" title="${esc(t("sched.nextTitle"))}">${esc(t("sched.next"))}: ${next || "—"}</div>
      ${l.last ? badge(statusLabel(l.last.status), l.last.status) : badge(t("detail.neverRun"), "dim")}
      ${ot ? `<span class="sched-ot" title="${esc(t("sched.onetimePendingTitle"))}">⏱ ${esc(fmtDateTime(ot.at))}${ot.note ? ` · ${esc(ot.note)}` : ""}</span>` : ""}
      <span class="schedactions">
        <button class="run" title="${esc(t("sched.runNowTitle"))}" data-act="sched-run-now" data-project="${esc(l.project)}" data-loop="${esc(l.loop)}">${esc(t("sched.runNow"))}</button>
        <button class="ghost" title="${esc(t("sched.onetimeTitle"))}" data-act="sched-ot-open" data-project="${esc(l.project)}" data-loop="${esc(l.loop)}">⏱</button>
      </span>
    </div>`;
  }).join("");
  const pending = (schedData.onetime || []).map((e) => `<div class="schedrow">
    <div class="schedrow-main"><span class="schedname">${esc(e.project)}/${esc(e.loop)}</span>
      <span class="sched-ot">⏱ ${esc(fmtDateTime(e.at))}${e.note ? ` · ${esc(e.note)}` : ""}</span></div>
    <span class="schedactions"><button class="ghost" title="${esc(t("sched.onetimeCancelTitle"))}"
      data-act="sched-ot-cancel" data-project="${esc(e.project)}" data-loop="${esc(e.loop)}">✕</button></span>
  </div>`).join("");
  $("#schedbody").innerHTML = `
    ${renderQueue()}
    <div class="sched-sec">${esc(t("sched.cronSection"))}</div>
    ${rows || `<div class="sched-empty">${esc(t("sched.noCron"))}</div>`}
    ${pending ? `<div class="sched-sec">${esc(t("sched.onetimeSection"))}</div>` + pending : ""}`;
}

function schedOtOpen(project, loop) {
  schedOtTarget = { project, loop };
  renderSchedForm();
}

function schedOtClose() {
  schedOtTarget = null;
  renderSchedForm();
}

async function schedOnetimeSubmit() {
  const when = ($("#sched-when") || { value: "" }).value;
  const target = schedOtTarget;
  if (!target) return;
  try {
    await api("/api/schedule/onetime", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project: target.project, loop: target.loop, when }),
    });
    schedOtClose();
    await refreshSchedule();
  } catch (e) {
    alert(t("sched.onetimeFailed", { error: e.detail || e.message }));
  }
}

async function schedOnetimeCancel(project, loop) {
  try {
    await api("/api/schedule/onetime", {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project, loop }),
    });
    await refreshSchedule();
  } catch (e) {
    alert(t("sched.onetimeFailed", { error: e.detail || e.message }));
  }
}

function setChat(open) {
  $("#chatpanel").classList.toggle("hidden", !open);
  document.body.classList.toggle("chat-open", open);
}
$("#chattoggle").addEventListener("click", () => {
  const open = $("#chatpanel").classList.contains("hidden");
  setChat(open);
  if (open && sessionReady()) refreshLlm(); // picks up connections changed elsewhere
});
$("#llmhint").addEventListener("click", openSettings);
$("#chatclose").addEventListener("click", () => setChat(false));
$("#schattoggle").addEventListener("click", () => setSchedule($("#schedpanel").classList.contains("hidden")));
$("#schedclose").addEventListener("click", () => setSchedule(false));
$("#chatform").addEventListener("submit", chatSend);
$("#llmselect").addEventListener("change", (e) => setLlm(e.target.value));
$("#llmmodelselect").addEventListener("change", (e) => setLlm($("#llmselect").value, e.target.value));
$("#langtoggle").addEventListener("click", toggleLang);

setInterval(() => { $("#clock").textContent = new Date().toLocaleTimeString(i18nLocale()); }, 1000);
$("#runclose").addEventListener("click", closeRun);
document.querySelectorAll("#runtabs button").forEach((b) => {
  b.addEventListener("click", () => showRunTab(b.dataset.tab));
});
$("#runbackdrop").addEventListener("click", closeRun);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#settingspanel").classList.contains("hidden")) closeSettings();
  else if (e.key === "Escape" && !$("#runpanel").classList.contains("hidden")) closeRun();
});
$("#loginform").addEventListener("submit", doLogin);
$("#logout").addEventListener("click", doLogout);
// Delegated handlers (issue #268): the containers are static in index.html,
// so one listener each suffices for all dynamically rendered [data-act] elements.
$("#projects").addEventListener("click", onProjectsClick);
$("#detail").addEventListener("click", onDetailClick);
$("#graphctx").addEventListener("click", onGraphCtxClick);
$("#schedpanel").addEventListener("click", onSchedClick);
$("#inbox").addEventListener("click", onInboxClick);
$("#runactions").addEventListener("click", (e) => {
  const el = e.target.closest("[data-act=run-resume]");
  if (el) resumeDecidedRun(el.dataset.project, el.dataset.run);
});
$("#inbox").addEventListener("change", onInboxChange);
$("#memory").addEventListener("click", onMemoryClick);
$("#memory").addEventListener("change", onMemoryChange);
$("#dashboard").addEventListener("click", onDashboardClick);
$("#dashboard").addEventListener("change", onDashboardChange);
$("#dashboard").addEventListener("input", onDashboardInput);
window.addEventListener("hashchange", applyRoute);
// Leaving the run modal for its inbox entry: close the modal, the hash change renders the entry.
document.addEventListener("click", (e) => { if (e.target.closest("[data-act='run-to-inbox']")) closeRun(); });
$("#schedpanel").addEventListener("keydown", onSchedKeydown);
// i18n: load catalogs, resolve the language (localStorage > browser > "en") and
// apply it (static + dynamic views). The chat greeting is content —
// it only appears once the language is known.
const i18nReady = i18nLoad().then(() => {
  i18n.lang = i18nResolve();
  i18nApply();
  chatAdd("fabrikant", t("chat.greeting"));
});
// Start only after the catalogs: otherwise the first refresh() renders raw keys.
i18nReady.then(initSession);
setInterval(() => i18n.ready && sessionReady() && refresh(), 5000);
