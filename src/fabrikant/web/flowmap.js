// Flow map: the project page's third view mode (list | graph | flow) at #/flow/<project>[?loop=&node=]: how issues and
// PRs travel between a project's loops, read-only, over GET /api/projects/<name>/flow (ADR 0092). Loaded after
// cardstyle.js and before app.js; only defines names. inbox.js routes to it, memory.js renders its host (#flowhost);
// app.js provides $, esc, t, tOr, api, graph.js trigLabel, memory.js memoryHash.
//
// Top level: entries → loops → exits (top-down), one edge per (source, target, kind) with the hand-offs it stands for. A click
// selects a node: its upstream and downstream stay lit, the rest fades, the focus panel opens. "steps ▸" (or a double
// click) drills into a loop: its steps as a chain, each producing step wired to the loops it starts. View, drilled
// loop and selected node live in the URL, so a position can be linked and the back button works.

const FLOW_ROUTE = "#/flow";
const FLOW_LAYOUT_SPACING = 1.0;
const FLOW_LABEL_MAX = 2; // distinct edge labels shown before "+n"
const FLOW_CERTAINTY_RANK = { certain: 2, possible: 1 };

const flow = { route: null, project: "", data: null, error: "", seq: 0, cy: null, drawn: "", anim: 0 };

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
  flowStopAnimation();
  if (flow.cy) { flow.cy.destroy(); flow.cy = null; }
  flow.route = null;
  flow.drawn = "";
}

// Reload the map (e.g. after a spec change): the next openFlow fetches again.
function reloadFlow() {
  flow.data = null;
  flow.drawn = "";  // the draw cache keys on counts alone: a spec edit keeping them equal must redraw
  if (flow.route) void openFlow(flow.route);
}

// ---- data helpers

const flowNodes = () => Object.fromEntries((flow.data?.nodes || []).map((n) => [n.id, n]));
const flowLoopMemories = (loop) => flow.data?.memories?.loops?.[loop] || [];

// "issue +ready −needs approval", "new PR [fabrikant]", "PR merged", "PR closed +ready", "PR reopened" …
function flowHandoffText(h) {
  const item = t(`flow.item.${h.item}`);
  const parts = [...h.added.map((l) => `+${l}`), ...h.removed.map((l) => `−${l}`)];
  if (h.wildcard) parts.push(t("flow.wildcard"));
  const labels = parts.join(" ");
  // The state semantics first (round-6 review point 2): a reopen, a may-close-or-reopen edit and a
  // label-with-state hand-off are not no-ops — the text must say what the step does to the state, and
  // still carry the labels the step adds/removes.
  if (h.state_unknown) {
    const text = t("flow.stateUnknown", { item });
    return labels ? `${text} ${labels}` : text;
  }
  if (h.state_changed) {
    const text = h.state !== "open" ? t(`flow.state.${h.state}`, { item }) : t("flow.reopened", { item });
    return labels ? `${text} ${labels}` : text;
  }
  if (h.state !== "open") {
    const text = t(`flow.state.${h.state}`, { item });
    return labels ? `${text} ${labels}` : text;
  }
  if (h.new) return t("flow.newItem", { item, labels: h.labels.join(", ") || "—" });
  return `${item} ${labels}`.trim();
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

// What a node card says: a title, and a second line (what starts a loop and its memories; a trigger's schedule).
function flowCard(n) {
  if (n.kind === "loop") {
    const trig = n.triggers[0];
    const start = trig ? [trigLabel(trig.type), ...(trig.labels || [])].join(" · ") + (n.triggers.length > 1 ? ` +${n.triggers.length - 1}` : "") : "";
    const mems = flowLoopMemories(n.loop).length;
    return { title: n.loop, sub: [start, mems ? t("flow.memCount", { n: mems }) : ""].filter(Boolean).join("   ") };
  }
  if (n.kind === "entry") return { title: trigLabel(n.label), sub: n.trigger.cron || n.trigger.glob || n.trigger.source || "" };
  if (n.kind === "external") return { title: t("flow.externalTitle", { item: t(`flow.item.${n.item}`) }), sub: n.labels.length ? n.labels.join(" + ") : t("flow.anyLabel") };
  return { title: t(`flow.node.${n.kind}`), sub: "" };
}

// One-line name of a node (panels, edge titles).
function flowNodeLabel(n) {
  return n.kind === "external" ? flowExternalLabel(n) : flowCard(n).title;
}

const flowCardData = ({ title, sub }) => cardData(title, sub);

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
  const nodes = data.nodes.map((n) => ({ id: n.id, kind: n.kind, ...flowCardData(flowCard(n)), mem: n.kind === "loop" ? flowLoopMemories(n.loop).length : 0 }));
  return { nodes, edges: flowAggregate(data.edges) };
}

