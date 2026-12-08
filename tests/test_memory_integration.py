# ruff: noqa: F811  (fixtures imported from test_server_api / test_auth)
"""Project memory end to end (ADR 0079 stage 1): ``memory_change`` requests through the real decision service and SQL
run store (SQLite here, PostgreSQL in the CI job ``postgres``), the HTTP API, the stdio MCP tools, the chat copilot's
tools and the CLI.

a. create → approve → version 1; update → version 2 supersedes version 1; expire; all in the response's transaction;
b. the decision rules come from the framework: a rejection needs a note, only a human operator responds (never an
   agent, the API token or a viewer);
c. security: a secret is refused, a stale update is refused at creation and becomes stale at the response, a viewer
   cannot propose through the chat, a request about a memory must name its project;
d. an admin's hard delete removes every version while a run's references stay; nobody else may delete;
e. reading: list (project, status, kind) and detail with history, for every signed-in user; the JSON store reports
   memory as unsupported.
"""

from __future__ import annotations

import json

import pytest
from helpers import not_none
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import insert, select
from test_auth import _login, local_url  # noqa: F401
from test_server_api import _req, fabrikant_home, fabrikant_url  # noqa: F401

from fabrikant import auth, cli, config, mcp_server
from fabrikant.copilot import scope as copilot_scope
from fabrikant.copilot import tools
from fabrikant.decisions import memory_change, service, staleness
from fabrikant.decisions import store as decision_store
from fabrikant.decisions.model import (
    Actor,
    DecisionsUnsupported,
    NoteRequired,
    RequestConflict,
    RequestForbidden,
    RequestInvalid,
)
from fabrikant.memory import api as memory_api
from fabrikant.memory.model import MemoryNotFound, MemoryUnsupported
from fabrikant.memory.store import memory_store
from fabrikant.runmodel import DecisionStatus, MemoryStatus
from fabrikant.runschema import memories, memory_scopes, memory_tags, run_memory_refs
from fabrikant.runstore_sql import store_for_url

S = DecisionStatus
ANN = Actor.human("ann", auth.OPERATOR)
AGENT = Actor.agent("mcp:4711")
SECRET = "ghp_" + "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4G5h6J7k8"
CONTENT = {
    "kind": "decision",
    "title": "New endpoints use the v2 router",
    "body": "Every new endpoint goes to the v2 router module; v1 is frozen.",
    "scopes": [{"type": "paths", "value": "src/api/**"}],
    "tags": ["api"],
}
PATH = "/api/memories"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


@pytest.fixture
def project(fabrikant_home) -> str:
    """The project ``uitest`` (from test_server_api's home) and a second one, ``other``."""
    (fabrikant_home / "projects" / "other.fabrikant.yaml").write_text("name: other\nloops: {}\n")
    return "uitest"


def _approve(req, actor: Actor = ANN):
    return service.respond(req.id, "approve", actor=actor)


def _create(project: str | None = "uitest", **content) -> str:
    """A memory through the whole path (an agent asks, a human approves); its id."""
    req = memory_change.propose(AGENT, op="create", project=project, memory={**CONTENT, **content}, reason="r")
    assert _approve(req).status is S.APPLIED
    return req.subject["memory_id"]


def _current(memory_id: str) -> dict:
    return memory_api.detail_payload(memory_id)["memory"]


def _update(memory_id: str, actor: Actor = AGENT, **content):
    cur = _current(memory_id)
    return memory_change.propose(
        actor,
        op="update",
        memory_id=memory_id,
        base_version=cur["version"],
        base_hash=cur["content_hash"],
        memory=content,
    )


# ---------------------------------------------------------------- a. the lifecycle


