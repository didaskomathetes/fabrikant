// Step-aware log view + trace view. Split from app.js along the section seams; loaded after loopspec.js, shares its globals.
// Shared globals owned by app.js / loopspec.js — bare `var` declares them here for the
// per-file analysis (Sonar javascript:S2703) without resetting the value; a `let` would collide.
var runPanelRec;
var runStream;
var runLogPoll;
var runLogView;
// ---- Step-aware log view ----
// The engine writes per step `[HH:MM:SS] ▶ <name> [<type>]` and at the end `✔|✖|⊘ <name> …`.
// From that, segment live: step bar (running step highlighted) + click = only
// that step's log. Lines before the first step (run context) belong to segment 0 ("run").
const LOG_STEP_START = /^\[[\d:]{8}\] ▶ (.+) \[([^\[\]]+)\]$/;
const LOG_STEP_END = /^\[[\d:]{8}\] ([✔✖⊘]) /;
const LOG_END_STATES = { "✔": "pass", "✖": "fail", "⊘": "canceled" };
const LOG_RUN_END = /^\[[\d:]{8}\] ■ /;

function logGroupRound(item, segs, recordRound) {
  let n = recordRound || 0;
  for (const seg of segs) {
    if (seg.name === item.name) n = Math.max(n, 1);
    else {
      const suffix = splitChainExtraName(seg.name);
      if (suffix && suffix.base === item.name) n = Math.max(n, suffix.n);
    }
  }
  return n;
}

