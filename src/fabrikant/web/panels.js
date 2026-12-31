// Settings/connections, chat, LLM providers, schedule, and the boot sequence. Split from app.js along the section seams; loaded last, shares the globals of all previous scripts.
// Shared global owned by app.js (loaded earlier) — bare `var` declares it here for the
// per-file analysis (Sonar javascript:S2703) without resetting the value; a `let` would collide.
var runPanelRec;
// ---- Settings: connections (ADR 0052) ----
let connData = { connections: [], drivers: { agent: [], llm: [] } };

// Connection writes are admin-only (auth.required_role); without auth (mode none) everybody is admin.
const canEditConnections = () => auth.mode === "none" || auth.role === "admin";

async function openSettings() {
  $("#settingsbackdrop").classList.remove("hidden");
  $("#settingspanel").classList.remove("hidden");
  await loadConnections();
}

function closeSettings() {
  $("#settingsbackdrop").classList.add("hidden");
  $("#settingspanel").classList.add("hidden");
}

async function loadConnections() {
  try {
    connData = await api("/api/connections");
  } catch (e) {
    $("#settingsbody").innerHTML = `<div class="runerr">${esc(t("settings.loadFailed", { error: e.message }))}</div>`;
    return;
  }
  renderConnections();
}

function connRow(c) {
  const target = [c.endpoint, c.model].filter(Boolean).join(" · ");
  const flags = [
    c.is_default ? `<span class="badge pass">${esc(t("settings.default"))}</span>` : "",
    `<span class="badge trig">${esc(t(`settings.source.${c.source}`))}</span>`,
    c.secret_set ? `<span title="${esc(t("settings.secretSet"))}">🔑</span>` : "",
  ].join(" ");
  const actions = canEditConnections()
    ? `<button class="ghost" data-conn-test="${esc(c.name)}" data-conn-kind="${esc(c.kind)}">${esc(t("settings.test"))}</button> ` +
      `<button class="ghost" data-conn-edit="${esc(c.name)}">${esc(t(c.source === "env" ? "settings.override" : "settings.edit"))}</button>` +
      (c.source === "db" ? ` <button class="ghost" data-conn-del="${esc(c.name)}">${esc(t("settings.delete"))}</button>` : "") +
      ` <span class="conntestresult" data-conn-result="${esc(`${c.kind}:${c.name}`)}" role="status"></span>`
    : "";
  return `<tr><td>${esc(c.name)}</td><td>${esc(t(`settings.kind.${c.kind}`))}</td><td>${esc(c.driver)}</td>` +
    `<td>${esc(target)}</td><td>${flags}</td><td class="connactions">${actions}</td></tr>`;
}

function renderConnections() {
  const rows = connData.connections.map(connRow).join("") ||
    `<tr><td colspan="6" style="color:var(--dim)">${esc(t("settings.empty"))}</td></tr>`;
  $("#settingsbody").innerHTML =
    `<table class="conntable"><thead><tr><th>${esc(t("settings.name"))}</th><th>${esc(t("settings.kind"))}</th>` +
    `<th>${esc(t("settings.driver"))}</th><th>${esc(t("settings.target"))}</th><th></th><th></th></tr></thead>` +
    `<tbody>${rows}</tbody></table>` +
    (canEditConnections()
      ? `<button class="run" id="connadd">${esc(t("settings.add"))}</button>`
      : `<div style="color:var(--dim)">${esc(t("settings.readOnly"))}</div>`) +
    `<div id="connformbox"></div>`;
}

// Example URL for the HTTP LLM driver: the server requests the endpoint exactly as entered.
const LLM_HTTP_ENDPOINT_EXAMPLE = "http://127.0.0.1:11434/v1/chat/completions";

// A note below a form field; `data-i18n` lets a language switch retranslate it.
const connNote = (id, key, text) =>
  `<span></span><span class="connnote" id="${id}" data-i18n="${key}">${esc(text)}</span>`;