def test_create_is_stored_only_when_a_human_approves(project):
    req = memory_change.propose(AGENT, op="create", project=project, memory=CONTENT, reason="told in review #12")
    assert req.status is S.PENDING and req.source == AGENT.name and req.blocks is False
    assert memory_api.list_payload({})["items"] == []  # nothing stored before the approval
    review = service.detail(req.id)["review"]
    assert review["op"] == "create" and review["new"]["title"] == CONTENT["title"] and review["base"] is None

    decided = _approve(req)
    assert decided.status is S.APPLIED and decided.decided_by == "ann" and req.subject["memory_id"] in decided.result
    stored = _current(req.subject["memory_id"])
    assert stored["version"] == 1 and stored["status"] == "active" and stored["supersedes_id"] is None
    assert (stored["created_by"], stored["approved_by"], stored["request_id"]) == (AGENT.name, "ann", req.id)
    assert stored["scopes"] == CONTENT["scopes"] and stored["tags"] == ["api"] and stored["project"] == project
    assert stored["content_hash"] == req.subject["new"]["content_hash"]


def test_update_inserts_a_new_version_and_supersedes_the_old(project):
    mid = _create()
    v1 = _current(mid)
    req = _update(mid, body="Every new endpoint goes to the v2 router module.", tags=["api", "v2"])
    review = service.detail(req.id)["review"]
    assert review["changes"] == ["body", "tags"] and review["base"]["version"] == 1
    assert "-Every new endpoint goes to the v2 router module; v1 is frozen." in review["body_diff"]
    assert _approve(req).status is S.APPLIED

    detail = memory_api.detail_payload(mid)
    assert [(v["version"], v["status"]) for v in detail["history"]] == [(2, "active"), (1, "superseded")]
    v2, old = detail["history"]
    assert v2["supersedes_id"] == v1["id"] and old["content_hash"] == v1["content_hash"]  # v1 is unchanged
    assert old["body"] == CONTENT["body"] and v2["title"] == CONTENT["title"]  # omitted fields kept
    assert v2["content_hash"] != v1["content_hash"] and v2["request_id"] == req.id
    listed = memory_api.list_payload({"status": "all"})["items"]
    assert [(m["memory_id"], m["version"]) for m in listed] == [(mid, 2)]  # one row per memory: the current one
    assert "body" not in listed[0]


def test_expire_ends_a_memory_and_an_expired_one_cannot_change(project):
    mid = _create()
    cur = _current(mid)
    req = memory_change.propose(
        AGENT, op="expire", memory_id=mid, base_version=1, base_hash=cur["content_hash"], reason="v1 is gone"
    )
    assert req.project == project  # taken from the memory
    assert service.detail(req.id)["review"]["changes"] == []
    assert _approve(req).status is S.APPLIED
    stored = _current(mid)
    assert (stored["status"], stored["expired_by"], stored["expire_request_id"]) == ("expired", "ann", req.id)
    assert stored["version"] == 1 and stored["content_hash"] == cur["content_hash"]
    assert memory_api.list_payload({})["items"] == []
    assert [m["memory_id"] for m in memory_api.list_payload({"status": "expired"})["items"]] == [mid]
    with pytest.raises(RequestInvalid, match="expired"):
        _update(mid, body="again")


def test_list_filters_by_project_status_and_kind_and_pages(project):
    a = _create(title="Alpha rule")
    b = _create(project="other", kind="goal", title="Beta goal")
    g = _create(project=None, kind="fact", title="Global fact")
    assert {m["memory_id"] for m in memory_api.list_payload({})["items"]} == {a, b, g}
    assert [m["memory_id"] for m in memory_api.list_payload({"project": "other"})["items"]] == [b]
    assert [m["memory_id"] for m in memory_api.list_payload({"kind": "fact"})["items"]] == [g]
    first = memory_api.list_payload({"limit": "2"})
    rest = memory_api.list_payload({"limit": "2", "cursor": first["next_cursor"]})
    assert [m["memory_id"] for m in first["items"] + rest["items"]] == [g, b, a] and rest["next_cursor"] is None


def test_the_review_shows_similar_entries_of_the_same_project(project):
    near = _create(title="Router module layout", body="The v2 router module lives in src/api/v2.")
    _create(project="other", title="Router module layout", body="The v2 router module lives elsewhere.")
    req = memory_change.propose(AGENT, op="create", project=project, memory=CONTENT)
    similar = service.detail(req.id)["review"]["similar"]
    assert [s["memory_id"] for s in similar] == [near]  # same project only
    assert {"module", "router"} <= set(similar[0]["shared_words"])


