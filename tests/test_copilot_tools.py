"""The chat copilot's tool registry (ADR 0078, "Chat copilot"): read-only, masked, size-limited, one principal.

Each tool is called through :func:`fabrikant.copilot.tools.call` — the in-process path of function calling, with
the SDK's schema validation — against real specs and run records.
"""

from __future__ import annotations

import json
import time

import pytest
from helpers import not_none, put_run

from fabrikant import config
from fabrikant.copilot import scope as copilot_scope
from fabrikant.copilot import tools
from fabrikant.decisions.model import ActorKind
from fabrikant.secrets import MASKED_VALUE

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture
def chat_scope() -> copilot_scope.ChatScope:
    return copilot_scope.ChatScope(user="ada", chat_id="c1", tools=tools.TOOL_NAMES, role="operator")


@pytest.fixture
def project(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    spec = projects_dir / "p.fabrikant.yaml"
    spec.write_text(
        f"name: p\nroot: {root}\ndescription: demo\nloops:\n"
        "  build:\n    steps:\n      - type: shell\n        cmd: make\n"
        "        env:\n          API_TOKEN: " + SECRET + "\n"
        "  nightly:\n    triggers:\n      - {type: cron, cron: '0 3 * * *'}\n"
        "    steps:\n      - {type: shell, cmd: 'true'}\n"
    )
    return spec


def _call(scope, name, args=None):
    result = tools.call(name, args or {}, scope)
    return result, (json.loads(result.text) if not result.error else None)


def _run(rid, status="fail", **extra):
    rec = {"id": rid, "project": "p", "loop": "build", "status": status, "started": f"2026-01-01T00:00:{rid[-2:]}Z"}
    put_run("p", {**rec, "steps": [], "vars": {}, **extra})


# ---------------------------------------------------------------- the registry


def test_registry_is_read_only_and_excludes_actions():
    names = {tool.name for tool in tools.TOOLS}
    assert names == {
        "list_projects",
        "get_spec",
        "validate_spec",
        "list_runs",
        "get_run",
        "get_run_log",
        "list_decision_requests",
        "get_decision_request",
        "get_schedule",
        "list_memories",
        "get_memory",
        "create_spec_change",
        "propose_memory",
    }
    # The writes ask a human: for a spec change (ADR 0078 stage 3) and for a memory (ADR 0079).
    assert [tool.name for tool in tools.TOOLS if not tool.read_only] == ["create_spec_change", "propose_memory"]
    for excluded in ("start_run", "approve_run", "reject_run", "create_decision_request", "withdraw_decision_request"):
        assert excluded not in names


def test_specs_carry_schemas_from_the_sdk(chat_scope):
    specs = {s["name"]: s for s in tools.specs(chat_scope)}
    assert set(specs) == tools.TOOL_NAMES
    assert specs["get_run_log"]["parameters"]["properties"]["lines"]["maximum"] == tools.MAX_LOG_LINES
    assert "run_id" in specs["get_run_log"]["parameters"]["required"]


def test_specs_only_list_what_the_scope_allows():
    narrow = copilot_scope.ChatScope(user="ada", chat_id="c", tools=frozenset({"list_projects"}))
    assert [s["name"] for s in tools.specs(narrow)] == ["list_projects"]


def test_call_refuses_a_tool_outside_the_scope_or_registry(chat_scope, project):
    narrow = copilot_scope.ChatScope(user="ada", chat_id="c", tools=frozenset({"list_projects"}))
    assert tools.call("get_spec", {"project": "p"}, narrow).error
    result = tools.call("start_run", {"project": "p", "loop": "build"}, chat_scope)
    assert result.error and "start_run" in result.text


def test_call_refuses_bad_arguments(chat_scope, project):
    assert tools.call("get_spec", "p", chat_scope).error
    result = tools.call("get_run_log", {"run_id": "x", "lines": 10_000}, chat_scope)
    assert result.error


def test_scope_principal_is_the_chat_agent():
    scope = copilot_scope.ChatScope(user="ada", chat_id="c", tools=frozenset())
    assert scope.principal == "chat:ada"
    assert scope.actor.kind is ActorKind.AGENT
    assert scope.actor.may_respond is False


# ---------------------------------------------------------------- the tools


def test_list_projects(chat_scope, project):
    result, data = _call(chat_scope, "list_projects")
    assert not result.error
    assert data["projects"] == [{"name": "p", "description": "demo", "loops": ["build", "nightly"]}]


def test_get_spec_masks_secrets_and_has_the_hash(chat_scope, project):
    for raw in (False, True):
        result, data = _call(chat_scope, "get_spec", {"project": "p", "raw": raw})
        assert not result.error
        assert SECRET not in result.text
        assert data["loops"]["build"]["steps"][0]["env"]["API_TOKEN"] == MASKED_VALUE
        assert len(data["_hash"]) == 64
        assert "_path" not in not_none(data)


def test_get_spec_unknown_project(chat_scope, project):
    result = tools.call("get_spec", {"project": "nope"}, chat_scope)
    assert result.error and "nope" in result.text


def test_validate_spec_current_and_dry_run_patch(chat_scope, project):
    before = project.read_text()
    _, data = _call(chat_scope, "validate_spec", {"project": "p"})
    assert data["valid"] is True

    good = {"loops": {"lint": {"steps": [{"type": "shell", "cmd": "ruff check"}]}}}
    _, data = _call(chat_scope, "validate_spec", {"project": "p", "patch": good})
    assert data == {"project": "p", "valid": True, "errors": []}

    bad = {"loops": {"lint": {"steps": [{"type": "no-such-step"}]}}}
    _, data = _call(chat_scope, "validate_spec", {"project": "p", "patch": bad})
    assert data["valid"] is False and data["errors"]

    masked = {"loops": {"build": {"steps": [{"type": "shell", "cmd": "make", "env": {"API_TOKEN": MASKED_VALUE}}]}}}
    _, data = _call(chat_scope, "validate_spec", {"project": "p", "patch": masked})
    assert data["valid"] is False and "redacted" in data["errors"][0]

    assert project.read_text() == before  # a dry run writes nothing
    assert sorted(p.name for p in project.parent.iterdir()) == ["p.fabrikant.yaml"]


def test_list_runs_is_compact_and_capped(chat_scope, project):
    for i in range(3):
        _run(f"2026-01-01-0{i}", note=f"token={SECRET}")
    result, data = _call(chat_scope, "list_runs", {"project": "p", "limit": 2})
    assert data["count"] == 2
    assert set(data["runs"][0]) <= set(tools.RUN_SUMMARY_FIELDS)
    assert SECRET not in result.text
    assert tools.call("list_runs", {"limit": tools.MAX_LIST_RUNS + 1}, chat_scope).error


def test_get_run_masks_vars(chat_scope, project):
    _run("2026-01-01-07", vars={"GITHUB_TOKEN": SECRET, "issue": "7"})
    result, data = _call(chat_scope, "get_run", {"run_id": "2026-01-01-07"})
    assert data["vars"] == {"GITHUB_TOKEN": MASKED_VALUE, "issue": "7"}
    assert SECRET not in result.text


def test_get_run_log_tail_masked_and_bounded(chat_scope, project, monkeypatch):
    _run("2026-01-01-08")
    log = config.RUNS_DIR / "p" / "2026-01-01-08.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i} " + "x" * 200 for i in range(300)] + [f"Authorization: Bearer {SECRET}"]
    log.write_text("\n".join(lines))

    result, data = _call(chat_scope, "get_run_log", {"run_id": "2026-01-01-08", "lines": 200})
    assert data["truncated"] is True
    assert len(data["log"]) <= tools.MAX_LOG_CHARS
    assert SECRET not in result.text
    assert "REDACTED" in data["log"].splitlines()[-1]