function connForm(c) {
  const isNew = !c || c.source === "env";
  const cur = c || { name: "", kind: "agent", driver: "", endpoint: "", model: "", models: [], username: "", secret_set: false, auth_mode: "", is_default: false };
  connFormBase = cur.models || []; // the stored entries: an unchanged id keeps its pricing fields
  const kindOpts = ["agent", "llm"].map((k) =>
    `<option value="${k}"${cur.kind === k ? " selected" : ""}>${esc(t(`settings.kind.${k}`))}</option>`).join("");
  const authMode = cur.auth_mode || "";
  const authModeOpts = [
    ["", t("settings.authMode.unset")],
    ["api_key", t("settings.authMode.api_key")],
    ["subscription", t("settings.authMode.subscription")],
  ].map(([value, label]) =>
    `<option value="${value}"${authMode === value ? " selected" : ""}>${esc(label)}</option>`).join("");
  const field = (id, label, val, extra = "") =>
    `<label for="cf-${id}">${esc(label)}</label><input id="cf-${id}" type="text" value="${esc(val)}" autocomplete="off" ${extra}>`;
  $("#connformbox").innerHTML =
    `<form class="connform" id="connform"><h3>${esc(t(c ? "settings.editing" : "settings.new", { name: cur.name }))}</h3>` +
    field("name", t("settings.name"), cur.name, isNew ? 'aria-describedby="cf-name-hint"' : "readonly") +
    (isNew ? connNote("cf-name-hint", "settings.nameHint", t("settings.nameHint")) : "") +
    `<label for="cf-kind">${esc(t("settings.kind"))}</label><select id="cf-kind">${kindOpts}</select>` +
    `<label for="cf-driver">${esc(t("settings.driver"))}</label><select id="cf-driver"></select>` +
    `<span id="cf-auth-mode-row" style="display:contents">` +
    `<label for="cf-auth-mode">${esc(t("settings.authMode"))}</label><select id="cf-auth-mode">${authModeOpts}</select>` +
    `</span>` +
    field("endpoint", t("settings.endpoint"), cur.endpoint, 'aria-describedby="cf-endpoint-hint"') +
    connNote("cf-endpoint-hint", "settings.endpointHint", t("settings.endpointHint")) +
    // Agent connections keep the free-text model field; LLM connections edit the model list below
    // instead (the checked row is the default model — no second free-text field, ADR 0052 amendment).
    `<span id="cf-model-row" style="display:contents">` +
    field("model", t("settings.model"), cur.model) +
    `</span>` +
    `<span id="cf-models-row" style="display:contents">` +
    `<label id="cf-models-label">${esc(t("settings.models"))}</label>` +
    `<span class="connmodels-cell">` +
    `<span id="cf-modelslist" role="group" aria-labelledby="cf-models-label" aria-describedby="cf-models-hint"></span>` +
    `<button type="button" class="ghost" id="cf-modeladd" data-i18n-title="settings.addModel" ` +
    `aria-label="${esc(t("settings.addModel"))}" title="${esc(t("settings.addModel"))}">+</button>` +
    connNote("cf-models-hint", "settings.modelsHint", t("settings.modelsHint")) +
    `</span>` +
    `</span>` +
    `<span id="cf-username-row" style="display:contents">${field("username", t("settings.username"), cur.username)}</span>` +
    `<label for="cf-secret">${esc(t("settings.secret"))}</label><input id="cf-secret" type="password" autocomplete="new-password" ` +
    `placeholder="${esc(cur.secret_set && !isNewOverride(c) ? t("settings.secretKeep") : "")}">` +
    `<span></span><span class="connhint" id="cf-secret-hint"></span>` +
    `<span></span><span><label class="inline"><input type="checkbox" id="cf-default"${cur.is_default ? " checked" : ""}> ${esc(t("settings.makeDefault"))}</label>` +
    (cur.secret_set && !isNewOverride(c) ? ` <label class="inline"><input type="checkbox" id="cf-clear"> ${esc(t("settings.clearSecret"))}</label>` : "") + `</span>` +
    `<div class="connbuttons"><button class="run" type="submit">${esc(t("settings.save"))}</button>` +
    `<button class="ghost" type="button" id="cf-cancel">${esc(t("settings.cancel"))}</button><span class="connerror" id="cf-error"></span></div></form>`;
  syncConnDriver(cur.driver);
  connInitModelRows(cur);
  $("#cf-secret").addEventListener("input", syncSecretHint);
  $("#cf-driver").addEventListener("change", () => { syncEndpointHint(); syncAuthModeRow(); });
}

// Short secrets are not masked by log masking (secrets.MIN_SECRET_LEN) — hint about that while typing.
function syncSecretHint() {
  const len = $("#cf-secret").value.length;
  const min = connData.min_masked_secret_len || 0;
  $("#cf-secret-hint").textContent = len > 0 && len < min ? t("settings.secretShort", { min }) : "";
}

// Env connections don't deliver a secret: an override starts without a stored secret.
const isNewOverride = (c) => !!c && c.source === "env";

// The model entries the open connection form started from (ADR 0052 amendment): an id kept
// unchanged on save keeps its stored entry (pricing fields and all); a new id becomes {"id": …}.
let connFormBase = [];

// Id of a stored model entry (older payloads carry plain strings).
const connModelId = (m) => (typeof m === "string" ? m : m.id);

// Unique per row: the radio and the remove button are named after their row's id field
// (aria-labelledby reads the field's current value: "default small", "Remove model small").
let connModelRowSeq = 0;

// One row of the LLM model-list editor: id field, default radio, remove button. A row added while
// no row is the default becomes the default, so the radio always shows what saving will store.
function connAddModelRow(id, checked) {
  const n = ++connModelRowSeq;
  const row = document.createElement("div");
  row.className = "connmodelrow";
  row.innerHTML =
    `<input type="text" class="cm-id" id="cm-id-${n}" value="${esc(id)}" autocomplete="off" aria-label="${esc(t("settings.model"))}">` +
    `<label class="inline cm-default"><input type="radio" name="cf-modeldefault" aria-labelledby="cm-def-${n} cm-id-${n}"> ` +
    `<span id="cm-def-${n}" data-i18n="settings.default">${esc(t("settings.default"))}</span></label>` +
    `<button type="button" class="ghost cm-del" id="cm-del-${n}" data-i18n-title="settings.removeModel" ` +
    `aria-label="${esc(t("settings.removeModel"))}" aria-labelledby="cm-del-${n} cm-id-${n}" ` +
    `title="${esc(t("settings.removeModel"))}">−</button>`;
  const list = $("#cf-modelslist");
  const hasDefault = !!list.querySelector("input[type=radio]:checked");
  list.appendChild(row);
  if (checked || !hasDefault) row.querySelector("input[type=radio]").checked = true;
  return row;
}