def test_the_detail_lists_open_requests_about_the_memory(project):
    mid = _create()
    pending = _update(mid, body="changed")
    _create(title="unrelated")
    assert [r["id"] for r in memory_api.detail_payload(mid)["open_requests"]] == [pending.id]


# ---------------------------------------------------------------- b. the decision rules come from the framework


def test_a_rejection_needs_a_note_and_stores_nothing(project):
    req = memory_change.propose(AGENT, op="create", project=project, memory=CONTENT)
    with pytest.raises(NoteRequired):
        service.respond(req.id, "reject", actor=ANN)
    decided = service.respond(req.id, "reject", "this is in AGENTS.md already", actor=ANN)
    assert decided.status is S.REJECTED and decided.note == "this is in AGENTS.md already"
    assert memory_store().current(req.subject["memory_id"]) is None


@pytest.mark.parametrize(
    "actor",
    [
        Actor.machine("api:token"),
        Actor.agent("mcp:4711"),  # even the source itself
        Actor.agent("chat:ann"),
        Actor.human("vera", auth.VIEWER),
    ],
)
def test_only_a_human_operator_responds(project, actor):
    req = memory_change.propose(AGENT, op="create", project=project, memory=CONTENT)
    with pytest.raises(RequestForbidden):
        service.respond(req.id, "approve", actor=actor)
    assert service.get(req.id).status is S.PENDING and memory_store().current(req.subject["memory_id"]) is None


def test_the_api_token_cannot_respond_over_http(fabrikant_url, project, monkeypatch):
    monkeypatch.setenv("FABRIKANT_TOKEN", "machine-token-123")
    token = {"Authorization": "Bearer machine-token-123"}
    body = {"kind": "memory_change", "project": project, "subject": {"op": "create", "memory": CONTENT}}
    status, text, _ = _req(fabrikant_url + "/api/decision-requests", "POST", body, headers=token)
    assert status == 200, text
    rid = json.loads(text)["id"]
    status, text, _ = _req(
        f"{fabrikant_url}/api/decision-requests/{rid}/respond", "POST", {"response": "approve"}, token
    )
    assert status == 403 and service.get(rid).status is S.PENDING


def test_a_response_cannot_apply_twice(project):
    req = memory_change.propose(AGENT, op="create", project=project, memory=CONTENT)
    _approve(req)
    with pytest.raises(RequestConflict):
        _approve(req)
    assert len(memory_store().history(req.subject["memory_id"])) == 1


# ---------------------------------------------------------------- c. security and validation


@pytest.mark.parametrize(
    "content",
    [
        {"body": f"Deploy with token {SECRET}"},
        {"title": f"token {SECRET}"},
        {"scopes": [{"type": "sprint", "value": SECRET}]},
        {"body": "-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----"},
        {"body": "db at postgres://app:hunter2secret@db.internal:5432/app"},
    ],
)
def test_a_secret_is_refused(project, content):
    with pytest.raises(RequestInvalid, match="secret"):
        memory_change.propose(AGENT, op="create", project=project, memory={**CONTENT, **content})
    assert service.list_requests(decision_store.Query(kind="memory_change", statuses=())).items == []


def test_a_secret_in_an_update_or_the_reason_is_refused(project):
    mid = _create()
    with pytest.raises(RequestInvalid, match="secret"):
        _update(mid, body=f"now with {SECRET}")
    cur = _current(mid)
    with pytest.raises(RequestInvalid, match="secret"):
        memory_change.propose(
            AGENT, op="expire", memory_id=mid, base_version=1, base_hash=cur["content_hash"], reason=f"use {SECRET}"
        )


def test_a_stale_update_is_refused_at_creation(project):
    mid = _create()
    cur = _current(mid)
    for version, digest in ((2, cur["content_hash"]), (1, "0" * 64), (True, cur["content_hash"]), (1, None)):
        with pytest.raises(RequestInvalid):
            memory_change.propose(
                AGENT, op="update", memory_id=mid, base_version=version, base_hash=digest, memory={"body": "x"}
            )
    _approve(_update(mid, body="second"))
    with pytest.raises(RequestInvalid, match="version 2"):  # made on version 1, which is superseded now
        memory_change.propose(
            AGENT, op="update", memory_id=mid, base_version=1, base_hash=cur["content_hash"], memory={"body": "x"}
        )


