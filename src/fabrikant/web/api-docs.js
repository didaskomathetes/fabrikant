/* Minimal read-only API explorer over /api/openapi.json.
 * Everything is rendered with DOM APIs (no inline scripts or innerHTML), so the page works
 * under a strict Content-Security-Policy and needs no CDN assets. */
(function () {
  "use strict";

  var nav = document.getElementById("nav");
  var detail = document.getElementById("detail");

  // ---- i18n (ADR 0049): same catalogs and stored language choice as app.js ----
  var LANGS = ["de", "en"];
  var DEFAULT_LANG = "en";
  var LANG_KEY = "fabrikant.lang";
  var catalogs = {};
  var lang = DEFAULT_LANG;

  function resolveLang() {
    var stored = null;
    try { stored = localStorage.getItem(LANG_KEY); } catch (e) { /* private mode */ }
    if (stored && LANGS.indexOf(stored) !== -1) return stored;
    var browser = (navigator.language || "").toLowerCase().slice(0, 2);
    return LANGS.indexOf(browser) !== -1 ? browser : DEFAULT_LANG;
  }

  function t(key, vars) {
    var text = (catalogs[lang] && catalogs[lang][key]) ||
      (catalogs[DEFAULT_LANG] && catalogs[DEFAULT_LANG][key]) || key;
    if (vars) Object.keys(vars).forEach(function (name) {
      text = text.split("{" + name + "}").join(String(vars[name]));
    });
    return text;
  }

  function loadCatalogs() {
    return Promise.all(LANGS.map(function (code) {
      return fetch("/i18n/" + code + ".json")
        .then(function (response) { return response.ok ? response.json() : {}; })
        .catch(function () { return {}; });
    })).then(function (loaded) {
      LANGS.forEach(function (code, index) { catalogs[code] = loaded[index]; });
    });
  }

  function applyLanguage() {
    document.documentElement.lang = lang;
    document.title = t("apiDocs.title");
    document.querySelectorAll("[data-i18n]").forEach(function (node) {
      node.textContent = t(node.dataset.i18n);
    });
    document.querySelectorAll("[data-i18n-aria]").forEach(function (node) {
      node.setAttribute("aria-label", t(node.dataset.i18nAria));
    });
  }

  function el(tag, text, className) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function addField(root, label, value) {
    var p = el("p");
    p.appendChild(el("strong", label + ": "));
    p.appendChild(el("code", typeof value === "string" ? value : JSON.stringify(value)));
    root.appendChild(p);
  }

  function renderOperation(method, path, op) {
    detail.textContent = "";
    var heading = el("h2");
    heading.appendChild(el("span", method.toUpperCase() + " ", "method"));
    heading.appendChild(el("code", path));
    detail.appendChild(heading);
    if (op.description) detail.appendChild(el("p", op.description));
    if (op["x-fabrikant-role"]) addField(detail, t("apiDocs.role"), op["x-fabrikant-role"]);
    if (op.security && op.security.length) addField(detail, t("apiDocs.security"), op.security);
    if (op.parameters && op.parameters.length) {
      detail.appendChild(el("h3", t("apiDocs.parameters")));
      op.parameters.forEach(function (param) {
        var label = param.in + " " + param.name;
        if (param.required) label = t("apiDocs.requiredParam", { param: label });
        addField(detail, label, param.schema || {});
      });
    }
    if (op.requestBody) {
      detail.appendChild(el("h3", t("apiDocs.requestBody")));
      detail.appendChild(el("pre", JSON.stringify(op.requestBody, null, 2)));
    }
    detail.appendChild(el("h3", t("apiDocs.responses")));
    detail.appendChild(el("pre", JSON.stringify(op.responses, null, 2)));
  }

  function render(doc) {
    nav.textContent = "";
    var groups = {};
    Object.keys(doc.paths || {}).forEach(function (path) {
      Object.keys(doc.paths[path]).forEach(function (method) {
        var op = doc.paths[path][method];
        var tag = (op.tags && op.tags[0]) || "other";
        if (!groups[tag]) groups[tag] = [];
        groups[tag].push({ method: method, path: path, op: op });
      });
    });
    Object.keys(groups).sort().forEach(function (tag) {
      nav.appendChild(el("div", tag === "other" ? t("apiDocs.other") : tag, "group"));
      groups[tag].forEach(function (item) {
        var button = el("button", null, "endpoint");
        button.type = "button";
        button.appendChild(el("span", item.method.toUpperCase(), "method"));
        button.appendChild(el("span", item.path));
        button.addEventListener("click", function () {
          Array.prototype.forEach.call(nav.querySelectorAll(".endpoint"), function (other) {
            other.removeAttribute("aria-current");
          });
          button.setAttribute("aria-current", "true");
          renderOperation(item.method, item.path, item.op);
        });
        nav.appendChild(button);
      });
    });
    detail.textContent = "";
    detail.appendChild(el("p", t("apiDocs.select")));
  }

  lang = resolveLang();
  loadCatalogs()
    .then(function () {
      applyLanguage();
      return fetch("/api/openapi.json");
    })
    .then(function (response) {
      if (!response.ok) throw new Error("HTTP " + response.status);
      return response.json();
    })
    .then(render)
    .catch(function (error) {
      detail.textContent = t("apiDocs.loadFailed", { error: error.message });
    });
})();
