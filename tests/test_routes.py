"""The server's route table (``fabrikant.server.handler.ROUTES``): matching, authorization and completeness."""

from __future__ import annotations

import http.client
import re
from urllib.parse import urlsplit

import pytest

from fabrikant import auth
from fabrikant.copilot import mcp_http
from fabrikant.routes import Route, find_route
from fabrikant.server import INTAKE_PATH_PREFIXES, ROUTES

PARAMETER = re.compile(r"<[a-z_]+>")
SIGNED = "signature"
BEARER = "API token"
PUBLIC = "public"
VIEW, OPER, ADM = auth.ROLES

#: Who may call what. A new route or a changed role has to be written down here too.
EXPECTED_ACCESS = {
    PUBLIC: [
        "GET /api/health",
        "GET /api/session",
        "POST /api/login",
        "GET /api/login/oidc",
        "GET /api/oidc/callback",
    ],
    VIEW: [
        "POST /api/logout",
        "GET /api/openapi.json",
        "GET /api/docs",
        "GET /api/projects",
        "GET /api/projects/<name>",
        "GET /api/projects/<name>/spec",
        "GET /api/projects/<name>/spec.yaml",
        "GET /api/projects/<name>/flow",
        "GET /api/projects/<name>/model-stats",
        "GET /api/templates/<name>/params",
        "GET /api/projects/<name>/branches",
        "GET /api/runs",
        "GET /api/run/<id>",
        "GET /api/run/<id>/log",
        "GET /api/run/<id>/stream",
        "GET /api/run/<id>/transcript",
        "GET /api/run/<id>/events",
        "GET /api/approvals",
        "GET /api/decision-requests",
        "GET /api/decision-requests/<id>",
        "GET /api/decision-requests/<id>/file",
        "GET /api/memories",
        "GET /api/memories/<id>",
        "GET /api/start",
        "GET /api/schedule",
        "GET /api/retry-chains",
        "GET /api/llm",
        "GET /api/connections",
        "GET /api/kpis",
        "GET /api/kpis/costs",
        "GET /api/kpis/dashboard",
        "GET /api/metrics",
        "GET /api/observability/alerts",
        "GET /api/observability/kill-switch",
        "GET /api/run/<id>/live",
        "GET /api/chat/sessions",
        "GET /api/chat/sessions/<id>",
        "GET /api/tokens",
        "POST /api/tokens",
        "DELETE /api/tokens/<id>",
    ],
    OPER: [
        "POST /api/projects",
        "PUT /api/projects/<name>/spec",
        "POST /api/projects/<name>/state",
        "POST /api/runs",
        "POST /api/schedule/onetime",
        "DELETE /api/schedule/onetime",
        "POST /api/approve",
        "POST /api/reject",
        "POST /api/run/<id>/cancel",
        "POST /api/retry-chains/dismiss",
        "POST /api/retry-chains/retry-now",
        "POST /api/chat",
        "POST /api/chat/cancel",
        "DELETE /api/chat/sessions/<id>",
        "POST /api/decision-requests",
        "POST /api/decision-requests/<id>/respond",
        "POST /api/decision-requests/<id>/withdraw",
    ],
    ADM: [
        "POST /api/projects/<name>/branch",
        "POST /api/llm",
        "PUT /api/connections/<name>",
        "DELETE /api/connections/<name>",
        "POST /api/connections/<name>/test",
    ],
    SIGNED: ["POST /api/webhook/<project>/<loop>", "POST /api/alert/<project>/<loop>"],
    BEARER: ["POST /api/mcp", "GET /api/mcp", "DELETE /api/mcp", "POST /api/memory-gateway"],
}


def _key(route: Route) -> str:
    return f"{route.method} {route.path}"


def _access(route: Route) -> str:
    if route.signed:
        return SIGNED
    if route.bearer:
        return BEARER
    return auth.required_role(route.method, _example(route)) or PUBLIC


def _example(route: Route) -> str:
    return PARAMETER.sub("x", route.path)


def test_every_route_has_the_expected_access():
    expected = {key: access for access, keys in EXPECTED_ACCESS.items() for key in keys}
    actual = {_key(r): _access(r) for r in ROUTES}

    assert actual == expected
    assert len(actual) == len(ROUTES), "a route is listed twice"


def test_exactly_the_intake_routes_skip_the_auth_checks():
    assert sorted(r.prefix for r in ROUTES if r.signed) == sorted(INTAKE_PATH_PREFIXES)


def test_the_chat_mcp_endpoint_is_not_on_the_main_server():
    # It has its own listener (ADR 0078 "Chat copilot"): the HTTP API never serves it.
    assert find_route(ROUTES, "POST", mcp_http.PATH) is None


@pytest.mark.parametrize("route", ROUTES, ids=_key)
def test_a_request_reaches_only_its_own_route(route):
    path = _example(route)

    assert [r for r in ROUTES if r.match(route.method, path) is not None] == [route]


@pytest.mark.parametrize("route", ROUTES, ids=_key)
def test_every_route_is_documented(route):
    assert route.summary


@pytest.mark.parametrize("route", [r for r in ROUTES if PARAMETER.search(r.path) and not r.signed], ids=_key)
def test_a_parameter_is_one_segment(route):
    assert route.match(route.method, PARAMETER.sub("../x", route.path)) is None


def test_match_returns_the_parameters():
    route = Route("GET", "/api/a/<name>/b.yaml", lambda h: None, "s")

    assert route.match("GET", "/api/a/p1/b.yaml") == ("p1",)
    assert route.match("GET", "/api/a/p1/bxyaml") is None
    assert route.match("POST", "/api/a/p1/b.yaml") is None
    assert find_route([route], "GET", "/api/other") is None


def test_a_signed_route_takes_every_path_below_its_prefix():
    route = Route("POST", "/in/<project>/<loop>", lambda h: None, "s", signed=True)

    assert route.match("POST", "/in/a/b/c") == ("/in/a/b/c",)
    assert route.match("POST", "/in") is None


def _status(url: str, method: str, path: str) -> int:
    """Request without credentials; ``path`` is sent as written (no client-side normalization)."""
    conn = http.client.HTTPConnection(urlsplit(url).netloc, timeout=10)
    try:
        conn.request(method, path, b"{}" if method != "GET" else None)
        return conn.getresponse().status
    finally:
        conn.close()


@pytest.mark.parametrize("route", [r for r in ROUTES if not (r.signed or r.bearer)], ids=_key)
def test_anonymous_is_refused_unless_the_route_is_public(live_server, monkeypatch, route):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    public = _key(route) in EXPECTED_ACCESS[PUBLIC]
    # The OIDC routes are unknown paths unless that mode is on; logging in with `{}` is a 401 of its own.
    status = _status(live_server(), route.method, _example(route))

    if not public:
        assert status == 401
    elif route.path != "/api/login":
        assert status != 401