// Drill-down: the loop's steps as a chain; producing steps wired to the loops (and exits) they reach; feeders in front.
// Positions are fixed (preset layout): the chain in one column, feeders to the left, targets to the right, each level
// with the first step that reaches it.
const FLOW_STEP_GAP = 64;
const FLOW_SIDE_X = 380;

function flowLoopElements(data, loop) {
  const byId = flowNodes();
  const loopId = `loop:${loop}`;
  const self = byId[loopId];
  if (!self) return null;
  const stepId = (i) => `step:${loop}:${i}`;
  const outgoing = data.edges.filter((e) => e.source === loopId && e.step !== null && e.kind !== "entry");
  const incoming = data.edges.filter((e) => e.target === loopId && e.source !== loopId);
  const reaching = new Set(outgoing.map((e) => e.step));
  const nodes = [{ id: loopId, kind: "loop", ...flowCardData(flowCard(self)), mem: flowLoopMemories(loop).length, position: { x: 0, y: 0 } }];
  const edges = [];
  let prev = loopId;
  for (const s of self.steps) {
    const kind = s.gate ? "gstep" : reaching.has(s.index) ? "pstep" : "step";
    const card = flowCardData({ title: `${s.index + 1}. ${s.name || s.type}`, sub: s.name && s.name !== s.type ? s.type : "" });
    nodes.push({ id: stepId(s.index), kind, ...card, position: { x: 0, y: (s.index + 1) * FLOW_STEP_GAP } });
    edges.push({ id: `${prev}>${stepId(s.index)}`, source: prev, target: stepId(s.index), kind: "next", label: "" });
    prev = stepId(s.index);
  }
  const placed = new Set([loopId]);
  const side = (id, x, y) => {
    if (placed.has(id) || !byId[id]) return;
    placed.add(id);
    nodes.push({ id, kind: byId[id].kind, ...flowCardData(flowCard(byId[id])), mem: 0, context: true, position: { x, y } });
  };
  const usedY = new Set();
  const freeY = (y) => { while (usedY.has(y)) y += FLOW_STEP_GAP; usedY.add(y); return y; };
  // A step that starts its own loop again: the edge bends out to the left instead of running along the chain.
  const out = flowAggregate(outgoing.map((e) => ({ ...e, source: stepId(e.step) })))
    .map((e) => (e.target === loopId ? { ...e, loopback: true } : { ...e, taxi: "horizontal" }));
  for (const e of out) side(e.target, FLOW_SIDE_X, freeY((e.edges[0].step + 1) * FLOW_STEP_GAP));
  const feeders = flowAggregate(incoming);
  feeders.forEach((e, i) => {
    side(e.source, -FLOW_SIDE_X, i * FLOW_STEP_GAP);
  });
  return { nodes, edges: [...edges, ...out, ...feeders.map((e) => ({ ...e, taxi: "horizontal" }))], preset: true };
}

// ---- rendering

