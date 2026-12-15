// Graph node card editor (form schema, field values, save/discard). Split from app.js along the section seams; loaded after graph.js, shares its globals.
// ---- Floating node card (#graphnode) — details + edit IN the graph ----
// Absolute card in #graphview, anchored at the clicked node (renderedPosition),
// follows on pan/zoom. Edits the draft (dry-run); save writes the spec.
// Card kinds → the node color family (CSS `[data-kind]` on #graphnode) and the badge in the header. Template and
// generated nodes (tstep, gloop) share their family but are read-only.
const GN_KINDS = {
  project: { family: "project", label: () => t("graph.kind.project") },
  loop: { family: "loop", label: () => t("graph.kind.loop") },
  gloop: { family: "loop", label: () => t("graph.kind.loop"), readonly: true },
  step: { family: "step", label: () => t("graph.kind.step") },
  tstep: { family: "step", label: () => t("graph.kind.step"), readonly: true },
};

// Card header: kind badge, title (+ meta line), close button. `title`/`meta` are already HTML (callers escape
// dynamic values themselves) — do NOT escape here.
function cardHead(kind, title, meta = "") {
  const k = GN_KINDS[kind];
  const ro = k.readonly ? `<span class="gn-ro">${esc(t("graph.readonly"))}</span>` : "";
  return `<div class="graphnode-head">
    <span class="gn-kind">${esc(k.label())}</span>
    <div class="gn-titles"><b id="graphnode-title">${title}</b>${meta ? `<span class="gn-meta">${meta}</span>` : ""}</div>
    ${ro}
    <button class="ghost gn-close" id="gn-close" title="${esc(t("graph.cardClose"))}" aria-label="${esc(t("graph.cardClose"))}" data-act="close-card">✕</button>
  </div>`;
}

// Card footer: dirty state, errors (own row above the buttons), discard + save (enabled only with changes).
function cardFoot() {
  return `<div class="graphnode-foot">
    <span class="graphnode-err" id="graphnode-err" role="alert"></span>
    <span class="graphnode-dirty" id="graphnode-dirty" aria-live="polite"></span>
    <button class="ghost" id="gn-discard" title="${esc(t("graph.discardTitle"))}" data-act="graph-discard">${esc(t("graph.discard"))}</button>
    <button class="run" id="gn-save" title="${esc(t("graph.saveTitle"))}" data-act="graph-save">${esc(t("graph.save"))}</button>
  </div>`;
}

// Open (or switch) the card: render, place next to the node, focus the first field (keyboard users start typing).
function openGraphCard(name) {
  renderGraphCard(name);
  positionGraphCard(name);
  const el = $("#graphnode");
  if (!el || el.classList.contains("hidden")) return;
  const first = el.querySelector(".graphnode-body input, .graphnode-body select, .graphnode-body textarea") || $("#gn-close");
  if (first) first.focus({ preventScroll: true });
}

function closeGraphCard() {
  const el = $("#graphnode");
  const hadFocus = el && el.contains(document.activeElement);
  if (el) { el.classList.add("hidden"); el.innerHTML = ""; }
  graphSel = null;
  graphError(""); // field errors belong to the closed card
  // Don't leave the keyboard focus on a removed element (it would fall back to <body> anyway, but explicitly).
  if (hadFocus) document.activeElement?.blur?.();
  if (state.selected) updateGraphDirtyBadge(state.selected); // show the save bar again if needed
}

// Loop definition that the card edits (step/loop card) — from draft + graphSel.
function graphCardLoop(name) {
  const draft = graphDrafts[name];
  if (!draft || !graphSel) return null;
  return draft.loops[graphSel.loop] || null;
}

// Expanded step rows of the loop card (indices) — steps start collapsed so a long chain stays scannable; the set
// belongs to one card (geOpenStepsFor = graphSel.id) and survives re-renders (type switch, add, move).
let geOpenSteps = new Set();
let geOpenStepsFor = null;

// Section heading of the card body: title, item count, optional action button on the right.
function geSection(title, count, action = "") {
  const n = count === null ? "" : `<span class="ge-count">${count}</span>`;
  return `<div class="ge-sec"><span>${esc(title)}</span>${n}${action}</div>`;
}

// Body of a project card.
function projectCardBody(draft) {
  return `${geInput("gn-description", t("graph.field.description"), `data-gn="description" value="${esc(draft.description)}" placeholder="${esc(t("graph.hint.description"))}"`)}
    ${geInput("gn-max_parallel", t("graph.field.max_parallel"), `type="number" min="1" data-gn="max_parallel" value="${esc(draft.max_parallel)}" placeholder="${esc(t("graph.hint.maxParallel"))}"`)}`;
}

// Body of an editable loop card: name/description, with: (template loops), triggers, steps, remove.
function loopCardBody(name, ldef) {
  if (geOpenStepsFor !== graphSel.id) { geOpenSteps = new Set(); geOpenStepsFor = graphSel.id; }
  const trigs = (ldef.triggers || []).map((tr, i) => geTriggerRow(tr, i)).join("");
  const steps = (ldef.steps || []).map((s, i) => geStepCard(s, i, geOpenSteps.has(i))).join("");
  // Template loops (`use:`): show inherited triggers/steps as a hint only.
  const inh = (graphInherited[name] || {})[graphSel.loop] || {};
  const tpl = esc(ldef.use || "");
  const inhList = (xs, f) => xs.map((x) => esc(String(f(x)))).join(", ") || "—";
  const ownTriggers = Array.isArray(ldef.triggers);
  const trigsEmpty = ldef.use && !ownTriggers
    ? `<div class="ge-empty">${t("graph.inheritedTriggers", { tpl, list: inhList(inh.triggers || [], (tr) => trigLabel(tr.type)) })}</div>`
    : `<div class="ge-empty">${esc(t("graph.noTriggers"))}</div>`;
  const addTrigger = `<button class="ghost ge-add" id="ge-add-trigger" data-act="card-add-trigger">${esc(t("graph.addTrigger"))}</button>`;
  const editable = loopStepsEditable(ldef);
  const addStep = editable ? `<button class="ghost ge-add" id="ge-add-step" data-act="card-add-step">${esc(t("graph.addStep"))}</button>` : "";
  const stepsBlock = editable
    ? `<div id="ge-steps">${steps || `<div class="ge-empty">${esc(t("graph.noSteps"))}</div>`}</div>`
    : `<div id="ge-steps"><div class="ge-empty">${t("graph.inheritedSteps", { tpl, list: inhList(inh.steps || [], (s) => s.name || s.type || "step") })}</div></div>`;
  // Template loops (`use:`): with: parameters editable (fields are
  // loaded asynchronously from /api/templates/<tpl>/params → renderGraphWithFields).
  const withBlock = ldef.use
    ? `${geSection(t("graph.withSection", { tpl: ldef.use }), null)}<div id="ge-with" class="ge-group">${esc(t("graph.withLoading"))}</div>`
    : "";
  const nTrig = ownTriggers ? ldef.triggers.length : (inh.triggers || []).length;
  const nSteps = editable ? (ldef.steps || []).length : (inh.steps || []).length;
  return `<div class="ge-group">
      ${geInput("gn-name", t("graph.field.name"), `data-gn="name" value="${esc(graphSel.name ?? graphSel.loop)}" required aria-required="true" autocomplete="off" spellcheck="false"`, true)}
      ${geInput("gn-description", t("graph.field.description"), `data-gn="description" value="${esc(ldef.description || "")}" placeholder="${esc(t("graph.hint.description"))}"`)}
    </div>
    ${withBlock}
    ${geSection(t("graph.triggers"), nTrig, addTrigger)}
    <div id="ge-triggers">${trigs || trigsEmpty}</div>
    ${geSection(t("graph.steps"), nSteps, addStep)}
    ${stepsBlock}
    <div class="ge-actions ge-danger">
      <button class="ghost danger" title="${esc(t("graph.removeLoopTitle"))}" data-act="card-remove-loop">${esc(t("graph.removeLoop"))}</button>
    </div>`;
}

