// Approvals inbox + decision handlers. Split from app.js along the section seams; loaded after app.js, shares its globals. No build step.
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
  const flowRoute = parseFlowRoute(location.hash);
  const projectView = !r && !mr && !dashRoute;
  const projectRoute = projectView && !flowRoute ? parseProjectRoute(location.hash) : null;
  if (shownRun() && shownRun() !== projectRoute?.run) closeRun(); // "back" from a run closes it, whatever comes next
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
  applyFlowRoute(flowRoute);
  if (projectView && !flowRoute) applyProjectRoute(projectRoute);
  if (!r) return;
  if (r.id) {
    void loadInboxDetail(r);
  } else {
    inbox.listHash = location.hash;
    renderInbox();
    if (r.status === INBOX_OPEN) void refreshInbox();
    else void loadPast(true);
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
      ${inboxSelect("inbox-project", t("inbox.filter.project"), r.project, all.concat([...names].sort(byText).map((n) => [n, n])))}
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
  // A run gate without a request (a pre-stage-2 run): the same note box as a request — a rejection needs it.
  const decide = pending && !waitsOn && canDecideApprovals();
  const noteBox = decide ? `<div class="drrespond">
      <label for="dr-note">${esc(t("inbox.noteLabel"))}</label>
      <textarea id="dr-note" rows="3" placeholder="${esc(t("inbox.notePlaceholder"))}"></textarea></div>` : "";
  const buttons = decide
    ? `<button type="button" class="decision-reject" data-act="inbox-reject" data-decision="${esc(rec.id)}">${esc(t("history.reject"))}</button>
       <button type="button" class="decision-approve" data-act="inbox-approve" data-decision="${esc(rec.id)}">${esc(t("history.approve"))}</button>` : "";
  const waits = pending && waitsOn
    ? `<div class="appr-inbox"><a href="${esc(inboxHash({ project: rec.project, id: waitsOn }))}">${esc(t("run.decideInInbox"))} →</a></div>` : "";
  return `<h2>${esc(inboxKindLabel(INBOX_RUN_GATE))} · ${esc(rec.project)} / ${esc(rec.loop)}</h2>
    ${locationSummaryHtml(rec.project || "")}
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
        <button type="button" class="decision-reject" data-act="dr-reject" data-decision="${esc(d.id)}">${esc(t("history.reject"))}</button>
        <button type="button" class="decision-approve" data-act="dr-approve" data-decision="${esc(d.id)}"${d.stale_reason ? " disabled" : ""}>${esc(t("history.approve"))}</button>
      </div></div>` : "";
  // Decided, but its run still waits (the wake was dropped: loop disabled, worker not started): wake it.
  const resume = d.run_waits && canDecideApprovals() ? `<div class="propactions drresume">
      <span class="inboxdim">${esc(t("run.decidedStillWaiting"))}</span>
      <button class="run" data-act="run-resume" data-decision="${esc(d.run_id)}" data-run="${esc(d.run_id)}" data-project="${esc(d.project || "")}">${esc(t("run.resume"))}</button></div>` : "";
  return `<h2>${esc(inboxKindLabel(d.kind))} · ${esc(d.project || t("inbox.global"))}</h2>
    ${d.project ? locationSummaryHtml(d.project) : ""}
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
function headChecksChangeHtml(change) {
  if (!change || typeof change !== "object") return "";
  const state = (s) => t(`inbox.checkState.${s}`);
  const lines = [];
  if (change.head) {
    lines.push(esc(t("inbox.headChecksChangedHead", { snapshot: change.head.snapshot, current: change.head.current })));
  }
  for (const c of change.checks || []) {
    const text = c.snapshot == null ? t("inbox.headChecksChangedAppeared", { name: c.name, current: state(c.current) })
      : c.current == null ? t("inbox.headChecksChangedDisappeared", { name: c.name, snapshot: state(c.snapshot) })
      : t("inbox.headChecksChangedCheck", { name: c.name, snapshot: state(c.snapshot), current: state(c.current) });
    lines.push(esc(text));
  }
  return lines.length ? `<div class="srcheckschange"><div class="appr-title">${esc(t("inbox.headChecksChangedTitle"))}</div>${lines.map((l) => `<div class="srcheckchange">${l}</div>`).join("")}</div>` : "";
}

function headChecksHtml(hc, change) {
  if (!hc || typeof hc !== "object") return "";
  const head = hc.head_sha || "-";
  const title = `<div class="appr-title">${esc(t("inbox.headChecksTitle", { head }))}</div>`;
  if (hc.unavailable) {
    return `<div class="runapproval srchecks">${title}${apprRow(t("inbox.headChecksState"), esc(t("inbox.headChecksUnavailable")))}</div>`;
  }
  const checks = Array.isArray(hc.checks) ? hc.checks : [];
  const rows = checks.map((c) => apprRow(esc(c.name || ""), esc(t(`inbox.checkState.${c.state}`)))).join("");
  const empty = checks.length ? "" : `<div class="inboxdim">${esc(t("inbox.headChecksNone"))}</div>`;
  return `<div class="runapproval srchecks">${title}${rows}${empty}${headChecksChangeHtml(change)}</div>`;
}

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
    </div>${headChecksHtml(rv.head_checks, rv.head_checks_change)}`;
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
    ? `<div class="mcbase"><div class="appr-k">${esc(t("memoryChange.current", { n: rv.base.version }))}</div>${memoryContentHtml(rv.base, rv.project)}</div>` : "";
  return `<div class="runapproval mcmeta">
      ${apprRow(t("memoryChange.op"), badge(t(`memoryChange.op.${rv.op}`), `mcop ${esc(rv.op)}`))}
      ${apprRow(t("memoryChange.memory"), link)}
      ${rv.changes?.length ? apprRow(t("memoryChange.changes"), esc(rv.changes.join(", "))) : ""}
      ${rv.reason ? apprRow(t("memoryChange.reason"), `<span class="mcreason">${esc(rv.reason)}</span>`) : ""}
      ${rv.source_run_id ? apprRow(t("memoryChange.sourceRun"), `<code>${esc(rv.source_run_id)}</code>`) : ""}
    </div>
    <div class="mcgrid">
      <div class="mcnew"><div class="appr-k">${esc(t(rv.op === "expire" ? "memoryChange.expiring" : "memoryChange.proposed"))}</div>${memoryContentHtml(shown, rv.project)}</div>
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
  if (d && d.project) ensureProjectOverview(d.project);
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

// Advisory guards for approvals (issue #661). The UI mirrors fabrikant.approval_guard (CLI/tests).
const REJECTION_NOTE_RE = /\b(?:reject(?:s|ed|ing|ion)?|ab(?:ge)?lehn\w*|lehn(?:e|en|t)\b[^.!?\n]{0,60}\bab|(?:(?:don|can)['’]?t|do\s+not|(?:can)?not(?:\s+be)?|never)\s+(?:merged?|approved?)|nicht\s+(?:mergen|gemerged|gemergt|freige(?:ge)?b\w*|genehmig\w*|zusammenführ\w*))\b/i;
function soundsLikeRejection(note) {
  return REJECTION_NOTE_RE.test(String(note || ""));
}
function isIrreversibleDecision(d) {
  return d?.irreversible === true || d?.step === "pr_merge";
}
function irreversibleConfirm(d) {
  const action = d?.merge_action || d?.what || d?.step || "";
  return t("inbox.confirmIrreversible", { action, head: d?.head_sha || "-" });
}
function confirmContradictingNote(note) {
  return !soundsLikeRejection(note) || confirm(t("inbox.noteSoundsRejection"));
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
  if (giveUp && !confirm(t("inbox.confirmGiveUp", { id: d.id }))) return;
  if (approve && !confirmContradictingNote(note)) return;
  if (approve) {
    const rv = d.review || {};
    const question = isIrreversibleDecision(rv)
      ? irreversibleConfirm(rv) : t("inbox.confirmApprove", { id: d.id });
    if (!confirm(question)) return;
  }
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
  void refresh();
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
  if (ok) {
    const approval = { ...(d.approval || {}), step: d.approval?.step || d.waiting_step || "" };
    if (!confirmContradictingNote(note)) return;
    const question = isIrreversibleDecision(approval)
      ? irreversibleConfirm(approval) : t("history.confirm", { runId: d.id, action: t("history.approve") });
    if (!confirm(question)) return;
  }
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
  void refresh();
}

function onInboxClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  switch (el.dataset.act) {
    case "inbox-open": location.hash = el.dataset.href; break;
    case "inbox-more": void loadPast(false); break;
    case "inbox-approve": void inboxDecide(true); break;
    case "inbox-reject": void inboxDecide(false); break;
    case "dr-approve": void respondRequest(true); break;
    case "dr-reject": void respondRequest(false); break;
    case "dr-answer": void answerRequest(null); break;
    case "dr-choice": void answerRequest(el.dataset.choice); break;
    case "pd-file": e.preventDefault(); void toggleFullFile(el.dataset.path); break;
    case "inbox-run": openRun(el.dataset.run, el.dataset.project || undefined); break;
    case "run-resume": void resumeDecidedRun(el.dataset.project, el.dataset.run); break;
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
  void refresh();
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


// The flow map is the project page in flow mode: select the project, render it in that mode, open the map.
function applyFlowRoute(route) {
  if (!route) {
    if (state.flowOpen) {
      const name = state.flowOpen;
      state.flowOpen = null;
      closeFlow();
      if (state.selected === name) renderDetail(name);
    }
    return;
  }
  const enteringMode = state.flowOpen !== route.project || state.selected !== route.project;
  if (state.selected !== route.project) {
    state.flowOpen = null; // entering from elsewhere: selectProject must not treat this as leaving flow mode
    selectProject(route.project);
  }
  state.graphOpen = null;
  state.flowOpen = route.project;
  if (enteringMode || !$("#flowhost")) renderDetail(route.project);
  void openFlow(route);
}