// Toolbar, legend, canvas and panel inside the project page's #flowhost (rendered by memory.js renderDetail).
function renderFlowShell() {
  const host = $("#flowhost");
  if (!host) return false;
  host.innerHTML = `
    <div class="viewbar">
      <span id="flow-back"></span>
      <input id="flow-find" list="flow-loops" placeholder="${esc(t("flow.find"))}" autocomplete="off">
      <datalist id="flow-loops"></datalist>
      <button class="ghost" data-act="flow-issue-memories" id="flow-issuemem"></button>
      <span class="viewbar-right">
        <button class="ghost" data-act="flow-fit" title="${esc(t("flow.fit"))}">⤢</button>
        <button class="ghost" data-act="flow-reload" title="${esc(t("flow.reload"))}">↻</button>
      </span>
    </div>
    <div class="flowlegend">
      <span><i class="fl-certain"></i>${esc(t("flow.legend.certain"))}</span>
      <span><i class="fl-possible"></i>${esc(t("flow.legend.possible"))}</span>
      <span><i class="fl-route"></i>${esc(t("flow.legend.route"))}</span>
      <span class="dim">${esc(t("flow.legend.invisible"))}</span>
    </div>
    <div class="graphview cardcanvas">
      <div id="flowcanvas" class="graphcanvas"><div class="graphmsg">${esc(t("flow.loading"))}</div></div>
      <div id="flowpanel" class="graphnode flowpanel hidden"></div>
    </div>`;
  flow.drawn = "";
  return true;
}

