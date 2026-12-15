// Flow map view (top-level, #/flow/<project>[?loop=&node=]): how issues and PRs travel between a project's loops,
// read-only, over GET /api/projects/<name>/flow (ADR 0092). Loaded before app.js and only defines names; app.js /
// inbox.js route to it and provide $, esc, t, tOr, api, trigLabel (graph.js) and memoryHash (memory.js).
//
// Top level: entries → loops → exits (top-down), one edge per (source, target, kind) with the hand-offs it stands for. A click
// selects a node: its upstream and downstream stay lit, the rest fades, the focus panel opens. "steps ▸" (or a double
// click) drills into a loop: its steps as a chain, each producing step wired to the loops it starts. View, drilled
// loop and selected node live in the URL, so a position can be linked and the back button works.

const FLOW_ROUTE = "#/flow";
const FLOW_LAYOUT_SPACING = 1.1;
const FLOW_LABEL_MAX = 2; // distinct edge labels shown before "+n"
const FLOW_CERTAINTY_RANK = { certain: 2, possible: 1 };

const flow = { route: null, project: "", data: null, error: "", seq: 0, cy: null, drawn: "" };

// ---- routes

function flowHash({ project, loop = "", node = "" }) {
  const qs = new URLSearchParams();
  if (loop) qs.set("loop", loop);
  if (node) qs.set("node", node);
  const q = qs.toString();
  return `${FLOW_ROUTE}/${encodeURIComponent(project)}${q ? `?${q}` : ""}`;
}

// {project, loop, node} of a flow hash, else null.
function parseFlowRoute(hash) {
  const [path, query = ""] = hash.split("?");
  if (!path.startsWith(`${FLOW_ROUTE}/`)) return null;
  let project = "";
  try {
    project = decodeURIComponent(path.slice(FLOW_ROUTE.length + 1));
  } catch {
    return null;
  }
  if (!project) return null;
  const qs = new URLSearchParams(query);
  return { project, loop: qs.get("loop") || "", node: qs.get("node") || "" };
}

function flowGo(patch) {
  location.hash = flowHash({ ...flow.route, ...patch });
}

// ---- lifecycle

async function openFlow(route) {
  flow.route = route;
  if (route.project !== flow.project || !flow.data) {
    flow.project = route.project;
    flow.data = null;
    flow.error = "";
    flow.drawn = "";
    renderFlowShell();
    const seq = ++flow.seq;
    try {
      const data = await api(`/api/projects/${encodeURIComponent(route.project)}/flow`);
      if (seq !== flow.seq) return;
      flow.data = data;
    } catch (e) {
      if (seq !== flow.seq) return;
      flow.error = e.detail || e.message;
    }
  }
  renderFlow();
}

function closeFlow() {
  if (flow.cy) { flow.cy.destroy(); flow.cy = null; }
  flow.route = null;
  flow.drawn = "";
}

// Reload the map (e.g. after a spec change): the next openFlow fetches again.
function reloadFlow() {
  flow.data = null;
  if (flow.route) void openFlow(flow.route);
}

// ---- data helpers

const flowNodes = () => Object.fromEntries((flow.data?.nodes || []).map((n) => [n.id, n]));
const flowLoopMemories = (loop) => flow.data?.memories?.loops?.[loop] || [];

// "issue +ready −needs approval", "new PR [fabrikant]", "PR merged" …
function flowHandoffText(h) {
  const item = t(`flow.item.${h.item}`);
  if (h.state !== "open") return t(`flow.state.${h.state}`, { item });
  if (h.new) return t("flow.newItem", { item, labels: h.labels.join(", ") || "—" });
  const parts = [...h.added.map((l) => `+${l}`), ...h.removed.map((l) => `−${l}`)];
  if (h.wildcard) parts.push(t("flow.wildcard"));
  return `${item} ${parts.join(" ")}`.trim();
}

function flowEdgeText(e) {
  if (e.kind === "handoff") return flowHandoffText(e.handoff);
  if (e.kind === "route") return e.label === "*" ? t("flow.routeFallback") : e.label;
  return "";
}

function flowExternalLabel(n) {
  const labels = n.labels.length ? n.labels.join(" + ") : t("flow.anyLabel");
  return t("flow.externalLabel", { item: t(`flow.item.${n.item}`), labels });
}