def _leaks(text: str, secret: str = SECRET, min_len: int = 8) -> bool:
    """Whether any piece of ``secret`` of ``min_len`` characters or more is in ``text``."""
    return any(secret[i : i + min_len] in text for i in range(len(secret) - min_len + 1))


def test_get_run_log_never_cuts_a_secret_before_masking(chat_scope, project, monkeypatch):
    """The scan cap falls inside a line with a secret: that line is dropped whole, so no suffix of the secret
    (which no pattern would match any more) reaches the model."""
    _run("2026-01-01-09")
    log = config.RUNS_DIR / "p" / "2026-01-01-09.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    tail = [f"line {i}" for i in range(40)]
    pushed = "ghp_" + "Q9w8E7r6T5y4U3i2O1p0A9s8D7f6G5h4J3k2"  # a token of the shape the patterns know
    lines = ["x" * 50, f"push with token={pushed} done", *tail]
    log.write_text("\n".join(lines))
    # The cap starts 30 characters into the line with the token: "push with token=ghp_Q9w8E7r6T5" lies before it.
    monkeypatch.setattr(tools, "MAX_LOG_SCAN_CHARS", len("\n".join(lines[1:])) - 30)

    result, data = _call(chat_scope, "get_run_log", {"run_id": "2026-01-01-09", "lines": 200})
    assert not _leaks(result.text, pushed)
    assert data["truncated"] is True and data["log"].endswith("line 39")


