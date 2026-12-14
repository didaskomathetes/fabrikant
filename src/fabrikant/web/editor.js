// Graph node card editor (form schema, field values, save/discard). Split from app.js along the section seams; loaded after graph.js, shares its globals.
// ---- Floating node card (#graphnode) — details + edit IN the graph ----
// Absolute card in #graphview, anchored at the clicked node (renderedPosition),
// follows on pan/zoom. Edits the draft (dry-run); save writes the spec.
function cardHead(title) {
  // `title` is already HTML (callers escape dynamic values themselves), e.g.
  // the step card with <span class="dim">…</span> — do NOT escape here.
  return `<div class="graphnode-head"><b>${title}</b><button class="ghost" title="${esc(t("graph.cardClose"))}" data-act="close-card">✕</button></div>`;
}

function cardFoot(name) {
  return `<div class="graphnode-foot">
    <span class="graphnode-dirty" id="graphnode-dirty"></span>
    <span class="graphnode-err" id="graphnode-err"></span>
    <button class="ghost" title="${esc(t("graph.discardTitle"))}" data-act="graph-discard">${esc(t("graph.discard"))}</button>
    <button class="run" data-act="graph-save">${esc(t("graph.save"))}</button>
  </div>`;
}

function openGraphCard(name) {
  renderGraphCard(name);
  positionGraphCard(name);
}

function closeGraphCard() {
  const el = $("#graphnode");
  if (el) { el.classList.add("hidden"); el.innerHTML = ""; }
  graphSel = null;
  if (state.selected) updateGraphDirtyBadge(state.selected); // show the save bar again if needed
}

// Loop definition that the card edits (step/loop card) — from draft + graphSel.
function graphCardLoop(name) {
  const draft = graphDrafts[name];
  if (!draft || !graphSel) return null;
  return draft.loops[graphSel.loop] || null;
}

