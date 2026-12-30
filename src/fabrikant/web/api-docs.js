/* Minimal read-only API explorer over /api/openapi.json.
 * Everything is rendered with DOM APIs (no inline scripts or innerHTML), so the page works
 * under a strict Content-Security-Policy and needs no CDN assets. */
(function () {
  "use strict";

  var nav = document.getElementById("nav");
  var detail = document.getElementById("detail");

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
    if (op["x-fabrikant-role"]) addField(detail, "Minimum role / auth", op["x-fabrikant-role"]);
    if (op.security && op.security.length) addField(detail, "Security", op.security);
    if (op.parameters && op.parameters.length) {
      detail.appendChild(el("h3", "Parameters"));
      op.parameters.forEach(function (param) {
        addField(detail, param.in + " " + param.name + (param.required ? " (required)" : ""), param.schema || {});
      });
    }
    if (op.requestBody) {
      detail.appendChild(el("h3", "Request body"));
      detail.appendChild(el("pre", JSON.stringify(op.requestBody, null, 2)));
    }
    detail.appendChild(el("h3", "Responses"));
    detail.appendChild(el("pre", JSON.stringify(op.responses, null, 2)));
  }

  function render(doc) {
    nav.textContent = "";
    var groups = {};
    Object.keys(doc.paths || {}).forEach(function (path) {
      Object.keys(doc.paths[path]).forEach(function (method) {
        var op = doc.paths[path][method];
        var tag = (op.tags && op.tags[0]) || "other";
        (groups[tag] = groups[tag] || []).push({ method: method, path: path, op: op });
      });
    });
    Object.keys(groups).sort().forEach(function (tag) {
      nav.appendChild(el("div", tag, "group"));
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
    detail.appendChild(el("p", "Select an endpoint."));
  }

  fetch("/api/openapi.json")
    .then(function (response) {
      if (!response.ok) throw new Error("HTTP " + response.status);
      return response.json();
    })
    .then(render)
    .catch(function (error) {
      detail.textContent = "Could not load /api/openapi.json: " + error.message;
    });
})();