// Body of an editable step card: type, name, the type's fields, extra keys, move/remove.
function stepCardBody(ldef, s) {
  const i = graphSel.index;
  const type = s.type || "shell";
  const fields = geSchemaFor("step", type).map((d) => geFieldHtml("step", type, d, s, i)).join("");
  const extra = geExtraHtml("step", type, s, i);
  const n = ldef.steps.length;
  return `<div class="ge-group">
      ${geControl(`ge-step-${i}-type`, t("graph.field.type"), `<select id="ge-step-${i}-type" data-ge="type" data-ge-kind="step" data-ge-idx="${i}">${geTypeOptions(GE_STEP_TYPES, type, (x) => x)}</select>`)}
      ${geInput(`ge-step-${i}-name`, t("graph.field.name"), `data-ge="name" data-ge-kind="step" data-ge-idx="${i}" value="${esc(s.name || "")}" placeholder="${esc(t("graph.namePlaceholder"))}" autocomplete="off" spellcheck="false"`)}
    </div>
    ${geSection(t("graph.params"), null)}
    <div class="ge-group">${fields}${extra}</div>
    <div class="ge-actions">
      <button class="ghost" id="gn-step-up" title="${esc(t("graph.moveUp"))}" aria-label="${esc(t("graph.moveUp"))}" data-act="card-move-step" data-dir="-1"${i === 0 ? " disabled" : ""}>↑</button>
      <button class="ghost" id="gn-step-down" title="${esc(t("graph.moveDown"))}" aria-label="${esc(t("graph.moveDown"))}" data-act="card-move-step" data-dir="1"${i === n - 1 ? " disabled" : ""}>↓</button>
      <button class="ghost danger" title="${esc(t("graph.remove"))}" data-act="card-remove-step">${esc(t("graph.removeStep"))}</button>
    </div>`;
}

// Header + body + footer of the card for graphSel ("" = node gone → close).
function graphCardHtml(name, draft) {
  const kind = graphSel.kind;
  if (kind === "project") {
    return cardHead(kind, esc(name)) + `<div class="graphnode-body">${projectCardBody(draft)}</div>` + cardFoot();
  }
  if (kind === "gloop") return generatedLoopCard(name, graphSel.loop);
  if (kind === "tstep") return readonlyStepCard(name, graphSel.loop, graphSel.index);
  const ldef = graphCardLoop(name);
  if (!ldef) return "";
  if (kind === "loop") {
    const meta = ldef.use ? esc(t("graph.usesTemplate", { tpl: ldef.use })) : "";
    return cardHead(kind, esc(graphSel.loop), meta) + `<div class="graphnode-body">${loopCardBody(name, ldef)}</div>` + cardFoot();
  }
  const s = (ldef.steps || [])[graphSel.index];
  if (kind !== "step" || !s) return "";
  const meta = esc(t("graph.stepOf", { n: graphSel.index + 1, total: ldef.steps.length, loop: graphSel.loop }));
  return cardHead(kind, esc(s.name || s.type || "step"), meta) + `<div class="graphnode-body">${stepCardBody(ldef, s)}</div>` + cardFoot();
}

// (Re-)render the card. A re-render of the SAME node (type switch, add/move/remove, discard) keeps the keyboard
// focus and the scroll position — no jumps while editing.
function renderGraphCard(name) {
  const el = $("#graphnode");
  if (!el || !graphSel) return;
  const draft = graphDrafts[name];
  if (!draft) return;
  const html = graphCardHtml(name, draft);
  if (!html) { closeGraphCard(); return; }
  const same = el.dataset.sel === graphSel.id && !el.classList.contains("hidden");
  const body = el.querySelector(".graphnode-body");
  const scroll = same && body ? body.scrollTop : 0;
  const focusId = same && el.contains(document.activeElement) ? document.activeElement.id : "";
  const kind = GN_KINDS[graphSel.kind];
  el.innerHTML = html;
  el.dataset.sel = graphSel.id;
  el.dataset.kind = kind.family;
  el.classList.toggle("readonly", !!kind.readonly);
  el.classList.remove("hidden");
  const nbody = el.querySelector(".graphnode-body");
  if (nbody) nbody.scrollTop = scroll;
  if (focusId) document.getElementById(focusId)?.focus({ preventScroll: true });
  updateGraphDirtyBadge(name);
  // Load the with: fields of the `use:` loop asynchronously (template params).
  if (graphSel.kind === "loop") {
    const ldef = graphCardLoop(name);
    if (ldef && ldef.use) void renderGraphWithFields(name);
  }
}

// with: values ↔ input text: edited as JSON literals (3, true, [1,2]);
// anything that is not JSON stays a string.
function withToText(v) {
  return typeof v === "string" ? v : JSON.stringify(v);
}
function withFromText(text) {
  const s = text.trim();
  if (s === "") return undefined;
  try {
    return JSON.parse(s);
  } catch (e) {
    return text;
  }
}

// Load the template parameters (with:) of a `use:` loop (cached) and render them
// as edit fields in the loop card. Default = template default;
// a `null` default = required field (marked with *).
async function renderGraphWithFields(name) {
  const ldef = graphCardLoop(name);
  if (!ldef || !ldef.use) return;
  const tpl = ldef.use;
  // Cache per project+template (project-local templates take precedence);
  // errors (null = with: not editable) are not cached.
  const ckey = `${name}/${tpl}`;
  let params = graphTplParams[ckey];
  if (params === undefined) {
    try {
      const data = await api(`/api/templates/${encodeURIComponent(tpl)}/params?project=${encodeURIComponent(name)}`);
      params = graphTplParams[ckey] = data.params || {};
    } catch (e) {
      params = null;
    }
  }
  // Card closed/changed in the meantime → don't render anymore.
  const cur = graphCardLoop(name);
  const box = $("#ge-with");
  if (!cur || cur.use !== tpl || !box) return;
  if (params === null) {
    box.innerHTML = `<div class="ge-empty">${esc(t("graph.withUnknown", { tpl }))}</div>`;
    return;
  }
  const keys = Object.keys(params);
  if (!keys.length) {
    box.innerHTML = `<div class="ge-empty">${esc(t("graph.withNone"))}</div>`;
    return;
  }
  const withVals = cur.with || {};
  box.innerHTML = keys
    .map((k) => {
      const val = withVals[k] !== undefined ? withVals[k] : params[k] ?? "";
      const req = params[k] === null;
      const id = `ge-with-${geIdPart(k)}`;
      const attrs = `data-gw="${esc(k)}" value="${esc(withToText(val))}"${req ? ` required aria-required="true" placeholder="${esc(t("graph.hint.required"))}"` : ""} spellcheck="false"`;
      return geInput(id, k, attrs, !!req);
    })
    .join("");
}