function renderGraphCard(name) {
  const el = $("#graphnode");
  if (!el || !graphSel) return;
  const draft = graphDrafts[name];
  if (!draft) return;
  let html = "";
  if (graphSel.kind === "project") {
    html = cardHead(`✎ ${esc(name)}`) + `
      <div class="graphnode-body">
        <div class="ge-field"><label>${esc(t("graph.field.description"))}</label><input data-gn="description" value="${esc(draft.description)}"></div>
        <div class="ge-field"><label>${esc(t("graph.field.max_parallel"))}</label><input type="number" min="1" data-gn="max_parallel" value="${esc(draft.max_parallel)}"></div>
      </div>` + cardFoot(name);
  } else if (graphSel.kind === "loop") {
    const ldef = graphCardLoop(name);
    if (!ldef) { closeGraphCard(); return; }
    const trigs = (ldef.triggers || []).map((t, i) => geTriggerRow(t, i)).join("");
    const steps = (ldef.steps || []).map((s, i) => geStepCard(s, i)).join("");
    // Template loops (`use:`): show inherited triggers/steps as a hint only.
    const inh = (graphInherited[name] || {})[graphSel.loop] || {};
    const tpl = esc(ldef.use || "");
    const inhList = (xs, f) => xs.map((x) => esc(String(f(x)))).join(", ") || "—";
    const trigsEmpty = ldef.use && !Array.isArray(ldef.triggers)
      ? `<div class="ge-empty">${t("graph.inheritedTriggers", { tpl, list: inhList(inh.triggers || [], (tr) => trigLabel(tr.type)) })}</div>`
      : `<div class="ge-empty">${esc(t("graph.noTriggers"))}</div>`;
    const stepsBlock = loopStepsEditable(ldef)
      ? `<div id="ge-steps">${steps || `<div class="ge-empty">${esc(t("graph.noSteps"))}</div>`}</div>
        <button class="ghost" data-act="card-add-step">${esc(t("graph.addStep"))}</button>`
      : `<div id="ge-steps"><div class="ge-empty">${t("graph.inheritedSteps", { tpl, list: inhList(inh.steps || [], (s) => s.name || s.type || "step") })}</div></div>`;
    // Template loops (`use:`): with: parameters editable (fields are
    // loaded asynchronously from /api/templates/<tpl>/params → renderGraphWithFields).
    const withBlock = ldef.use
      ? `<div class="ge-sec">${esc(t("graph.withSection", { tpl: ldef.use }))}</div>
        <div id="ge-with">${esc(t("graph.withLoading"))}</div>`
      : "";
    html = cardHead(`✎ ${esc(graphSel.loop)}`) + `
      <div class="graphnode-body">
        <div class="ge-field"><label>${esc(t("graph.field.name"))}</label><input data-gn="name" value="${esc(graphSel.name || graphSel.loop)}"></div>
        <div class="ge-field"><label>${esc(t("graph.field.description"))}</label><input data-gn="description" value="${esc(ldef.description || "")}"></div>
        ${withBlock}
        <div class="ge-sec">${esc(t("graph.triggers"))}</div>
        <div id="ge-triggers">${trigs || trigsEmpty}</div>
        <button class="ghost" data-act="card-add-trigger">${esc(t("graph.addTrigger"))}</button>
        <div class="ge-sec">${esc(t("graph.steps"))}</div>
        ${stepsBlock}
        <div class="ge-step-actions" style="margin-top:8px">
          <button class="ghost" title="${esc(t("graph.removeLoopTitle"))}" data-act="card-remove-loop">${esc(t("graph.removeLoop"))}</button>
        </div>
      </div>` + cardFoot(name);
  } else if (graphSel.kind === "gloop") {
    html = generatedLoopCard(name, graphSel.loop);
    if (!html) { closeGraphCard(); return; }
  } else if (graphSel.kind === "tstep") {
    html = readonlyStepCard(name, graphSel.loop, graphSel.index);
    if (!html) { closeGraphCard(); return; }
  } else if (graphSel.kind === "step") {
    const ldef = graphCardLoop(name);
    const s = ldef && (ldef.steps || [])[graphSel.index];
    if (!s) { closeGraphCard(); return; }
    const type = s.type || "shell";
    const fields = geSchemaFor("step", type).map((d) => geFieldHtml("step", type, d, s, graphSel.index)).join("");
    const extra = geExtraHtml("step", type, s, graphSel.index);
    html = cardHead(`✎ ${esc(s.name || s.type || "step")} <span class="dim">(${graphSel.index + 1}/${ldef.steps.length} · ${esc(graphSel.loop)})</span>`) + `
      <div class="graphnode-body">
        <div class="ge-field"><label>${esc(t("graph.field.type"))}</label><select data-ge="type" data-ge-kind="step" data-ge-idx="${graphSel.index}">${GE_STEP_TYPES.map((t) => `<option value="${esc(t)}"${t === type ? " selected" : ""}>${esc(t)}</option>`).join("")}</select></div>
        <div class="ge-field"><label>${esc(t("graph.field.name"))}</label><input data-ge="name" data-ge-kind="step" data-ge-idx="${graphSel.index}" value="${esc(s.name || "")}"></div>
        ${fields}${extra}
        <div class="ge-step-actions" style="margin-top:8px">
          <button class="ghost" title="${esc(t("graph.moveUp"))}" data-act="card-move-step" data-dir="-1">↑</button>
          <button class="ghost" title="${esc(t("graph.moveDown"))}" data-act="card-move-step" data-dir="1">↓</button>
          <button class="ghost" title="${esc(t("graph.remove"))}" data-act="card-remove-step">${esc(t("graph.remove"))}</button>
        </div>
      </div>` + cardFoot(name);
  }
  el.innerHTML = html;
  el.classList.remove("hidden");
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
      const req = params[k] === null ? " *" : "";
      return `<div class="ge-field"><label>${esc(k)}${req}</label><input data-gw="${esc(k)}" value="${esc(withToText(val))}"></div>`;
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
    .map(([k, v]) => `<div class="ge-field"><label>${esc(k)}</label><pre class="ge-ro">${esc(roValue(v))}</pre></div>`)
    .join("");
}

function roSourceNote(name, loop) {
  const generated = loop in (graphGenerated[name] || {});
  const use = ((graphDrafts[name] || { loops: {} }).loops[loop] || {}).use;
  const src = generated ? t("graph.roGenerated") : t("graph.roTemplate", { use: `<b>${esc(use || "?")}</b>` });
  return `<div class="ge-empty">${t("graph.roNote", { src })}</div>`;
}