function flowNodeLabel(n) {
  if (n.kind === "loop") {
    const mems = flowLoopMemories(n.loop).length;
    return mems ? `${n.label}\n${t("flow.memCount", { n: mems })}` : n.label;
  }
  if (n.kind === "entry") return [trigLabel(n.label), n.trigger.cron || n.trigger.glob || ""].filter(Boolean).join(" ");
  if (n.kind === "external") return flowExternalLabel(n);
  return t(`flow.node.${n.kind}`);
}

// One drawn edge per (source, target, kind): the surest certainty, the distinct texts, the underlying edges.
function flowAggregate(edges) {
  const byKey = new Map();
  for (const e of edges) {
    const key = `${e.source}|${e.target}|${e.kind}`;
    const agg = byKey.get(key) || { id: key, source: e.source, target: e.target, kind: e.kind, certainty: e.certainty, texts: new Set(), edges: [] };
    if (FLOW_CERTAINTY_RANK[e.certainty] > FLOW_CERTAINTY_RANK[agg.certainty]) agg.certainty = e.certainty;
    const text = flowEdgeText(e);
    if (text) agg.texts.add(text);
    agg.edges.push(e);
    byKey.set(key, agg);
  }
  return [...byKey.values()].map((a) => {
    const texts = [...a.texts];
    const more = texts.length - FLOW_LABEL_MAX;
    return { ...a, label: texts.slice(0, FLOW_LABEL_MAX).join(" · ") + (more > 0 ? ` +${more}` : "") };
  });
}

// ---- elements per view

function flowTopElements(data) {
  const nodes = data.nodes.map((n) => ({ id: n.id, kind: n.kind, label: flowNodeLabel(n), mem: n.kind === "loop" ? flowLoopMemories(n.loop).length : 0 }));
  return { nodes, edges: flowAggregate(data.edges) };
}

// Drill-down: the loop's steps as a chain; producing steps wired to the loops (and exits) they reach; feeders in front.
// Positions are fixed (preset layout): the chain in one column, feeders to the left, targets to the right, each level
// with the first step that reaches it.
const FLOW_STEP_GAP = 62;
const FLOW_SIDE_X = 360;

function flowLoopElements(data, loop) {
  const byId = flowNodes();
  const loopId = `loop:${loop}`;
  const self = byId[loopId];
  if (!self) return null;
  const stepId = (i) => `step:${loop}:${i}`;
  const outgoing = data.edges.filter((e) => e.source === loopId && e.step !== null && e.kind !== "entry");
  const incoming = data.edges.filter((e) => e.target === loopId && e.source !== loopId);
  const reaching = new Set(outgoing.map((e) => e.step));
  const nodes = [{ id: loopId, kind: "loop", label: flowNodeLabel(self), mem: flowLoopMemories(loop).length, position: { x: 0, y: 0 } }];
  const edges = [];
  let prev = loopId;
  for (const s of self.steps) {
    const kind = s.gate ? "gstep" : reaching.has(s.index) ? "pstep" : "step";
    nodes.push({ id: stepId(s.index), kind, label: `${s.index + 1}. ${s.name || s.type}`, position: { x: 0, y: (s.index + 1) * FLOW_STEP_GAP } });
    edges.push({ id: `${prev}>${stepId(s.index)}`, source: prev, target: stepId(s.index), kind: "next", label: "" });
    prev = stepId(s.index);
  }
  const placed = new Set([loopId]);
  const side = (id, x, y) => {
    if (placed.has(id) || !byId[id]) return;
    placed.add(id);
    nodes.push({ id, kind: byId[id].kind, label: flowNodeLabel(byId[id]), mem: 0, context: true, position: { x, y } });
  };
  const usedY = new Set();
  const freeY = (y) => { while (usedY.has(y)) y += FLOW_STEP_GAP; usedY.add(y); return y; };
  // A step that starts its own loop again: the edge bends out to the left instead of running along the chain.
  const out = flowAggregate(outgoing.map((e) => ({ ...e, source: stepId(e.step) })))
    .map((e) => (e.target === loopId ? { ...e, loopback: true } : e));
  for (const e of out) side(e.target, FLOW_SIDE_X, freeY((e.edges[0].step + 1) * FLOW_STEP_GAP));
  const feeders = flowAggregate(incoming);
  feeders.forEach((e, i) => {
    side(e.source, -FLOW_SIDE_X, i * FLOW_STEP_GAP);
  });
  return { nodes, edges: [...edges, ...out, ...feeders], preset: true };
}

