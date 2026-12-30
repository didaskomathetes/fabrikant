"""OpenAPI document and interactive API docs generated from the route table (issue #634)."""

from __future__ import annotations

import http.client
import importlib.metadata
import json
from urllib.parse import urlsplit

from fabrikant import auth
from fabrikant.openapi import build_document, document
from fabrikant.routes import Route
from fabrikant.server import ROUTES


def _get(url: str, path: str, method: str = "GET", headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection(urlsplit(url).netloc, timeout=10)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read(), dict(resp.getheaders())
    finally:
        conn.close()


def test_every_route_appears_in_the_document():
    doc = build_document(ROUTES)
    actual = {(method.upper(), path) for path, operations in doc["paths"].items() for method in operations}
    expected = {(route.method, route.path.replace("<", "{").replace(">", "}")) for route in ROUTES}

    assert actual == expected


def test_document_describes_methods_auth_and_payloads():
    routes = [
        Route(
            "POST",
            "/api/things/<name>",
            lambda _h: None,
            "Create a thing",
            query="dry_run=&mode=",
            body='{"name","count"?,"choice"|"other"}',
        ),
        Route("GET", "/api/things/<name>", lambda _h: None, "Get a thing"),
        Route("POST", "/api/hook/<name>", lambda _h: None, "Signed hook", signed=True),
        Route("POST", "/api/mcp", lambda _h: None, "MCP", bearer=True),
        Route(
            "POST",
            "/api/memory-gateway",
            lambda _h: None,
            "Memory gateway",
            bearer=True,
            docs_auth="gateway credential + run token",
        ),
        Route("GET", "/api/health", lambda _h: None, "Liveness"),
    ]
    doc = build_document(routes)

    assert doc["openapi"] == "3.1.0"
    security = doc["components"]["securitySchemes"]
    assert security["sessionCookie"]["in"] == "cookie"
    assert security["sessionCookie"]["name"] == auth.COOKIE_NAME
    assert security["csrfHeader"]["name"] == auth.CSRF_HEADER
    assert security["machineToken"]["scheme"] == "bearer"
    assert security["userApiToken"]["scheme"] == "bearer"
    assert security["memoryGatewayToken"]["scheme"] == "bearer"
    assert "bearerAuth" not in security

    post = doc["paths"]["/api/things/{name}"]["post"]
    assert post["summary"] == "Create a thing"
    assert post["description"] == "Create a thing"
    assert post["x-fabrikant-role"] == "operator"
    assert post["security"] == [{"sessionCookie": [], "csrfHeader": []}, {"machineToken": []}]
    params = {p["name"]: p for p in post["parameters"]}
    assert params["name"] == {"name": "name", "in": "path", "required": True, "schema": {"type": "string"}}
    assert params["dry_run"]["in"] == "query" and params["mode"]["in"] == "query"
    schema = post["requestBody"]["content"]["application/json"]["schema"]
    assert schema["properties"] == {"name": {}, "count": {}, "choice": {}, "other": {}}
    assert schema["required"] == ["name"]

    get = doc["paths"]["/api/things/{name}"]["get"]
    assert get["security"] == [{"sessionCookie": []}, {"machineToken": []}]
    assert doc["paths"]["/api/hook/{name}"]["post"]["security"] == []
    assert doc["paths"]["/api/hook/{name}"]["post"]["x-fabrikant-role"] == "signature"
    assert doc["paths"]["/api/mcp"]["post"]["security"] == [{"userApiToken": []}]
    assert doc["paths"]["/api/mcp"]["post"]["x-fabrikant-role"] == "API token (role per tool)"
    gateway = doc["paths"]["/api/memory-gateway"]["post"]
    assert gateway["security"] == [{"memoryGatewayToken": []}]
    assert gateway["x-fabrikant-role"] == "gateway credential + run token"
    assert doc["paths"]["/api/health"]["get"]["security"] == []
    assert doc["paths"]["/api/health"]["get"]["x-fabrikant-role"] == "public"


def test_non_brace_body_sketch_and_optional_nothing():
    doc = build_document(
        [
            Route("POST", "/api/mcp", lambda _h: None, "MCP", body="JSON-RPC", bearer=True),
            Route("POST", "/api/items", lambda _h: None, "Items", body='{"name","optional"?}'),
        ]
    )

    rpc = doc["paths"]["/api/mcp"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert rpc == {"type": "object", "description": "JSON-RPC"}
    items = doc["paths"]["/api/items"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert items == {"type": "object", "properties": {"name": {}, "optional": {}}, "required": ["name"]}


def test_document_uses_package_version(monkeypatch):
    assert document()["info"]["version"]

    def missing(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError

    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert document()["info"]["version"] == "0"


def test_session_cookie_scheme_uses_configured_cookie_name(monkeypatch):
    monkeypatch.setenv("FABRIKANT_COOKIE_NAME", "fab_custom")
    scheme = build_document([])["components"]["securitySchemes"]["sessionCookie"]
    assert scheme["name"] == "fab_custom"
    monkeypatch.setenv("FABRIKANT_COOKIE_NAME", "__Host-fabrikant_session")
    monkeypatch.setenv("FABRIKANT_COOKIE_SECURE", "1")
    scheme = build_document([])["components"]["securitySchemes"]["sessionCookie"]
    assert scheme["name"] == "__Host-fabrikant_session"


def test_real_routes_use_the_matching_auth_scheme():
    doc = build_document(ROUTES)
    assert doc["paths"]["/api/runs"]["get"]["security"] == [{"sessionCookie": []}, {"machineToken": []}]
    assert doc["paths"]["/api/runs"]["post"]["security"] == [
        {"sessionCookie": [], "csrfHeader": []},
        {"machineToken": []},
    ]
    assert doc["paths"]["/api/mcp"]["post"]["security"] == [{"userApiToken": []}]
    assert doc["paths"]["/api/memory-gateway"]["post"]["security"] == [{"memoryGatewayToken": []}]
    assert doc["paths"]["/api/webhook/{project}/{loop}"]["post"]["security"] == []


def test_non_api_signed_route_uses_intake_tag():
    doc = build_document([Route("POST", "/in/<project>/<loop>", lambda _h: None, "Signed hook", signed=True)])

    operation = doc["paths"]["/in/{project}/{loop}"]["post"]
    assert operation["tags"] == ["intake"]
    assert operation["x-fabrikant-role"] == "signature"


def test_openapi_and_docs_need_the_viewer_role_and_are_self_hosted(live_server, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.setenv("FABRIKANT_TOKEN", "machine-secret")
    assert auth.required_role("GET", "/api/openapi.json") == auth.VIEWER
    assert auth.required_role("GET", "/api/docs") == auth.VIEWER
    url = live_server()

    assert _get(url, "/api/openapi.json")[0] == 401
    assert _get(url, "/api/docs")[0] == 401

    headers = {"Authorization": "Bearer machine-secret"}
    status, body, _ = _get(url, "/api/openapi.json", headers=headers)
    assert status == 200
    doc = json.loads(body)
    assert doc == document()

    status, body, headers = _get(url, "/api/docs", headers=headers)
    assert status == 200 and "text/html" in headers["Content-Type"]
    assert b"/api-docs.js" in body and b"/api-docs.css" in body
    assert b"cdn" not in body.lower()
    assert b'<script src="/api-docs.js"></script>' in body

    for asset in ("/api-docs.js", "/api-docs.css"):
        status, body, _ = _get(url, asset)
        assert status == 200 and body