// ---- Read-only cards: generated loops (e.g. `relay:`) and their/template steps ----
// Value for display: strings literal (prompts, cmd), everything else as JSON.
function roValue(v) {
  return typeof v === "string" ? v : JSON.stringify(v, null, 2);
}

function roFields(obj, skip) {
  return Object.entries(obj || {})
    .filter(([k]) => !skip.includes(k))
    .map(([k, v]) => roField(esc(k), v))
    .join("");
}

// One read-only label/value row (`label` is HTML).
function roField(label, value) {
  return `<div class="ge-field"><span class="ge-label">${label}</span><pre class="ge-ro">${esc(roValue(value))}</pre></div>`;
}

function roSourceNote(name, loop) {
  const generated = loop in (graphGenerated[name] || {});
  const use = ((graphDrafts[name] || { loops: {} }).loops[loop] || {}).use;
  const src = generated ? t("graph.roGenerated") : t("graph.roTemplate", { use: `<b>${esc(use || "?")}</b>` });
  return `<div class="ge-note">${t("graph.roNote", { src })}</div>`;
}

function generatedLoopCard(name, loop) {
  const gdef = (graphGenerated[name] || {})[loop];
  if (!gdef) return "";
  const trigs = gdef.triggers.map((tr) => roField(esc(trigLabel(tr.type)), Object.fromEntries(Object.entries(tr).filter(([k]) => k !== "type")))).join("");
  const steps = gdef.steps.map((st, i) => roField(`${i + 1}. ${esc(st.name || st.type || "step")}`, st.type || "")).join("");
  return cardHead("gloop", esc(loop)) + `
    <div class="graphnode-body">
      ${roSourceNote(name, loop)}
      ${gdef.description ? `<div class="ge-group">${roField(esc(t("graph.field.description")), gdef.description)}</div>` : ""}
      ${geSection(t("graph.triggers"), gdef.triggers.length)}
      <div class="ge-group">${trigs || `<div class="ge-empty">${esc(t("graph.noTriggers"))}</div>`}</div>
      ${geSection(t("graph.steps"), gdef.steps.length)}
      <div class="ge-group">${steps || `<div class="ge-empty">${esc(t("graph.noSteps"))}</div>`}</div>
    </div>`;
}

function readonlyStepCard(name, loop, index) {
  const steps = ((graphInherited[name] || {})[loop] || {}).steps || [];
  const st = steps[index];
  if (!st) return "";
  const meta = esc(t("graph.stepOf", { n: index + 1, total: steps.length, loop }));
  return cardHead("tstep", esc(st.name || st.type || "step"), meta) + `
    <div class="graphnode-body">
      ${roSourceNote(name, loop)}
      <div class="ge-group">${roField(esc(t("graph.field.type")), st.type || "shell")}${roFields(st, ["name", "type"])}</div>
    </div>`;
}

// Place the card next to the node, never over it when there is room: right of the node, else left, below, above
// (the first side where the card fits the canvas), clamped into the canvas along the other axis. Without a fitting
// side it sits on the right, clamped (may cover the node on a tiny canvas).
const GN_PLACE = { gap: 14, margin: 8 };
function positionGraphCard(name) {
  const el = $("#graphnode");
  const view = $("#graphview");
  const canvas = $("#graphcanvas");
  const cy = canvas && canvas._cy;
  if (!el || !view || !cy || !graphSel || graphSel.project !== name) return;
  const node = cy.getElementById(graphSel.id);
  if (!node || node.empty() || node.removed()) return;
  const bb = node.renderedBoundingBox({ includeLabels: false, includeOverlays: false });
  const { gap, margin: m } = GN_PLACE;
  const w = el.offsetWidth || 380;
  const h = el.offsetHeight || 200;
  const vw = view.clientWidth;
  const vh = view.clientHeight;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(v, hi));
  const cy0 = clamp(bb.y1 - 8, m, vh - h - m); // side placement: top edge near the node's top
  const cx0 = clamp(bb.x1, m, vw - w - m); // above/below: left edge at the node's left
  const sides = [
    { x: bb.x2 + gap, y: cy0, ok: bb.x2 + gap + w <= vw - m },
    { x: bb.x1 - gap - w, y: cy0, ok: bb.x1 - gap - w >= m },
    { x: cx0, y: bb.y2 + gap, ok: bb.y2 + gap + h <= vh - m },
    { x: cx0, y: bb.y1 - gap - h, ok: bb.y1 - gap - h >= m },
  ];
  const at = sides.find((p) => p.ok) || { x: clamp(bb.x2 + gap, m, vw - w - m), y: cy0 };
  el.style.left = `${Math.max(m, at.x)}px`;
  el.style.top = `${Math.max(m, at.y)}px`;
}

// A loop rename typed into the loop card (applied to the draft key only on save).
function pendingRename() {
  return graphSel && graphSel.kind === "loop" && graphSel.name && graphSel.name !== graphSel.loop ? graphSel.name : "";
}

// Show the dirty state: badge + enabled save/discard in the card resp. save bar in the graph. The
// bar appears only with a closed card (that one has its own save/discard
// in the footer; so the two never overlap) — otherwise after
// "✕ remove loop" (which closes the card) there would be no way left to save.
function updateGraphDirtyBadge(name) {
  const draftChanged = draftDirty(name);
  // An edit the draft could not take (invalid field) counts too: save then points at it, discard resets it.
  const dirty = draftChanged || !!pendingRename() || !!$("#graphnode [aria-invalid='true']");
  const card = $("#graphnode");
  const cardOpen = card && !card.classList.contains("hidden");
  if (card) card.classList.toggle("dirty", !!cardOpen && dirty);
  const badge = $("#graphnode-dirty");
  if (badge) badge.textContent = dirty ? t("graph.dirtyShort") : "";
  for (const id of ["#gn-save", "#gn-discard"]) {
    const b = $(id);
    if (b) b.disabled = !dirty;
  }
  const bar = $("#graphbar");
  if (bar) bar.classList.toggle("hidden", !draftChanged || cardOpen);
}

// Show draft-editor errors in the card AND the save bar ("" = clear).
function graphError(msg) {
  for (const id of ["#graphnode-err", "#graphbar-err"]) {
    const el = $(id);
    if (el) el.textContent = msg;
  }
}