// Seed the editor from the stored list; a current default model that is not listed yet is added
// first so saving keeps it. The radio starts on the stored default, else on the first row.
function connInitModelRows(cur) {
  const ids = (cur.models || []).map(connModelId).filter(Boolean);
  if (cur.model && !ids.includes(cur.model)) ids.unshift(cur.model);
  for (const id of ids) connAddModelRow(id, id === cur.model);
}

// The editor rows → the `models` payload and the default `model`. Ids are trimmed and
// de-duplicated (first row wins); an id kept from the stored list keeps its entry (pricing
// fields and all), a new id becomes {"id": …}. The default is the checked row, else the first.
// A single-model connection (empty stored list) whose editor holds only its default model stays
// a single-model connection: the list goes back as empty (ADR 0052 amendment: existing
// connections behave as before — no one-entry model picker appears just because the form was saved).
function connModelsPayload() {
  const seen = new Set();
  const rows = [];
  for (const r of document.querySelectorAll("#cf-modelslist .connmodelrow")) {
    const id = r.querySelector(".cm-id").value.trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    rows.push({ id, def: r.querySelector("input[type=radio]").checked });
  }
  const models = rows.map(({ id }) => {
    const prev = connFormBase.find((m) => connModelId(m) === id);
    return prev && typeof prev === "object" ? prev : { id };
  });
  const model = (rows.find((r) => r.def) || rows[0])?.id || "";
  const stillSingle = !connFormBase.length && models.length === 1 && models[0].id === model
    && Object.keys(models[0]).length === 1;
  return { model, models: stillSingle ? [] : models };
}

// Driver selection, username, model field and model-list editor depend on the kind (agent/llm).
function syncConnDriver(selected) {
  const kind = $("#cf-kind").value;
  $("#cf-driver").innerHTML = (connData.drivers[kind] || []).map((d) =>
    `<option value="${esc(d)}"${d === selected ? " selected" : ""}>${esc(d)}</option>`).join("");
  $("#cf-username-row").style.display = kind === "agent" ? "contents" : "none";
  $("#cf-model-row").style.display = kind === "agent" ? "contents" : "none";
  $("#cf-models-row").style.display = kind === "llm" ? "contents" : "none";
  syncEndpointHint();
  syncAuthModeRow();
}

// Only claude_code agent connections use an explicit authentication mode for their secret.
function syncAuthModeRow() {
  const isClaude = $("#cf-kind").value === "agent" && $("#cf-driver").value === "claude_code";
  $("#cf-auth-mode-row").style.display = isClaude ? "contents" : "none";
}

// Only the HTTP LLM driver expects the full chat completions URL.
function syncEndpointHint() {
  const isLlmHttp = $("#cf-kind").value === "llm" && $("#cf-driver").value === "http";
  $("#cf-endpoint").placeholder = isLlmHttp ? LLM_HTTP_ENDPOINT_EXAMPLE : "";
  const note = $("#cf-endpoint-hint");
  note.hidden = !isLlmHttp;
  note.previousElementSibling.hidden = !isLlmHttp; // the empty grid cell in front of it
}

