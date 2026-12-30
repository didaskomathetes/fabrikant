"""Endpoint-mixin split: ``FabrikantHandler`` composes the per-area mixins.

The endpoint bodies moved verbatim from ``fabrikant.server.handler`` into
``endpoints_*`` modules (issue: split the god class); these tests pin
the composition: every former handler method still resolves on the handler,
from the mixin that now owns it, and ``ROUTES`` handlers are unchanged.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fabrikant import server
from fabrikant.decisions.model import DecisionError
from fabrikant.server import ROUTES, FabrikantHandler
from fabrikant.server.endpoints_auth import INTAKE_PATH_PREFIXES, AuthEndpointsMixin
from fabrikant.server.endpoints_chat import ChatEndpointsMixin
from fabrikant.server.endpoints_connections import ConnectionEndpointsMixin
from fabrikant.server.endpoints_decisions import DecisionEndpointsMixin
from fabrikant.server.endpoints_projects import ProjectEndpointsMixin
from fabrikant.server.endpoints_runs import RunEndpointsMixin
from fabrikant.server.handler_base import HandlerBase

EXPECTED = {
    AuthEndpointsMixin: [
        "_auth_ok",
        "_actor",
        "_audit_actor",
        "_gate",
        "_session",
        "_session_payload",
        "_login",
        "_redirect",
        "_oidc_login",
        "_oidc_callback",
        "_logout",
        "_get_session",
        "_get_oidc_login",
        "_get_oidc_callback",
        "_get_health",
        "_get_openapi",
        "_get_api_docs",
    ],
    DecisionEndpointsMixin: [
        "_read_intake",
        "_webhook",
        "_alert",
        "_decision_actor",
        "_decision_response",
        "_list_decisions",
        "_create_decision",
        "_get_decision",
        "_get_decision_file",
        "_respond_decision",
        "_withdraw_decision",
        "_list_memories",
        "_get_memory",
        "_get_approvals",
    ],
    ProjectEndpointsMixin: [
        "_get_projects",
        "_post_projects",
        "_get_spec_file",
        "_get_spec",
        "_get_flow",
        "_get_model_stats",
        "_get_branches",
        "_get_template_params",
        "_put_spec",
        "_post_state",
        "_post_branch",
    ],
    ChatEndpointsMixin: [
        "_post_chat",
        "_post_chat_cancel",
        "_list_chat_sessions",
        "_get_chat_session",
        "_delete_chat_session",
    ],
    RunEndpointsMixin: [
        "_start_run",
        "_run_log",
        "_get_run",
        "_report_response",
        "_get_kpis",
        "_get_costs",
        "_get_dashboard",
        "_get_metrics",
        "_get_llm",
        "_get_retry_chains",
        "_post_run",
        "_post_onetime",
        "_decide_approval",
        "_post_approve",
        "_post_reject",
        "_post_llm",
        "_act_on_chain",
        "_post_chain_dismiss",
        "_post_chain_retry",
        "_get_schedule",
        "_delete_onetime",
    ],
    ConnectionEndpointsMixin: [
        "_get_connections",
        "_delete_connection",
        "_post_connection_test",
        "_connection_put",
        "_connections_payload",
    ],
}


def test_handler_composes_endpoint_mixins():
    for mixin in EXPECTED:
        assert issubclass(FabrikantHandler, mixin)
    assert issubclass(FabrikantHandler, HandlerBase)


def test_every_moved_method_resolves_from_its_mixin():
    for mixin, names in EXPECTED.items():
        for name in set(names):
            func = getattr(FabrikantHandler, name)
            if isinstance(func, property):  # _actor/_decision_actor are properties
                func = func.fget
            assert func.__qualname__.startswith(f"{mixin.__name__}."), (name, func.__qualname__)
            own = getattr(mixin, name)
            assert (own.fget if isinstance(own, property) else own) is func


def test_routes_handlers_are_the_handler_methods():
    for route in ROUTES:
        assert callable(route.handler)
        assert getattr(FabrikantHandler, route.handler.__name__) is route.handler


def test_intake_prefixes_reexported_from_server():
    assert server.INTAKE_PATH_PREFIXES is INTAKE_PATH_PREFIXES


def test_handler_base_state_and_stubs():
    base = object.__new__(HandlerBase)
    assert base._who is None and base._via_token is False
    # Stubs only declare the interface; the real (composing) handler overrides them.
    assert base._json({}) is None
    assert base._read_json() is None
    assert base._query_param("x") is None
    assert base._query_params() is None
    assert base._origin_ok() is None
    assert base._static("index.html") is None
    assert base._start_run() is None
    assert base._llm_payload() is None
    assert base._projects_payload() is None
    assert base._schedule_payload() is None
    assert base._run_retry_info({}) is None
    assert base._actor is None
    assert base._audit_actor is None
    assert base._decision_actor is None


def test_runs_helpers_live_in_runs_module(monkeypatch):
    from fabrikant.server import endpoints_runs as runs_mod

    result = runs_mod.RunStartResult({"ok": True}, 201)
    assert (result.payload, result.status) == ({"ok": True}, 201)

    monkeypatch.setattr(runs_mod.server_payloads, "chains_or_empty", lambda: ["chain"])
    assert runs_mod._chains_or_empty() == ["chain"]

    monkeypatch.setattr(runs_mod, "waiting_on", lambda record: None)
    assert runs_mod._waiting_decision({}) is None

    monkeypatch.setattr(runs_mod, "waiting_on", lambda record: "req-1")
    monkeypatch.setattr(runs_mod.decision_service, "get", lambda rid: SimpleNamespace(id=rid))
    monkeypatch.setattr(runs_mod.decision_api, "list_item", lambda req: {"id": req.id})
    assert runs_mod._waiting_decision({}) == {"id": "req-1"}

    def boom(rid):
        raise DecisionError("gone")

    monkeypatch.setattr(runs_mod.decision_service, "get", boom)
    assert runs_mod._waiting_decision({}) is None


def test_get_run_loads_only_run_project_spec_once(monkeypatch):
    from fabrikant.server import endpoints_runs as runs_mod

    record = {"id": "r1", "project": "p", "loop": "l", "trigger": "manual", "status": "failed"}
    spec = {"github": "o/r", "loops": {}}
    loads = []
    monkeypatch.setattr(runs_mod, "get_run", lambda rid, proj=None: record)
    monkeypatch.setattr(runs_mod, "load_project", lambda name: loads.append(name) or spec)
    monkeypatch.setattr("fabrikant.specs.load_projects", lambda: pytest.fail("must not load all specs"))
    monkeypatch.setattr(runs_mod, "parse_runs", lambda runs, project: [])
    monkeypatch.setattr(runs_mod, "_waiting_decision", lambda r: None)
    monkeypatch.setattr(runs_mod, "is_queued_resume", lambda r: True)
    monkeypatch.setattr(runs_mod, "load_records", lambda project: [])
    seen = {}

    def fake_queued_resumes(records, specs):
        seen.update(specs)
        return []

    monkeypatch.setattr(runs_mod, "queued_resumes", fake_queued_resumes)
    handler = object.__new__(FabrikantHandler)
    sent = []
    handler._json = lambda obj, code=200: sent.append((obj, code))  # type: ignore[method-assign]
    handler._query_param = lambda name: None
    retry_args = []
    handler._run_retry_info = lambda r, loaded=None, **kw: retry_args.append((loaded, kw))  # type: ignore[method-assign]
    handler._get_run("r1")
    assert loads == ["p"]
    assert retry_args == [(spec, {"spec_loaded": True})]
    assert seen == {"p": spec}
    assert sent and sent[0][1] == 200


def _get_run_handler(monkeypatch, record, snapshot=None, snapshot_error=None):
    from fabrikant.server import endpoints_runs as runs_mod

    monkeypatch.setattr(runs_mod, "get_run", lambda rid, proj=None: record)
    monkeypatch.setattr(runs_mod, "load_project", lambda name: {"loops": {}})
    monkeypatch.setattr(runs_mod, "parse_runs", lambda runs, project: [])
    monkeypatch.setattr(runs_mod, "_waiting_decision", lambda r: None)
    monkeypatch.setattr(runs_mod, "is_queued_resume", lambda r: False)

    class FakeStore:
        def get_spec_snapshot(self, run_id):
            assert run_id == record["id"]
            if snapshot_error is not None:
                raise snapshot_error
            return snapshot

    monkeypatch.setattr(runs_mod, "STORE", FakeStore())
    handler = object.__new__(FabrikantHandler)
    sent = []
    handler._json = lambda obj, code=200: sent.append((obj, code))  # type: ignore[method-assign]
    handler._query_param = lambda name: None
    handler._run_retry_info = lambda r, loaded=None, **kw: None  # type: ignore[method-assign]
    handler._get_run(record["id"])
    assert sent and sent[0][1] == 200
    return sent[0][0]


def test_get_run_attaches_chain_from_spec_snapshot(monkeypatch):
    record = {"id": "r-chain", "project": "p", "loop": "develop", "trigger": "manual", "status": "running"}
    snapshot = {
        "spec": {
            "loops": {
                "develop": {
                    "steps": [
                        {"name": "prepare", "type": "git"},
                        {"name": "review", "type": "pr_review", "max_rounds": 2},
                    ]
                }
            }
        }
    }
    payload = _get_run_handler(monkeypatch, record, snapshot=snapshot)
    assert payload["chain"] == [
        {"name": "prepare", "type": "git", "repeat": False},
        {"name": "review", "type": "pr_review", "repeat": True},
    ]


def test_get_run_omits_chain_without_snapshot_or_loop(monkeypatch):
    record = {"id": "r-no-chain", "project": "p", "loop": "develop", "trigger": "manual", "status": "pass"}
    assert "chain" not in _get_run_handler(monkeypatch, record, snapshot=None)
    assert "chain" not in _get_run_handler(monkeypatch, record, snapshot={"spec": {"loops": {}}})


@pytest.mark.parametrize("error_cls", ["RunStoreError", "OSError"])
def test_get_run_ignores_snapshot_read_errors(monkeypatch, error_cls):
    from fabrikant.runstore import RunStoreError

    record = {"id": "r-broken-snapshot", "project": "p", "loop": "develop", "trigger": "manual", "status": "pass"}
    error = (RunStoreError if error_cls == "RunStoreError" else OSError)("cannot read snapshot")
    payload = _get_run_handler(monkeypatch, record, snapshot_error=error)
    assert payload["id"] == record["id"]
    assert "chain" not in payload


def test_handler_still_serves_via_mixin_delegates():
    handler = object.__new__(FabrikantHandler)
    sent: list[tuple[dict[str, object], int]] = []
    handler._json = lambda obj, code=200: sent.append((obj, code))  # type: ignore[method-assign]
    handler._get_health()
    payload, code = sent[0]
    assert code == 200 and payload["ok"] is True and payload["time"]