function renderFlow() {
  if (!flow.route) return;
  if (!$("#flowcanvas") && !renderFlowShell()) return;
  const el = $("#flowcanvas");
  if (flow.error) { el.innerHTML = `<div class="graphmsg err">${esc(flow.error)}</div>`; return; }
  if (!flow.data) return;
  const { loop, node } = flow.route;
  $("#flow-back").innerHTML = loop
    ? `<button class="ghost chip" data-act="flow-overview" title="${esc(t("flow.overview"))}">‹ ${esc(t("flow.allLoops"))}</button><span class="viewbar-loop">${esc(loop)}</span>`
    : "";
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

// Kinds on top of the shared card style (cardstyle.js): the border says what a node is, the line what it hands on.
// Hand-off edges carry moving dashes (flowAnimate), so the direction of travel shows.
const FC = CARD_COLORS;
const FLOW_DASH = [7, 5];
const FLOW_STYLE = [
  ...CARD_BASE_STYLE,
  { selector: 'node[kind="loop"]', style: cardKind(FC.green, FC.greenFill, { "border-width": 2 }) },
  { selector: "node[mem > 0]", style: { "outline-color": FC.memory, "outline-width": 1.5, "outline-offset": 3, "outline-opacity": 0.8 } },
  { selector: 'node[kind="entry"]', style: cardKind(FC.purple, FC.purpleFill, { "corner-radius": 15, "font-size": 10 }) },
  { selector: 'node[kind="external"]', style: cardKind(FC.grey, FC.card, { "border-style": "dashed", "background-opacity": 0, "color": FC.dim, "font-size": 10 }) },
  { selector: 'node[kind="human"]', style: cardKind(FC.orange, FC.orangeFill, { "corner-radius": 15 }) },
  { selector: 'node[kind="merged"]', style: cardKind(FC.blue, FC.blueFill, { "corner-radius": 15 }) },
  { selector: 'node[kind="step"]', style: { "font-size": 10, "color": FC.dim } },
  { selector: 'node[kind="pstep"]', style: cardKind(FC.amber, FC.amberFill, { "font-size": 10 }) },
  { selector: 'node[kind="gstep"]', style: cardKind(FC.orange, FC.orangeFill, { "font-size": 10 }) },
  { selector: "node[?context]", style: { "opacity": 0.8 } },
  { selector: 'edge[taxi="horizontal"]', style: { "taxi-direction": "horizontal" } },
  { selector: 'edge[kind="handoff"], edge[kind="route"]', style: { "line-style": "dashed", "line-dash-pattern": FLOW_DASH } },
  { selector: 'edge[certainty="possible"]', style: { "line-dash-pattern": [2, 5], "opacity": 0.75, "color": FC.dim } },
  { selector: 'edge[kind="route"]', style: { "line-color": FC.red, "target-arrow-color": FC.red } },
  { selector: 'edge[kind="entry"]', style: { "line-color": FC.entryLine, "target-arrow-color": FC.entryLine, "width": 1.2 } },
  { selector: 'edge[kind="gate"]', style: { "line-color": FC.orange, "target-arrow-color": FC.orange, "width": 1.2 } },
  { selector: 'edge[kind="merge"]', style: { "line-color": FC.blue, "target-arrow-color": FC.blue, "width": 1.2 } },
  { selector: 'edge[kind="next"]', style: { "curve-style": "straight", "line-color": FC.step, "target-arrow-color": FC.step, "width": 1.2, "arrow-scale": 0.7 } },
  { selector: "edge[?loopback]", style: { "curve-style": "unbundled-bezier", "control-point-distances": [200], "control-point-weights": [0.5] } },
  { selector: ".faded", style: { "opacity": 0.13 } },
];

// Moving dashes along hand-off and route edges (possible ones at half speed); off when the system asks for reduced
// motion. One loop per drawn map, stopped with it.
const FLOW_ANIM_FRAME_MS = 40;
function flowAnimate(cy) {
  flowStopAnimation();
  if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
  const sure = cy.edges('[kind="handoff"][certainty="certain"], [kind="route"]');
  const maybe = cy.edges('[kind="handoff"][certainty="possible"]');
  if (sure.empty() && maybe.empty()) return;
  let offset = 0;
  let last = 0;
  const step = (now) => {
    if (flow.cy !== cy) return;
    if (now - last >= FLOW_ANIM_FRAME_MS) {
      last = now;
      offset = (offset + 1) % 1200;
      cy.batch(() => {
        sure.style("line-dash-offset", -offset);
        maybe.style("line-dash-offset", -offset / 2);
      });
    }
    flow.anim = requestAnimationFrame(step);
  };
  flow.anim = requestAnimationFrame(step);
}

function flowStopAnimation() {
  if (flow.anim) cancelAnimationFrame(flow.anim);
  flow.anim = 0;
}

function flowDraw(el, loop) {
  flowStopAnimation();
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
        data: { id: e.id, source: e.source, target: e.target, kind: e.kind, certainty: e.certainty || "certain", label: e.label || "", loopback: !!e.loopback, taxi: e.taxi || "" },
      })),
    ],
    style: FLOW_STYLE,
    // Top level, top-down: entries on top, exits at the bottom; the few levels a project has fit a wide screen.
    layout: els.preset
      ? { name: "preset", padding: 24 }
      : { name: "breadthfirst", directed: true, roots, padding: 32, spacingFactor: FLOW_LAYOUT_SPACING, nodeDimensionsIncludeLabels: true, animate: true, animationDuration: 350, animationEasing: "ease-out-cubic" },
    minZoom: 0.2,
    maxZoom: 2.5,
    wheelSensitivity: 0.3,
  });
  flow.cy._edgesById = Object.fromEntries(els.edges.map((e) => [e.id, e]));
  cardLabelsFollowLayout(flow.cy, !els.preset);
  // Readable initial zoom (cardstyle.js): once the animated layout has settled, or right away for a preset one.
  if (els.preset) cardInitialView(flow.cy);
  else flow.cy.one("layoutstop", () => cardInitialView(flow.cy));
  flow.cy.on("tap", "node", (ev) => flowGo({ node: ev.target.id() }));
  flow.cy.on("dbltap", 'node[kind="loop"]', (ev) => flowGo({ loop: ev.target.id().slice("loop:".length), node: "" }));
  flow.cy.on("tap", "edge", (ev) => flowShowEdge(flow.cy._edgesById[ev.target.id()]));
  flow.cy.on("tap", (ev) => { if (ev.target === flow.cy) flowClosePanel(); });
  cardHover(flow.cy);
  flowAnimate(flow.cy);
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
  cy.animate({ center: { eles: node } }, { duration: 250, easing: "ease-out-cubic" });
  flowShowNode(nodeId);
}

