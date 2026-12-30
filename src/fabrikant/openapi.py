"""OpenAPI 3.1 document generated from the HTTP route table.

The document is derived from :data:`fabrikant.server.handler.ROUTES` so new routes show up
automatically. Route metadata only carries summary, query/body sketches and auth flags; payload
schemas are therefore inferred from those sketches rather than hand-maintained.
"""

from __future__ import annotations

import importlib.metadata
import re
from collections.abc import Iterable
from typing import Any

from . import auth
from .routes import Route

_PARAMETER = re.compile(r"<([a-z_]+)>")
_BODY_FIELD = re.compile(r'"([^"]+)"(\?)?(\|)?')
_QUERY_FIELD = re.compile(r"^[a-z_][a-z0-9_]*$")
_CSRF_HEADER = auth.CSRF_HEADER
_SESSION_COOKIE = auth.COOKIE_NAME
_BEARER = "bearerAuth"
_SESSION = "sessionCookie"
_CSRF = "csrfHeader"


def _version() -> str:
    try:
        return importlib.metadata.version("fabrikant")
    except importlib.metadata.PackageNotFoundError:
        return "0"


def _body_schema(sketch: str) -> dict[str, Any]:
    if not sketch.startswith("{"):
        return {"type": "object", "description": sketch}
    properties: dict[str, Any] = {}
    required: list[str] = []
    fields = _BODY_FIELD.findall(sketch)
    for index, (name, optional, alternative) in enumerate(fields):
        properties[name] = {}
        part_of_alternative = bool(alternative) or (index > 0 and bool(fields[index - 1][2]))
        if not optional and not part_of_alternative:
            required.append(name)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _query_parameters(query: str) -> list[dict[str, Any]]:
    if not query:
        return []
    names = [part.split("=", 1)[0].strip() for part in query.split("&")]
    return [
        {"name": name, "in": "query", "required": False, "schema": {"type": "string"}}
        for name in names
        if _QUERY_FIELD.fullmatch(name)
    ]


def _role(route: Route) -> str:
    if route.signed:
        return "signature"
    if route.docs_auth:
        return route.docs_auth
    if route.bearer:
        return "API token (role per tool)"
    return auth.required_role(route.method, route.path) or "public"


def _security(route: Route) -> list[dict[str, list[str]]]:
    if route.signed or _role(route) == "public":
        return []
    if route.bearer:
        return [{_BEARER: []}]
    if route.method in ("GET", "HEAD"):
        return [{_SESSION: []}, {_BEARER: []}]
    return [{_SESSION: [], _CSRF: []}, {_BEARER: []}]


def _operation(route: Route) -> dict[str, Any]:
    path = _PARAMETER.sub(r"{\1}", route.path)
    parameters = [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
        for name in _PARAMETER.findall(route.path)
    ]
    parameters.extend(_query_parameters(route.query))
    operation: dict[str, Any] = {
        "summary": route.summary,
        "description": route.summary,
        "operationId": f"{route.method.lower()}_{path.strip('/').replace('/', '_').replace('{', '').replace('}', '')}",
        "tags": [path.strip("/").split("/")[1] if path.startswith("/api/") else "intake"],
        "x-fabrikant-role": _role(route),
        "security": _security(route),
        "responses": {
            "200": {"description": "Successful response"},
            "400": {
                "description": "Invalid request",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
            },
            "401": {"description": "Authentication required"},
            "403": {"description": "Insufficient role, CSRF token or origin"},
        },
    }
    if parameters:
        operation["parameters"] = parameters
    if route.body:
        operation["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": _body_schema(route.body)}},
        }
    return operation


def build_document(routes: Iterable[Route]) -> dict[str, Any]:
    """Build the OpenAPI document for ``routes``."""
    paths: dict[str, dict[str, Any]] = {}
    for route in routes:
        path = _PARAMETER.sub(r"{\1}", route.path)
        paths.setdefault(path, {})[route.method.lower()] = _operation(route)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Fabrikant HTTP API",
            "version": _version(),
            "description": (
                "HTTP API of `fabrikant serve`. Browser sessions use the session cookie and, on state-changing "
                f"requests, the `{_CSRF_HEADER}` header with the token from `GET /api/session` or `POST /api/login`. "
                "Automation can use `Authorization: Bearer` with `FABRIKANT_TOKEN` or a per-user API token. "
                "Webhook/alert intake routes verify an HMAC signature of the raw body instead."
            ),
        },
        "paths": paths,
        "components": {
            "securitySchemes": {
                _SESSION: {"type": "apiKey", "in": "cookie", "name": _SESSION_COOKIE, "description": "Session cookie"},
                _CSRF: {
                    "type": "apiKey",
                    "in": "header",
                    "name": _CSRF_HEADER,
                    "description": "CSRF token of the current browser session",
                },
                _BEARER: {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "`FABRIKANT_TOKEN` or a per-user API token",
                },
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "properties": {"error": {"type": "string"}},
                    "required": ["error"],
                }
            },
        },
    }


def document() -> dict[str, Any]:
    """The OpenAPI document of the running server's route table."""
    from .server.handler import ROUTES

    return build_document(ROUTES)