function generatedLoopCard(name, loop) {
  const gdef = (graphGenerated[name] || {})[loop];
  if (!gdef) return "";
  const trigs = gdef.triggers.map((t) => `<div class="ge-field"><label>${esc(t.type || "?")}</label><pre class="ge-ro">${esc(roValue(Object.fromEntries(Object.entries(t).filter(([k]) => k !== "type"))))}</pre></div>`).join("");
  const steps = gdef.steps.map((st, i) => `<div class="ge-field"><label>${i + 1}. ${esc(st.name || st.type || "step")}</label><pre class="ge-ro">${esc(st.type || "")}</pre></div>`).join("");
  return cardHead(`ⓘ ${esc(loop)}`) + `
    <div class="graphnode-body">
      ${roSourceNote(name, loop)}
      ${gdef.description ? `<div class="ge-field"><label>description</label><pre class="ge-ro">${esc(gdef.description)}</pre></div>` : ""}
      <div class="ge-sec">Triggers</div>${trigs || '<div class="ge-empty">no triggers</div>'}
      <div class="ge-sec">Steps</div>${steps || '<div class="ge-empty">no steps</div>'}
    </div>`;
}

function readonlyStepCard(name, loop, index) {
  const steps = ((graphInherited[name] || {})[loop] || {}).steps || [];
  const st = steps[index];
  if (!st) return "";
  return cardHead(`ⓘ ${esc(st.name || st.type || "step")} <span class="dim">(${index + 1}/${steps.length} · ${esc(loop)})</span>`) + `
    <div class="graphnode-body">
      ${roSourceNote(name, loop)}
      <div class="ge-field"><label>type</label><pre class="ge-ro">${esc(st.type || "shell")}</pre></div>
      ${roFields(st, ["name", "type"])}
    </div>`;
}

// Anchor the card at the node (renderedPosition → canvas coordinates).
function positionGraphCard(name) {
  const el = $("#graphnode");
  const view = $("#graphview");
  const canvas = $("#graphcanvas");
  const cy = canvas && canvas._cy;
  if (!el || !cy || !graphSel) return;
  const node = cy.getElementById(graphSel.id);
  if (!node || node.removed()) return;
  const p = node.renderedPosition();
  const w = el.offsetWidth || 320;
  const h = el.offsetHeight || 200;
  const vw = view.clientWidth;
  const vh = view.clientHeight;
  // Right of the node; on overflow mirror to the left/top.
  let x = p.x + 24;
  let y = p.y - 12;
  if (x + w > vw - 8) x = p.x - w - 24;
  if (x < 8) x = 8;
  if (y + h > vh - 8) y = vh - h - 8;
  if (y < 8) y = 8;
  el.style.left = `${x}px`;
  el.style.top = `${y}px`;
}

// Update the dirty badge in the card footer.
// Show the dirty state: badge in the card resp. save bar in the graph. The
// bar appears only with a closed card (that one has its own save/discard
// in the footer; so the two never overlap) — otherwise after
// "✕ remove loop" (which closes the card) there would be no way left to save.
function updateGraphDirtyBadge(name) {
  const dirty = draftDirty(name);
  const el = $("#graphnode-dirty");
  if (el) el.textContent = dirty ? t("graph.dirtyShort") : "";
  const card = $("#graphnode");
  const cardOpen = card && !card.classList.contains("hidden");
  const bar = $("#graphbar");
  if (bar) bar.classList.toggle("hidden", !dirty || cardOpen);
}

// Show draft-editor errors in the card AND the save bar ("" = clear).
function graphError(msg) {
  for (const id of ["#graphnode-err", "#graphbar-err"]) {
    const el = $(id);
    if (el) el.textContent = msg;
  }
}