// ---- rendering

function renderFlowShell() {
  const project = flow.route?.project || "";
  $("#flow").innerHTML = `
    <div class="flowhead">
      <h2><a href="#/" data-act="flow-project">${esc(project)}</a><span id="flow-crumb"></span></h2>
      <input id="flow-find" list="flow-loops" placeholder="${esc(t("flow.find"))}" autocomplete="off">
      <datalist id="flow-loops"></datalist>
      <button class="ghost" data-act="flow-issue-memories" id="flow-issuemem"></button>
      <button class="ghost" data-act="flow-reload" title="${esc(t("flow.reload"))}">↻</button>
    </div>
    <div class="flowlegend">
      <span><i class="fl-certain"></i>${esc(t("flow.legend.certain"))}</span>
      <span><i class="fl-possible"></i>${esc(t("flow.legend.possible"))}</span>
      <span><i class="fl-route"></i>${esc(t("flow.legend.route"))}</span>
      <span class="dim">${esc(t("flow.legend.invisible"))}</span>
    </div>
    <div class="flowview">
      <div id="flowcanvas" class="graphcanvas"><div class="graphmsg">${esc(t("flow.loading"))}</div></div>
      <div id="flowpanel" class="graphnode flowpanel hidden"></div>
    </div>`;
}

function renderFlow() {
  if (!flow.route) return;
  if (!$("#flowcanvas")) renderFlowShell();
  const el = $("#flowcanvas");
  if (flow.error) { el.innerHTML = `<div class="graphmsg err">${esc(flow.error)}</div>`; return; }
  if (!flow.data) return;
  const { loop, node } = flow.route;
  $("#flow-crumb").innerHTML = loop ? ` <span class="dim">›</span> ${esc(loop)}` : ` <span class="dim">› ${esc(t("flow.title"))}</span>`;
  const loops = flow.data.nodes.filter((n) => n.kind === "loop").map((n) => n.loop);
  $("#flow-loops").innerHTML = loops.map((l) => `<option value="${esc(l)}">`).join("");
  const issueMems = flow.data.memories?.issues || [];
  const btn = $("#flow-issuemem");
  btn.textContent = t("flow.issueMemories", { n: issueMems.length });
  btn.classList.toggle("hidden", !issueMems.length);
  const key = `${flow.project}|${loop}|${flow.data.nodes.length}|${flow.data.edges.length}`;
  if (flow.drawn !== key || !flow.cy) {
    if (!flowDraw(el, loop)) return;
    flow.drawn = key;
  }
  flowSelect(node);
}