// Mark a card field invalid (red, message as tooltip + in the footer) or valid again; the footer error clears once
// no field of the card is invalid anymore.
function geFieldError(el, msg) {
  if (msg) {
    el.setAttribute("aria-invalid", "true");
    el.title = msg;
    graphError(msg);
    return;
  }
  if (el.getAttribute("aria-invalid") !== "true") return;
  el.removeAttribute("aria-invalid");
  el.removeAttribute("title");
  if (!$("#graphnode [aria-invalid='true']")) graphError("");
}

// Project/loop fields (data-gn).
function graphNodeInputGn(name, draft, el) {
  const key = el.dataset.gn;
  if (graphSel.kind === "project") {
    if (key === "description") draft.description = el.value;
    else if (key === "max_parallel") draft.max_parallel = el.value === "" ? "" : parseInt(el.value, 10);
    return;
  }
  const ldef = graphSel.kind === "loop" ? graphCardLoop(name) : null;
  if (!ldef) return;
  if (key === "description") ldef.description = el.value;
  // Name: only remember it (graphSel.name); the draft key is only renamed on save
  // (no re-render per keystroke → focus/cursor stays). Checked live: not empty, not taken.
  else if (key === "name") {
    const nn = el.value.trim();
    graphSel.name = nn;
    if (!nn) geFieldError(el, t("graph.nameRequired"));
    else if (nn !== graphSel.loop && draft.loops[nn]) geFieldError(el, t("graph.loopExists", { name: nn }));
    else geFieldError(el, "");
  }
}

// Template parameters (with:) of a `use:` loop (data-gw).
function graphNodeInputGw(name, el) {
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  const key = el.dataset.gw;
  ldef.with = ldef.with || {};
  const parsed = withFromText(el.value);
  // Empty → remove the key (template default applies / required field stays missing).
  if (parsed === undefined) delete ldef.with[key];
  else ldef.with[key] = parsed;
  if (!Object.keys(ldef.with).length) delete ldef.with;
}

// Step/trigger fields (data-ge). Returns false if the card was re-rendered (type switch).
function graphNodeInputGe(name, el) {
  const loop = graphCardLoop(name);
  if (!loop) return true;
  const key = el.dataset.ge;
  const kind = el.dataset.geKind;
  const idx = parseInt(el.dataset.geIdx, 10);
  const obj = ((kind === "step" ? loop.steps : loop.triggers) || [])[idx];
  if (!obj) return true;
  // Type switch (step/trigger): the schema changes → re-render (values stay).
  if (key === "type") {
    obj.type = el.value;
    renderGraphCard(name);
    return false;
  }
  if (key === "name") { obj.name = el.value; return true; }
  if (key === "__extra__") {
    const txt = el.value.trim();
    if (txt === "") return true;
    let parsed;
    try { parsed = JSON.parse(txt); } catch (err) { geFieldError(el, t("graph.extraError", { error: err.message })); return true; }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) { geFieldError(el, t("graph.extraNotObject")); return true; }
    geFieldError(el, "");
    const schemaKeys = new Set(geSchemaFor(kind, obj.type).map((d) => d[0]));
    for (const k of Object.keys(obj)) if (!schemaKeys.has(k) && k !== "type" && k !== "name") delete obj[k];
    Object.assign(obj, parsed);
    return true;
  }
  const def = geSchemaFor(kind, obj.type).find((d) => d[0] === key);
  if (!def) return true;
  try {
    geSetField(obj, key, def, geReadField(el, def));
    geFieldError(el, "");
  } catch (err) {
    geFieldError(el, t("graph.fieldError", { key, error: err.message }));
  }
  return true;
}

// Delegated input handler of the card: field change → draft update (dry-run), without re-rendering the card
// (except a type switch), so the focused field keeps focus and cursor.
function graphNodeInput(e) {
  const el = e.target;
  const name = state.selected;
  const draft = graphDrafts[name];
  if (!draft || !graphSel) return;
  if (el.dataset.gn !== undefined) graphNodeInputGn(name, draft, el);
  else if (el.dataset.gw !== undefined) graphNodeInputGw(name, el);
  else if (el.dataset.ge === undefined || !graphNodeInputGe(name, el)) return;
  updateGraphDirtyBadge(name);
}

// Keyboard of the graph view (document keydown, after the modal panels): Esc closes the context menu, then the
// card; Ctrl/⌘+Enter in the card saves.
function onGraphKey(e) {
  if (!state.graphOpen) return;
  const card = $("#graphnode");
  const cardOpen = card && !card.classList.contains("hidden");
  if (e.key === "Escape") {
    const menu = $("#graphctx");
    if (menu && !menu.classList.contains("hidden")) hideGraphCtx();
    else if (cardOpen) closeGraphCard();
    else return;
    e.preventDefault();
  } else if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && cardOpen && card.contains(e.target)) {
    e.preventDefault();
    const save = $("#gn-save");
    if (save && !save.disabled) void graphDraftSave();
  }
}

// ---- Structural actions of the card (add/move/remove) — edit the draft ----
function graphCardAddStep() {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !loopStepsEditable(ldef)) return;
  const steps = loopList(ldef, "steps");
  steps.push({ type: "shell", name: "new-step", cmd: "echo TODO" });
  geOpenSteps.add(steps.length - 1); // the new step opens, its name field takes the focus
  renderGraphCard(name);
  renderGraph(name);
  geFocus(`ge-step-${steps.length - 1}-name`, true);
}

// Focus (and optionally select) a card control by id, scrolling it into the card body's view.
function geFocus(id, select = false) {
  const el = document.getElementById(id);
  if (!el) return;
  el.focus({ preventScroll: true });
  el.scrollIntoView({ block: "nearest" });
  if (select && el.select) el.select();
}

function graphCardAddTrigger() {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  loopList(ldef, "triggers").push({ type: "manual" });
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardMoveStep(dir) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  const i = graphSel.index;
  const j = i + dir;
  if (!Array.isArray(ldef.steps) || j < 0 || j >= ldef.steps.length) return;
  const tmp = ldef.steps[i];
  ldef.steps[i] = ldef.steps[j];
  ldef.steps[j] = tmp;
  graphSel.index = j;
  graphSel.id = `step:${name}:${graphSel.loop}:${j}`;
  const card = $("#graphnode");
  if (card) card.dataset.sel = graphSel.id; // same card, new index: keep focus and scroll
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardRemoveStep() {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !Array.isArray(ldef.steps)) return;
  ldef.steps.splice(graphSel.index, 1);
  pruneEmptyList(ldef, "steps");
  closeGraphCard();
  renderGraph(name);
}

// Remove a loop from the draft (dry-run — only effective with save, discard
// brings it back). The drill-down into the loop is reset along with it.
function graphCardRemoveLoop() {
  const name = state.selected;
  const draft = graphDrafts[name];
  if (!draft || !graphSel || graphSel.kind !== "loop") return;
  delete draft.loops[graphSel.loop];
  if (graphDrill && graphDrill.project === name && graphDrill.loop === graphSel.loop) graphDrill = null;
  closeGraphCard();
  renderGraph(name);
}