async function saveConnection(e) {
  e.preventDefault();
  const val = (id) => $(`#cf-${id}`).value.trim();
  const body = {
    kind: val("kind"), driver: val("driver"), endpoint: val("endpoint"),
    username: val("username"), is_default: $("#cf-default").checked,
  };
  if (val("secret")) body.secret = $("#cf-secret").value;
  if ($("#cf-clear")?.checked) body.clear_secret = true;
  if (body.kind === "llm") {
    // LLM connections always send the full edited list (the form has no free-text model field
    // for them). Agent connections omit `models`, so a stored list survives (the server keeps it
    // when the payload has no `models`).
    Object.assign(body, connModelsPayload());
  } else {
    body.model = val("model");
    if (body.driver === "claude_code") body.auth_mode = $("#cf-auth-mode").value;
  }
  try {
    await api(`/api/connections/${encodeURIComponent(val("name"))}`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch (err) {
    $("#cf-error").textContent = err.detail || err.message;
    return;
  }
  await loadConnections();
  void refreshLlm();
}

// Settings → Test: one ping (HTTP status / CLI installed / backend health), the outcome shown beside the row.
async function testConnection(btn) {
  // Kind + name: an agent and an LLM connection may share a name (env and UI connections).
  const name = btn.dataset.connTest;
  const kind = btn.dataset.connKind;
  const out = [...document.querySelectorAll("[data-conn-result]")].find((el) => el.dataset.connResult === `${kind}:${name}`);
  btn.disabled = true;
  out.className = "conntestresult";
  out.textContent = t("settings.testing");
  try {
    const r = await api(`/api/connections/${encodeURIComponent(name)}/test?kind=${encodeURIComponent(kind)}`, { method: "POST" });
    // ok but not everything checked (the key, or a CLI in the sandbox image): "?" instead of "✓".
    const state = !r.ok ? "fail" : r.verified === false ? "unverified" : "ok";
    out.className = `conntestresult ${state}`;
    out.textContent = `${{ ok: "✓", unverified: "?", fail: "✗" }[state]} ${r.detail} (${r.elapsed_ms} ms)`;
  } catch (err) {
    out.className = "conntestresult fail";
    out.textContent = `✗ ${err.detail || err.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function deleteConnection(name) {
  if (!confirm(t("settings.confirmDelete", { name }))) return;
  try {
    await api(`/api/connections/${encodeURIComponent(name)}`, { method: "DELETE" });
  } catch (err) {
    alert(t("settings.deleteFailed", { error: err.detail || err.message }));
    return;
  }
  await loadConnections();
  void refreshLlm();
}

$("#settingstoggle").addEventListener("click", () => void openSettings());
$("#settingsclose").addEventListener("click", closeSettings);
$("#settingsbackdrop").addEventListener("click", closeSettings);
$("#settingsbody").addEventListener("click", (e) => {
  const edit = e.target.closest("[data-conn-edit]");
  const del = e.target.closest("[data-conn-del]");
  const test = e.target.closest("[data-conn-test]");
  const addModel = e.target.closest("#cf-modeladd");
  const delModel = e.target.closest(".cm-del");
  if (test) void testConnection(test);
  else if (edit) connForm(connData.connections.find((c) => c.name === edit.dataset.connEdit));
  else if (del) void deleteConnection(del.dataset.connDel);
  else if (e.target.id === "connadd") connForm(null);
  else if (e.target.id === "cf-cancel") $("#connformbox").innerHTML = "";
  else if (addModel) connAddModelRow("", false).querySelector(".cm-id").focus();
  else if (delModel) {
    const row = delModel.closest(".connmodelrow");
    const wasDefault = row.querySelector("input[type=radio]").checked;
    row.remove();
    // A removed default hands the radio to the first remaining row, so the default stays set.
    const rest = [...document.querySelectorAll("#cf-modelslist input[type=radio]")];
    if (wasDefault && rest.length && !rest.some((r) => r.checked)) rest[0].checked = true;
  }
});
$("#settingsbody").addEventListener("submit", (e) => void saveConnection(e));
$("#settingsbody").addEventListener("change", (e) => { if (e.target.id === "cf-kind") syncConnDriver(""); });

// ---- Chat ----
function chatFmt(t) {
  return esc(t)
    .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\n/g, "<br>");
}

function chatAdd(who, text) {
  const log = $("#chatlog");
  log.insertAdjacentHTML("beforeend",
    `<div class="chatline ${who}"><span class="chatwho">${esc(who === "me" ? t("chat.me") : t("chat.fabrikant"))}</span><span>${chatFmt(text)}</span></div>`);
  log.scrollTop = log.scrollHeight;
}

let chatAbort = null;
// Project ("" = none selected) → id of the stored chat session this page continues there. Page memory only: a
// reload starts new sessions until the session list exists (#741).
let chatSessions = {};

function clearChatSessions() {
  chatSessions = {};
}

// Forget a session the server no longer knows, so that the next message starts a new one.
function chatSessionLost(sessions, project, status) {
  if (status === 404) delete sessions[project];
}

function chatPending() {
  const log = $("#chatlog");
  const div = document.createElement("div");
  div.className = "chatline fabrikant pending";
  div.innerHTML =
    `<span class="chatwho">${esc(t("chat.fabrikant"))}</span>` +
    `<span class="chatpending"><span class="dots"><i></i><i></i><i></i></span>` +
    `<button class="cancel" title="${esc(t("chat.cancelTitle"))}">${esc(t("chat.cancel"))}</button></span>`;
  log.appendChild(div);
  div.querySelector(".cancel").addEventListener("click", () => chatAbort && chatAbort.abort());
  log.scrollTop = log.scrollHeight;
  return div;
}

async function chatSend(e) {
  if (e) e.preventDefault();
  const input = $("#chatinput");
  const msg = input.value.trim();
  if (!msg || chatAbort) return; // a session answers one message at a time: the text stays in the input
  const project = state.selected || "";
  const sessions = chatSessions; // a sign-out meanwhile replaces it: a late answer then changes nothing
  input.value = "";
  chatAdd("me", msg);
  const pend = chatPending();
  // UI-only request id (pairs the pending bubble with its abort/settle) — not a token, secret or
  // security-relevant value, so Math.random is sufficient here (no CSPRNG needed): Sonar S2245.
  const reqId = `c${Date.now()}-${Math.random().toString(36).slice(2, 8)}`; // NOSONAR javascript:S2245
  chatAbort = new AbortController();
  // Replace the flex container (.chatpending) with a plain <span> so the text
  // flows the way it does in chatAdd() (inline-flex would lay <br>/lines side by side).
  const settle = (html, text) => {
    const span = document.createElement("span");
    if (text !== undefined) span.textContent = text;
    else span.innerHTML = html;
    pend.querySelector(".chatpending").replaceWith(span);
    pend.classList.remove("pending");
  };
  try {
    const r = await api("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: msg, project, req_id: reqId, session: sessions[project] || null }),
      signal: chatAbort.signal,
    });
    if (r.session) sessions[project] = r.session;
    settle(chatFmt(r.reply));
  } catch (err) {
    if (err.name === "AbortError") {
      settle(null, t("chat.aborted"));
      // Wait for it: the session is free for the next message once the cancel is recorded, and a first message's
      // session is only known from this answer.
      const c = await api("/api/chat/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ req_id: reqId }),
      }).catch(() => null);
      if (c && c.session) sessions[project] = c.session;
    } else {
      chatSessionLost(sessions, project, err.status);
      settle(null, `✖ ${err.message}`);
    }
  }
  $("#chatlog").scrollTop = $("#chatlog").scrollHeight;
  chatAbort = null;
  void refresh();
}

// ---- LLM providers ----
/** Placeholder entry of the disabled dropdown; `data-i18n` lets a language switch retranslate it. */
function llmPlaceholder(key, text) {
  return `<option value="" data-i18n="${key}">${esc(text)}</option>`;
}

// Sequence number of the latest refreshLlm()/clearLlm(): calls overlap (chat open, setLlm, login), and a
// slower, older response must not overwrite a newer one.
let llmSeq = 0;

/** Empty, disabled dropdown without hint (signed out); also drops any refresh still in flight. */
function clearLlm() {
  llmSeq++;
  const sel = $("#llmselect");
  if (!sel) return;
  sel.innerHTML = "";
  sel.disabled = true;
  const modelSel = $("#llmmodelselect");
  if (modelSel) {
    modelSel.innerHTML = "";
    modelSel.classList.add("hidden");
  }
  $("#llmhint").hidden = true;
}

// Model picker for the chosen provider (ADR 0052 amendment): shown only when that provider
// carries a models list; the selection mirrors the persisted active model ("" = provider default).
function renderModelPicker(providers, data) {
  const sel = $("#llmmodelselect");
  if (!sel) return;
  const name = $("#llmselect").value || data.active;
  const prov = providers.find((p) => p.name === name);
  const models = (prov && prov.models) || [];
  if (!models.length) {
    sel.innerHTML = "";
    sel.classList.add("hidden");
    return;
  }
  const ids = models.map(connModelId).filter(Boolean);
  const active = data.active === name ? data.active_model || (prov && prov.model) || "" : "";
  if (active && !ids.includes(active)) ids.unshift(active); // an active model outside the list still shows
  sel.innerHTML = ids.map((id) => `<option value="${esc(id)}"${id === active ? " selected" : ""}>${esc(id)}</option>`).join("");
  sel.disabled = !data.active;
  sel.classList.remove("hidden");
}

// Lists exactly what the chat can switch between (GET /api/llm: LLM providers, not agent connections).
// Called whenever the session becomes usable, connections change and the chat opens.
async function refreshLlm() {
  const sel = $("#llmselect");
  if (!sel) return;
  const hint = $("#llmhint");
  const seq = ++llmSeq;
  try {
    const data = await api("/api/llm");
    if (seq !== llmSeq) return; // a newer call is (or was) in flight: its answer counts
    const providers = data.providers || [];
    const prev = sel.value || data.active;
    // Listed but none active (the built-in opencode connection is never active by fallback): a "choose" entry
    // first, so the dropdown does not show a provider the chat would not use and picking it fires `change`.
    const choose = providers.length && !data.active ? llmPlaceholder("llm.choose", t("llm.choose")) : "";
    sel.innerHTML = choose + providers.map((p) =>
      `<option value="${esc(p.name)}"${p.name === data.active ? " selected" : ""}>${esc(p.name)} · ${esc(p.model)}</option>`
    ).join("") || llmPlaceholder("llm.none", t("llm.none"));
    if (!sel.value && prev && data.active) sel.value = prev;
    sel.disabled = !providers.length;
    renderModelPicker(providers, data);
    // Nothing selectable: point to Settings — only for whoever can add a connection there.
    hint.hidden = providers.length > 0 || !canEditConnections();
  } catch (e) {
    if (seq !== llmSeq) return;
    sel.innerHTML = llmPlaceholder("llm.offline", t("llm.offline"));
    sel.disabled = true;
    const modelSel = $("#llmmodelselect");
    if (modelSel) {
      modelSel.innerHTML = "";
      modelSel.classList.add("hidden");
    }
    hint.hidden = true;
  }
}

// Switch the active provider (and optionally its model): one persisted active choice (ADR 0052 §5).
async function setLlm(name, model = "") {
  try {
    await api("/api/llm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(model ? { provider: name, model } : { provider: name }),
    });
    await refreshLlm();
  } catch (e) {
    alert(t("llm.switchFailed", { error: e.message }));
    void refreshLlm();
  }
}

// ---- Schedule view: cron outlook + one-time overrides ----
// Shows when which loops (cron) run next; run runs now
// (startRun) or set a one-time override ("15:05", "in 10 min",
// ISO-8601) → POST/DELETE /api/schedule/onetime, the scheduler fires it.
let schedData = null;
let schedOtTarget = null; // {project, loop} of the open one-time form

function fmtDur(s) {
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

// Queue section: cron times are only the plan — here you see what is actually
// running (elapsed) / queued (submission time + start estimate) / waiting for
// approval, plus worker and slot context (concurrency limits).
function renderQueue() {
  const q = schedData.queue || {};
  const pool = q.pool || { workers: 0, queue: 0 };
  const running = q.running || [];
  const queued = q.queued || [];
  const approval = q.approval || [];
  const resumes = q.queued_resumes || [];
  const chips = (q.projects || []).map((p) =>
    `<span class="sched-chip" title="${esc(t("sched.slotsTitle", { name: p.name, used: p.slots_used, limit: p.slots_limit }))}">${esc(p.name)} ${p.slots_used}/${p.slots_limit}</span>`
  ).concat((q.loops || []).map((l) =>
    `<span class="sched-chip" title="${esc(t("sched.loopSlotsTitle", { name: `${l.project}/${l.loop}`, used: l.running, limit: l.limit, waiting: l.waiting }))}">${esc(l.project)}/${esc(l.loop)} ${l.running}/${l.limit}${l.waiting ? ` +${l.waiting}` : ""}</span>`
  )).join(" ");
  const head = `<div class="sched-sec" title="${esc(t("sched.queueTitle"))}">${esc(t("sched.queueSection"))}</div>
    <div class="sched-queue-summary">${esc(t("sched.queueSummary", { workers: pool.workers, q: pool.queue, r: running.length }))} ${chips}</div>`;
  if (!running.length && !queued.length && !approval.length && !resumes.length) {
    return head + `<div class="sched-empty">${esc(t("sched.queueEmpty"))}</div>`;
  }
  const estLabel = (e) => (e === "now" ? t("sched.estNow") : e === "worker" ? t("sched.estWorker") : t("sched.estSlot"));
  const runningRows = running.map((r) => `<div class="schedrow q-running">
    <div class="schedrow-main">
      <span class="schedname">${esc(r.project)}/${esc(r.loop)}</span>
      <span class="badge trig">${esc(r.trigger)}</span>
      <span class="q-wait q-run" title="${esc(fmtDateTime(r.started))}">${esc(t("sched.qElapsed", { d: fmtDur(r.elapsed_s) }))}</span>
    </div>
  </div>`).join("");
  const queuedRows = queued.map((e) => `<div class="schedrow q-queued">
    <div class="schedrow-main">
      <span class="schedname">${esc(e.project)}/${esc(e.loop)}</span>
      <span class="badge trig">${esc(e.trigger)}</span>
      <span class="q-wait q-waiting">⏳ ${esc(t("sched.queuedSince", { t: fmtDateTime(e.queued_at) }))} · ${esc(estLabel(e.est))}</span>
    </div>
  </div>`).join("");
  const resumeRows = resumes.map((e) => `<div class="schedrow q-resume">
    <div class="schedrow-main">
      <span class="schedname">${esc(e.project)}/${esc(e.loop)}</span>
      <span class="q-wait q-waiting" title="${esc(queuedResumeApprovedText(e))}">⏳ ${esc(t("run.status.approval_queued"))} · ${esc(queuedResumeWaitText(e))}</span>
    </div>
  </div>`).join("");
  const approvalRows = approval.map((a) => `<div class="schedrow q-approval">
    <div class="schedrow-main">
      <span class="schedname">${esc(a.project)}/${esc(a.loop)}</span>
      <span class="q-wait q-approval-wait">🔒 ${esc(t("sched.approvalWait"))}</span>
    </div>
  </div>`).join("");
  return head + runningRows + queuedRows + resumeRows + approvalRows;
}

function setSchedule(open) {
  state.schedOpen = open;
  $("#schedpanel").classList.toggle("hidden", !open);
  $("#schattoggle").classList.toggle("active", open);
  if (open) {
    void refreshSchedule();
    state.schedTimer = setInterval(() => void refreshSchedule(), 5000);
  } else if (state.schedTimer) {
    clearInterval(state.schedTimer);
    state.schedTimer = null;
  }
}

async function refreshSchedule() {
  try {
    schedData = await api("/api/schedule");
  } catch (e) {
    if (state.schedOpen) {
      $("#schedbody").innerHTML = `<div class="sched-err">${esc(t("sched.loadFailed", { error: e.message }))}</div>`;
    }
    return;
  }
  if (state.schedOpen) renderSchedule();
}

// One-time form (⏱ button of a row). Rebuilt only on open/close —
// not on the 5-s refresh, otherwise input and focus would be lost.
function renderSchedForm() {
  const form = $("#schedform");
  if (schedOtTarget) {
    form.innerHTML = `<div class="schedform">
      <span class="schedname">${esc(schedOtTarget.project)}/${esc(schedOtTarget.loop)}</span>
      <input id="sched-when" placeholder="${esc(t("sched.onetimePlaceholder"))}" autocomplete="off">
      <button class="run" data-act="sched-ot-submit">${esc(t("sched.onetimeSet"))}</button>
      <button class="ghost" data-act="sched-ot-close">✕</button>
    </div>`;
    const inp = $("#sched-when");
    if (inp) inp.focus();
  } else {
    form.innerHTML = "";
  }
}

function renderSchedule() {
  if (!schedData) return;
  const rows = (schedData.loops || []).map((l) => {
    const next = (l.next || []).slice(0, 3).map((x) => esc(fmtDateTime(x))).join(" · ");
    const ot = l.onetime;
    return `<div class="schedrow">
      <div class="schedrow-main">
        <span class="schedname">${esc(l.project)}/${esc(l.loop)}</span>
        <span class="badge trig">${esc(l.cron)}</span>
        ${l.effective_state !== "active" ? stateBadge({ state: l.effective_state }) : ""}
      </div>
      <div class="schednext" title="${esc(t("sched.nextTitle"))}">${esc(t("sched.next"))}: ${next || "—"}</div>
      ${l.last ? badge(statusLabel(l.last.status), l.last.status) : badge(t("detail.neverRun"), "dim")}
      ${ot ? `<span class="sched-ot" title="${esc(t("sched.onetimePendingTitle"))}">⏱ ${esc(fmtDateTime(ot.at))}${ot.note ? ` · ${esc(ot.note)}` : ""}</span>` : ""}
      <span class="schedactions">
        <button class="run" title="${esc(t("sched.runNowTitle"))}" data-act="sched-run-now" data-project="${esc(l.project)}" data-loop="${esc(l.loop)}">${esc(t("sched.runNow"))}</button>
        <button class="ghost" title="${esc(t("sched.onetimeTitle"))}" data-act="sched-ot-open" data-project="${esc(l.project)}" data-loop="${esc(l.loop)}">⏱</button>
      </span>
    </div>`;
  }).join("");
  const pending = (schedData.onetime || []).map((e) => `<div class="schedrow">
    <div class="schedrow-main"><span class="schedname">${esc(e.project)}/${esc(e.loop)}</span>
      <span class="sched-ot">⏱ ${esc(fmtDateTime(e.at))}${e.note ? ` · ${esc(e.note)}` : ""}</span></div>
    <span class="schedactions"><button class="ghost" title="${esc(t("sched.onetimeCancelTitle"))}"
      data-act="sched-ot-cancel" data-project="${esc(e.project)}" data-loop="${esc(e.loop)}">✕</button></span>
  </div>`).join("");
  $("#schedbody").innerHTML = `
    ${renderQueue()}
    <div class="sched-sec">${esc(t("sched.cronSection"))}</div>
    ${rows || `<div class="sched-empty">${esc(t("sched.noCron"))}</div>`}
    ${pending ? `<div class="sched-sec">${esc(t("sched.onetimeSection"))}</div>` + pending : ""}`;
}

function schedOtOpen(project, loop) {
  schedOtTarget = { project, loop };
  renderSchedForm();
}

function schedOtClose() {
  schedOtTarget = null;
  renderSchedForm();
}

async function schedOnetimeSubmit() {
  const when = ($("#sched-when") || { value: "" }).value;
  const target = schedOtTarget;
  if (!target) return;
  try {
    await api("/api/schedule/onetime", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project: target.project, loop: target.loop, when }),
    });
    schedOtClose();
    await refreshSchedule();
  } catch (e) {
    alert(t("sched.onetimeFailed", { error: e.detail || e.message }));
  }
}

async function schedOnetimeCancel(project, loop) {
  try {
    await api("/api/schedule/onetime", {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project, loop }),
    });
    await refreshSchedule();
  } catch (e) {
    alert(t("sched.onetimeFailed", { error: e.detail || e.message }));
  }
}

// ---- Chat panel height preference (localStorage, like the language choice in app.js) ----
const CHAT_HEIGHT_KEY = "fabrikant.chatHeight";
const CHAT_DEFAULT_HEIGHT = 340;
const CHAT_MIN_HEIGHT = 180;
const CHAT_MAX_VIEWPORT_RATIO = 0.8;

/** Clamp a panel height to the usable range: at least the minimum, at most 80% of the viewport. */
function clampChatHeight(height) {
  const max = Math.max(CHAT_MIN_HEIGHT, Math.floor(window.innerHeight * CHAT_MAX_VIEWPORT_RATIO));
  return Math.min(max, Math.max(CHAT_MIN_HEIGHT, Math.round(height)));
}

/** Apply one height value to the panel and its scroll compensation (both read `--chat-h`). */
function applyChatHeight(height) {
  document.documentElement.style.setProperty("--chat-h", `${height}px`);
}

/** Current rendered panel height (falls back to the default if the CSS variable is unreadable). */
function chatHeight() {
  const raw = getComputedStyle(document.documentElement).getPropertyValue("--chat-h");
  const parsed = Number.parseFloat(raw);
  return Number.isFinite(parsed) ? parsed : CHAT_DEFAULT_HEIGHT;
}

/** Restore the stored height, clamping out-of-bounds values and falling back on unreadable ones. */
function restoreChatHeight() {
  let stored = null;
  try {
    stored = localStorage.getItem(CHAT_HEIGHT_KEY);
  } catch (e) {
    /* private mode */
  }
  const parsed = stored === null || stored.trim() === "" ? Number.NaN : Number(stored);
  applyChatHeight(clampChatHeight(Number.isFinite(parsed) ? parsed : CHAT_DEFAULT_HEIGHT));
}

function saveChatHeight(height) {
  try {
    localStorage.setItem(CHAT_HEIGHT_KEY, String(height));
  } catch (e) {
    /* private mode */
  }
}

let chatDrag = null;
const chatResizeHandle = $("#chatresize");
chatResizeHandle.addEventListener("pointerdown", (e) => {
  chatDrag = { startY: e.clientY, startHeight: $("#chatpanel").getBoundingClientRect().height };
  chatResizeHandle.classList.add("dragging");
  e.preventDefault();
});
document.addEventListener("pointermove", (e) => {
  if (!chatDrag) return;
  applyChatHeight(clampChatHeight(chatDrag.startHeight + (chatDrag.startY - e.clientY)));
});
function endChatDrag() {
  if (!chatDrag) return;
  chatDrag = null;
  chatResizeHandle.classList.remove("dragging");
  saveChatHeight(chatHeight());
}
document.addEventListener("pointerup", endChatDrag);
document.addEventListener("pointercancel", endChatDrag);
window.addEventListener("resize", () => applyChatHeight(clampChatHeight(chatHeight())));
restoreChatHeight();

function setChat(open) {
  $("#chatpanel").classList.toggle("hidden", !open);
  document.body.classList.toggle("chat-open", open);
}
$("#chattoggle").addEventListener("click", () => {
  const open = $("#chatpanel").classList.contains("hidden");
  setChat(open);
  if (open && sessionReady()) void refreshLlm(); // picks up connections changed elsewhere
});
$("#llmhint").addEventListener("click", () => void openSettings());
$("#chatclose").addEventListener("click", () => setChat(false));
$("#schattoggle").addEventListener("click", () => setSchedule($("#schedpanel").classList.contains("hidden")));
$("#schedclose").addEventListener("click", () => setSchedule(false));
$("#chatform").addEventListener("submit", (e) => void chatSend(e));
$("#llmselect").addEventListener("change", (e) => void setLlm(e.target.value));
$("#llmmodelselect").addEventListener("change", (e) => void setLlm($("#llmselect").value, e.target.value));
$("#langtoggle").addEventListener("click", toggleLang);

setInterval(() => { $("#clock").textContent = new Date().toLocaleTimeString(i18nLocale()); }, 1000);
$("#fhost").textContent = location.host;
$("#runclose").addEventListener("click", closeRun);
document.querySelectorAll("#runtabs button").forEach((b) => {
  b.addEventListener("click", () => showRunTab(b.dataset.tab));
});
$("#runbackdrop").addEventListener("click", closeRun);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#settingspanel").classList.contains("hidden")) closeSettings();
  else if (e.key === "Escape" && !$("#runpanel").classList.contains("hidden")) closeRun();
  else onGraphKey(e); // only when no modal panel took the key
});
$("#loginform").addEventListener("submit", (e) => void doLogin(e));
$("#logout").addEventListener("click", () => void doLogout());
// Delegated handlers (issue #268): the containers are static in index.html,
// so one listener each suffices for all dynamically rendered [data-act] elements.
$("#projects").addEventListener("click", onProjectsClick);
$("#detail").addEventListener("click", onDetailClick);
$("#graphctx").addEventListener("click", onGraphCtxClick);
$("#schedpanel").addEventListener("click", onSchedClick);
$("#inbox").addEventListener("click", onInboxClick);
$("#runlog").addEventListener("click", (e) => {
  if (e.target.closest(".rsoutput")) return; // let output text be clicked/selected
  const selection = window.getSelection();
  if (selection && !selection.isCollapsed) return;
  const el = e.target.closest("[data-trace-step]");
  if (el) openTraceStep(el.dataset.traceStep);
});
$("#runactions").addEventListener("click", (e) => {
  const el = e.target.closest("[data-act=run-resume]");
  if (el) { void resumeDecidedRun(el.dataset.project, el.dataset.run); return; }
  const cancel = e.target.closest("[data-act=run-cancel]");
  if (cancel) {
    const rec = runPanelRec;
    if (!rec || !confirm(t("run.cancelConfirm", { runId: rec.id }))) return;
    void postJson(`/api/run/${encodeURIComponent(rec.id)}/cancel`, { project: rec.project })
      .then(() => api(`/api/run/${encodeURIComponent(rec.id)}?project=${encodeURIComponent(rec.project || "")}`))
      .then((fresh) => { runPanelRec = fresh; setRunStatus(fresh.status); renderRunActions(fresh.status); })
      .catch(() => {});
  }
});
$("#inbox").addEventListener("change", onInboxChange);
$("#memory").addEventListener("click", onMemoryClick);
$("#memory").addEventListener("change", onMemoryChange);
$("#dashboard").addEventListener("click", onDashboardClick);
$("#dashboard").addEventListener("change", onDashboardChange);
$("#dashboard").addEventListener("input", onDashboardInput);
$("#detail").addEventListener("click", onFlowClick);
$("#detail").addEventListener("change", onFlowChange);
document.addEventListener("keydown", onFlowKey);
window.addEventListener("hashchange", applyRoute);
// Leaving the run modal for its inbox entry: close the modal, the hash change renders the entry.
document.addEventListener("click", (e) => { if (e.target.closest("[data-act='run-to-inbox']")) closeRun(); });
// Keep the user's choice: the auto-refresh renders the card again (the click comes before the browser toggles it).
document.addEventListener("click", (e) => {
  const summary = e.target.closest("[data-act='toggle-overview']");
  if (summary) overviewOpen[summary.dataset.view] = !summary.parentElement.open;
});
// Project overview link (run view / decision request): leave the inbox or modal and select the project.
document.addEventListener("click", (e) => {
  const link = e.target.closest("[data-act='open-project']");
  if (!link) return;
  e.preventDefault();
  if (!$("#runpanel").classList.contains("hidden")) closeRun();
  if (location.hash && location.hash !== "#/") history.replaceState(null, "", "#/");
  applyRoute();
  selectProject(link.dataset.name);
});
$("#schedpanel").addEventListener("keydown", onSchedKeydown);
// i18n: load catalogs, resolve the language (localStorage > browser > "en") and
// apply it (static + dynamic views). The chat greeting is content —
// it only appears once the language is known.
const i18nReady = i18nLoad().then(() => {
  i18n.lang = i18nResolve();
  i18nApply();
  chatAdd("fabrikant", t("chat.greeting"));
});
// Start only after the catalogs: otherwise the first refresh() renders raw keys.
void i18nReady.then(initSession).catch(() => setHealth(false));
setInterval(() => { if (i18n.ready && sessionReady()) void refresh(); }, 5000);