class RunLogView {
  constructor(box) {
    box.innerHTML = '<div class="logsteps"></div><div class="logbody"></div>';
    this.bar = box.firstChild;
    this.body = box.lastChild;
    this.segs = [];
    this.partial = "";
    this.filter = null; // null = all segments; number or list of segment indices = filtered
    this.bar.addEventListener("click", (ev) => {
      const trace = ev.target.closest("[data-trace-step]");
      if (trace) { openTraceStep(trace.dataset.traceStep); return; }
      const chip = ev.target.closest("[data-seg],[data-segs]");
      if (!chip) return;
      if (chip.dataset.segs !== undefined) this.setFilter(chip.dataset.segs.split(","));
      else this.setFilter(chip.dataset.seg === "all" ? null : Number(chip.dataset.seg));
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
    if (text) followRunLog();
  }
  endSegment(rest) {
    let match = null;
    for (const seg of this.segs) {
      if (!seg.name || seg.prelude || !rest.startsWith(seg.name)) continue;
      const next = rest.charAt(seg.name.length);
      if (next && !" (:".includes(next)) continue;
      if (!match || seg.name.length >= match.name.length) match = seg;
    }
    return match;
  }
  // A step that paused itself wrote no end marker and starts again on resume: both segments are one step.
  startSegment(name, type) {
    const paused = this.segs.findLast((s) => s.open && s.name === name && s.type === type);
    const seg = this.addSegment(name, type, "running");
    seg.open = true; // no end marker yet
    if (paused) seg.paused = paused;
  }
  closeSegment(seg, state) {
    for (let s = seg; s; s = s.paused) {
      s.state = state;
      s.open = false;
    }
  }
  addLine(line) {
    const body = line.replace(/\n$/, "");
    const start = LOG_STEP_START.exec(body);
    if (start) this.startSegment(start[1], start[2]);
    const end = start ? null : LOG_STEP_END.exec(body);
    const target = end ? this.endSegment(body.slice(end[0].length)) : null;
    const seg = target || this.current;
    seg.pre.appendChild(document.createTextNode(line));
    seg.empty = false;
    // A gate that failed and is then canceled in a fix round gets a second end: the cancel decides.
    if (target?.open || (target && end[1] === "⊘")) this.closeSegment(target, LOG_END_STATES[end[1]]);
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
    followRunLog();
  }
  setFilter(idx) {
    if (idx === null || idx === undefined || idx === "all" || idx === "") {
      this.filter = null;
    } else if (Array.isArray(idx)) {
      const nums = [...new Set(idx.map(Number).filter((n) => Number.isInteger(n) && n >= 0))];
      this.filter = nums.length === 0 ? null : nums.length === 1 ? nums[0] : nums;
    } else if (typeof idx === "string" && idx.includes(",")) {
      this.setFilter(idx.split(",").map(Number));
      return;
    } else {
      const n = Number(idx);
      this.filter = Number.isInteger(n) && n >= 0 ? n : null;
    }
    this.render();
    followRunLog();
  }
  isFiltered(i) {
    if (this.filter === null) return true;
    return Array.isArray(this.filter) ? this.filter.includes(i) : this.filter === i;
  }
  isFilterActive(i) { return this.filter !== null && this.isFiltered(i); }
  segMatchesChain(seg, item) {
    if (seg.name === item.name) return true;
    const suffix = splitChainExtraName(seg.name);
    return item.repeat && !!suffix && suffix.base === item.name;
  }
  groupState(segs, item) {
    for (let i = segs.length - 1; i >= 0; i -= 1) {
      if (segs[i].state === "running") return "running";
    }
    if (!segs.length) return "pending";
    if (segs.some((s) => s.state === "canceled")) return "canceled"; // as in chainEffectiveState
    const own = item && item.type ? segs.filter((s) => s.type === item.type) : [];
    const last = own.length ? own[own.length - 1] : segs[segs.length - 1];
    return last.state || "pending";
  }
  segChip(s, i) {
    const state = s.state || "pending";
    return {
      name: s.name,
      type: s.type,
      state,
      segs: [i],
      icon: s.prelude ? "" : stepIcon(state),
      prelude: !!s.prelude,
      traceName: s.prelude ? "" : s.name,
      round: 0,
    };
  }
  // Chips in chain order (when the run record carries the planned chain): future steps as pending,
  // repeated steps collapsed to one chip with their current round; extra/unmatched segments stay visible.
  chipPlan() {
    const chain = Array.isArray(runPanelRec?.chain) ? runPanelRec.chain : [];
    const chips = [];
    const preludeIdx = this.segs.findIndex((s) => s.prelude && !s.empty);
    if (preludeIdx >= 0) {
      const s = this.segs[preludeIdx];
      chips.push({
        name: s.name, type: s.type, state: s.state, segs: [preludeIdx], icon: "",
        prelude: true, traceName: "", round: 0,
      });
    }
    if (!chain.length) {
      this.segs.forEach((s, i) => {
        if ((s.prelude && s.empty) || i === preludeIdx) return;
        chips.push(this.segChip(s, i));
      });
      return chips;
    }
    const used = new Set();
    if (preludeIdx >= 0) used.add(preludeIdx);
    for (const entry of resolveRunChain(runPanelRec)) {
      const item = entry.item;
      const idxs = [];
      if (item.repeat) {
        this.segs.forEach((s, i) => {
          if (!used.has(i) && !s.prelude && this.segMatchesChain(s, item)) {
            idxs.push(i);
            used.add(i);
          }
        });
      } else {
        const i = this.segs.findIndex((s, idx) => !used.has(idx) && !s.prelude && s.name === item.name);
        if (i >= 0) idxs.push(i);
        this.segs.forEach((s, idx) => { // starts after a pause
          if (s.paused && idxs.includes(this.segs.indexOf(s.paused))) idxs.push(idx);
        });
        for (const idx of idxs) used.add(idx);
      }
      if (!idxs.length) {
        chips.push({
          name: item.name, type: item.type, state: entry.state, segs: [], icon: stepIcon(entry.state),
          prelude: false, traceName: entry.traceName, round: item.repeat ? entry.round : 0,
        });
        continue;
      }
      const segs = idxs.map((i) => this.segs[i]);
      const logged = this.groupState(segs, item);
      // A step that pauses for a person writes no end marker: only the record knows it waits.
      const state = logged === "running" && entry.state === "waiting" ? "waiting" : logged;
      const latest = segs[segs.length - 1];
      chips.push({
        name: item.name,
        type: item.type,
        state,
        segs: idxs,
        icon: stepIcon(state),
        prelude: false,
        traceName: latest ? latest.name : entry.traceName,
        round: item.repeat ? logGroupRound(item, segs, entry.round) : 0,
      });
    }
    this.segs.forEach((s, i) => {
      if (used.has(i) || s.prelude) return;
      chips.push(this.segChip(s, i));
    });
    return chips;
  }
  // Never scrolls: a poll re-renders the bar for a fresh record while the user may be reading further up.
  render() {
    const chips = [`<button class="logchip ${this.filter === null ? "active" : ""}" data-seg="all">${esc(t("run.logAll"))}</button>`];
    for (const chip of this.chipPlan()) {
      const active = chip.segs.some((i) => this.isFilterActive(i));
      const attrs = chip.segs.length === 1
        ? ` data-seg="${chip.segs[0]}"`
        : chip.segs.length > 1 ? ` data-segs="${chip.segs.join(",")}"` : "";
      const round = chip.round
        ? `<span class="chainround">${esc(t("run.trace.round", { n: chip.round }))}</span>`
        : "";
      const title = chip.type ? ` title="${esc(chip.type)}"` : "";
      const trace = chip.traceName
        ? `<button class="logchiptrace" data-trace-step="${esc(chip.traceName)}" title="${esc(t("run.tab.trace"))}">↗</button>`
        : "";
      const cls = `logchip ${esc(chip.state)}${active ? " active" : ""}`;
      const body = `<span class="rsicon">${chip.icon}</span>${esc(chip.name)}${round}`;
      const main = chip.segs.length
        ? `<button class="${cls}"${attrs}${title}>${body}</button>`
        : `<span class="${cls}"${title}>${body}</span>`;
      chips.push(`<span class="logchipwrap">${main}${trace}</span>`);
    }
    const html = chips.join("");
    if (html !== this.barHtml) { // unchanged on most polls: keep the elements (focus, a click in progress)
      this.barHtml = html;
      this.bar.innerHTML = html;
    }
    this.segs.forEach((s, i) => {
      s.pre.classList.toggle("hidden", !this.isFiltered(i));
    });
  }
}

// Log tab: SSE (reconnect/Last-Event-ID is handled by the browser); without EventSource or on
// a persistent connection error fall back to polling the complete log.
function startRunLog(box) {
  const view = new RunLogView(box);
  runLogView = view;
  const pre = { dataset: {}, view }; // marker object for ended/fallback state
  const project = encodeURIComponent(runPanelRec.project || "");
  if (typeof EventSource === "undefined") { void pollRunLog(pre, project); return; }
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
    api(`/api/run/${encodeURIComponent(runPanelRec.id)}?project=${project}`)
      .then((rec) => { if (runPanelRec && runPanelRec.id === rec.id) setRunRecord(rec); }).catch(() => {});
  });
  es.onerror = () => {
    streamErrors += 1;
    if (!pre.dataset.ended && !fallbackTimer) {
      fallbackTimer = setTimeout(() => {
        fallbackTimer = null;
        if (streamErrors && runStream === es && !pre.dataset.ended) {
          es.close();
          runStream = null;
          void pollRunLog(pre, project);
        }
      }, 5000);
    }
    if (es.readyState === EventSource.CLOSED && !pre.dataset.ended) {
      runStream = null;
      void pollRunLog(pre, project);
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
      if (keep !== null && keep !== undefined) {
        const idxs = Array.isArray(keep) ? keep : [keep];
        const valid = idxs.filter((i) => Number.isInteger(i) && i >= 0 && i < pre.view.segs.length);
        if (valid.length) pre.view.setFilter(Array.isArray(keep) ? valid : valid[0]);
      }
    }
  } catch (e) { /* next attempt */ }
  const st = $("#runstatus").dataset.status;
  if (st === "running" || st === "queued" || st === "needs_approval") {
    runLogPoll = setTimeout(() => void pollRunLog(pre, project), 2000);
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
// Read from the run-store database.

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
const TRACE_TERMINAL_RUN_STATUSES = new Set(["pass", "fail", "error", "rejected", "canceled"]);

function settleRunningTraceSteps(blocks, status) {
  for (const b of blocks) if (b.type === "step" && b.status === "running") b.status = status;
}

function buildTraceBlocks(events) {
  const blocks = [];
  let cur = null; // currently open step block
  const openStep = (name, type) => {
    // Agent events can precede the step's own record (extra records are logged at step end):
    // reuse the running block of that name instead of opening a duplicate.
    const existing = blocks.find((b) => b.type === "step" && b.name === name && b.status === "running");
    if (existing) {
      if (!existing.stepType && type) existing.stepType = type;
      cur = existing;
      return existing;
    }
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
      const b = openStep(ev.step_name, ev.step_type);
      b.status = ev.status || "pass";
      b.durationS = d.duration_s ?? null;
      b.usage = d.usage ?? null;
    } else if (kind === "prompt" || kind === "tool_call" || kind === "message") {
      const fallback = !ev.step_name || ev.step_name === "agent";
      const b = fallback && cur && cur.status === "running" ? cur : openStep(ev.step_name || "agent", ev.step_type || "agent");
      b.events.push({ role: kind, ts: ev.ts, text: d.text ?? "", tool: d.tool ?? null });
    } else if (kind === "approval") {
      settleRunningTraceSteps(blocks, "waiting");
      blocks.push({ type: "approval", ts: ev.ts, data: d });
      cur = null;
    } else if (kind === "warning") {
      blocks.push({ type: "warning", ts: ev.ts, data: d });
    } else if (kind === "run_end") {
      settleRunningTraceSteps(blocks, ev.status || "fail");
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

// A repeated review round's record name ends in " · round N"; split it for the step header.
const TRACE_STEP_ROUND = /^(.*?) · round (\d+)$/;

function splitTraceStepName(name) {
  const m = TRACE_STEP_ROUND.exec(name || "");
  return m ? { base: m[1], round: Number(m[2]) } : { base: name || "", round: null };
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

function traceBlock(b, verdicts = {}, index = 0) {
  if (b.type === "run_start")
    return `<div class="trace-entry trace-runstart"><span class="trace-icon">▶</span> ${esc(t("run.trace.started"))} · ${esc(t("run.trace.loop"))}: ${esc(b.loop || "")} · ${esc(t("run.trace.trigger"))}: ${esc(b.trigger || "")}${runPanelRec?.started_by ? ` · ${esc(fmtRunBy(runPanelRec.started_by))}` : ""}</div>`;
  if (b.type === "run_end")
    return `<div class="trace-entry trace-runend"><span class="trace-icon">■</span> ${esc(t("run.trace.ended"))} · ${badge(statusLabel(b.status), b.status)}</div>`;
  if (b.type === "approval")
    return `<div class="trace-entry trace-approval"><span class="trace-icon">⏸</span> ${esc(t("run.trace.approval"))}</div>`;
  if (b.type === "warning") {
    const msg = (b.data && (b.data.message || b.data.text || b.data.warning)) || "";
    return `<div class="trace-entry trace-warning"><span class="trace-icon">⚠</span> ${esc(t("run.trace.warning"))}${msg ? `: ${esc(msg)}` : ""}</div>`;
  }
  // step block: a collapsible step header (summary) with its events inside; the running step starts open
  const icon = stepIcon(b.status);
  const { base, round } = splitTraceStepName(b.name);
  const roundBadge = round != null ? `<span class="trace-round">${esc(t("run.trace.round", { n: round }))}</span>` : "";
  const dur = b.durationS != null ? `<span class="trace-dur">${fmtDur(Math.round(b.durationS))}</span>` : "";
  const usage = b.usage ? `<span class="trace-usage">${esc(fmtStepUsage(b.usage))}</span>` : "";
  const verdict = verdicts[b.name] ? verdictBadge({ verdict: verdicts[b.name] }) : "";
  const count = b.events.length ? `<span class="trace-count">${b.events.length} ${esc(t("run.trace.events"))}</span>` : "";
  const events = b.events.map(traceAgentEvent).join("");
  const open = b.status === "running" ? " open" : "";
  return `<details class="trace-step ${esc(b.status)}" id="trace-step-${index}" data-step="${esc(b.name)}"${open}>
    <summary class="trace-stephead">
      <span class="trace-icon">${icon}</span>
      <span class="trace-stepname">${esc(base)}</span>
      <span class="trace-steptype">[${esc(b.stepType || "")}]</span>
      ${roundBadge}
      <span class="trace-status">${esc(statusLabel(b.status))}</span>
      ${verdict}${dur}${usage}${count}
    </summary>
    ${events ? `<div class="trace-events">${events}</div>` : ""}
  </details>`;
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

// Jump from the step bar or overview to a step's trace header (opens a collapsed step).
let pendingTraceStep = null;

function focusTraceStep(name) {
  // Duplicate step names (resumed steps): the last block has the final result.
  const step = [...document.querySelectorAll("#runlog .trace-step")].filter((el) => el.dataset.step === name).at(-1);
  if (!step) return;
  step.open = true;
  step.scrollIntoView({ block: "start" });
}

function openTraceStep(name) {
  if (!name || !runPanelRec) return;
  if (runTab === "trace") { focusTraceStep(name); return; }
  pendingTraceStep = name;
  showRunTab("trace");
}

async function loadTrace(box) {
  const targetStep = pendingTraceStep;
  pendingTraceStep = null;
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
  // A dead process has no run_end: settle still-running steps from the record's terminal status.
  if (TRACE_TERMINAL_RUN_STATUSES.has(runPanelRec.status)) settleRunningTraceSteps(blocks, runPanelRec.status);
  const artifacts = data.artifacts || [];
  if (!blocks.length && !artifacts.length) {
    list.innerHTML = `<div style="color:var(--dim)">${esc(t("run.noTrace"))}</div>`;
    return;
  }
  // Verdicts live in the run record (not the session log): map step name → verdict.
  const verdicts = {};
  for (const s of runPanelRec.steps || []) if (s && s.verdict) verdicts[s.name] = s.verdict;
  list.innerHTML = blocks.map((b, i) => traceBlock(b, verdicts, i)).join("") + (artifacts.length ? traceArtifacts(artifacts) : "");
  if (targetStep) focusTraceStep(targetStep);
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
  const cancelable = ["queued", "running", "needs_approval"].includes(status);
  const cancelBtn = cancelable && rec && canDecideApprovals()
    ? `<button class="ghost" data-act="run-cancel" data-run="${esc(rec.id)}" data-project="${esc(rec.project)}">${esc(t("run.cancel"))}</button>`
    : "";
  const pendingAct = status !== RUN_PENDING || !awaitsHuman(rec) ? ""
    : decided && canDecideApprovals()
      ? `<button class="run" data-act="run-resume" data-decision="${esc(rec.id)}" data-run="${esc(rec.id)}" data-project="${esc(rec.project)}" title="${esc(t("run.decidedStillWaiting"))}">${esc(t("run.resume"))}</button>`
      : `<a class="run linkbtn" href="${esc(decideHash(rec))}" data-act="run-to-inbox">${esc(t("run.decideInInbox"))} →</a>`;
  $("#runactions").innerHTML = pendingAct + cancelBtn;
  applyDecisionBusy();
}

// Ends the polling of the run shown so far and returns the generation of the next one.
function nextRunPoll() {
  clearTimeout(state.runTimer);
  state.runPollGen += 1;
  state.pendingRun = null;
  return state.runPollGen;
}

function openRun(id, project) {
  const gen = nextRunPoll();
  state.pendingRun = { id, project }; // requested, not shown yet: keeps its place in the URL
  syncProjectHash();
  const qs = project ? `?project=${encodeURIComponent(project)}` : "";
  void api(`/api/run/${encodeURIComponent(id)}${qs}`)
    .then((rec) => {
      if (gen !== state.runPollGen) return; // closed or another run opened meanwhile
      state.pendingRun = null;
      openRunPanel(`${rec.project} / ${rec.loop} · ${id}`, rec.status);
      setRunRecord(rec);
      if (rec.status === "running" || rec.status === "queued") {
        state.runTimer = setTimeout(() => void pollRunById(rec.project, rec.id, gen), 1500);
      }
    })
    .catch((e) => {
      if (gen !== state.runPollGen) return;
      state.pendingRun.failed = true; // stays in the URL; the next look at the route asks again (e.g. after a login)
      if (e.status) showRunError(id, e.status === 404 ? t("run.notFound") : e.detail || e.message);
      else setHealth(false); // no answer at all
    });
}

// The server answered, but there is no run to show (deleted, mistyped link).
function showRunError(id, message) {
  stopRunStream();
  runPanelRec = null;
  openRunPanel(id, "");
  $("#runlog").innerHTML = `<div class="runerr">✖ ${esc(message)}</div>`;
}

function closeRun() {
  nextRunPoll();
  runPanelRec = null;
  stopRunStream();
  $("#runpanel").classList.add("hidden");
  $("#runbackdrop").classList.add("hidden");
  syncProjectHash();
}

