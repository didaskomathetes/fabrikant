// Loop spec view (clickable loops). Split from app.js along the section seams; loaded after editor.js, shares its globals.
// ---- Loop spec (clickable loops) ----
// Shared global owned by app.js (loaded earlier) — bare `var` declares it here for the
// per-file analysis (Sonar javascript:S2703) without resetting the value; a `let` would collide.
var runPanelRec;
// `var` (not `const`): memory.js writes into it before this file loads and re-declares it with
// a bare `var` (Sonar javascript:S2703); a second `let`/`const` across scripts would be a SyntaxError.
var loopSpecCache = {};

function toggleLoopSpec(project, loop) {
  const el = $(`#loopspec-${CSS.escape(loop)}`);
  if (!el) return;
  if (el.classList.contains("hidden")) {
    void openLoopSpec(project, loop);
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
    const author = kind === "pr" && m.author ? ` · ${esc(m.author)}` : "";
    const files = kind === "pr" && m.url ? ` · <a href="${esc(m.url)}/files" target="_blank" rel="noopener">${esc(t("approval.prFiles"))}</a>` : "";
    rows.push(`<div class="appr-row"><span class="appr-k">${esc(t(`approval.${kind}`))}</span><span class="appr-v">${val}${author}${files}</span></div>`);
  }
  return rows.length ? `<div class="runmetabox">${rows.join("")}</div>` : "";
}

// Channels an audit name can carry (ADR 0030, 0064): `cli:<os user>` (CLI), `mcp:<user>` (hosted MCP), or the bare
// channel name `mcp` (local MCP profile, no user). Any other bare name is a logged-in user of the web UI/API or the
// chat (chat-started runs store the bare user name).
const ACTOR_CHANNELS = ["cli", "mcp"];

// `{who, via}` of a run's `started_by`: via "" = web UI/API session or chat, who "" = channel without a user (local
// MCP); null for runs a trigger started.
function runActor(startedBy) {
  if (!startedBy) return null;
  if (ACTOR_CHANNELS.includes(startedBy)) return { who: "", via: startedBy };
  const i = startedBy.indexOf(":");
  const via = i > 0 ? startedBy.slice(0, i) : "";
  return ACTOR_CHANNELS.includes(via) ? { who: startedBy.slice(i + 1), via } : { who: startedBy, via: "" };
}

// "dom via MCP" / "via MCP" / "dom": who started a run and through which channel; "" for trigger runs.
function fmtRunActor(startedBy) {
  const a = runActor(startedBy);
  if (!a) return "";
  if (!a.via) return a.who;
  const via = t(`run.origin.channel.${a.via}`);
  return a.who ? t("run.origin.via", { who: a.who, via }) : t("run.origin.viaOnly", { via });
}

// "by dom via MCP" / "via MCP" for a list row or trace line; "" for trigger runs.
function fmtRunBy(startedBy) {
  const a = runActor(startedBy);
  if (!a) return "";
  return a.who ? t("run.origin.by", { who: fmtRunActor(startedBy) }) : fmtRunActor(startedBy);
}

// Effective sandbox images of a run: the distinct per-step images when the sandbox ran, else the base image.
function fmtSandboxImage(rec) {
  const env = rec.sandbox;
  if (env && env.enabled && Array.isArray(env.step_images)) {
    const images = [...new Set(env.step_images.filter((img) => typeof img === "string" && img))];
    if (images.length) return images.join(", ");
  }
  return rec.sandbox_image;
}