// ---- focus panel

// ✕, Esc or a click on the empty canvas: deselect if a node is selected (URL), else just close the panel.
function flowClosePanel() {
  if (flow.route?.node) flowGo({ node: "" });
  else flowHidePanel();
}

function flowHidePanel() {
  const p = $("#flowpanel");
  if (p) p.classList.add("hidden");
}

function flowPanel(title, body) {
  const p = $("#flowpanel");
  p.innerHTML = `<div class="graphnode-head"><b>${title}</b><button class="ghost gn-close" title="${esc(t("graph.cardClose"))}" aria-label="${esc(t("graph.cardClose"))}" data-act="flow-close">✕</button></div><div class="graphnode-body">${body}</div>`;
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
  // Steps carry their original spec index (the backend skips junk steps), so look the step up by index.
  const step = loop?.steps.find((s) => s.index === Number(id.slice(id.lastIndexOf(":") + 1)));
  if (!step) { flowHidePanel(); return; }
  const handoffs = step.handoffs.map((h) => `<li>${esc(flowHandoffText(h))}</li>`).join("");
  const out = flow.data.edges.filter((e) => e.source === loop.id && e.step === step.index);
  flowPanel(esc(`${step.index + 1}. ${step.name || step.type}`), `
    <div class="dim">${esc(step.type)}${step.gate ? ` · ${esc(t("flow.gate"))}` : ""}${step.fix_rounds ? ` · ${esc(t("flow.fixRounds", { n: step.fix_rounds }))}` : ""}</div>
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
    const triggers = n.triggers.map((tr) => `<span class="badge trig">${esc(trigLabel(tr.type))}${tr.labels ? ` · ${esc(tr.labels.join(" + "))}` : ""}${tr.exclude_labels ? ` · ¬${esc(tr.exclude_labels.join(", "))}` : ""}${tr.states ? ` · ${esc(tr.states.join("/"))}` : ""}${tr.repo ? ` · ${esc(tr.repo)}` : ""}</span>`).join(" ");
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
    flowPanel(esc(flowExternalLabel(n)), `<div class="ldesc">${esc(t("flow.externalHint"))}</div>${n.exclude.length ? `<div class="dim">${esc(t("flow.excluding", { labels: n.exclude.join(", ") }))}</div>` : ""}${n.states && n.states.length ? `<div class="dim">${esc(t("flow.states", { states: n.states.join("/") }))}</div>` : ""}`);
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
  if (!agg.edges) return;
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
    case "flow-close": flowClosePanel(); break;
    case "flow-fit": flow.cy?.animate({ fit: { padding: 32 } }, { duration: 300, easing: "ease-out-cubic" }); break;
    case "flow-drill": flowGo({ loop: el.dataset.loop, node: `loop:${el.dataset.loop}` }); break;
    case "flow-reload": reloadFlow(); break;
    case "flow-issue-memories": flowShowIssueMemories(); break;
    case "flow-overview": flowGo({ loop: "", node: flow.route.loop ? `loop:${flow.route.loop}` : "" }); break;
    case "flow-edit": setViewMode(flow.project, "graph"); break;
  }
}

function onFlowChange(e) {
  if (e.target.id !== "flow-find") return;
  const loop = e.target.value.trim();
  if (!flowNodes()[`loop:${loop}`]) return;
  e.target.value = "";
  flowGo({ loop: flow.route.loop ? loop : "", node: `loop:${loop}` });
}

// Esc closes the panel while the flow view is open.
function onFlowKey(e) {
  if (e.key === "Escape" && flow.route && !$("#flowpanel")?.classList.contains("hidden")) flowClosePanel();
}
