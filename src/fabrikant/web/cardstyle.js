// Shared look of the Cytoscape views (spec graph, flow map): cards with their text inside, rounded orthogonal edges
// with labels on pills, hover and selection glow, and label placement that keeps edge labels from stacking.
// Loaded before graph.js and flowmap.js; only defines names. Literal hex: Cytoscape does not resolve CSS variables.

const CARD_COLORS = {
  text: "#d8dee7", dim: "#9aa5b4", card: "#1b1f26", page: "#0d0f12", pillBorder: "#2c333d",
  green: "#50b867", greenFill: "#1a2620", purple: "#9b59b6", purpleFill: "#221b2b", grey: "#7d8899",
  orange: "#ffb454", orangeFill: "#2b2315", blue: "#4a90d9", blueFill: "#16212d", amber: "#e0a030", amberFill: "#29231a",
  red: "#e05561", redFill: "#2b1a1d", cyan: "#56b6c2", step: "#3a4250", memory: "#c792ea", entryLine: "#4a5260",
};

const CARD_SIZE = { charPx: 7, padPx: 28, minW: 92, maxW: 250, h1: 32, h2: 48 };

// Cytoscape data of a card: ``label`` = its name (what code and tests read), ``display`` = the drawn text with the
// second line, and a size that fits it (Cytoscape does not size nodes by their label).
function cardData(title, sub = "") {
  const longest = Math.max(title.length, sub.length * 0.85);
  const w = Math.min(CARD_SIZE.maxW, Math.max(CARD_SIZE.minW, Math.round(longest * CARD_SIZE.charPx + CARD_SIZE.padPx)));
  return { label: title, display: sub ? `${title}\n${sub}` : title, w, h: sub ? CARD_SIZE.h2 : CARD_SIZE.h1 };
}

// A card of one kind: border, fill and optionally text color.
const cardKind = (border, fill, extra = {}) => ({ "border-color": border, "background-color": fill, ...extra });

// Base rules both views start from; each adds its kinds on top.
const CARD_BASE_STYLE = [
  { selector: "node", style: {
    "shape": "round-rectangle", "corner-radius": 8, "width": "data(w)", "height": "data(h)",
    "background-color": CARD_COLORS.card, "border-width": 1.5, "border-color": CARD_COLORS.step,
    "label": "data(display)", "color": CARD_COLORS.text, "font-size": 12, "font-weight": 500, "text-wrap": "wrap",
    "text-max-width": "data(w)", "text-valign": "center", "text-halign": "center", "line-height": 1.35,
    "transition-property": "opacity, border-width, underlay-opacity", "transition-duration": 180,
  } },
  { selector: "node.hover", style: { "underlay-color": CARD_COLORS.text, "underlay-opacity": 0.08, "underlay-padding": 6, "underlay-shape": "round-rectangle" } },
  { selector: "node:selected", style: { "border-width": 2.5, "underlay-color": CARD_COLORS.orange, "underlay-opacity": 0.18, "underlay-padding": 8, "underlay-shape": "round-rectangle" } },
  { selector: "edge", style: {
    "width": 1.6, "curve-style": "round-taxi", "taxi-direction": "downward", "taxi-radius": 14, "taxi-turn": "50%",
    "line-color": CARD_COLORS.cyan, "target-arrow-shape": "triangle-backcurve", "target-arrow-color": CARD_COLORS.cyan, "arrow-scale": 0.9,
    "label": "data(label)", "font-size": 9.5, "color": CARD_COLORS.text, "text-rotation": "none",
    "text-background-color": CARD_COLORS.page, "text-background-opacity": 0.92, "text-background-shape": "round-rectangle",
    "text-background-padding": 3, "text-border-color": CARD_COLORS.pillBorder, "text-border-width": 1, "text-border-opacity": 1,
    "transition-property": "opacity", "transition-duration": 180,
  } },
  { selector: "edge.hover", style: { "width": 2.4, "z-index": 10 } },
  { selector: ".faded", style: { "opacity": 0.13 } },
];