def test_an_update_that_lost_the_race_becomes_stale_and_writes_nothing(project):
    mid = _create()
    first, second, third = (_update(mid, body=body) for body in ("first", "second", "third"))
    assert _approve(first).status is S.APPLIED
    lost = _approve(second)
    assert lost.status is S.STALE and "version 2" in (lost.result or "")
    shown = service.detail(third.id)  # a human's read stores it stale (#378)
    assert shown["status"] == S.STALE and "version 2" in shown["stale_reason"]
    with pytest.raises(RequestConflict):
        _approve(third)
    assert [v.content.body for v in memory_store().history(mid)] == [CONTENT["body"], "first"]


def test_the_effect_rechecks_the_base_inside_its_transaction(project, monkeypatch):
    """Between the stale check and the write another request may land: the effect's own check under the lock makes
    the request stale and rolls back, so a version is never built on a superseded base."""
    mid = _create()
    first, second = _update(mid, body="first"), _update(mid, body="second")
    _approve(first)
    monkeypatch.setattr(memory_change.MemoryChange, "stale_reason", lambda self, req: "")
    lost = _approve(second)
    assert lost.status is S.STALE and len(memory_store().history(mid)) == 2


@pytest.mark.parametrize(
    ("subject", "match"),
    [
        ({"op": "rename"}, "rename"),
        ({"op": "create"}, "content"),
        ({"op": "create", "memory": CONTENT, "memory_id": "mem_" + "a" * 24}, "update"),
        ({"op": "create", "memory": CONTENT, "owner": "me"}, "owner"),
        ({"op": "create", "memory": CONTENT, "reason": "x" * 2001}, "2000"),
        ({"op": "update", "memory": {"body": "x"}}, "memory_id"),
        ({"op": "update", "memory_id": "mem_" + "a" * 24, "base_version": 1, "base_hash": "h"}, "not found"),
    ],
)
def test_malformed_requests_are_refused(project, subject, match):
    with pytest.raises(RequestInvalid, match=match):
        service.create("memory_change", subject, actor=AGENT, project=project)


def test_project_rules(project):
    with pytest.raises(RequestInvalid, match="unknown project"):
        memory_change.propose(AGENT, op="create", project="nope", memory=CONTENT)
    mid = _create()
    cur = _current(mid)
    with pytest.raises(RequestInvalid, match="belongs to project uitest"):
        memory_change.propose(
            AGENT, op="expire", project="other", memory_id=mid, base_version=1, base_hash=cur["content_hash"]
        )
    with pytest.raises(RequestInvalid, match="leaves the memory as it is"):
        _update(mid, body=CONTENT["body"])
    with pytest.raises(RequestInvalid, match="takes no content"):
        memory_change.propose(
            AGENT, op="expire", memory_id=mid, base_version=1, base_hash=cur["content_hash"], memory={"body": "x"}
        )
    gid = _create(project=None)
    assert _current(gid)["project"] is None


def test_a_request_made_for_a_run_records_the_run(project):
    from helpers import put_run

    put_run(project, {"id": "20261208-build", "loop": "t", "status": "pass", "started": "2026-12-08T00:00:00"})
    req = memory_change.propose(AGENT, op="create", project=project, memory=CONTENT, run_id="20261208-build")
    assert req.subject["source_run_id"] == "20261208-build"
    _approve(req)
    assert _current(req.subject["memory_id"])["source_run_id"] == "20261208-build"


@pytest.mark.parametrize("run_id", ["no-such-run", "20261208-elsewhere", "bad\nid"])
def test_a_proposal_cannot_claim_a_run_that_is_not_this_projects(project, run_id):
    from helpers import put_run

    put_run("other", {"id": "20261208-elsewhere", "loop": "t", "status": "pass", "started": "2026-12-08T00:00:00"})
    with pytest.raises(RequestInvalid, match="existing run"):
        memory_change.propose(AGENT, op="create", project=project, memory=CONTENT, run_id=run_id)