// ---- Save / discard (the single commit point of the draft editor) ----
// Diff draft vs. last save state → only changed loops + deleted names +
// changed top-level fields. This way a save doesn't overwrite foreign,
// interim changes to other loops (in addition to the optimistic lock via
// base_hash), and untouched fields stay out of the payload.
function draftDelta(name) {
  const draft = graphDrafts[name];
  const saved = graphSaved[name] ? JSON.parse(graphSaved[name]) : { loops: {}, description: "", max_parallel: "" };
  const loops = {};
  const remove_loops = [];
  for (const [ln, ldef] of Object.entries(draft.loops)) {
    if (JSON.stringify(ldef) !== JSON.stringify(saved.loops[ln])) loops[ln] = ldef;
  }
  for (const ln of Object.keys(saved.loops)) {
    if (!(ln in draft.loops)) remove_loops.push(ln);
  }
  const delta = { loops, remove_loops };
  if (draft.description !== (saved.description ?? "")) delta.description = draft.description;
  if (draft.max_parallel !== (saved.max_parallel ?? "")) delta.max_parallel = draft.max_parallel;
  return delta;
}

// Save: PUT the changed loops + deleted names + top-level fields as a spec update
// (base_hash = optimistic lock). The server merges per loop.
async function graphDraftSave() {
  const name = state.selected;
  const draft = graphDrafts[name];
  if (!draft) return;
  // A field the draft could not take (invalid JSON, taken name) would be lost silently → fix it first.
  const bad = $("#graphnode [aria-invalid='true']");
  if (bad) {
    graphError(bad.title || t("graph.invalidFields"));
    bad.focus();
    return;
  }
  graphError("");
  // Rename a loop (name field of the loop card) → switch the draft key only now.
  if (graphSel && graphSel.kind === "loop" && graphSel.name && graphSel.name !== graphSel.loop) {
    const nn = graphSel.name;
    if (draft.loops[nn]) { graphError(t("graph.loopExists", { name: nn })); return; }
    draft.loops[nn] = draft.loops[graphSel.loop];
    delete draft.loops[graphSel.loop];
    const inh = graphInherited[name];
    if (inh && inh[graphSel.loop]) { inh[nn] = inh[graphSel.loop]; delete inh[graphSel.loop]; }
    graphSel.loop = nn;
    graphSel.id = `loop:${name}:${nn}`;
    if (graphDrill && graphDrill.project === name) graphDrill.loop = nn;
  }
  // Validation: every loop needs at least one step — except template loops
  // (`use:`) without own steps, whose steps come from the template.
  for (const [ln, ldef] of Object.entries(draft.loops)) {
    if (loopStepsEditable(ldef) && !(ldef.steps || []).length) { graphError(t("graph.loopNeedsStep", { name: ln })); return; }
  }
  const delta = draftDelta(name);
  const body = { loops: delta.loops };
  // Send top-level fields only if they changed — otherwise e.g.
  // `description: ''` would be written into specs that had no description.
  if (delta.description !== undefined) body.description = delta.description;
  if (delta.max_parallel !== "" && delta.max_parallel != null) body.max_parallel = delta.max_parallel;
  if (delta.remove_loops.length) body.remove_loops = delta.remove_loops;
  if (graphBaseHash[name]) body.base_hash = graphBaseHash[name];
  try {
    const resp = await api(`/api/projects/${encodeURIComponent(name)}/spec`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    graphBaseHash[name] = (resp.spec && resp.spec._hash) || graphBaseHash[name];
  } catch (e) {
    if (e.status === 409) {
      // External change since draft load → draft outdated, reload it.
      delete graphDrafts[name];
      graphError(t("graph.specChanged"));
      await loadGraph(name);
    } else {
      graphError(e.message);
    }
    return;
  }
  graphSaved[name] = JSON.stringify(draft);
  delete graphInherited[name]; // reload the template expansion (loadGraph on re-render)
  // Invalidate all caches of the project (loopSpecCache is keyed per project/loop,
  // specCache per project) — the old no-op `name + "/"` never hit.
  for (const k of Object.keys(loopSpecCache)) if (k.startsWith(name + "/")) delete loopSpecCache[k];
  delete specCache[name];
  // refresh(force) re-renders the detail view; renderDetail calls loadGraph.
  await refresh({ force: true });
  closeGraphCard();
}

// Discard: reset the draft to the last save state.
function graphDraftDiscard() {
  const name = state.selected;
  if (graphSaved[name] == null) return;
  graphDrafts[name] = JSON.parse(graphSaved[name]);
  if (graphSel) graphSel.name = undefined; // discard a pending loop rename as well
  graphError("");
  renderGraphCard(name);
  renderGraph(name);
}

// Context menu (right-click): run + stateButtons + "✎ edit" (opens the card).
// State buttons in the menu close it before the status switch (onGraphCtxClick).
function showGraphCtx(x, y, node) {
  const menu = $("#graphctx");
  const name = state.selected;
  const p = state.projects.find((x) => x.name === name);
  if (!menu || !p) return;
  const kind = node.data("kind");
  const id = node.data("id");
  let html = "";
  if (isLoopKind(kind)) {
    const loop = loopNameFromId(name, id);
    const l = (p.loops || []).find((x) => x.name === loop);
    html = (l && l.effective_state === "disabled"
      ? `<button class="ghost" disabled title="${esc(t("graph.ctxRunDisabled"))}">${esc(t("detail.run"))}</button>`
      : `<button class="ghost" data-act="ctx-run">${esc(t("detail.run"))}</button>`)
      + stateButtons(name, loop, l && l.state)
      // Generated loops: details only (the source is e.g. the `relay:` block in the YAML).
      + (kind === "loop"
        ? `<button class="ghost" data-act="ctx-edit">${esc(t("graph.edit"))}</button>`
        : `<button class="ghost" data-act="ctx-edit">${esc(t("graph.details"))}</button>`);
  } else if (kind === "tstep") {
    html = `<button class="ghost" data-act="ctx-edit">${esc(t("graph.details"))}</button>`;
  } else if (kind === "step") {
    html = `<button class="ghost" data-act="ctx-edit">${esc(t("graph.edit"))}</button>`;
  } else if (kind === "project") {
    html = stateButtons(name, null, p.state) + `<button class="ghost" data-act="ctx-edit">${esc(t("graph.edit"))}</button>`;
  }
  if (!html) { hideGraphCtx(); return; }
  graphCtxTarget = { kind, id };
  menu.innerHTML = html;
  menu.classList.remove("hidden");
  const r = menu.getBoundingClientRect();
  menu.style.left = `${Math.max(4, Math.min(x, innerWidth - r.width - 8))}px`;
  menu.style.top = `${Math.max(4, Math.min(y, innerHeight - r.height - 8))}px`;
  if (graphCtxClose) document.removeEventListener("pointerdown", graphCtxClose);
  graphCtxClose = (e) => { if (!menu.contains(e.target)) hideGraphCtx(); };
  document.addEventListener("pointerdown", graphCtxClose);
}

function hideGraphCtx() {
  const menu = $("#graphctx");
  if (menu) menu.classList.add("hidden");
  if (graphCtxClose) { document.removeEventListener("pointerdown", graphCtxClose); graphCtxClose = null; }
  graphCtxTarget = null;
}

function graphCtxRun() {
  const t = graphCtxTarget;
  hideGraphCtx();
  if (t && isLoopKind(t.kind)) void startRun(state.selected, loopNameFromId(state.selected, t.id));
}

// "✎ edit" → open the floating card for the node.
function graphCtxEdit() {
  const t = graphCtxTarget;
  hideGraphCtx();
  if (!t) return;
  const name = state.selected;
  if (isLoopKind(t.kind)) {
    graphSel = { project: name, kind: t.kind, id: t.id, loop: loopNameFromId(name, t.id) };
    openGraphCard(name);
  } else if (t.kind === "step" || t.kind === "tstep") {
    const info = stepInfoFromId(name, t.id);
    graphSel = { project: name, kind: t.kind, id: t.id, loop: info.loop, index: info.index };
    openGraphCard(name);
  } else if (t.kind === "project") {
    graphSel = { project: name, kind: "project", id: t.id };
    openGraphCard(name);
  }
}

// ---- Form schema (step/trigger type → fields) — as in the YAML spec ----
// Field definition: [key, hint, type, opts?] — the label is the YAML key; hint = id of a `graph.hint.*` text
// (placeholder or checkbox caption, "" = none). Types:
//   text  single line · area  multi line · num  integer · float  decimal
//   bool  checkbox · sel   select (opts.options) · list  comma list
//   json  JSON-Textarea
// Absence = field not set (deleted on save). bool with
// opts.default: checkbox state = value (or default); to default → deleted.
const GE_FIELD = { text: "text", area: "area", num: "num", float: "float", bool: "bool", sel: "sel", list: "list", json: "json" };
const GE_STEP_TYPES = ["shell", "git", "pr", "agent", "report", "http", "llm", "notify", "state", "verify", "review", "pr_review", "pr_merge", "issue", "human_gate"];
const GE_TRIGGER_TYPES = ["manual", "cron", "on_file", "on_issue", "on_pr", "on_webhook"];

// reconcile (on_pr): true/false/"head" — as a select with conversion.
const GE_RECONCILE_TO_STORED = (v) => (v === "" ? undefined : v === "true" ? true : v === "false" ? false : v);
const GE_RECONCILE_TO_DISPLAY = (v) => (v === true ? "true" : v === false ? "false" : v == null ? "" : String(v));

const GE_STEP_SCHEMAS = {
  shell: [
    ["cmd", "", GE_FIELD.area, { required: true }],
    ["workdir", "", GE_FIELD.text],
    ["env", "jsonEnv", GE_FIELD.json],
    ["timeout", "seconds", GE_FIELD.num],
    ["failure_kind", "", GE_FIELD.sel, { options: ["transient", "environment", "outcome", "interrupted"] }],
  ],
  git: [
    ["fetch", "", GE_FIELD.bool],
    ["branch", "", GE_FIELD.text],
    ["track", "", GE_FIELD.bool, { default: true }],
    ["commit", "jsonCommit", GE_FIELD.json],
    ["push", "", GE_FIELD.bool],
    ["protected", "list", GE_FIELD.list],
  ],
  pr: [
    ["repo", "ownerName", GE_FIELD.text, { required: true }],
    ["base", "", GE_FIELD.text],
    ["head", "", GE_FIELD.text],
    ["title", "", GE_FIELD.text],
    ["body", "", GE_FIELD.area],
    ["labels", "list", GE_FIELD.list],
  ],
  agent: [
    ["prompt", "", GE_FIELD.area],
    ["prompt_file", "", GE_FIELD.text],
    ["backend", "", GE_FIELD.text],
    ["model", "", GE_FIELD.text],
    ["endpoint", "", GE_FIELD.text],
    ["github_identity", "", GE_FIELD.text],
    ["workdir", "", GE_FIELD.text],
    ["timeout", "seconds", GE_FIELD.num],
    ["retries", "", GE_FIELD.num],
    ["permissions", "json", GE_FIELD.json],
  ],
  report: [
    ["text", "", GE_FIELD.area],
    ["write", "path", GE_FIELD.text],
  ],
  http: [
    ["url", "", GE_FIELD.text, { required: true }],
    ["method", "", GE_FIELD.sel, { options: ["GET", "POST", "PUT", "PATCH", "DELETE"] }],
    ["headers", "json", GE_FIELD.json],
    ["body", "", GE_FIELD.area],
    ["expect", "httpStatus", GE_FIELD.num],
    ["timeout", "seconds", GE_FIELD.num],
    ["emit", "", GE_FIELD.bool],
  ],
  llm: [
    ["prompt", "", GE_FIELD.area, { required: true }],
    ["system", "", GE_FIELD.area],
    ["model", "", GE_FIELD.text],
    ["provider", "", GE_FIELD.text],
    ["temperature", "", GE_FIELD.float],
    ["max_tokens", "", GE_FIELD.num],
    ["schema", "json", GE_FIELD.json],
    ["untrusted", "", GE_FIELD.bool],
    ["timeout", "seconds", GE_FIELD.num],
  ],
  notify: [
    ["message", "", GE_FIELD.area],
    ["slack", "json", GE_FIELD.json],
    ["webhooks", "json", GE_FIELD.json],
  ],
  state: [
    ["action", "", GE_FIELD.sel, { options: ["get", "set", "add"], required: true }],
    ["key", "", GE_FIELD.text, { required: true }],
    ["value", "", GE_FIELD.text],
    ["file", "", GE_FIELD.text],
  ],
  verify: [
    ["checks", "jsonSteps", GE_FIELD.json],
  ],
  review: [
    ["model", "", GE_FIELD.text, { required: true }],
    ["backend", "", GE_FIELD.text],
    ["target", "", GE_FIELD.text],
    ["prompt_file", "", GE_FIELD.text],
  ],
  pr_review: [
    ["repo", "ownerName", GE_FIELD.text, { required: true }],
    ["pr", "", GE_FIELD.text],
    ["model", "", GE_FIELD.text, { required: true }],
    ["backend", "", GE_FIELD.text],
    ["fix_backend", "", GE_FIELD.text],
    ["fix_model", "", GE_FIELD.text],
    ["fix_commit", "", GE_FIELD.bool],
    ["max_rounds", "", GE_FIELD.num],
    ["max_findings", "", GE_FIELD.num],
    ["protected", "list", GE_FIELD.list],
  ],
  pr_merge: [
    ["repo", "ownerName", GE_FIELD.text, { required: true }],
    ["pr", "", GE_FIELD.text],
    ["method", "", GE_FIELD.sel, { options: ["squash", "merge", "rebase"] }],
  ],
  issue: [
    ["repo", "ownerName", GE_FIELD.text],
    ["number", "", GE_FIELD.text],
    ["action", "", GE_FIELD.text],
    ["labels", "list", GE_FIELD.list],
    ["remove_labels", "list", GE_FIELD.list],
    ["inherit_labels", "", GE_FIELD.bool],
    ["limit", "", GE_FIELD.num],
    ["only_if", "", GE_FIELD.text],
    ["append", "", GE_FIELD.area],
    ["skip_if_empty", "", GE_FIELD.bool],
    ["emit", "", GE_FIELD.bool],
  ],
  human_gate: [
    ["repo", "", GE_FIELD.text],
    ["keywords", "list", GE_FIELD.list],
    ["adr_paths", "list", GE_FIELD.list],
    ["max_files", "", GE_FIELD.num],
    ["max_lines", "", GE_FIELD.num],
    ["llm", "", GE_FIELD.bool],
  ],
};

// Fields that apply to EVERY step (approval + gate) — appended to the type schema.
const GE_STEP_COMMON = [
  ["gate", "gate", GE_FIELD.bool, { default: true }],
  ["approval", "approval", GE_FIELD.bool],
  ["approval_reason", "", GE_FIELD.text],
  ["approval_when", "jsonApprovalWhen", GE_FIELD.json],
];

const GE_TRIGGER_SCHEMAS = {
  manual: [],
  cron: [["cron", "cron", GE_FIELD.text, { required: true }]],
  on_file: [
    ["glob", "", GE_FIELD.text],
    ["debounce", "seconds", GE_FIELD.num],
  ],
  on_issue: [
    ["repo", "ownerName", GE_FIELD.text],
    ["labels", "list", GE_FIELD.list],
    ["priority_labels", "list", GE_FIELD.list],
    ["poll", "seconds", GE_FIELD.num],
    ["reconcile", "", GE_FIELD.bool],
    ["skip_blocked", "", GE_FIELD.bool],
    ["max_per_poll", "", GE_FIELD.num],
  ],
  on_pr: [
    ["repo", "ownerName", GE_FIELD.text],
    ["labels", "list", GE_FIELD.list],
    ["states", "list", GE_FIELD.list],
    ["poll", "seconds", GE_FIELD.num],
    ["reconcile", "", GE_FIELD.sel, { options: ["", "true", "false", "head"], toStored: GE_RECONCILE_TO_STORED, toDisplay: GE_RECONCILE_TO_DISPLAY }],
  ],
  on_webhook: [
    ["secret_env", "", GE_FIELD.text, { required: true }],
    ["map", "json", GE_FIELD.json],
  ],
};

function geSchemaFor(kind, type) {
  const base = kind === "step" ? (GE_STEP_SCHEMAS[type] || []) : (GE_TRIGGER_SCHEMAS[type] || []);
  return kind === "step" ? base.concat(GE_STEP_COMMON) : base;
}

// Safe id fragment of a key (field ids must be unique in the card and valid in selectors).
function geIdPart(key) {
  return String(key).replace(/[^\w-]/g, "_");
}

// One labelled row of the card: label (linked to the control by id) + control HTML. `required` adds the marker.
function geControl(id, label, control, required = false) {
  const req = required ? `<i class="ge-req" aria-hidden="true">*</i>` : "";
  return `<div class="ge-field"><label class="ge-label" for="${id}">${esc(label)}${req}</label>${control}</div>`;
}

// A labelled single-line input (`attrs` are the input's attributes, already escaped).
function geInput(id, label, attrs, required = false) {
  return geControl(id, label, `<input id="${id}" ${attrs}>`, required);
}

// <option>s of a type select (`label` maps a type to its display name).
function geTypeOptions(types, cur, label) {
  return types.map((x) => `<option value="${esc(x)}"${x === cur ? " selected" : ""}>${esc(label(x))}</option>`).join("");
}

// Display hint of a schema field (placeholder / checkbox caption); "" = none.
function geHint(def) {
  return def[1] ? tOr(`graph.hint.${def[1]}`, def[1]) : "";
}

// The control of one schema field (input, select, textarea, checkbox with caption).
function geFieldControl(id, def, val, data) {
  const [, , ftype, opts = {}] = def;
  const hint = geHint(def);
  const ph = hint ? ` placeholder="${esc(hint)}"` : "";
  const req = opts.required ? ' data-ge-req="1" required aria-required="true"' : "";
  const attrs = `id="${id}" ${data}${req}`;
  const str = (v) => (v == null ? "" : String(v));
  if (ftype === GE_FIELD.bool) {
    const checked = (val === undefined ? (opts.default ?? false) : val) ? " checked" : "";
    return `<span class="ge-check"><input type="checkbox" ${attrs}${checked}>${hint ? `<span class="ge-hint">${esc(hint)}</span>` : ""}</span>`;
  }
  if (ftype === GE_FIELD.sel) {
    const disp = opts.toDisplay ? opts.toDisplay(val) : str(val);
    const options = ["", ...(opts.options || []).filter((o) => o !== "")]
      .map((o) => `<option value="${esc(o)}"${String(o) === String(disp) ? " selected" : ""}>${o === "" ? "—" : esc(o)}</option>`);
    return `<select ${attrs}>${options.join("")}</select>`;
  }
  if (ftype === GE_FIELD.json || ftype === GE_FIELD.area) {
    const txt = ftype === GE_FIELD.json ? (val === undefined ? "" : JSON.stringify(val, null, 2)) : str(val);
    const cls = ftype === GE_FIELD.json ? ' class="ge-code"' : "";
    return `<textarea rows="3" spellcheck="false"${cls} ${attrs}${ph}>${esc(txt)}</textarea>`;
  }
  if (ftype === GE_FIELD.num || ftype === GE_FIELD.float) {
    const step = ftype === GE_FIELD.float ? ' step="any"' : "";
    return `<input type="number"${step} ${attrs}${ph} value="${esc(str(val))}">`;
  }
  const txt = ftype === GE_FIELD.list && Array.isArray(val) ? val.join(", ") : str(val);
  return `<input ${attrs}${ph} value="${esc(txt)}" autocomplete="off" spellcheck="false">`;
}

function geFieldHtml(kind, type, def, obj, idx) {
  const key = def[0];
  const id = `ge-${kind}-${idx}-${geIdPart(key)}`;
  const data = `data-ge="${esc(key)}" data-ge-kind="${kind}" data-ge-idx="${idx}"`;
  return geControl(id, key, geFieldControl(id, def, obj[key], data), !!(def[3] && def[3].required));
}

// Non-schema fields of an object as JSON (so nothing is hidden/lost).
function geExtraHtml(kind, type, obj, idx) {
  const schemaKeys = new Set(geSchemaFor(kind, type).map((d) => d[0]));
  const skip = new Set(["type", "name", ...schemaKeys]);
  const extra = {};
  for (const [k, v] of Object.entries(obj)) if (!skip.has(k)) extra[k] = v;
  if (!Object.keys(extra).length) return "";
  const id = `ge-${kind}-${idx}-__extra__`;
  const data = `data-ge="__extra__" data-ge-kind="${kind}" data-ge-idx="${idx}"`;
  return `<div class="ge-extra">${geControl(id, t("graph.extra"), `<textarea id="${id}" rows="3" spellcheck="false" class="ge-code" ${data}>${esc(JSON.stringify(extra, null, 2))}</textarea>`)}</div>`;
}

// Icon button of a list row (move/remove/expand): title + aria-label.
function geRowButton(label, text, attrs) {
  return `<button class="ghost ge-icon" title="${esc(label)}" aria-label="${esc(label)}" ${attrs}>${text}</button>`;
}

// A step row of the loop card: toggle, number, type, name, move/remove; the fields below only when expanded.
function geStepCard(s, i, open) {
  const type = s.type || "shell";
  const n = (graphCardLoop(state.selected)?.steps || []).length;
  const body = open
    ? `<div class="ge-step-body" id="ge-step-${i}-body">${geSchemaFor("step", type).map((d) => geFieldHtml("step", type, d, s, i)).join("")}${geExtraHtml("step", type, s, i)}</div>`
    : "";
  const toggle = t(open ? "graph.collapse" : "graph.expand");
  return `<div class="ge-step${open ? " open" : ""}" data-ge-step="${i}">
    <div class="ge-step-head">
      <button class="ghost ge-icon ge-toggle" id="ge-step-${i}-toggle" title="${esc(toggle)}" aria-label="${esc(toggle)}" aria-expanded="${open}" data-act="step-toggle" data-idx="${i}">${open ? "▾" : "▸"}</button>
      <span class="ge-step-no">${i + 1}</span>
      <select id="ge-step-${i}-type" aria-label="${esc(t("graph.field.type"))}" data-ge="type" data-ge-kind="step" data-ge-idx="${i}">${geTypeOptions(GE_STEP_TYPES, type, (x) => x)}</select>
      <input id="ge-step-${i}-name" aria-label="${esc(t("graph.field.name"))}" data-ge="name" data-ge-kind="step" data-ge-idx="${i}" placeholder="${esc(t("graph.namePlaceholder"))}" value="${esc(s.name || "")}" autocomplete="off" spellcheck="false">
      <span class="ge-step-actions">
        ${geRowButton(t("graph.moveUp"), "↑", `id="ge-step-${i}-up" data-act="step-move" data-idx="${i}" data-dir="-1"${i === 0 ? " disabled" : ""}`)}
        ${geRowButton(t("graph.moveDown"), "↓", `id="ge-step-${i}-down" data-act="step-move" data-idx="${i}" data-dir="1"${i === n - 1 ? " disabled" : ""}`)}
        ${geRowButton(t("graph.remove"), "✕", `data-act="step-remove" data-idx="${i}"`)}
      </span>
    </div>
    ${body}
  </div>`;
}

function geTriggerRow(trig, i) {
  const type = trig.type || "manual";
  const fields = geSchemaFor("trigger", type).map((d) => geFieldHtml("trigger", type, d, trig, i)).join("");
  const extra = geExtraHtml("trigger", type, trig, i);
  const body = fields || extra ? `<div class="ge-trig-body">${fields}${extra}</div>` : "";
  return `<div class="ge-trig" data-ge-trig="${i}">
    <div class="ge-trig-head">
      <select id="ge-trigger-${i}-type" aria-label="${esc(t("graph.field.type"))}" data-ge="type" data-ge-kind="trigger" data-ge-idx="${i}">${geTypeOptions(GE_TRIGGER_TYPES, type, trigLabel)}</select>
      <span class="ge-step-actions">${geRowButton(t("graph.remove"), "✕", `data-act="trigger-remove" data-idx="${i}"`)}</span>
    </div>
    ${body}
  </div>`;
}

// Expand/collapse a step row of the loop card (re-render keeps focus on the toggle).
function graphCardToggleStep(i) {
  if (geOpenSteps.has(i)) geOpenSteps.delete(i);
  else geOpenSteps.add(i);
  renderGraphCard(state.selected);
}

// Structural actions inside the loop card (index-based, not graphSel). The expanded rows move with their steps.
function graphCardMoveStepInLoop(i, dir) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  const j = i + dir;
  if (!Array.isArray(ldef.steps) || j < 0 || j >= ldef.steps.length) return;
  const tmp = ldef.steps[i];
  ldef.steps[i] = ldef.steps[j];
  ldef.steps[j] = tmp;
  const oi = geOpenSteps.has(i);
  const oj = geOpenSteps.has(j);
  geOpenSteps.delete(i);
  geOpenSteps.delete(j);
  if (oi) geOpenSteps.add(j);
  if (oj) geOpenSteps.add(i);
  renderGraphCard(name);
  renderGraph(name);
  // Keep the focus on the moved step's button (or the other one once it hit the end of the chain).
  const btn = document.getElementById(`ge-step-${j}-${dir < 0 ? "up" : "down"}`);
  geFocus(btn && !btn.disabled ? btn.id : `ge-step-${j}-${dir < 0 ? "down" : "up"}`);
}