def test_get_run_log_masks_only_a_bounded_input(chat_scope, project, monkeypatch):
    monkeypatch.setattr(tools, "MAX_LOG_SCAN_CHARS", 5_000)
    seen = []
    real = tools.redact_text
    monkeypatch.setattr(tools, "redact_text", lambda text: seen.append(len(text)) or real(text))
    _run("2026-01-01-10")
    log = config.RUNS_DIR / "p" / "2026-01-01-10.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join("y" * 99 for _ in range(10_000)))  # 1 MB

    _call(chat_scope, "get_run_log", {"run_id": "2026-01-01-10", "lines": 10})
    assert seen and max(seen) <= 5_000


def test_every_result_is_masked_on_the_way_out(chat_scope, project, monkeypatch):
    """`_bounded` masks whatever a tool returns, also a value its source left unmasked."""
    monkeypatch.setattr(tools.mcp_server, "get_run_tool", lambda run_id, project=None: {"note": f"used {SECRET}"})
    result, data = _call(chat_scope, "get_run", {"run_id": "2026-01-01-11"})
    assert SECRET not in result.text and "used" in data["note"]
    assert tools._bounded({"a": [f"Bearer {SECRET}"]}) != {"a": [f"Bearer {SECRET}"]}


def test_an_oversized_result_is_refused_not_cut(chat_scope, project, monkeypatch):
    monkeypatch.setattr(tools, "MAX_RESULT_CHARS", 50)
    result = tools.call("get_spec", {"project": "p"}, chat_scope)
    assert result.error and "50)" in result.text  # the limit is named; nothing of the spec is returned
    assert "loops" not in result.text


def test_decision_requests_read_only(chat_scope, project):
    result, data = _call(chat_scope, "list_decision_requests")
    assert not result.error and data["items"] == []
    result = tools.call("get_decision_request", {"request_id": "dr_" + "0" * 24}, chat_scope)
    assert result.error


def test_get_schedule(chat_scope, project):
    result, data = _call(chat_scope, "get_schedule", {"project": "p"})
    assert not result.error
    assert [(loop["project"], loop["loop"]) for loop in data["loops"]] == [("p", "nightly")]
    assert len(data["loops"][0]["next"]) == 5


