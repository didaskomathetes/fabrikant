// Spec graph (Cytoscape) + in-memory draft. Split from app.js along the section seams; loaded after history.js, shares its globals.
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
// `var` (not `let`): editor.js assigns these too and re-declares them with a bare `var`
// (Sonar javascript:S2703); a second `let`/`const` across scripts would be a SyntaxError.
var graphDrill = null;  // { project, loop } — current drill-down layer
var graphCtxTarget = null; // node for which the context menu is open
var graphCtxClose = null;  // document listener that closes the menu
var graphSel = null;     // { kind, id, loop?, index? } — node with an open card

// Trigger type → edge color (literal hex: Cytoscape does not resolve CSS var()).
// Keys = config.TRIGGER_TYPES (manual, cron, on_file, on_issue, on_pr, on_webhook, on_alert, on_slack).
const TRIGGER_EDGE_COLORS = {
  manual: "#7d8899", cron: "#d9a441", on_file: "#50b867",
  on_issue: "#9b59b6", on_pr: "#56b6c2", on_webhook: "#e05561",
  on_alert: "#8d6e00", on_slack: "#611f69",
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

// Cytoscape stylesheet: the shared card look (cardstyle.js) with the editor's kinds on top. Literal hex: Cytoscape
// does not resolve CSS var().
const GC = CARD_COLORS;
const GRAPH_STYLE = [
  ...CARD_BASE_STYLE,
  { selector: 'node[kind="project"]', style: cardKind(GC.blue, GC.blueFill, { "border-width": 2, "font-size": 12, "font-weight": 700, "corner-radius": 15 }) },
  { selector: 'node[kind="loop"]', style: cardKind(GC.green, GC.greenFill, { "border-width": 2 }) },
  // Generated loops (e.g. from `relay:`): read-only, dashed and dimmed.
  { selector: 'node[kind="gloop"]', style: cardKind(GC.green, GC.card, { "border-style": "dashed", "color": GC.dim }) },
  { selector: 'node[kind="step"]', style: cardKind(GC.amber, GC.amberFill, { "font-size": 11 }) },
  { selector: 'node[kind="trigger"]', style: cardKind(GC.purple, GC.purpleFill, { "corner-radius": 15, "font-size": 10 }) },
  { selector: 'node[kind="template"]', style: cardKind(GC.red, GC.redFill, { "font-size": 10 }) },
  // Steps inherited from the template (read-only): dashed and dimmed.
  { selector: 'node[kind="tstep"]', style: cardKind(GC.amber, GC.card, { "border-style": "dashed", "color": GC.dim, "font-size": 11 }) },
  { selector: 'node[kind="ghost"]', style: { "background-opacity": 0, "border-color": "#5a6472", "border-style": "dashed", "color": GC.grey, "font-size": 10, "cursor": "pointer" } },
  // The trigger types are on the loop cards; on the shared run the edge labels would crowd (data label kept).
  { selector: 'edge[kind="has_loop"]', style: { "width": 2, "text-opacity": 0, "text-background-opacity": 0, "text-border-opacity": 0 } },
  // Step chain (has_step = entry at the loop, next_step = chain): arrows show the execution order (loop → s1 → s2 …).
  { selector: 'edge[kind="has_step"], edge[kind="next_step"]', style: { "line-color": GC.amber, "target-arrow-color": GC.amber, "width": 1.3, "arrow-scale": 0.7 } },
  // Positions decide the routing: cards on one row are joined straight (the chain left to right), an edge into a
  // lower row drops down (the chain wrapping, a template, the overview's loops).
  { selector: "edge[?sameRow]", style: { "curve-style": "straight" } },
  { selector: "edge[!sameRow]", style: { "curve-style": "round-taxi", "taxi-direction": "vertical" } },
  // Overview: every line from the project turns right below it, so drops to a lower row run between the (offset)
  // cards of the rows above instead of through them.
  { selector: 'edge[kind="has_loop"][!sameRow], edge[kind="ghost_edge"][!sameRow]', style: { "taxi-turn": "28px", "taxi-turn-min-distance": "8px" } },
  { selector: 'edge[kind="uses_template"]', style: { "line-color": GC.red, "target-arrow-color": GC.red, "line-style": "dashed" } },
  { selector: 'edge[kind="ghost_edge"]', style: { "line-color": "#5a6472", "line-style": "dashed", "width": 1, "target-arrow-shape": "none" } },
];

// Second line of a graph card: a loop's trigger types, a step's type.
function graphCardSub(n) {
  if (isLoopKind(n.kind)) return (n.triggers || []).map(trigLabel).join(", ");
  if (n.kind === "step" || n.kind === "tstep") return n.type && n.type !== n.label ? n.type : "";
  return "";
}

// ---- layout (preset): rows that read at normal zoom instead of breadthfirst's one wide or tall line

const GRAPH_LAYOUT = { gapX: 44, gapY: 70, rowGapY: 96, maxRowFactor: 1 / VIEW_ZOOM.min };

// Drill-down: project → loop → steps left to right, wrapping into further rows; templates above the loop, where
// their edge crosses no row.
function graphDrillPositions(nodes, edges, width) {
  const byId = Object.fromEntries(nodes.map((n) => [n.id, n]));
  const next = {};
  for (const e of edges) {
    if (e.kind === "has_step" || e.kind === "next_step" || e.kind === "ghost_edge" || e.kind === "has_loop") next[e.source] = e.target;
  }
  const proj = nodes.find((n) => n.kind === "project");
  const chain = [];
  for (let id = proj?.id; id && byId[id] && !chain.includes(id); id = next[id]) chain.push(id);
  const pos = {};
  const maxRow = Math.max(width * GRAPH_LAYOUT.maxRowFactor, 400);
  let x = 0;
  let y = 0;
  for (const id of chain) {
    const w = byId[id].w;
    if (x > 0 && x + w > maxRow) {
      x = 0;
      y += GRAPH_LAYOUT.rowGapY;
    }
    pos[id] = { x: x + w / 2, y };
    x += w + GRAPH_LAYOUT.gapX;
  }
  const loopNode = nodes.find((n) => isLoopKind(n.kind));
  let tx = loopNode && pos[loopNode.id] ? pos[loopNode.id].x : 0;
  for (const n of nodes) {
    if (pos[n.id]) continue;
    pos[n.id] = { x: tx, y: -GRAPH_LAYOUT.rowGapY }; // templates and anything off the chain
    tx += n.w + GRAPH_LAYOUT.gapX;
  }
  return pos;
}

// Top level: the project above rows of loop cards, as many per row as fit the canvas at normal zoom; every other
// row is offset by half a column, so the lines from the project pass between the cards above.
function graphTopPositions(nodes, width) {
  const proj = nodes.find((n) => n.kind === "project");
  const cards = nodes.filter((n) => n !== proj);
  const colW = Math.max(...cards.map((n) => n.w), 80) + GRAPH_LAYOUT.gapX;
  const perRow = Math.max(1, Math.min(cards.length, Math.floor((width * GRAPH_LAYOUT.maxRowFactor) / colW)));
  const pos = {};
  cards.forEach((n, i) => {
    const row = Math.floor(i / perRow);
    const inRow = Math.min(perRow, cards.length - row * perRow);
    const offset = (row % 2 ? colW / 2 : 0) - ((inRow - 1) * colW) / 2;
    pos[n.id] = { x: offset + (i % perRow) * colW, y: GRAPH_LAYOUT.rowGapY + row * GRAPH_LAYOUT.gapY + row * 20 };
  });
  if (proj) pos[proj.id] = { x: 0, y: 0 };
  return pos;
}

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
  // Loops name their triggers on the card's second line (the trigger edges no longer draw their label).
  const cards = nodes.map((n) => ({ id: n.id, kind: n.kind, type: n.type || null, ghost: n.ghost || null, ...cardData(String(n.label ?? ""), graphCardSub(n)) }));
  const width = el.clientWidth || 1000;
  const positions = graphDrill && graphDrill.project === name ? graphDrillPositions(cards, edges, width) : graphTopPositions(cards, width);
  const els = [
    ...cards.map((data) => ({ data, position: positions[data.id] })),
    ...edges.map((e) => ({
      data: {
        id: `${e.source}→${e.target}:${e.kind}`, source: e.source, target: e.target, kind: e.kind, label: e.label || "",
        sameRow: positions[e.source]?.y === positions[e.target]?.y,
      },
      // Color the has_loop edge after the loop's (first) trigger type (raw type as key).
      style: e.kind === "has_loop"
        ? { "line-color": TRIGGER_EDGE_COLORS[e.colorKey] || EDGE_DEFAULT_COLOR, "target-arrow-color": TRIGGER_EDGE_COLORS[e.colorKey] || EDGE_DEFAULT_COLOR }
        : undefined,
    })),
  ];
  const cy = cytoscape({
    container: el,
    elements: els,
    style: GRAPH_STYLE,
    layout: { name: "preset", fit: false },
    minZoom: 0.2,
    wheelSensitivity: 0.3,
  });
  el._cy = cy;
  cardInitialView(cy);
  cardHover(cy);
  cardLabelsFollowLayout(cy, false);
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
  return { loop: rest.slice(0, i), index: Number.parseInt(rest.slice(i + 1), 10) };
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