// Who and what started a run, and who decided it (audit fields of the record): rows only for what is set.
function formatRunOrigin(rec) {
  const rows = [
    ["startedBy", fmtRunActor(rec.started_by)],
    ["sandboxImage", fmtSandboxImage(rec)],
    ["note", rec.note],
    ["retryOf", rec.retry_of],
    ["replayOf", rec.replay_of],
    ["approvedBy", rec.approved_by],
    ["rejectedBy", rec.rejected_by],
  ].filter(([, v]) => v);
  return rows.length
    ? `<div class="runmetabox runorigin">${rows.map(([k, v]) => `<div class="appr-row"><span class="appr-k">${esc(t(`run.origin.${k}`))}</span><span class="appr-v">${esc(v)}</span></div>`).join("")}</div>`
    : "";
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

const STEP_ICONS = { pass: "✔", skipped: "–", waiting: "⏸", running: "▶", pending: "○", canceled: "⊘" };
function stepIcon(state) {
  return STEP_ICONS[state] || "✖";
}
const CHAIN_EXTRA_RE = /^(.*?) · (round|fix|retry|check) (\d+)$/;

// A repeated step's extra record name ("review · round 2", "gate · retry 1"): base name, kind and iteration.
// A fix check is not a round of its step (n = 0) and never advances the round badge.
function splitChainExtraName(name) {
  const m = CHAIN_EXTRA_RE.exec(typeof name === "string" ? name : "");
  return m ? { base: m[1], kind: m[2], n: m[2] === "check" ? 0 : Number(m[3]) } : null;
}

// Effective status like steprecords.effective_status: a same-type extra record (gate retry) decides the
// outcome, except a canceled base record; a fix-session extra never turns a failed gate green, but a
// running extra marks the step as running.
function chainEffectiveState(base, extras) {
  if (!base) return "pending";
  if (base.status === "canceled") return "canceled";
  let state = base.status || "pending";
  for (const extra of extras) {
    if (!extra || !extra.status) continue;
    if (extra.type === base.type) state = extra.status;
    else if (extra.status === "running") state = "running";
  }
  return state;
}

// Chain entries joined with the run's recorded executions: base record, extras, effective state, round
// number (for repeatable steps, 1 after the base record and the highest suffix seen so far).
function resolveRunChain(rec) {
  const chain = Array.isArray(rec?.chain) ? rec.chain : [];
  if (!chain.length) return [];
  const steps = Array.isArray(rec?.steps) ? rec.steps : [];
  const used = new Set();
  const out = [];
  for (const raw of chain) {
    if (!raw || typeof raw !== "object") continue;
    const item = { name: String(raw.name || ""), type: String(raw.type || "?"), repeat: !!raw.repeat };
    let idx = steps.findIndex((s, i) => !used.has(i) && s && s.name === item.name && s.type === item.type);
    if (idx < 0) idx = steps.findIndex((s, i) => !used.has(i) && s && s.name === item.name);
    const base = idx >= 0 ? steps[idx] : null;
    if (idx >= 0) used.add(idx);
    const extras = base && Array.isArray(base.extra_records)
      ? base.extra_records.filter((x) => x && typeof x === "object")
      : [];
    const records = base ? [base, ...extras] : [];
    let round = 0;
    if (item.repeat && base) {
      round = 1;
      for (const r of records) {
        const suffix = splitChainExtraName(r.name);
        if (suffix && suffix.base === item.name) round = Math.max(round, suffix.n);
      }
    }
    const latest = records.length ? records[records.length - 1] : null;
    out.push({
      item,
      base,
      extras,
      state: chainEffectiveState(base, extras),
      round,
      traceName: latest && latest.name ? latest.name : base ? item.name : "",
    });
  }
  return out;
}

function formatRunChain(rec) {
  const entries = resolveRunChain(rec);
  if (!entries.length) return "";
  const rows = entries.map(({ item, state, round, traceName }) => {
    const roundBadge = item.repeat && round ? `<span class="chainround">${esc(t("run.trace.round", { n: round }))}</span>` : "";
    const trace = traceName ? ` data-trace-step="${esc(traceName)}" title="${esc(t("run.tab.trace"))}"` : "";
    return `<div class="chainstep ${esc(state)}${item.repeat ? " repeat" : ""}"${trace}>
      <span class="rsicon">${stepIcon(state)}</span>
      <span class="rsname">${esc(item.name)}</span>
      <span class="rstype">[${esc(item.type)}]</span>${roundBadge}
    </div>`;
  });
  return `<div class="runchain">${rows.join("")}</div>`;
}

// ---- Project overview (issue #642): identity, execution, roles and path vars ----
const OVERVIEW_REFRESH_MS = 60000;
const overviewCache = {};
const overviewLoadedAt = {};
const overviewPending = {};
const overviewError = {};
// The user's choice per kind of view. Graph and flow need the height: there the card starts collapsed.
const overviewOpen = { list: true, canvas: false };

const overviewView = (project) => (state.graphOpen === project || state.flowOpen === project ? "canvas" : "list");

function ensureProjectOverview(project) {
  if (!project || overviewPending[project]) return;
  if (overviewCache[project] && Date.now() - overviewLoadedAt[project] < OVERVIEW_REFRESH_MS) return;
  overviewPending[project] = api(`/api/projects/${encodeURIComponent(project)}`)
    .then((ov) => {
      overviewCache[project] = ov;
      overviewLoadedAt[project] = Date.now();
      delete overviewError[project];
    })
    .catch((e) => { overviewError[project] = e.message; })
    .then(() => {
      delete overviewPending[project];
      refreshOverviewDisplays(project);
    });
}

// After a spec change: keep showing the old data until the next ensureProjectOverview has the new one.
function invalidateProjectOverview(project) {
  overviewLoadedAt[project] = 0;
}

// The data, or why there is none (yet).
function overviewOr(project, html) {
  if (overviewCache[project]) return html(overviewCache[project]);
  if (overviewError[project]) return esc(t("overview.failed", { error: overviewError[project] }));
  return esc(t("overview.loading"));
}

function refreshOverviewDisplays(project) {
  document.querySelectorAll("[data-project-summary]").forEach((el) => {
    if (el.dataset.projectSummary === project) el.innerHTML = overviewOr(project, projectSummaryHtml);
  });
  const box = $("#project-overview");
  if (box && box.dataset.project === project) box.innerHTML = overviewOr(project, projectOverviewHtml);
  if (runPanelRec && runPanelRec.project === project && runTab === "overview") {
    $("#runlog").innerHTML = formatRun(runPanelRec);
  }
  if (inbox.route && inbox.route.id && inbox.detail && inbox.detail.project === project) renderInboxDetail();
}

function projectSummaryHtml(ov) {
  const id = ov.identity || {};
  const spec = id.spec || {};
  const repo = id.repo
    ? (id.repo_url ? `<a href="${esc(id.repo_url)}" target="_blank" rel="noopener">${esc(id.repo)}</a>` : esc(id.repo))
    : "—";
  const folder = id.folder ? `${id.folder}/` : "./";
  const specName = String(spec.path || "").split("/").pop();
  const specLink = `<span title="${esc(spec.path || "")}">${esc(specName)}</span>`;
  return `<a href="#/" data-act="open-project" data-name="${esc(ov.project)}">${esc(ov.project)}</a>
    · ${repo}@${esc(id.branch || "-")} · <span title="${esc(t("overview.folderTitle"))}">${esc(folder)}</span> · ${specLink}`;
}

function locationSummaryHtml(project) {
  return `<div class="projectsummary" data-project-summary="${esc(project)}">${overviewOr(project, projectSummaryHtml)}</div>`;
}

function overviewLink(url, text) {
  return url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(text)}</a>` : esc(text || "—");
}

function projectOverviewHtml(ov) {
  const id = ov.identity || {};
  const spec = id.spec || {};
  const ex = ov.execution || {};
  const sb = ex.sandbox || {};
  const resources = [sb.cpus ? `${sb.cpus} cpu` : "", sb.memory ? `${sb.memory} mem` : "",
    sb.cpu_request ? `req ${sb.cpu_request} cpu` : "", sb.memory_request ? `req ${sb.memory_request} mem` : ""]
    .filter(Boolean).join(" · ");
  const identity = [
    apprRow(t("overview.specSource"), `${esc(spec.kind || "file")} · <span class="mono">${esc(spec.path || "—")}</span>`),
    apprRow(t("overview.specHash"), `<span class="mono" title="${esc(spec.hash || "")}">${esc(String(spec.hash || "").slice(0, 12) || "—")}</span>`),
    apprRow(t("overview.repo"), overviewLink(id.repo_url, id.repo)),
    apprRow(t("overview.branch"), esc(id.branch || "-")),
    apprRow(t("overview.root"), `<span class="mono">${esc(id.root || "—")}</span>`),
    apprRow(t("overview.folder"), `<span class="mono">${esc(id.folder ? `${id.folder}/` : "./")}</span>`),
  ].join("");
  const execution = [
    apprRow(t("overview.sandboxImage"), `<span class="mono">${esc(sb.image || "—")}</span>`),
    apprRow(t("overview.sandboxResources"), esc(resources || "—")),
    apprRow(t("overview.worktrees"), `<span class="mono">${esc(ex.worktrees_dir || "—")}</span>`),
    apprRow(t("overview.egress"), esc(ex.egress || "—")),
    apprRow(t("overview.maxParallel"), esc(ex.max_parallel == null ? "—" : ex.max_parallel)),
  ].join("");
  const roles = (ov.roles || []).length
    ? (ov.roles || []).map((r) => apprRow(r.role, `${esc(r.backend || "—")}${r.model ? ` / ${esc(r.model)}` : ""}${r.connection ? ` (${esc(r.connection)})` : ""}${r.connection_ok ? "" : ` <span class="badge warn">${esc(t("overview.badConnection"))}</span>`}`)).join("")
    : `<div class="appr-row"><span class="appr-v">${esc(t("overview.none"))}</span></div>`;
  const pathVars = (ov.path_vars || []).length
    ? (ov.path_vars || []).map((p) => `<div class="appr-row"><span class="appr-k">${esc(p.name)}</span>
        <span class="appr-v"><span class="mono">${esc(p.value)}</span> ${p.exists
          ? `<span class="badge pass">${esc(t("overview.exists"))}</span>`
          : `<span class="badge warn">${esc(t("overview.missing"))}</span>`}</span></div>`).join("")
    : `<div class="appr-row"><span class="appr-v">${esc(t("overview.none"))}</span></div>`;
  const envNames = (ov.env_names || []).length
    ? `<div class="appr-row"><span class="appr-k">${esc(t("overview.envNames"))}</span><span class="appr-v">${esc((ov.env_names || []).join(", "))}</span></div>`
    : "";
  const view = overviewView(ov.project);
  return `<details${overviewOpen[view] ? " open" : ""} class="overviewcard"><summary data-act="toggle-overview" data-view="${view}">${esc(t("overview.title"))}</summary>
    <div class="overviewgrid">
      <div class="runmetabox"><div class="appr-title">${esc(t("overview.identity"))}</div>${identity}</div>
      <div class="runmetabox"><div class="appr-title">${esc(t("overview.execution"))}</div>${execution}</div>
      <div class="runmetabox"><div class="appr-title">${esc(t("overview.roles"))}</div>${roles}</div>
      <div class="runmetabox"><div class="appr-title">${esc(t("overview.pathVars"))}</div>${pathVars}${envNames}</div>
    </div></details>`;
}

function formatRun(rec) {
  if (!rec) return t("run.noRecord");
  let out = `<div class="runmeta">${esc(rec.id)} · ${badge(statusLabel(rec.status), rec.status)}${kindBadge(rec)}${verdictBadge(rec)} · ${esc(rec.trigger)} · ${esc(fmtDateTime(rec.started))}</div>`;
  out += locationSummaryHtml(rec.project || "");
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
  out += formatRunOrigin(rec);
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
  out += formatRunChain(rec);
  // A step's extra visible records (ADR 0097: a gate's "· fix N" / "· retry N") follow it as rows of their own.
  for (const s of (rec.steps || []).flatMap((st) => [st, ...(st.extra_records || [])])) {
    out += `<div class="runstep ${esc(s.status)}" data-trace-step="${esc(s.name)}" title="${esc(t("run.tab.trace"))}">
      <span class="rsicon">${stepIcon(s.status)}</span>
      <span class="rsname">${esc(s.name)}</span>
      <span class="rstype">[${esc(s.type)}]</span>${kindBadge(s, FAILED_STEP_STATUSES)}${timeoutReasonBadge(s)}${verdictBadge(s)}
      ${s.duration_s ? `<span class="rsdur">${s.duration_s}s</span>` : ""}
      <span class="rssummary">${esc(s.summary || "")}</span>
      ${s.output ? `<pre class="rsoutput">${esc(s.output.slice(-3000))}</pre>` : ""}
    </div>`;
  }
  if (rec.error) out += `<div class="runerr">${esc(t("run.error", { error: rec.error }))}</div>`;
  return out;
}

function timeoutReasonBadge(s) {
  if (!s || s.status !== "timeout" || !s.timeout_reason) return "";
  const label = tOr(`run.timeoutReason.${s.timeout_reason}`, s.timeout_reason);
  const running = (s.progress && (s.progress.running_nodeids || s.progress.running_tests)) || [];
  const title = running.length ? ` title="${esc(running.join(", "))}"` : "";
  return `<span class="badge timeout-reason"${title}>${esc(label)}</span>`;
}

// Show a run record in the panel (tab "overview"). Stores the record for the
// tabs. For a NEW run (different id) the modal jumps to "overview"; for the
// same run (live polling) the tab stays — log/transcript are not overwritten.
function setRunRecord(rec) {
  const isNew = !runPanelRec || runPanelRec.id !== rec.id;
  runPanelRec = rec;
  ensureProjectOverview(rec.project || "");
  setRunStatus(rec.status);
  renderRunActions(rec.status);
  // Running runs open directly in the log tab (the step bar shows the active step).
  if (isNew) showRunTab(rec.status === "running" ? "log" : "overview");
  else if (runTab === "overview") updateRunOverview();
  else if (runTab === "log" && runLogView) runLogView.render(); // chips without a log line (skipped) follow the record
}

// Refresh the open overview for a polled record without moving the reader: an unchanged overview stays as it is
// (text selection), a changed one keeps the scroll position of the panel and of each step's output box.
let runOverviewHtml = null;
function updateRunOverview() {
  const html = formatRun(runPanelRec);
  if (html === runOverviewHtml) return;
  const box = $("#runlog");
  const outputs = () => [...box.querySelectorAll(".runstep .rsoutput")];
  const key = (el) => el.parentElement.dataset.traceStep;
  const top = box.scrollTop;
  const tops = new Map(outputs().map((el) => [key(el), el.scrollTop]));
  box.innerHTML = html;
  runOverviewHtml = html;
  for (const el of outputs()) el.scrollTop = tops.get(key(el)) || 0;
  box.scrollTop = top;
}

let runTab = "overview";
// `var` (not `let`): runview.js assigns these too and re-declares them with a bare `var`
// (Sonar javascript:S2703); a second `let`/`const` across scripts would be a SyntaxError.
var runStream = null; // EventSource of the log tab
var runLogPoll = null; // polling fallback (timer id)
var runLogView = null; // step bar and segments of the open log tab

function stopRunStream() {
  if (runStream) runStream.close();
  runStream = null;
  runLogView = null;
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
  if (tab === "overview") {
    runOverviewHtml = null; // the box showed another tab or run
    box.innerHTML = ""; // its output scroll positions do not apply here
    updateRunOverview();
    box.scrollTop = 0;
  }
  else if (tab === "log") startRunLog(box);
  else if (tab === "trace") void loadTrace(box);
  else void loadTranscript(box);
}

function runApiPath(suffix) {
  return `/api/run/${encodeURIComponent(runPanelRec.id)}/${suffix}`;
}

// Auto-scroll only with the active "follow" toggle.
function followRunLog() {
  if ($("#runfollow").checked) $("#runlog").scrollTop = $("#runlog").scrollHeight;
}