def test_tools_change_nothing(chat_scope, project):
    _run("2026-01-01-09")
    before = (project.read_text(), sorted(p.name for p in config.RUNS_DIR.rglob("*")))
    for spec in tools.specs(chat_scope):
        if spec["name"] == "create_spec_change":
            continue  # the one write (tests/test_spec_change_integration.py)
        args = {"project": "p"} if "project" in spec["parameters"].get("required", []) else {}
        if "run_id" in spec["parameters"].get("required", []):
            args["run_id"] = "2026-01-01-09"
        if "request_id" in spec["parameters"].get("required", []):
            args["request_id"] = "dr_" + "1" * 24
        tools.call(spec["name"], args, chat_scope)
    assert (project.read_text(), sorted(p.name for p in config.RUNS_DIR.rglob("*"))) == before


# ---------------------------------------------------------------- tokens


def test_token_lifecycle():
    scope = copilot_scope.ChatScope(user="ada", chat_id="c", tools=tools.TOOL_NAMES, expires_at=time.monotonic() + 60)
    with copilot_scope.minted(scope) as token:
        assert copilot_scope.resolve(token) == scope
        assert copilot_scope.resolve(token + "x") is None
        assert copilot_scope.resolve("") is None
    assert copilot_scope.resolve(token) is None  # revoked when the chat request ends


def test_token_expires():
    scope = copilot_scope.ChatScope(user="ada", chat_id="c", tools=tools.TOOL_NAMES, expires_at=100.0)
    token = copilot_scope.mint(scope)
    assert copilot_scope.resolve(token, clock=lambda: 99.0) == scope
    assert copilot_scope.resolve(token, clock=lambda: 100.0) is None
    assert copilot_scope.resolve(token, clock=lambda: 0.0) is None  # dropped once expired


def test_token_call_budget():
    scope = copilot_scope.ChatScope(user="ada", chat_id="c", tools=tools.TOOL_NAMES, max_calls=2)
    with copilot_scope.minted(scope) as token:
        assert copilot_scope.charge(token) and copilot_scope.charge(token)
        assert not copilot_scope.charge(token)
    assert not copilot_scope.charge(token)


def test_token_is_masked_as_a_secret():
    from fabrikant.secrets import redact_for_agent

    with copilot_scope.minted(copilot_scope.ChatScope(user="ada", chat_id="c", tools=frozenset())) as token:
        assert token not in redact_for_agent(f"the token is {token}")


def test_tokens_do_not_pile_up_in_the_secret_list():
    """Every chat request mints a token; revoked or expired ones leave the masking list again."""
    from fabrikant import secrets

    before = len(secrets._runtime_secrets)
    scope = copilot_scope.ChatScope(user="ada", chat_id="c", tools=frozenset())
    for _ in range(200):
        with copilot_scope.minted(scope):
            pass
    assert len(secrets._runtime_secrets) == before

    expired = copilot_scope.ChatScope(user="ada", chat_id="c", tools=frozenset(), expires_at=100.0)
    for _ in range(200):  # never revoked: the next mint sweeps them
        copilot_scope.mint(expired, clock=lambda: 50.0)
    last = copilot_scope.mint(expired, clock=lambda: 150.0)
    assert len(secrets._runtime_secrets) == before + 1
    copilot_scope.revoke(last)
    assert len(secrets._runtime_secrets) == before


def test_rbac_in_the_registry():
    from fabrikant import auth

    for role in auth.ROLES:
        assert {"get_spec", "list_runs", "get_run_log"} <= tools.tools_for(role)
    assert "create_spec_change" not in tools.tools_for(auth.VIEWER)
    assert "create_spec_change" in tools.tools_for(auth.OPERATOR) and "create_spec_change" in tools.tools_for(
        auth.ADMIN
    )
    assert tools.tools_for("nobody") == frozenset()
    scope = copilot_scope.ChatScope(user="x", chat_id="c", tools=tools.TOOL_NAMES, role="nobody")
    assert not tools.permitted(scope, "get_spec")
    assert tools.call("get_spec", {"project": "p"}, scope).error
