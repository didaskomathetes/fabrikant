// fabrikant UI — vanilla JS, no build
const $ = (s) => document.querySelector(s);
let state = { projects: [], loaded: false, selected: null, runTimer: null, runPollGen: 0, pendingRun: null, openLoop: null, graphOpen: null, flowOpen: null, detailTab: "list", specOpen: false, openShelved: null, schedOpen: false, schedTimer: null };
// Cross-file shared globals: declared + initialised here (loaded early), assigned from the
// split files below. They use `var` on purpose — Sonar javascript:S2703 requires a declaration
// in every assigning file, and those files re-declare them with a bare `var` (which never
// resets the value), while a second `let`/`const` across scripts would be a SyntaxError.
// Last loaded run record of the open panel — basis for the log toggle
// (formatted view ↔ raw log) and for the refresh after approve/reject.
var runPanelRec = null;
// Re-render guard: counts renderDetail calls. Stale (outdated) renders
// must no longer overwrite the detail view, otherwise a parallel
// auto-refresh would discard a just-opened loop spec.
var detailRenderSeq = 0;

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
  document.querySelectorAll("[data-i18n-aria]").forEach((el) => { el.setAttribute("aria-label", t(el.dataset.i18nAria)); });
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
  renderStart();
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
    if (runTab === "overview") updateRunOverview();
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

// Attach the cached CSRF token to a write request (headers of the caller preserved).
function withCsrf(opts) {
  if (!auth.csrf) return opts;
  const headers = new Headers(opts.headers);
  headers.set("X-CSRF-Token", auth.csrf);
  return { ...opts, headers };
}

// Server reason (`{"error": …}`) of a failed response, "" when there is none.
async function errorDetail(r) {
  return r.json().then((b) => (b && typeof b.error === "string" ? b.error : ""), () => "");
}

// The server's CSRF rejection is localized (ADR 0049); both catalogs name the CSRF token.
function isCsrfInvalid(detail) {
  return detail.toLowerCase().includes("csrf");
}

function apiError(path, status, detail) {
  const err = new Error(detail ? `${path} → ${status}: ${detail}` : `${path} → ${status}`);
  err.status = status; // e.g. 409 = optimistic lock (spec changed externally)
  err.detail = detail;
  return err;
}

// The session changed under the open page: the write cannot be retried safely; ask for a reload.
function sessionChangedError() {
  const msg = t("session.changedReload");
  const err = new Error(msg);
  err.status = 403;
  err.detail = msg;
  return err;
}

// Refresh the cached session after a stale CSRF token; null when it cannot be fetched.
async function refreshSession() {
  try {
    const r = await fetch("/api/session");
    if (!r.ok) return null;
    const s = await r.json();
    if (!s || typeof s !== "object") return null;
    applySession(s);
    return s;
  } catch (e) {
    return null;
  }
}

async function api(path, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const write = method !== "GET";
  const before = auth.user; // user on whose behalf the request is sent
  let r = await fetch(path, write ? withCsrf(opts) : opts);
  if (write && r.status === 403) {
    const detail = await errorDetail(r);
    if (!isCsrfInvalid(detail)) throw apiError(path, r.status, detail);
    // A stale CSRF token (e.g. after a re-login in another tab): refresh the session and
    // retry once if it still belongs to the same user.
    const session = await refreshSession();
    if (!session || !before || session.user !== before) throw sessionChangedError();
    r = await fetch(path, withCsrf(opts));
    if (r.status === 403) {
      const retryDetail = await errorDetail(r);
      if (isCsrfInvalid(retryDetail)) throw sessionChangedError();
      throw apiError(path, r.status, retryDetail);
    }
  }
  if (r.status === 401 && auth.mode !== "none") showLogin();
  if (!r.ok) throw apiError(path, r.status, await errorDetail(r));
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
  clearChatSessions(); // the next user has sessions of their own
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
    void refresh();
    void refreshLlm(); // here, not only at page load: after a login the chat's model list is readable only now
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
    case "select-project":
      // Only its name closes the open project: the card also holds the loop list and the description.
      if (d.name !== state.selected) location.hash = projectHash({ project: d.name });
      else if (e.target.closest(".pname")) location.hash = START_ROUTE;
      break;
    case "add-project":
      void addProject();
      break;
    case "nav": break; // a link (badge → approvals inbox): the browser follows it
    case "toggle-shelved": toggleShelved(d.name); break;
    case "shelved-retry":
    case "shelved-dismiss":
      void shelvedAction(d.name, d.loop, d.key, d.act === "shelved-retry" ? "retry" : "dismiss");
      break;
  }
}

// Register a target repository from its path; offers to start it paused so a second
// instance does not fire reconcile triggers for every open issue/PR (ADR 0019).
async function addProject() {
  const path = prompt(t("projects.addPath"));
  if (!path || !path.trim()) return;
  const paused = confirm(t("projects.addPaused"));
  try {
    await postJson("/api/projects", { path: path.trim(), paused });
    await refresh({ force: true });
  } catch (e) {
    alert(t("projects.addFailed", { error: e.detail || e.message }));
  }
}