# ---------------------------------------------------------------- d. hard delete


def _sql():
    return store_for_url(config.db_url())


def test_hard_delete_removes_every_version_and_the_refs_stay(project):
    from helpers import put_run

    mid = _create()
    _approve(_update(mid, body="second"))
    pending = _update(mid, body="third")
    put_run(project, {"id": "20261208-000000-t", "loop": "t", "status": "pass", "started": "2026-12-08T00:00:00"})
    v2 = _current(mid)
    with _sql().write_tx() as conn:
        conn.execute(
            insert(run_memory_refs).values(
                run_id="20261208-000000-t", memory_id=mid, version=2, content_hash=v2["content_hash"]
            )
        )
    admin = Actor.human("ada", auth.ADMIN)
    assert memory_api.delete_payload(mid, admin) == {"ok": True, "memory_id": mid, "deleted_versions": 2}

    with pytest.raises(MemoryNotFound):
        memory_api.detail_payload(mid)
    with _sql().read_tx() as conn:
        assert conn.execute(select(memories).where(memories.c.memory_id == mid)).all() == []
        assert conn.execute(select(memory_scopes)).all() == [] and conn.execute(select(memory_tags)).all() == []
    assert memory_store().run_refs("20261208-000000-t") == [
        {"run_id": "20261208-000000-t", "memory_id": mid, "version": 2, "content_hash": v2["content_hash"]}
    ]
    assert staleness.reconcile_pending() == [pending.id]  # nobody has to open it
    stored = service.get(pending.id)
    assert stored.status is S.STALE and "deleted" in (stored.result or "")
    with pytest.raises(MemoryNotFound):
        memory_api.delete_payload(mid, admin)


@pytest.mark.parametrize(
    "actor", [ANN, Actor.human("vera", auth.VIEWER), Actor.machine("api:token"), Actor.agent("chat:ada")]
)
def test_only_an_admin_hard_deletes(project, actor):
    mid = _create()
    with pytest.raises(RequestForbidden):
        memory_api.delete_payload(mid, actor)
    assert _current(mid)["version"] == 1


# ---------------------------------------------------------------- HTTP


def test_http_every_signed_in_user_reads_only_an_admin_deletes(local_url, project, monkeypatch):
    mid = _create()
    viewer = _login(local_url, auth.VIEWER)
    status, body, _ = _req(f"{local_url}{PATH}?project={project}", headers=viewer)
    assert status == 200 and [m["memory_id"] for m in json.loads(body)["items"]] == [mid]
    status, body, _ = _req(f"{local_url}{PATH}/{mid}", headers=viewer)
    assert status == 200 and json.loads(body)["memory"]["body"] == CONTENT["body"]
    assert _req(f"{local_url}{PATH}")[0] == 401  # signed in only
    assert _req(f"{local_url}{PATH}?status=bogus", headers=viewer)[0] == 400
    assert _req(f"{local_url}{PATH}/mem_{'0' * 24}", headers=viewer)[0] == 404

    for role in (auth.VIEWER, auth.OPERATOR):
        assert _req(f"{local_url}{PATH}/{mid}", "DELETE", headers=_login(local_url, role))[0] == 403
    monkeypatch.setenv("FABRIKANT_TOKEN", "machine-token-123")
    token = {"Authorization": "Bearer machine-token-123"}
    status, body, _ = _req(f"{local_url}{PATH}/{mid}", "DELETE", headers=token)
    assert status == 403 and "admin" in json.loads(body)["error"]  # the token is admin, but no person
    status, body, _ = _req(f"{local_url}{PATH}/{mid}", "DELETE", headers=_login(local_url, auth.ADMIN))
    assert status == 200 and json.loads(body)["deleted_versions"] == 1
    assert _req(f"{local_url}{PATH}/{mid}", headers=viewer)[0] == 404


def test_http_without_auth_the_local_caller_reads_and_deletes(fabrikant_url, project):
    mid = _create()
    assert json.loads(_req(f"{fabrikant_url}{PATH}")[1])["items"][0]["memory_id"] == mid
    status, body, _ = _req(f"{fabrikant_url}{PATH}/{mid}", "DELETE", headers={"Origin": fabrikant_url})
    assert status == 200, body