const FLOW_STYLE = [
  { selector: "node", style: { "label": "data(label)", "color": "#d8dee7", "font-size": 11, "text-valign": "bottom", "text-halign": "center", "text-margin-y": 4, "text-wrap": "wrap", "text-max-width": "160px", "text-background-color": "#15181d", "text-background-opacity": 0.85, "text-background-padding": 3, "width": 30, "height": 30 } },
  { selector: 'node[kind="loop"]', style: { "background-color": "#50b867", "shape": "round-rectangle", "width": 38, "height": 38 } },
  { selector: "node[mem > 0]", style: { "border-color": "#c792ea", "border-width": 2.5 } },
  { selector: 'node[kind="entry"]', style: { "background-color": "#9b59b6", "shape": "diamond", "width": 22, "height": 22, "font-size": 10 } },
  { selector: 'node[kind="external"]', style: { "background-opacity": 0, "border-color": "#7d8899", "border-width": 1.5, "border-style": "dashed", "shape": "round-rectangle", "color": "#9aa5b4", "font-size": 10 } },
  { selector: 'node[kind="human"]', style: { "background-color": "#ffb454", "shape": "ellipse" } },
  { selector: 'node[kind="merged"]', style: { "background-color": "#4a90d9", "shape": "ellipse" } },
  { selector: 'node[kind="step"]', style: { "background-color": "#5a6472", "shape": "rectangle", "width": 24, "height": 24, "font-size": 10 } },
  { selector: 'node[kind="pstep"]', style: { "background-color": "#e0a030", "shape": "rectangle", "width": 26, "height": 26, "font-size": 10 } },
  { selector: 'node[kind="gstep"]', style: { "background-color": "#ffb454", "shape": "octagon", "width": 26, "height": 26, "font-size": 10 } },
  { selector: "node[?context]", style: { "opacity": 0.75 } },
  { selector: "node:selected", style: { "border-color": "#ffb454", "border-width": 3 } },
  { selector: "edge", style: { "width": 1.6, "curve-style": "bezier", "line-color": "#56b6c2", "target-arrow-shape": "triangle", "target-arrow-color": "#56b6c2", "arrow-scale": 0.8, "label": "data(label)", "font-size": 9, "color": "#9aa5b4", "text-rotation": "autorotate", "text-background-color": "#15181d", "text-background-opacity": 0.85, "text-background-padding": 2 } },
  { selector: 'edge[certainty="possible"]', style: { "line-style": "dashed", "opacity": 0.8 } },
  { selector: 'edge[kind="route"]', style: { "line-color": "#e05561", "target-arrow-color": "#e05561", "line-style": "dashed" } },
  { selector: 'edge[kind="entry"]', style: { "line-color": "#5a6472", "target-arrow-color": "#5a6472" } },
  { selector: 'edge[kind="gate"]', style: { "line-color": "#ffb454", "target-arrow-color": "#ffb454" } },
  { selector: 'edge[kind="merge"]', style: { "line-color": "#4a90d9", "target-arrow-color": "#4a90d9" } },
  { selector: 'edge[kind="next"]', style: { "line-color": "#3a4250", "target-arrow-color": "#3a4250", "width": 1.2 } },
  { selector: "edge[?loopback]", style: { "curve-style": "unbundled-bezier", "control-point-distances": [180], "control-point-weights": [0.5] } },
  { selector: ".faded", style: { "opacity": 0.12 } },
];

function flowDraw(el, loop) {
  if (flow.cy) { flow.cy.destroy(); flow.cy = null; }
  el.innerHTML = "";
  if (!window.cytoscape) { el.innerHTML = `<div class="graphmsg err">${esc(t("graph.cytoscapeMissing"))}</div>`; return false; }
  const els = loop ? flowLoopElements(flow.data, loop) : flowTopElements(flow.data);
  if (!els) { el.innerHTML = `<div class="graphmsg err">${esc(t("flow.unknownLoop", { loop }))}</div>`; return false; }
  if (!els.nodes.length) { el.innerHTML = `<div class="graphmsg">${esc(t("graph.empty"))}</div>`; return false; }
  const ids = new Set(els.nodes.map((n) => n.id));
  const roots = els.nodes.filter((n) => !els.edges.some((e) => e.target === n.id && e.source !== n.id)).map((n) => n.id);
  flow.cy = cytoscape({
    container: el,
    elements: [
      ...els.nodes.map(({ position, ...n }) => ({ data: n, position })),
      ...els.edges.filter((e) => ids.has(e.source) && ids.has(e.target)).map((e) => ({
        data: { id: e.id, source: e.source, target: e.target, kind: e.kind, certainty: e.certainty || "certain", label: e.label || "", loopback: !!e.loopback },
      })),
    ],
    style: FLOW_STYLE,
    // Top level, top-down: entries on top, exits at the bottom; the few levels a project has fit a wide screen.
    layout: els.preset
      ? { name: "preset", padding: 24 }
      : { name: "breadthfirst", directed: true, roots, padding: 24, spacingFactor: FLOW_LAYOUT_SPACING },
    minZoom: 0.2,
    maxZoom: 2.5,
  });
  flow.cy._edgesById = Object.fromEntries(els.edges.map((e) => [e.id, e]));
  flow.cy.on("tap", "node", (ev) => flowGo({ node: ev.target.id() }));
  flow.cy.on("dbltap", 'node[kind="loop"]', (ev) => flowGo({ loop: ev.target.id().slice("loop:".length), node: "" }));
  flow.cy.on("tap", "edge", (ev) => flowShowEdge(flow.cy._edgesById[ev.target.id()]));
  flow.cy.on("tap", (ev) => { if (ev.target === flow.cy) flowGo({ node: "" }); });
  return true;
}

