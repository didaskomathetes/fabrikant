// ---- Form schema and field values of the graph edit card — split out of editor.js (reviewable-file limit) ----
// Plain script, loaded after editor.js; all GE_* definitions and their only users travel together.
// Shared global owned by editor.js (loaded earlier) — bare `var` declares it here for the
// per-file analysis (Sonar javascript:S2703) without resetting the value; a `let` would collide.
var geOpenSteps;
// Field definition: [key, hint, type, opts?] — the label is the YAML key; hint = id of a `graph.hint.*` text
// (placeholder or checkbox caption, "" = none). Types:
//   text  single line · area  multi line · num  integer · float  decimal
//   bool  checkbox · sel   select (opts.options) · list  comma list
//   json  JSON-Textarea
// Absence = field not set (deleted on save). bool with
// opts.default: checkbox state = value (or default); to default → deleted.
const GE_FIELD = { text: "text", area: "area", num: "num", float: "float", bool: "bool", sel: "sel", list: "list", json: "json" };
const GE_STEP_TYPES = ["shell", "git", "pr", "agent", "report", "http", "llm", "notify", "state", "verify", "review", "pr_review", "pr_merge", "issue", "alert_route", "escalation", "human_gate", "workflow_dispatch"];
const GE_TRIGGER_TYPES = ["manual", "cron", "on_file", "on_issue", "on_pr", "on_webhook", "on_alert", "on_slack"];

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
    ["title", "", GE_FIELD.text],
    ["body", "", GE_FIELD.area],
    ["labels", "list", GE_FIELD.list],
    ["remove_labels", "list", GE_FIELD.list],
    ["inherit_labels", "list", GE_FIELD.list],
    ["limit", "", GE_FIELD.num],
    ["only_if", "", GE_FIELD.text],
    ["append", "", GE_FIELD.bool],
    ["skip_if_empty", "", GE_FIELD.bool],
    ["emit", "", GE_FIELD.text],
    ["state", "", GE_FIELD.sel, { options: ["open", "closed"] }],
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
  on_alert: [
    ["source", "", GE_FIELD.sel, { options: ["sentry", "cloudwatch", "datadog"], required: true }],
    ["secret_env", "", GE_FIELD.text, { requiredWhen: { source: ["sentry", "cloudwatch"] } }],
    ["token_env", "", GE_FIELD.text],
    ["monitors", "list", GE_FIELD.list],
    ["site", "", GE_FIELD.sel, { options: ["", "datadoghq.com", "us3.datadoghq.com", "us5.datadoghq.com", "datadoghq.eu", "ap1.datadoghq.com", "ap2.datadoghq.com", "uk1.datadoghq.com", "ddog-gov.com", "us2.ddog-gov.com"] }],
    ["poll", "seconds", GE_FIELD.num],
  ],
  on_slack: [
    ["token_env", "", GE_FIELD.text, { required: true }],
    ["channels", "list", GE_FIELD.list, { required: true }],
    ["pattern", "", GE_FIELD.text],
    ["poll", "seconds", GE_FIELD.num],
    ["max_pages", "", GE_FIELD.num],
    ["max_alert_chars", "", GE_FIELD.num],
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

// Whether a schema field is required for this object: static `required` or conditional `requiredWhen`
// (`{field: [values...]}`), e.g. on_alert `secret_env` for the push sources only.
function geFieldRequired(def, obj) {
  const opts = def[3] || {};
  if (opts.requiredWhen) {
    return Object.entries(opts.requiredWhen).every(([key, values]) => values.includes(obj?.[key]));
  }
  return !!opts.required;
}

// The control of one schema field (input, select, textarea, checkbox with caption).
function geFieldControl(id, def, val, data, required = false) {
  const [, , ftype, opts = {}] = def;
  const hint = geHint(def);
  const ph = hint ? ` placeholder="${esc(hint)}"` : "";
  const req = required ? ' data-ge-req="1" required aria-required="true"' : "";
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
  const required = geFieldRequired(def, obj);
  return geControl(id, key, geFieldControl(id, def, obj[key], data, required), required);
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
    return v === "" ? undefined : Number.parseInt(v, 10);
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