// Delegated input handler of the card: field change → draft update (dry-run).
function graphNodeInput(e) {
  const el = e.target;
  const name = state.selected;
  const draft = graphDrafts[name];
  if (!draft || !graphSel) return;
  graphError("");
  // Project fields (description / max_parallel).
  if (el.dataset.gn !== undefined) {
    if (graphSel.kind === "project") {
      if (el.dataset.gn === "description") draft.description = el.value;
      else if (el.dataset.gn === "max_parallel") draft.max_parallel = el.value === "" ? "" : parseInt(el.value, 10);
    } else if (graphSel.kind === "loop") {
      const ldef = graphCardLoop(name);
      if (!ldef) return;
      if (el.dataset.gn === "description") ldef.description = el.value;
      // Name: only remember it (graphSel.name); the draft key is only renamed on save
      // (no re-render per keystroke → focus/cursor stays).
      else if (el.dataset.gn === "name") graphSel.name = el.value.trim();
    }
    updateGraphDirtyBadge(name);
    return;
  }
  // Template parameters (with:) of a `use:` loop (data-gw).
  if (el.dataset.gw !== undefined) {
    const ldef = graphCardLoop(name);
    if (!ldef) return;
    const key = el.dataset.gw;
    ldef.with = ldef.with || {};
    const parsed = withFromText(el.value);
    // Empty → remove the key (template default applies / required field stays missing).
    if (parsed === undefined) delete ldef.with[key];
    else ldef.with[key] = parsed;
    if (!Object.keys(ldef.with).length) delete ldef.with;
    updateGraphDirtyBadge(name);
    return;
  }
  // Step/trigger fields (data-ge).
  if (el.dataset.ge === undefined) return;
  const loop = graphCardLoop(name);
  if (!loop) return;
  const key = el.dataset.ge;
  const kind = el.dataset.geKind;
  const idx = parseInt(el.dataset.geIdx, 10);
  const arr = (kind === "step" ? loop.steps : loop.triggers) || [];
  const obj = arr[idx];
  if (!obj) return;
  // Type switch (step/trigger): the schema changes → re-render (values stay).
  if (key === "type") {
    obj.type = el.value;
    renderGraphCard(name);
    return;
  }
  if (key === "name") { obj.name = el.value; updateGraphDirtyBadge(name); return; }
  if (key === "__extra__") {
    const txt = el.value.trim();
    if (txt === "") return;
    let parsed;
    try { parsed = JSON.parse(txt); } catch (err) { graphError(t("graph.extraError", { error: err.message })); return; }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) { graphError(t("graph.extraNotObject")); return; }
    const schemaKeys = new Set(geSchemaFor(kind, obj.type).map((d) => d[0]));
    for (const k of Object.keys(obj)) if (!schemaKeys.has(k) && k !== "type" && k !== "name") delete obj[k];
    Object.assign(obj, parsed);
    updateGraphDirtyBadge(name);
    return;
  }
  const schema = geSchemaFor(kind, obj.type);
  const def = schema.find((d) => d[0] === key);
  if (!def) return;
  try {
    geSetField(obj, key, def, geReadField(el, def));
    updateGraphDirtyBadge(name);
  } catch (err) {
    graphError(t("graph.fieldError", { key, error: err.message }));
  }
}