// Select a node: light its upstream and downstream, fade the rest, open the panel.
function flowSelect(nodeId) {
  const cy = flow.cy;
  if (!cy) return;
  cy.elements().removeClass("faded").unselect();
  const node = nodeId ? cy.getElementById(nodeId) : null;
  if (!node || node.empty()) { flowHidePanel(); return; }
  const lit = node.union(node.predecessors()).union(node.successors());
  cy.elements().not(lit).addClass("faded");
  node.select();
  cy.animate({ center: { eles: node } }, { duration: 200 });
  flowShowNode(nodeId);
}

// ---- focus panel

function flowHidePanel() {
  const p = $("#flowpanel");
  if (p) p.classList.add("hidden");
}

function flowPanel(title, body) {
  const p = $("#flowpanel");
  p.innerHTML = `<div class="graphnode-head"><b>${title}</b><button class="ghost" data-act="flow-close">✕</button></div><div class="graphnode-body">${body}</div>`;
  p.classList.remove("hidden");
}

function flowEdgeList(edges, end) {
  const byId = flowNodes();
  if (!edges.length) return `<div class="dim">—</div>`;
  return `<ul class="flowlist">${edges.map((e) => {
    const other = byId[e[end]];
    const name = other ? (other.kind === "loop" ? other.loop : flowNodeLabel(other)) : e[end];
    const link = other?.kind === "loop" ? `<a href="${esc(flowHash({ ...flow.route, node: other.id }))}">${esc(name)}</a>` : esc(name);
    const step = e.step !== null && e.step !== undefined ? ` <span class="dim">${esc(t("flow.atStep", { n: e.step + 1 }))}</span>` : "";
    const text = flowEdgeText(e);
    return `<li class="${e.certainty === "possible" ? "possible" : ""}">${link}${step}${text ? ` — ${esc(text)}` : ""}${e.certainty === "possible" ? ` <span class="dim">(${esc(t("flow.legend.possible"))})</span>` : ""}</li>`;
  }).join("")}</ul>`;
}

function flowMemoryList(mems, withIssue = false) {
  if (!mems.length) return "";
  return `<ul class="flowlist">${mems.map((m) => `<li><a href="${esc(memoryHash({ id: m.memory_id }))}">${esc(m.title)}</a>
    <span class="dim">${esc(tOr(`memory.kind.${m.kind}`, m.kind))}${withIssue ? ` · ${esc(m.issue)}` : ""} · ${esc(t(`flow.link.${m.link}`))}</span></li>`).join("")}</ul>`;
}

// A step of the drilled loop: its type and what it hands on.
function flowShowStep(id) {
  const loop = flowNodes()[`loop:${flow.route.loop}`];
  const step = loop?.steps[Number(id.slice(id.lastIndexOf(":") + 1))];
  if (!step) { flowHidePanel(); return; }
  const handoffs = step.handoffs.map((h) => `<li>${esc(flowHandoffText(h))}</li>`).join("");
  const out = flow.data.edges.filter((e) => e.source === loop.id && e.step === step.index);
  flowPanel(esc(`${step.index + 1}. ${step.name || step.type}`), `
    <div class="dim">${esc(step.type)}${step.gate ? ` · ${esc(t("flow.gate"))}` : ""}</div>
    ${handoffs ? `<div class="flowsec"><div class="flowsec-h">${esc(t("flow.panel.changes"))}</div><ul class="flowlist">${handoffs}</ul></div>` : ""}
    <div class="flowsec"><div class="flowsec-h">${esc(t("flow.panel.handsOn"))}</div>${flowEdgeList(out, "target")}</div>`);
}