function graphCardRemoveStepInLoop(i) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !Array.isArray(ldef.steps)) return;
  ldef.steps.splice(i, 1);
  geOpenSteps = new Set([...geOpenSteps].filter((k) => k !== i).map((k) => (k > i ? k - 1 : k)));
  pruneEmptyList(ldef, "steps");
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardRemoveTriggerInLoop(i) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !Array.isArray(ldef.triggers)) return;
  ldef.triggers.splice(i, 1);
  pruneEmptyList(ldef, "triggers");
  renderGraphCard(name);
  renderGraph(name);
}

// ---- Read/write field values (draft update without re-render) ----
function geReadField(el, def) {
  const ftype = def[2];
  const opts = def[3] || {};
  if (ftype === GE_FIELD.bool) return el.checked;
  if (ftype === GE_FIELD.num) {
    const v = el.value.trim();
    return v === "" ? undefined : parseInt(v, 10);
  }
  if (ftype === GE_FIELD.float) {
    const v = el.value.trim();
    return v === "" ? undefined : parseFloat(v);
  }
  if (ftype === GE_FIELD.list) return el.value.split(",").map((x) => x.trim()).filter((x) => x);
  if (ftype === GE_FIELD.json) {
    const v = el.value.trim();
    if (v === "") return undefined;
    return JSON.parse(v); // throws on invalid JSON
  }
  if (ftype === GE_FIELD.sel) {
    const v = el.value;
    if (v === "") return undefined;
    return opts.toStored ? opts.toStored(v) : v;
  }
  const v = el.value;
  return v === "" ? undefined : v; // text / area
}

function geSetField(obj, key, def, raw) {
  const ftype = def[2];
  const opts = def[3] || {};
  if (ftype === GE_FIELD.bool) {
    const defval = opts.default ?? false;
    if (raw === defval) delete obj[key];
    else obj[key] = raw;
  } else if (raw === undefined) {
    delete obj[key];
  } else {
    obj[key] = raw;
  }
}