// ---- Structural actions of the card (add/move/remove) — edit the draft ----
function graphCardAddStep() {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !loopStepsEditable(ldef)) return;
  loopList(ldef, "steps").push({ type: "shell", name: "new-step", cmd: "echo TODO" });
  renderGraphCard(name);
  renderGraph(name);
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
// Field definition: [key, label, type, opts?]. Types:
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
    ["cmd", "cmd", GE_FIELD.area, { required: true }],
    ["workdir", "workdir", GE_FIELD.text],
    ["env", "env (JSON: K → V)", GE_FIELD.json],
    ["timeout", "timeout (s)", GE_FIELD.num],
    ["failure_kind", "failure_kind", GE_FIELD.sel, { options: ["transient", "environment", "outcome", "interrupted"] }],
  ],
  git: [
    ["fetch", "fetch", GE_FIELD.bool],
    ["branch", "branch", GE_FIELD.text],
    ["track", "track", GE_FIELD.bool, { default: true }],
    ["commit", "commit (JSON: {add, message})", GE_FIELD.json],
    ["push", "push", GE_FIELD.bool],
    ["protected", "protected (Liste)", GE_FIELD.list],
  ],
  pr: [
    ["repo", "repo (owner/name)", GE_FIELD.text, { required: true }],
    ["base", "base", GE_FIELD.text],
    ["head", "head", GE_FIELD.text],
    ["title", "title", GE_FIELD.text],
    ["body", "body", GE_FIELD.area],
    ["labels", "labels (Liste)", GE_FIELD.list],
  ],
  agent: [
    ["prompt", "prompt", GE_FIELD.area],
    ["prompt_file", "prompt_file", GE_FIELD.text],
    ["backend", "backend", GE_FIELD.text],
    ["model", "model", GE_FIELD.text],
    ["endpoint", "endpoint", GE_FIELD.text],
    ["github_identity", "github_identity", GE_FIELD.text],
    ["workdir", "workdir", GE_FIELD.text],
    ["timeout", "timeout (s)", GE_FIELD.num],
    ["retries", "retries", GE_FIELD.num],
    ["permissions", "permissions (JSON)", GE_FIELD.json],
  ],
  report: [
    ["text", "text", GE_FIELD.area],
    ["write", "write (path)", GE_FIELD.text],
  ],
  http: [
    ["url", "url", GE_FIELD.text, { required: true }],
    ["method", "method", GE_FIELD.sel, { options: ["GET", "POST", "PUT", "PATCH", "DELETE"] }],
    ["headers", "headers (JSON)", GE_FIELD.json],
    ["body", "body", GE_FIELD.area],
    ["expect", "expect (HTTP status)", GE_FIELD.num],
    ["timeout", "timeout (s)", GE_FIELD.num],
    ["emit", "emit", GE_FIELD.bool],
  ],
  llm: [
    ["prompt", "prompt", GE_FIELD.area, { required: true }],
    ["system", "system", GE_FIELD.area],
    ["model", "model", GE_FIELD.text],
    ["provider", "provider", GE_FIELD.text],
    ["temperature", "temperature", GE_FIELD.float],
    ["max_tokens", "max_tokens", GE_FIELD.num],
    ["schema", "schema (JSON)", GE_FIELD.json],
    ["untrusted", "untrusted", GE_FIELD.bool],
    ["timeout", "timeout (s)", GE_FIELD.num],
  ],
  notify: [
    ["message", "message", GE_FIELD.area],
    ["slack", "slack (JSON)", GE_FIELD.json],
    ["webhooks", "webhooks (JSON)", GE_FIELD.json],
  ],
  state: [
    ["action", "action", GE_FIELD.sel, { options: ["get", "set", "add"], required: true }],
    ["key", "key", GE_FIELD.text, { required: true }],
    ["value", "value", GE_FIELD.text],
    ["file", "file", GE_FIELD.text],
  ],
  verify: [
    ["checks", "checks (Liste von Steps, JSON)", GE_FIELD.json],
  ],
  review: [
    ["model", "model", GE_FIELD.text, { required: true }],
    ["backend", "backend", GE_FIELD.text],
    ["target", "target", GE_FIELD.text],
    ["prompt_file", "prompt_file", GE_FIELD.text],
  ],
  pr_review: [
    ["repo", "repo (owner/name)", GE_FIELD.text, { required: true }],
    ["pr", "pr", GE_FIELD.text],
    ["model", "model", GE_FIELD.text, { required: true }],
    ["backend", "backend", GE_FIELD.text],
    ["fix_backend", "fix_backend", GE_FIELD.text],
    ["fix_model", "fix_model", GE_FIELD.text],
    ["fix_commit", "fix_commit", GE_FIELD.bool],
    ["max_rounds", "max_rounds", GE_FIELD.num],
    ["max_findings", "max_findings", GE_FIELD.num],
    ["protected", "protected (Liste)", GE_FIELD.list],
  ],
  pr_merge: [
    ["repo", "repo (owner/name)", GE_FIELD.text, { required: true }],
    ["pr", "pr", GE_FIELD.text],
    ["method", "method", GE_FIELD.sel, { options: ["squash", "merge", "rebase"] }],
  ],
  issue: [
    ["repo", "repo (owner/name)", GE_FIELD.text],
    ["number", "number", GE_FIELD.text],
    ["action", "action", GE_FIELD.text],
    ["labels", "labels (Liste)", GE_FIELD.list],
    ["remove_labels", "remove_labels (Liste)", GE_FIELD.list],
    ["inherit_labels", "inherit_labels", GE_FIELD.bool],
    ["limit", "limit", GE_FIELD.num],
    ["only_if", "only_if", GE_FIELD.text],
    ["append", "append", GE_FIELD.area],
    ["skip_if_empty", "skip_if_empty", GE_FIELD.bool],
    ["emit", "emit", GE_FIELD.bool],
  ],
  human_gate: [
    ["repo", "repo", GE_FIELD.text],
    ["keywords", "keywords (Liste)", GE_FIELD.list],
    ["adr_paths", "adr_paths (Liste)", GE_FIELD.list],
    ["max_files", "max_files", GE_FIELD.num],
    ["max_lines", "max_lines", GE_FIELD.num],
    ["llm", "llm", GE_FIELD.bool],
  ],
};