function flowShowNode(id) {
  if (id.startsWith("step:")) { flowShowStep(id); return; }
  const n = flowNodes()[id];
  if (!n) { flowHidePanel(); return; }
  const edges = flow.data.edges;
  const fedBy = edges.filter((e) => e.target === id && e.kind !== "entry");
  const entries = edges.filter((e) => e.target === id && e.kind === "entry");
  const out = edges.filter((e) => e.source === id);
  const section = (title, html) => `<div class="flowsec"><div class="flowsec-h">${esc(title)}</div>${html}</div>`;
  if (n.kind === "loop") {
    const mems = flowLoopMemories(n.loop);
    const triggers = n.triggers.map((tr) => `<span class="badge trig">${esc(trigLabel(tr.type))}${tr.labels ? ` · ${esc(tr.labels.join(" + "))}` : ""}${tr.exclude_labels ? ` · ¬${esc(tr.exclude_labels.join(", "))}` : ""}</span>`).join(" ");
    const drill = flow.route.loop === n.loop ? "" : `<button class="ghost" data-act="flow-drill" data-loop="${esc(n.loop)}">${esc(t("flow.steps"))}</button>`;
    flowPanel(esc(n.loop), `
      ${n.description ? `<div class="ldesc">${esc(n.description)}</div>` : ""}
      ${section(t("flow.panel.triggers"), triggers || "—")}
      ${section(t("flow.panel.fedBy"), flowEdgeList([...entries.filter((e) => !e.source.startsWith("loop:")), ...fedBy], "source"))}
      ${section(t("flow.panel.handsOn"), flowEdgeList(out.filter((e) => e.kind !== "entry"), "target"))}
      ${mems.length ? section(t("flow.panel.memories"), flowMemoryList(mems)) : ""}
      <div class="row">${drill}<button class="ghost" data-act="flow-edit" data-loop="${esc(n.loop)}">${esc(t("flow.edit"))}</button></div>`);
    return;
  }
  if (n.kind === "external") {
    flowPanel(esc(flowExternalLabel(n)), `<div class="ldesc">${esc(t("flow.externalHint"))}</div>${n.exclude.length ? `<div class="dim">${esc(t("flow.excluding", { labels: n.exclude.join(", ") }))}</div>` : ""}`);
    return;
  }
  if (n.kind === "entry") {
    flowPanel(esc(flowNodeLabel(n)), `<pre class="flowpre">${esc(JSON.stringify(n.trigger, null, 2))}</pre>`);
    return;
  }
  flowPanel(esc(flowNodeLabel(n)), `<div class="ldesc">${esc(t(`flow.hint.${n.kind}`))}</div>${section(t("flow.panel.fedBy"), flowEdgeList(fedBy, "source"))}`);
}

function flowShowEdge(agg) {
  if (!agg) return;
  const byId = flowNodes();
  const name = (id) => (byId[id] ? flowNodeLabel(byId[id]).split("\n")[0] : id.replace(/^step:[^:]*:/, "#"));
  flowPanel(`${esc(name(agg.source))} → ${esc(name(agg.target))}`, flowEdgeList(agg.edges, "target"));
}

function flowShowIssueMemories() {
  const mems = flow.data?.memories?.issues || [];
  flowPanel(esc(t("flow.panel.issueMemories")), `<div class="ldesc">${esc(t("flow.issueMemoriesHint"))}</div>${flowMemoryList(mems, true)}`);
}

// ---- events (wired in panels.js)

function onFlowClick(e) {
  const el = e.target.closest("[data-act]");
  if (!el) return;
  switch (el.dataset.act) {
    case "flow-close": flowGo({ node: "" }); break;
    case "flow-drill": flowGo({ loop: el.dataset.loop, node: `loop:${el.dataset.loop}` }); break;
    case "flow-reload": reloadFlow(); break;
    case "flow-issue-memories": flowShowIssueMemories(); break;
    case "flow-project":
      e.preventDefault();
      location.hash = "#/";
      selectProject(flow.project);
      break;
    case "flow-edit":
      location.hash = "#/";
      selectProject(flow.project);
      if (state.graphOpen !== flow.project) toggleGraph(flow.project);
      break;
  }
}

function onFlowChange(e) {
  if (e.target.id !== "flow-find") return;
  const loop = e.target.value.trim();
  if (!flowNodes()[`loop:${loop}`]) return;
  e.target.value = "";
  flowGo({ loop: flow.route.loop ? loop : "", node: `loop:${loop}` });
}