// Hover lights a node and its edges (or one edge).
function cardHover(cy) {
  cy.on("mouseover", "node", (ev) => ev.target.union(ev.target.connectedEdges()).addClass("hover"));
  cy.on("mouseout", "node", (ev) => ev.target.union(ev.target.connectedEdges()).removeClass("hover"));
  cy.on("mouseover", "edge", (ev) => ev.target.addClass("hover"));
  cy.on("mouseout", "edge", (ev) => ev.target.removeClass("hover"));
}

// ---- edge label placement

const LABEL_GAP_PX = 4;
const LABEL_TRIES = 6;
const boxesOverlap = (a, b) => a.x1 < b.x2 && b.x1 < a.x2 && a.y1 < b.y2 && b.y1 < a.y2;
const shiftBox = (b, dx, dy) => ({ x1: b.x1 + dx, x2: b.x2 + dx, y1: b.y1 + dy, y2: b.y2 + dy });

// Edge labels sit at the middle of their edge; edges that share a run would stack them. Place them one by one
// (surest first), each at the first offset along the edge's cross direction where it overlaps neither a card nor an
// earlier label. Runs after a layout settles and after a card is dragged.
function spreadEdgeLabels(cy) {
  const labelled = cy.edges().filter((e) => e.data("label"));
  if (labelled.empty()) return;
  cy.batch(() => labelled.style({ "text-margin-x": 0, "text-margin-y": 0 }));
  const placed = cy.nodes().map((n) => n.boundingBox({ includeLabels: false }));
  const order = labelled.sort((a, b) => (a.data("certainty") === "possible") - (b.data("certainty") === "possible"));
  const moves = [];
  for (const edge of order) {
    const base = edge.boundingBox({ includeNodes: false, includeEdges: false, includeLabels: true, includeMainLabels: true, includeSourceLabels: false, includeTargetLabels: false });
    if (!Number.isFinite(base.w) || base.w === 0) continue;
    const vertical = Math.abs(edge.target().position("x") - edge.source().position("x")) < base.w / 2;
    const step = (vertical ? base.w : base.h) + LABEL_GAP_PX;
    let chosen = { dx: 0, dy: 0 };
    for (let i = 0; i <= LABEL_TRIES; i++) {
      const k = Math.ceil(i / 2) * (i % 2 ? -1 : 1);
      const offset = vertical ? { dx: k * step, dy: 0 } : { dx: 0, dy: k * step };
      const box = shiftBox(base, offset.dx, offset.dy);
      if (!placed.some((p) => boxesOverlap(box, p))) {
        chosen = offset;
        break;
      }
    }
    placed.push(shiftBox(base, chosen.dx, chosen.dy));
    if (chosen.dx || chosen.dy) moves.push([edge, chosen]);
  }
  cy.batch(() => {
    for (const [edge, { dx, dy }] of moves) edge.style({ "text-margin-x": dx, "text-margin-y": dy });
  });
}

// Spread labels once the (possibly animated) layout has settled, and again after a drag.
function cardLabelsFollowLayout(cy, animated) {
  if (animated) cy.one("layoutstop", () => spreadEdgeLabels(cy));
  else spreadEdgeLabels(cy);
  cy.on("dragfree", "node", () => spreadEdgeLabels(cy));
}

// ---- initial view

const VIEW_ZOOM = { min: 0.85, max: 1.25, padding: 24 };

// Fit the graph, but keep it readable: never smaller than VIEW_ZOOM.min (a graph that does not fit then starts at
// its top-left, the root, and is panned from there) and never blown up past VIEW_ZOOM.max (a graph of two cards).
function cardInitialView(cy) {
  cy.fit(undefined, VIEW_ZOOM.padding);
  const zoom = cy.zoom();
  if (zoom >= VIEW_ZOOM.min && zoom <= VIEW_ZOOM.max) return;
  const box = cy.elements().boundingBox();
  if (zoom > VIEW_ZOOM.max) {
    cy.zoom({ level: VIEW_ZOOM.max, position: { x: (box.x1 + box.x2) / 2, y: (box.y1 + box.y2) / 2 } });
    cy.center();
    return;
  }
  cy.zoom(VIEW_ZOOM.min);
  cy.pan({ x: VIEW_ZOOM.padding - box.x1 * VIEW_ZOOM.min, y: VIEW_ZOOM.padding - box.y1 * VIEW_ZOOM.min });
}