// Fields that apply to EVERY step (approval + gate) — appended to the type schema.
const GE_STEP_COMMON = [
  ["gate", "gate (error aborts the run)", GE_FIELD.bool, { default: true }],
  ["approval", "approval (always pause)", GE_FIELD.bool],
  ["approval_reason", "approval_reason", GE_FIELD.text],
  ["approval_when", "approval_when (JSON: var → value)", GE_FIELD.json],
];

const GE_TRIGGER_SCHEMAS = {
  manual: [],
  cron: [["cron", "cron (z. B. 0 9 * * *)", GE_FIELD.text, { required: true }]],
  on_file: [
    ["glob", "glob", GE_FIELD.text],
    ["debounce", "debounce (s)", GE_FIELD.num],
  ],
  on_issue: [
    ["repo", "repo (owner/name)", GE_FIELD.text],
    ["labels", "labels (Liste)", GE_FIELD.list],
    ["priority_labels", "priority_labels (Liste)", GE_FIELD.list],
    ["poll", "poll (s)", GE_FIELD.num],
    ["reconcile", "reconcile", GE_FIELD.bool],
    ["skip_blocked", "skip_blocked", GE_FIELD.bool],
    ["max_per_poll", "max_per_poll", GE_FIELD.num],
  ],
  on_pr: [
    ["repo", "repo (owner/name)", GE_FIELD.text],
    ["labels", "labels (Liste)", GE_FIELD.list],
    ["states", "states (Liste)", GE_FIELD.list],
    ["poll", "poll (s)", GE_FIELD.num],
    ["reconcile", "reconcile", GE_FIELD.sel, { options: ["", "true", "false", "head"], toStored: GE_RECONCILE_TO_STORED, toDisplay: GE_RECONCILE_TO_DISPLAY }],
  ],
  on_webhook: [
    ["secret_env", "secret_env", GE_FIELD.text, { required: true }],
    ["map", "map (JSON)", GE_FIELD.json],
  ],
};

function geSchemaFor(kind, type) {
  const base = kind === "step" ? (GE_STEP_SCHEMAS[type] || []) : (GE_TRIGGER_SCHEMAS[type] || []);
  return kind === "step" ? base.concat(GE_STEP_COMMON) : base;
}

function geFieldHtml(kind, type, def, obj, idx) {
  const [key, label, ftype, opts] = def;
  const val = obj[key];
  const data = `data-ge="${esc(key)}" data-ge-kind="${kind}" data-ge-idx="${idx}"`;
  const req = opts && opts.required ? ' data-ge-req="1"' : "";
  const inner = (() => {
    if (ftype === GE_FIELD.bool) {
      const defval = (opts && opts.default) ?? false;
      const checked = (val === undefined ? defval : val) ? "checked" : "";
      return `<input type="checkbox" ${data}${req} ${checked}>`;
    }
    if (ftype === GE_FIELD.sel) {
      const opts_ = (opts && opts.options) || [];
      const disp = opts && opts.toDisplay ? opts.toDisplay(val) : (val == null ? "" : String(val));
      const options = [`<option value="">—</option>`, ...opts_.map((o) => `<option value="${esc(o)}"${String(o) === String(disp) ? " selected" : ""}>${esc(o)}</option>`)];
      return `<select ${data}${req}>${options.join("")}</select>`;
    }
    if (ftype === GE_FIELD.json) {
      const txt = val === undefined ? "" : JSON.stringify(val, null, 2);
      return `<textarea rows="3" spellcheck="false" ${data}${req}>${esc(txt)}</textarea>`;
    }
    if (ftype === GE_FIELD.area) {
      return `<textarea rows="3" spellcheck="false" ${data}${req}>${esc(val == null ? "" : String(val))}</textarea>`;
    }
    if (ftype === GE_FIELD.num || ftype === GE_FIELD.float) {
      const step = ftype === GE_FIELD.float ? ' step="any"' : "";
      return `<input type="number"${step} ${data}${req} value="${esc(val == null ? "" : String(val))}">`;
    }
    if (ftype === GE_FIELD.list) {
      const txt = Array.isArray(val) ? val.join(", ") : (val == null ? "" : String(val));
      return `<input ${data}${req} value="${esc(txt)}">`;
    }
    return `<input ${data}${req} value="${esc(val == null ? "" : String(val))}">`;
  })();
  return `<div class="ge-field"><label>${esc(label)}</label>${inner}</div>`;
}

