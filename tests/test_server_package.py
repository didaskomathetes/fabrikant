"""Server subpackage layout: public re-exports and backward-compatible module aliases."""

from __future__ import annotations

import importlib

import pytest

from fabrikant import server
from fabrikant.server import endpoints_auth, handler

ALIASES = (
    ("fabrikant.server_handler_base", "fabrikant.server.handler_base"),
    ("fabrikant.server_payloads", "fabrikant.server.payloads"),
    ("fabrikant.server_streaming", "fabrikant.server.streaming"),
    ("fabrikant.server_endpoints_auth", "fabrikant.server.endpoints_auth"),
    ("fabrikant.server_endpoints_connections", "fabrikant.server.endpoints_connections"),
    ("fabrikant.server_endpoints_decisions", "fabrikant.server.endpoints_decisions"),
    ("fabrikant.server_endpoints_mcp", "fabrikant.server.endpoints_mcp"),
    ("fabrikant.server_endpoints_projects", "fabrikant.server.endpoints_projects"),
    ("fabrikant.server_endpoints_runs", "fabrikant.server.endpoints_runs"),
)


@pytest.mark.parametrize(("old_path", "new_path"), ALIASES)
def test_old_path_is_the_same_module_object_as_new_path(old_path, new_path, monkeypatch):
    old = importlib.import_module(old_path)
    new = importlib.import_module(new_path)
    assert old is new
    sentinel = object()
    monkeypatch.setattr(old, "_alias_probe", sentinel, raising=False)
    assert vars(new)["_alias_probe"] is sentinel


def test_server_package_reexports_public_api():
    assert server.FabrikantHandler is handler.FabrikantHandler
    assert server.ROUTES is handler.ROUTES
    assert server.INTAKE_PATH_PREFIXES is endpoints_auth.INTAKE_PATH_PREFIXES
    assert server.serve is handler.serve
    for name in server.__all__:
        assert getattr(server, name) is getattr(handler, name)