// Detail view: header (spec/graph), loop cards, run buttons, state buttons
// and the graph editor (card + save bar).
function onDetailClick(e) {
  if (e.target.closest("[data-stop]")) return;
  const el = e.target.closest("[data-act]");
  if (!el || !el.closest("#detail-main, #detail-loops")) return;
  if (e.target.closest("details.menu") && !el.closest("details.menu")) return; // opening a menu is no click on its loop row
  const d = el.dataset;
  switch (d.act) {
    case "toggle-spec": void toggleSpec(d.name); break;
    case "view-mode": setViewMode(d.name, d.mode); break;
    case "toggle-loop-spec": toggleLoopSpec(d.name, d.loop); break;
    case "start-run": void startRun(d.name, d.loop); break;
    case "set-state": void setRunState(d.name, d.loop || null, d.to); break;
    case "graph-save": void graphDraftSave(); break;
    case "graph-discard": graphDraftDiscard(); break;
    case "close-card": closeGraphCard(); break;
    case "card-add-step": graphCardAddStep(); break;
    case "card-add-trigger": graphCardAddTrigger(); break;
    case "card-remove-loop": graphCardRemoveLoop(); break;
    case "card-move-step": graphCardMoveStep(Number.parseInt(d.dir, 10)); break;
    case "card-remove-step": graphCardRemoveStep(); break;
    case "step-move": graphCardMoveStepInLoop(Number.parseInt(d.idx, 10), Number.parseInt(d.dir, 10)); break;
    case "step-remove": graphCardRemoveStepInLoop(Number.parseInt(d.idx, 10)); break;
    case "step-toggle": graphCardToggleStep(Number.parseInt(d.idx, 10)); break;
    case "trigger-remove": graphCardRemoveTriggerInLoop(Number.parseInt(d.idx, 10)); break;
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
  else if (d.act === "set-state") { hideGraphCtx(); void setRunState(d.name, d.loop || null, d.to); }
}

// Schedule panel: run now, one-time form (⏱ open, set, close)
// and pending (✕). Values in data-*.
function onSchedClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  const d = el.dataset;
  switch (d.act) {
    case "sched-run-now": void startRun(d.project, d.loop); break;
    case "sched-ot-open": schedOtOpen(d.project, d.loop); break;
    case "sched-ot-cancel": void schedOnetimeCancel(d.project, d.loop); break;
    case "sched-ot-submit": void schedOnetimeSubmit(); break;
    case "sched-ot-close": schedOtClose(); break;
  }
}

// Enter/Escape in the one-time field (#sched-when is re-created on every open).
function onSchedKeydown(e) {
  if (e.target.id !== "sched-when") return;
  if (e.key === "Enter") void schedOnetimeSubmit();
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
const FAILURE_KINDS = ["interrupted", "transient", "environment", "auth", "outcome", "unknown"];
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
    state.loaded = true;
  } catch (e) {
    setHealth(false);
    return;
  }
  setHealth(true);
  renderProjects();
  void refreshInbox().then(renderStart);
  // Re-render the detail view only if nothing is open in it (detailInUse)
  // — otherwise
  // the auto-refresh (5 s) would discard the open spec or menu. The
  // run history lies outside the re-rendered part and is always
  // updated in place (loaded pages + scroll position are preserved).
  if (!state.selected) {
    if (startVisible()) void loadStart({ poll: true });
    return;
  }
  // A project or flow URL opened before the projects were loaded has no page yet.
  const pagePending = !$("#detail-main") || (state.flowOpen && !$("#flowhost"));
  if (opts.force || pagePending || !detailInUse()) renderDetail(state.selected);
  void loadHistory(state.selected, "refresh");
}

function renderProjects() {
  const el = $("#projects");
  const add = `<div class="padd"><button class="ghost" data-act="add-project">${esc(t("projects.add"))}</button></div>`;
  el.innerHTML = add + state.projects.map((p) => {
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


// Project page tab (DETAIL_TABS): "graph" is the spec graph editor, "flow" the flow map (its own URL so it can be linked).
function setViewMode(name, mode) {
  if (mode === "flow") {
    location.hash = flowHash({ project: name });
    return;
  }
  state.detailTab = mode === "graph" ? "list" : mode;
  state.specOpen = false;
  state.openLoop = null;
  const leavingFlow = state.flowOpen === name;
  if (leavingFlow) {
    state.flowOpen = null;
    closeFlow();
    history.replaceState(null, "", projectHash({ project: name, tab: mode }));
  }
  if ((mode === "graph") !== (state.graphOpen === name)) toggleGraph(name);
  else renderDetail(name);
  syncProjectHash();
}