// Non-schema fields of an object as JSON (so nothing is hidden/lost).
function geExtraHtml(kind, type, obj, idx) {
  const schemaKeys = new Set(geSchemaFor(kind, type).map((d) => d[0]));
  const skip = new Set(["type", "name", ...schemaKeys]);
  const extra = {};
  for (const [k, v] of Object.entries(obj)) if (!skip.has(k)) extra[k] = v;
  if (!Object.keys(extra).length) return "";
  const data = `data-ge="__extra__" data-ge-kind="${kind}" data-ge-idx="${idx}"`;
  return `<div class="ge-field ge-extra"><label>${esc(t("graph.extra"))}</label><textarea rows="3" spellcheck="false" ${data}>${esc(JSON.stringify(extra, null, 2))}</textarea></div>`;
}

function geStepCard(s, i) {
  const type = s.type || "shell";
  const fields = geSchemaFor("step", type).map((d) => geFieldHtml("step", type, d, s, i)).join("");
  const extra = geExtraHtml("step", type, s, i);
  const typeOpts = GE_STEP_TYPES.map((t) => `<option value="${esc(t)}"${t === type ? " selected" : ""}>${esc(t)}</option>`).join("");
  return `<div class="ge-step" data-ge-step="${i}">
    <div class="ge-step-head">
      <span class="ge-step-no">${i + 1}</span>
      <select data-ge="type" data-ge-kind="step" data-ge-idx="${i}">${typeOpts}</select>
      <input data-ge="name" data-ge-kind="step" data-ge-idx="${i}" placeholder="${esc(t("graph.namePlaceholder"))}" value="${esc(s.name || "")}">
      <span class="ge-step-actions">
        <button class="ghost" title="${esc(t("graph.moveUp"))}" data-act="step-move" data-idx="${i}" data-dir="-1">↑</button>
        <button class="ghost" title="${esc(t("graph.moveDown"))}" data-act="step-move" data-idx="${i}" data-dir="1">↓</button>
        <button class="ghost" title="${esc(t("graph.remove"))}" data-act="step-remove" data-idx="${i}">✕</button>
      </span>
    </div>
    <div class="ge-step-body">${fields}${extra}</div>
  </div>`;
}

function geTriggerRow(trig, i) {
  const type = trig.type || "manual";
  const fields = geSchemaFor("trigger", type).map((d) => geFieldHtml("trigger", type, d, trig, i)).join("");
  const extra = geExtraHtml("trigger", type, trig, i);
  const typeOpts = GE_TRIGGER_TYPES.map((tt) => `<option value="${esc(tt)}"${tt === type ? " selected" : ""}>${esc(trigLabel(tt))}</option>`).join("");
  return `<div class="ge-trig" data-ge-trig="${i}">
    <div class="ge-trig-head">
      <select data-ge="type" data-ge-kind="trigger" data-ge-idx="${i}">${typeOpts}</select>
      <span class="ge-step-actions">
        <button class="ghost" title="${esc(t("graph.remove"))}" data-act="trigger-remove" data-idx="${i}">✕</button>
      </span>
    </div>
    <div class="ge-trig-body">${fields}${extra}</div>
  </div>`;
}

// Structural actions inside the loop card (index-based, not graphSel).
function graphCardMoveStepInLoop(i, dir) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef) return;
  const j = i + dir;
  if (!Array.isArray(ldef.steps) || j < 0 || j >= ldef.steps.length) return;
  const tmp = ldef.steps[i];
  ldef.steps[i] = ldef.steps[j];
  ldef.steps[j] = tmp;
  renderGraphCard(name);
  renderGraph(name);
}

function graphCardRemoveStepInLoop(i) {
  const name = state.selected;
  const ldef = graphCardLoop(name);
  if (!ldef || !Array.isArray(ldef.steps)) return;
  ldef.steps.splice(i, 1);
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