# ---------------------------------------------------------------- agents: stdio MCP and the chat copilot


def test_mcp_tools_propose_read_and_never_decide(project):
    proposed = mcp_server.propose_memory(
        op="create", memory=mcp_server.MemoryProposal(**CONTENT), project=project, reason="learned in run"
    )
    req = service.get(proposed["id"])
    assert proposed["status"] == "pending" and req.source.startswith("mcp:") and req.kind == "memory_change"
    with pytest.raises(ToolError, match="secret"):
        mcp_server.propose_memory(
            op="create", memory=mcp_server.MemoryProposal(**{**CONTENT, "body": SECRET}), project=project
        )
    _approve(req)
    mid = proposed["memory_id"]
    listed = mcp_server.list_memories(project=project)
    assert [m["memory_id"] for m in listed["items"]] == [mid]
    got = mcp_server.get_memory(mid)
    assert got["memory"]["content_hash"] and got["history"][0]["version"] == 1
    update = mcp_server.propose_memory(
        op="update",
        memory_id=mid,
        base_version=1,
        base_hash=got["memory"]["content_hash"],
        memory=mcp_server.MemoryProposal(body="changed"),
    )
    assert service.get(update["id"]).project == project
    with pytest.raises(ToolError, match="not found"):
        mcp_server.get_memory("mem_" + "0" * 24)
    names = {tool.name for tool in mcp_server.TOOLS}
    assert {"propose_memory", "list_memories", "get_memory"} <= names
    read_only = mcp_server.build_server(mcp_server.McpOptions(read_only=True))
    offered = {tool.name for tool in read_only._tool_manager.list_tools()}
    assert {"list_memories", "get_memory"} <= offered and "propose_memory" not in offered


def _scope(role: str, user: str = "ada") -> copilot_scope.ChatScope:
    return copilot_scope.for_user(auth.Principal(user, role), "c", tools.tools_for(role), float("inf"))


