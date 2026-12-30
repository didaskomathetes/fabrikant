// Run history list. Split from app.js along the section seams; loaded after memory.js, shares its globals.
// ---- History: searchable, paginated run list (issue #163) ----
const HISTORY_STATUSES = ["running", "queued", "needs_approval", "approval_queued", "pass", "fail", "error", "rejected", "canceled"];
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
  const onChange = () => { clearTimeout(histTimer); histTimer = setTimeout(() => void loadHistory(name, "reset"), 250); };
  for (const [id, key] of [["h-q", "q"], ["h-from", "from"], ["h-to", "to"], ["h-status", "status"], ["h-kind", "failure_kind"], ["h-loop", "loop"]]) {
    $("#" + id).addEventListener("input", (e) => { histFilter[key] = e.target.value; onChange(); });
  }
  $("#h-list").addEventListener("click", onHistoryClick);
  $("#h-more").addEventListener("click", () => void loadHistory(name, "more"));
  void loadHistory(name, "reset");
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
        <span class="histmeta">${esc(r.loop)} · ${esc(r.trigger)}${r.started_by ? ` · <span class="histby">${esc(fmtRunBy(r.started_by))}</span>` : ""} · ${esc(fmtDateTime(r.started))}</span>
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

// Where a waiting run is decided (ADR 0078 stage 2): the page of the request it waits on, else the run gate
// of a pre-stage-2 run in the inbox. No list, modal or chat button decides by itself: approve and reject (with a note)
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
    const gen = nextRunPoll();
    if (r.run_id) {
      openRunPanel(`${project} / ${loop} · ${r.run_id}`, r.queued ? "queued" : "running");
      void pollRunById(project, r.run_id, gen);
    } else {
      openRunPanel(`${project} / ${loop}`, "running");
    }
  } catch (e) {
    alert(t("run.startFailed", { error: e.message }));
  }
}

// Polls a specific run by id (robust against the start race) until it leaves running/queued; a run that pauses at
// a gate stops the polling: it waits for a human. `gen` (nextRunPoll) ends it when the panel was closed or shows
// another run, also for an answer still on its way.
async function pollRunById(project, runId, gen = state.runPollGen) {
  if (gen !== state.runPollGen) return;
  clearTimeout(state.runTimer);
  try {
    const rec = await api(`/api/run/${encodeURIComponent(runId)}?project=${encodeURIComponent(project)}`);
    if (gen !== state.runPollGen) return;
    openRunPanel(`${project} / ${rec.loop} · ${runId}`, rec.status);
    setRunRecord(rec);
  } catch (e) { /* ignore */ }
  if (gen !== state.runPollGen) return;
  const st = $("#runstatus").dataset.status;
  // queued: a manual run waits with priority for the project lock (ADR 0015).
  if (st === "running" || st === "queued") state.runTimer = setTimeout(() => void pollRunById(project, runId, gen), 1500);
  void refresh();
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

