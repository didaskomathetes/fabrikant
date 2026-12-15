// Flow map view (top-level, #/flow/<project>[?loop=&node=]): how issues and PRs travel between a project's loops,
// read-only, over GET /api/projects/<name>/flow (ADR 0092). Loaded before app.js and only defines names; app.js /
// inbox.js route to it and provide $, esc, t, tOr, api, trigLabel (graph.js) and memoryHash (memory.js).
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

const FLOW_CARD = { charPx: 6.4, padPx: 26, minW: 88, maxW: 230, h1: 30, h2: 44 };
// Cytoscape data of a card: text and a size that fits it (Cytoscape does not size nodes by their label).
function flowCardData({ title, sub }) {
  const longest = Math.max(title.length, sub.length * 0.85);
  const w = Math.min(FLOW_CARD.maxW, Math.max(FLOW_CARD.minW, Math.round(longest * FLOW_CARD.charPx + FLOW_CARD.padPx)));
  return { label: sub ? `${title}\n${sub}` : title, w, h: sub ? FLOW_CARD.h2 : FLOW_CARD.h1 };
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

function renderFlowShell() {
  const project = flow.route?.project || "";
  $("#flow").innerHTML = `
    <div class="flowhead">
      <h2><a href="#/" data-act="flow-project">${esc(project)}</a><span id="flow-crumb"></span></h2>
      <input id="flow-find" list="flow-loops" placeholder="${esc(t("flow.find"))}" autocomplete="off">
      <datalist id="flow-loops"></datalist>
      <button class="ghost" data-act="flow-issue-memories" id="flow-issuemem"></button>
      <button class="ghost" data-act="flow-fit" title="${esc(t("flow.fit"))}">⤢</button>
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

// Cards on a dot grid: the border color says what a node is, the line what it hands on. Literal hex: Cytoscape does
// not resolve CSS variables. Hand-off edges carry moving dashes (flowAnimate), so the direction of travel shows.
const FLOW_COLORS = {
  text: "#d8dee7", dim: "#9aa5b4", card: "#1b1f26", page: "#0d0f12",
  loop: "#50b867", entry: "#9b59b6", external: "#7d8899", human: "#ffb454", merged: "#4a90d9",
  step: "#3a4250", pstep: "#e0a030", handoff: "#56b6c2", route: "#e05561", memory: "#c792ea",
};
const FLOW_DASH = [7, 5];
const FLOW_STYLE = [
  { selector: "node", style: {
    "shape": "round-rectangle", "corner-radius": 8, "width": "data(w)", "height": "data(h)",
    "background-color": FLOW_COLORS.card, "border-width": 1.5, "border-color": FLOW_COLORS.step,
    "label": "data(label)", "color": FLOW_COLORS.text, "font-size": 11, "font-weight": 500, "text-wrap": "wrap",
    "text-valign": "center", "text-halign": "center", "line-height": 1.35,
    "transition-property": "opacity, border-width, underlay-opacity", "transition-duration": 180,
  } },
  { selector: 'node[kind="loop"]', style: { "border-color": FLOW_COLORS.loop, "background-color": "#1a2620", "border-width": 2 } },
  { selector: "node[mem > 0]", style: { "outline-color": FLOW_COLORS.memory, "outline-width": 1.5, "outline-offset": 3, "outline-opacity": 0.8 } },
  { selector: 'node[kind="entry"]', style: { "border-color": FLOW_COLORS.entry, "background-color": "#221b2b", "corner-radius": 15, "font-size": 10 } },
  { selector: 'node[kind="external"]', style: { "border-color": FLOW_COLORS.external, "border-style": "dashed", "background-opacity": 0, "color": FLOW_COLORS.dim, "font-size": 10 } },
  { selector: 'node[kind="human"]', style: { "border-color": FLOW_COLORS.human, "background-color": "#2b2315", "corner-radius": 15 } },
  { selector: 'node[kind="merged"]', style: { "border-color": FLOW_COLORS.merged, "background-color": "#16212d", "corner-radius": 15 } },
  { selector: 'node[kind="step"]', style: { "font-size": 10, "color": FLOW_COLORS.dim } },
  { selector: 'node[kind="pstep"]', style: { "border-color": FLOW_COLORS.pstep, "background-color": "#29231a", "font-size": 10 } },
  { selector: 'node[kind="gstep"]', style: { "border-color": FLOW_COLORS.human, "background-color": "#2b2315", "font-size": 10 } },
  { selector: "node[?context]", style: { "opacity": 0.8 } },
  { selector: "node.hover", style: { "underlay-color": FLOW_COLORS.text, "underlay-opacity": 0.08, "underlay-padding": 6, "underlay-shape": "round-rectangle" } },
  { selector: "node:selected", style: { "border-width": 2.5, "underlay-color": FLOW_COLORS.human, "underlay-opacity": 0.18, "underlay-padding": 8, "underlay-shape": "round-rectangle" } },
  { selector: "edge", style: {
    "width": 1.6, "curve-style": "round-taxi", "taxi-direction": "downward", "taxi-radius": 14, "taxi-turn": "50%",
    "line-color": FLOW_COLORS.handoff, "target-arrow-shape": "triangle-backcurve", "target-arrow-color": FLOW_COLORS.handoff, "arrow-scale": 0.9,
    "label": "data(label)", "font-size": 9.5, "color": FLOW_COLORS.text, "text-rotation": "none",
    "text-background-color": FLOW_COLORS.page, "text-background-opacity": 0.92, "text-background-shape": "round-rectangle", "text-background-padding": 3,
    "text-border-color": "#2c333d", "text-border-width": 1, "text-border-opacity": 1,
    "transition-property": "opacity", "transition-duration": 180,
  } },
  { selector: 'edge[taxi="horizontal"]', style: { "taxi-direction": "horizontal" } },
  { selector: 'edge[kind="handoff"], edge[kind="route"]', style: { "line-style": "dashed", "line-dash-pattern": FLOW_DASH } },
  { selector: 'edge[certainty="possible"]', style: { "line-dash-pattern": [2, 5], "opacity": 0.75, "color": FLOW_COLORS.dim } },
  { selector: 'edge[kind="route"]', style: { "line-color": FLOW_COLORS.route, "target-arrow-color": FLOW_COLORS.route } },
  { selector: 'edge[kind="entry"]', style: { "line-color": "#4a5260", "target-arrow-color": "#4a5260", "width": 1.2 } },
  { selector: 'edge[kind="gate"]', style: { "line-color": FLOW_COLORS.human, "target-arrow-color": FLOW_COLORS.human, "width": 1.2 } },
  { selector: 'edge[kind="merge"]', style: { "line-color": FLOW_COLORS.merged, "target-arrow-color": FLOW_COLORS.merged, "width": 1.2 } },
  { selector: 'edge[kind="next"]', style: { "curve-style": "straight", "line-color": "#3a4250", "target-arrow-color": "#3a4250", "width": 1.2, "arrow-scale": 0.7 } },
  { selector: "edge[?loopback]", style: { "curve-style": "unbundled-bezier", "control-point-distances": [200], "control-point-weights": [0.5] } },
  { selector: "edge.hover", style: { "width": 2.4, "z-index": 10 } },
  // Overview: edges sharing a run would stack their labels; they show on hover and along the selected path.
  { selector: "edge.quiet", style: { "text-opacity": 0 } },
  { selector: "edge.quiet.hover, edge.quiet.lit", style: { "text-opacity": 1, "z-index": 10 } },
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
  if (!els.preset) flow.cy.edges().addClass("quiet");
  flow.cy.on("tap", "node", (ev) => flowGo({ node: ev.target.id() }));
  flow.cy.on("dbltap", 'node[kind="loop"]', (ev) => flowGo({ loop: ev.target.id().slice("loop:".length), node: "" }));
  flow.cy.on("tap", "edge", (ev) => flowShowEdge(flow.cy._edgesById[ev.target.id()]));
  flow.cy.on("tap", (ev) => { if (ev.target === flow.cy) flowClosePanel(); });
  flow.cy.on("mouseover", "node", (ev) => ev.target.union(ev.target.connectedEdges()).addClass("hover"));
  flow.cy.on("mouseout", "node", (ev) => ev.target.union(ev.target.connectedEdges()).removeClass("hover"));
  flow.cy.on("mouseover", "edge", (ev) => ev.target.addClass("hover"));
  flow.cy.on("mouseout", "edge", (ev) => ev.target.removeClass("hover"));
  flowAnimate(flow.cy);
  return true;
}

// Select a node: light its upstream and downstream, fade the rest, open the panel.
function flowSelect(nodeId) {
  const cy = flow.cy;
  if (!cy) return;
  cy.elements().removeClass("faded lit").unselect();
  const node = nodeId ? cy.getElementById(nodeId) : null;
  if (!node || node.empty()) { flowHidePanel(); return; }
  const lit = node.union(node.predecessors()).union(node.successors());
  cy.elements().not(lit).addClass("faded");
  lit.edges().addClass("lit");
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
    case "flow-close": flowClosePanel(); break;
    case "flow-fit": flow.cy?.animate({ fit: { padding: 32 } }, { duration: 300, easing: "ease-out-cubic" }); break;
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

// Esc closes the panel while the flow view is open.
function onFlowKey(e) {
  if (e.key === "Escape" && flow.route && !$("#flowpanel")?.classList.contains("hidden")) flowClosePanel();
}