def test_a_viewer_cannot_propose_through_the_chat_an_operator_can(project, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    args = {"op": "create", "project": project, "memory": CONTENT, "reason": "the user asked"}
    refused = tools.call("propose_memory", args, _scope(auth.VIEWER))
    assert refused.error and "propose_memory" in refused.text
    with pytest.raises(ToolError, match="propose_memory"), copilot_scope.acting(_scope(auth.VIEWER)):
        tools.propose_memory(op="create", reason="r", memory=mcp_server.MemoryProposal(**CONTENT), project=project)
    with pytest.raises(ToolError):
        tools.propose_memory(op="create", reason="r", memory=mcp_server.MemoryProposal(**CONTENT), project=project)
    assert service.list_requests(decision_store.Query(kind="memory_change", statuses=())).items == []

    result = tools.call("propose_memory", args, _scope(auth.OPERATOR))
    assert not result.error, result.text
    req = service.get(json.loads(result.text)["id"])
    assert (req.source, req.requested_by, req.status) == ("chat:ada", "chat:ada", S.PENDING)
    # A viewer reads the memory through the chat like everyone else.
    _approve(req)
    listed = json.loads(tools.call("list_memories", {"project": project}, _scope(auth.VIEWER)).text)
    assert [m["memory_id"] for m in listed["items"]] == [req.subject["memory_id"]]
    got = json.loads(tools.call("get_memory", {"memory_id": req.subject["memory_id"]}, _scope(auth.VIEWER)).text)
    assert got["memory"]["title"] == CONTENT["title"]


def test_the_chat_masks_and_reports_errors_as_tool_errors(project, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    bad = tools.call("get_memory", {"memory_id": "nope"}, _scope(auth.VIEWER))
    assert bad.error and "not found" in bad.text
    secret = tools.call(
        "propose_memory",
        {"op": "create", "project": project, "memory": {**CONTENT, "body": SECRET}, "reason": "r"},
        _scope(auth.OPERATOR),
    )
    assert secret.error and SECRET not in secret.text


# ---------------------------------------------------------------- CLI


def test_cli_lists_shows_and_deletes_as_the_local_admin(project, capsys):
    mid = _create()
    pending = _update(mid, body="second")
    parser = cli.build_parser()
    args = parser.parse_args(["memory", "list", "--project", project])
    args.func(args)
    assert mid in capsys.readouterr().out
    args = parser.parse_args(["memory", "show", mid])
    args.func(args)
    out = capsys.readouterr().out
    assert "v1 active" in out and CONTENT["body"] in out and pending.id in out
    args = parser.parse_args(["requests", "show", pending.id])
    args.func(args)
    out = capsys.readouterr().out
    assert "update" in out and "+second" in out
    args = parser.parse_args(["memory", "delete", mid])
    args.func(args)
    assert "1 version" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        args.func(args)


# ---------------------------------------------------------------- e. the JSON store


@pytest.mark.run_stores("json")
def test_the_json_store_reports_memory_as_unsupported(fabrikant_url, project):
    with pytest.raises(MemoryUnsupported, match="SQL run store"):
        memory_api.list_payload({})
    with pytest.raises(DecisionsUnsupported):
        memory_change.propose(AGENT, op="create", project=project, memory=CONTENT)
    status, body, _ = _req(fabrikant_url + PATH)
    assert status == 501 and "SQL run store" in json.loads(body)["error"]
    with pytest.raises(ToolError, match="SQL run store"):
        mcp_server.list_memories()


def test_memory_statuses_match_the_schema():
    assert [str(s) for s in MemoryStatus] == ["active", "superseded", "expired"]


# ---------------------------------------------------------------- review fixes


def _all_versions() -> list:
    with _sql().read_tx() as conn:
        ids = sorted({r[0] for r in conn.execute(select(memories.c.memory_id))})
    return [v for mid in ids for v in memory_store().history(mid)]


def test_every_stored_version_hashes_to_its_content_hash(project):
    """Invariant: what a run will pin (``content_hash``) is the hash of the content read back from the store — for any
    tag order, on create and on update."""
    from fabrikant.memory.model import content_hash

    mid = _create(tags=["zeta", "alpha", "mid"])
    _approve(_update(mid, tags=["b", "a", "c"], body="second"))
    _create(project=None, tags=["y", "x"], title="Global")
    _create(project="other", tags=[], title="Untagged")
    versions = _all_versions()
    assert len(versions) == 4
    for v in versions:
        assert content_hash(v.project, v.content) == v.content_hash, v
    assert memory_store().current(mid).content.tags == ("a", "b", "c")  # type: ignore[union-attr]


def test_one_active_version_per_memory_is_enforced_by_the_database(project):
    import dataclasses

    from fabrikant.memory.model import new_version_id
    from fabrikant.memory.store import MemoryStore
    from fabrikant.runstore import RunStoreError

    mid = _create()
    active = not_none(memory_store().current(mid))
    twin = dataclasses.replace(active, id=new_version_id(), version=2, supersedes_id=active.id)
    with pytest.raises(RunStoreError), _sql().write_tx() as conn:
        MemoryStore.insert(conn, twin)
    assert len(memory_store().history(mid)) == 1
    with _sql().write_tx() as conn:  # superseded first: then the next version may be active
        MemoryStore.supersede(conn, active.id)
        MemoryStore.insert(conn, twin)
    assert [v.status for v in memory_store().history(mid)] == [MemoryStatus.SUPERSEDED, MemoryStatus.ACTIVE]


def test_a_global_memory_cannot_bind_the_project_scope(project):
    with pytest.raises(RequestInvalid, match="global memory"):
        memory_change.propose(AGENT, op="create", project=None, memory={**CONTENT, "scopes": [{"type": "project"}]})
    req = memory_change.propose(
        AGENT, op="create", project=project, memory={**CONTENT, "scopes": [{"type": "project"}]}
    )
    assert req.subject["new"]["scopes"] == [{"type": "project", "value": ""}]


def test_a_secret_in_a_tag_is_refused(project):
    assert len(SECRET) <= 40  # a valid tag by its shape
    with pytest.raises(RequestInvalid, match="secret"):
        memory_change.propose(AGENT, op="create", project=project, memory={**CONTENT, "tags": [SECRET]})


@pytest.mark.parametrize("char", ["‮", "​", "\U000e0049", "\r"])
def test_hidden_characters_in_the_reason_are_refused(project, char):
    with pytest.raises(RequestInvalid, match=f"U\\+{ord(char):04X}"):
        memory_change.propose(AGENT, op="create", project=project, memory=CONTENT, reason=f"see{char}this")


def test_a_failed_similarity_match_is_shown_masked_and_short(project, monkeypatch):
    from fabrikant.memory.store import MemoryStore

    req = memory_change.propose(AGENT, op="create", project=project, memory=CONTENT)

    def broken(self, project, limit=0):
        raise RuntimeError(f"db said {SECRET} " + "x" * 2000)

    monkeypatch.setattr(MemoryStore, "active", broken)
    review = service.detail(req.id)["review"]
    assert review["similar"] == [] and SECRET not in review["similar_error"]
    assert 0 < len(review["similar_error"]) <= memory_change.SIMILAR_ERROR_MAX_CHARS


def test_open_requests_are_found_beyond_the_first_page(project, monkeypatch):
    mid = _create()
    for i in range(4):
        memory_change.propose(AGENT, op="create", project=project, memory={**CONTENT, "title": f"other {i}"})
    wanted = _update(mid, body="newest")  # pending requests list oldest first: this one is on the last page
    monkeypatch.setattr(decision_store, "MAX_PAGE", 2)
    assert [r["id"] for r in memory_api.detail_payload(mid)["open_requests"]] == [wanted.id]


def test_hard_delete_locks_first_and_deletes_by_subquery(project):
    """The statement order that closes the race with a concurrent update (PostgreSQL, READ COMMITTED): lock the
    versions, then delete children and versions selected afresh in each statement — never by an id list read before."""
    from sqlalchemy import event

    mid = _create()
    engine = _sql().engine
    statements: list[str] = []

    def capture(conn, cursor, statement, *args):
        statements.append(" ".join(statement.split()).upper())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        memory_api.delete_payload(mid, Actor.human("ada", auth.ADMIN))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    work = [s for s in statements if "MEMOR" in s]
    assert work[0].startswith("SELECT") and "FROM MEMORIES" in work[0]
    if engine.dialect.name == "postgresql":
        assert "FOR UPDATE" in work[0]
    deletes = [s for s in work if s.startswith("DELETE")]
    assert [d.split()[2] for d in deletes] == ["MEMORY_SCOPES", "MEMORY_TAGS", "MEMORIES"]
    assert all("IN (SELECT" in d for d in deletes[:2])


def test_hard_delete_also_removes_a_version_an_update_committed_meanwhile(project):
    """Race: an approved update holds the current version locked and inserts version 2 while the admin deletes. The
    delete waits for it and removes version 2 as well — no version survives with a dangling ``supersedes_id``."""
    import dataclasses
    import threading

    from fabrikant.memory.model import new_version_id
    from fabrikant.memory.store import MemoryStore

    mid = _create()
    inserted, errors = threading.Event(), []

    def update() -> None:
        try:
            with _sql().write_tx() as conn:
                current = not_none(MemoryStore.lock_current(conn, mid))
                MemoryStore.supersede(conn, current.id)
                MemoryStore.insert(conn, dataclasses.replace(current, id=new_version_id(), version=2))
                inserted.set()
                threading.Event().wait(0.5)  # the delete starts while this transaction is open
        except Exception as e:  # noqa: BLE001 — reported below
            errors.append(e)
            inserted.set()

    def remove() -> None:
        inserted.wait(10)
        try:
            memory_api.delete_payload(mid, Actor.human("ada", auth.ADMIN))
        except Exception as e:  # noqa: BLE001 — reported below
            errors.append(e)

    threads = [threading.Thread(target=update), threading.Thread(target=remove)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert errors == []
    with _sql().read_tx() as conn:
        assert conn.execute(select(memories).where(memories.c.memory_id == mid)).all() == []
        assert conn.execute(select(memory_scopes)).all() == [] and conn.execute(select(memory_tags)).all() == []
