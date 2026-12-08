# ruff: noqa: F811  (fixtures imported from test_server_api / test_auth)
"""Decision-request API: HTTP, MCP and CLI on one service (ADR proposal 0078, decisions 5 and 12).

A stand-in kind (``note_test``) keeps git out of these tests; ``git_push`` is covered in test_git_push_requests.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_auth import _login, local_url  # noqa: F401
from test_server_api import _req, fabrikant_home, fabrikant_url  # noqa: F401

from fabrikant import auth, cli, mcp_server
from fabrikant.decisions import api, kinds, service
from fabrikant.decisions.model import Actor, DecisionRequest, RequestInvalid
from fabrikant.runmodel import DecisionStatus

PATH = "/api/decision-requests"
S = DecisionStatus


class NoteKind(kinds.Kind):
    """Subject {"text": str}; applying records it."""

    name = "note_test"
    applied: list[str] = []

    def validate(self, subject, *, project, run_id=None):
        if not isinstance(subject.get("text"), str) or not subject["text"]:
            raise RequestInvalid("text required")
        return {"text": subject["text"]}

    def summary(self, req: DecisionRequest) -> str:
        return f"note: {req.subject['text']}"

    def review(self, req: DecisionRequest) -> dict[str, Any]:
        return {"text": req.subject["text"]}

    def stale_reason(self, req: DecisionRequest) -> str:
        return "outdated" if req.subject["text"] == "stale" else ""

    def apply(self, req: DecisionRequest) -> str:
        self.applied.append(req.subject["text"])
        return "noted"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


@pytest.fixture(autouse=True)
def note_kind(monkeypatch):
    kind = NoteKind()
    NoteKind.applied = []
    kinds._load_builtin()
    monkeypatch.setitem(kinds._KINDS, kind.name, kind)
    return kind


def _new(text: str = "hello", **kw) -> DecisionRequest:
    return service.create("note_test", {"text": text}, actor=Actor.agent("mcp:1"), **kw)


# ------------------------------------------------------------------ query parsing
def test_status_filter_parsing():
    assert api.parse_statuses(None) == (S.PENDING,)
    assert api.parse_statuses("open") == (S.PENDING,)
    assert api.parse_statuses("rejected, applied") == (S.REJECTED, S.APPLIED)
    assert api.parse_statuses("all") == ()
    with pytest.raises(ValueError, match="unknown status"):
        api.parse_statuses("maybe")
    assert api.parse_query({}).newest_first is False  # pending: longest waiting first
    assert api.parse_query({"status": "all"}).newest_first is True  # past decisions: newest first
    assert api.parse_query({"status": "open", "order": "newest"}).newest_first is True
    with pytest.raises(ValueError):
        api.parse_query({"order": "random"})
    with pytest.raises(ValueError):
        api.parse_query({"limit": "ten"})


# ------------------------------------------------------------------ HTTP
def test_create_list_detail_over_http(fabrikant_url):
    status, body, _ = _req(fabrikant_url + PATH, "POST", {"kind": "note_test", "subject": {"text": "<b>x</b>"}})
    assert status == 200, body
    rid = json.loads(body)["id"]
    items = json.loads(_req(fabrikant_url + PATH)[1])["items"]
    assert [i["id"] for i in items] == [rid]
    assert "subject" not in items[0] and items[0]["summary"] == "note: <b>x</b>"
    detail = json.loads(_req(f"{fabrikant_url}{PATH}/{rid}")[1])
    assert detail["review"] == {"text": "<b>x</b>"} and detail["stale_reason"] == ""
    assert _req(f"{fabrikant_url}{PATH}/dr_{'0' * 24}")[0] == 404
    assert _req(f"{fabrikant_url}{PATH}", "POST", {"kind": "nope", "subject": {}})[0] == 422
    assert _req(f"{fabrikant_url}{PATH}", "POST", {"kind": "note_test", "subject": {}})[0] == 422


def test_past_decisions_filter_and_pages(fabrikant_url):
    reqs = [_new(f"n{i}") for i in range(4)]
    service.respond(reqs[0].id, "reject", "no", actor=Actor.human("ann", "operator"))
    service.respond(reqs[1].id, "approve", actor=Actor.human("ann", "operator"))
    service.withdraw(reqs[2].id, actor=Actor.agent("mcp:1"))

    def ids(query: str) -> list[str]:
        return [i["id"] for i in json.loads(_req(f"{fabrikant_url}{PATH}?{query}")[1])["items"]]

    assert ids("") == [reqs[3].id]
    assert ids("status=rejected,applied") == [reqs[1].id, reqs[0].id]  # newest first
    assert ids("status=all") == [r.id for r in reversed(reqs)]
    first = json.loads(_req(f"{fabrikant_url}{PATH}?status=all&limit=3")[1])
    assert len(first["items"]) == 3 and first["next_cursor"]
    rest = json.loads(_req(f"{fabrikant_url}{PATH}?status=all&limit=3&cursor={first['next_cursor']}")[1])
    assert [i["id"] for i in rest["items"]] == [reqs[0].id] and rest["next_cursor"] is None
    rejected = json.loads(_req(f"{fabrikant_url}{PATH}?status=rejected")[1])["items"][0]
    assert (rejected["decided_by"], rejected["note"], rejected["response"]) == ("ann", "no", "reject")
    applied = json.loads(_req(f"{fabrikant_url}{PATH}?status=applied")[1])["items"][0]
    assert applied["result"] == "noted" and applied["applied_at"]
    assert _req(f"{fabrikant_url}{PATH}?status=bogus")[0] == 400
    assert _req(f"{fabrikant_url}{PATH}?cursor=garbage")[0] == 400


def test_respond_needs_operator_csrf_and_a_note_to_reject(local_url):
    rid = _new().id
    viewer = _login(local_url, auth.VIEWER)
    operator = _login(local_url, auth.OPERATOR)
    url = f"{local_url}{PATH}/{rid}/respond"
    assert _req(url, "POST", {"response": "approve"}, headers=viewer)[0] == 403
    no_csrf = {"Cookie": operator["Cookie"]}
    assert _req(url, "POST", {"response": "approve"}, headers=no_csrf)[0] == 403
    status, body, _ = _req(url, "POST", {"response": "reject"}, headers=operator)
    assert status == 400 and "note" in json.loads(body)["error"]  # a request the caller must complete
    status, body, _ = _req(url, "POST", {"response": "reject", "note": "not now"}, headers=operator)
    assert status == 200, body
    assert json.loads(body)["request"]["decided_by"] == auth.OPERATOR
    assert _req(url, "POST", {"response": "approve"}, headers=operator)[0] == 409


def test_approve_applies_and_stale_is_not_applied(fabrikant_url, note_kind):
    ok, stale = _new("go"), _new("stale")
    status, body, _ = _req(f"{fabrikant_url}{PATH}/{ok.id}/respond", "POST", {"response": "approve", "note": "fine"})
    assert status == 200 and json.loads(body)["request"]["status"] == "applied"
    status, body, _ = _req(f"{fabrikant_url}{PATH}/{stale.id}/respond", "POST", {"response": "approve"})
    assert json.loads(body)["request"]["status"] == "stale"
    assert note_kind.applied == ["go"]


def test_withdraw_and_file_view_over_http(fabrikant_url):
    rid = _new().id
    assert _req(f"{fabrikant_url}{PATH}/{rid}/file?path=x")[0] == 422  # this kind has no file view
    status, body, _ = _req(f"{fabrikant_url}{PATH}/{rid}/withdraw", "POST", {"reason": "obsolete"})
    assert status == 200 and json.loads(body)["request"]["status"] == "withdrawn"


@pytest.mark.run_stores("json")
def test_json_store_answers_not_implemented(fabrikant_url):
    status, body, _ = _req(fabrikant_url + PATH)
    assert status == 501 and "SQL run store" in json.loads(body)["error"]


# ------------------------------------------------------------------ MCP
def test_mcp_lists_reads_creates_withdraws_but_never_responds():
    names = {tool.name for tool in mcp_server.TOOLS}
    assert {"list_decision_requests", "get_decision_request", "create_decision_request"} <= names
    assert not any("respond" in n or ("approve" in n and "request" in n) for n in names)
    created = mcp_server.create_decision_request("note_test", {"text": "from agent"})
    listed = mcp_server.list_decision_requests()
    assert [i["id"] for i in listed["items"]] == [created["id"]]
    assert mcp_server.get_decision_request(created["id"])["review"] == {"text": "from agent"}
    assert mcp_server.withdraw_decision_request(created["id"])["request"]["status"] == "withdrawn"
    with pytest.raises(mcp_server.ToolError):
        mcp_server.get_decision_request("dr_" + "0" * 24)


def test_mcp_cannot_withdraw_a_request_of_another_source():
    rid = service.create("note_test", {"text": "x"}, actor=Actor.agent("run:r1")).id
    with pytest.raises(mcp_server.ToolError, match="may not withdraw"):
        mcp_server.withdraw_decision_request(rid)


# ------------------------------------------------------------------ CLI
def _cli(*argv: str) -> None:
    cli.main(["requests", *argv])


def test_cli_lists_shows_and_decides(capsys, note_kind):
    a, b = _new("first"), _new("second")
    _cli("list")
    out = capsys.readouterr().out
    assert a.id in out and b.id in out and "note: first" in out
    _cli("show", a.id)
    assert "note: first" in capsys.readouterr().out
    _cli("approve", a.id, "--note", "ok")
    assert "applied" in capsys.readouterr().out and note_kind.applied == ["first"]
    with pytest.raises(SystemExit):
        _cli("reject", b.id)
    assert "note" in capsys.readouterr().out
    _cli("reject", b.id, "--note", "not like this")
    assert "rejected" in capsys.readouterr().out
    assert service.get(b.id).decided_by.startswith("cli:")
    _cli("list", "--status", "rejected")
    assert b.id in capsys.readouterr().out


# ------------------------------------------------------------------ who may respond
def test_the_api_token_is_a_machine_creates_and_withdraws_but_never_responds(fabrikant_url, monkeypatch, note_kind):
    monkeypatch.setenv("FABRIKANT_TOKEN", "machine-token-123")
    token = {"Authorization": "Bearer machine-token-123"}
    status, body, _ = _req(fabrikant_url + PATH, "POST", {"kind": "note_test", "subject": {"text": "t"}}, headers=token)
    assert status == 200, body
    rid = json.loads(body)["id"]
    assert service.get(rid).requested_by == "api:token"
    status, body, _ = _req(f"{fabrikant_url}{PATH}/{rid}/respond", "POST", {"response": "approve"}, headers=token)
    assert status == 403 and "machine" in json.loads(body)["error"]
    assert _req(f"{fabrikant_url}{PATH}/{rid}", headers=token)[0] == 200
    assert service.get(rid).status is S.PENDING and note_kind.applied == []
    status, body, _ = _req(f"{fabrikant_url}{PATH}/{rid}/withdraw", "POST", {}, headers=token)
    assert status == 200 and json.loads(body)["request"]["status"] == "withdrawn"
    other = _new("someone else's").id
    assert _req(f"{fabrikant_url}{PATH}/{other}/withdraw", "POST", {}, headers=token)[0] == 403


def test_the_api_token_cannot_respond_with_login_on_either(local_url, monkeypatch):
    monkeypatch.setenv("FABRIKANT_TOKEN", "machine-token-123")
    rid = _new().id
    url = f"{local_url}{PATH}/{rid}/respond"
    assert _req(url, "POST", {"response": "approve"}, headers={"Authorization": "Bearer machine-token-123"})[0] == 403
    assert _req(url, "POST", {"response": "approve"}, headers=_login(local_url, auth.OPERATOR))[0] == 200


def test_machine_actor_is_refused_in_the_service():
    rid = _new().id
    with pytest.raises(service.RequestForbidden, match="machine"):
        service.respond(rid, "approve", actor=Actor.machine("api:token"))


def test_cli_responds_directly_as_the_local_operator_even_with_a_token_set(monkeypatch, capsys, note_kind):
    """`fabrikant requests approve` does not go over HTTP with the token: it calls the service in-process."""
    monkeypatch.setenv("FABRIKANT_TOKEN", "machine-token-123")
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("the CLI must not use HTTP"))
    rid = _new("cli").id
    _cli("approve", rid)
    assert "applied" in capsys.readouterr().out and service.get(rid).decided_by.startswith("cli:")


# ------------------------------------------------------------------ blocks, effect classes, recovery
def test_blocks_defaults_to_the_kind_and_decides_the_wake():
    woken: list[str] = []
    default = _new("default", run_id="r1")
    blocking = _new("blocking", run_id="r1", blocks=True)
    assert default.blocks is False and blocking.blocks is True
    for req in (default, blocking):
        service.respond(req.id, "approve", actor=Actor.human("ann", "operator"), wake=lambda r: woken.append(r.id))
    assert woken == [blocking.id]
    assert service.get(blocking.id).to_dict()["blocks"] is True


class _External(NoteKind):
    name = "external_test"
    effect = kinds.EffectClass.EXTERNAL


def test_an_external_kind_without_a_reconciler_cannot_register():
    with pytest.raises(ValueError, match="reconciler"):
        kinds.register_kind(_External())

    class Reconciled(_External):
        name = "external_reconciled_test"

        def find_applied(self, req):
            return None

    kinds.register_kind(Reconciled())
    kinds._KINDS.pop(Reconciled.name)


def test_an_internal_effect_commits_with_applied_or_not_at_all(note_kind, monkeypatch):
    from sqlalchemy import text

    def apply_internal(req, conn):
        conn.execute(text("UPDATE decision_requests SET note = 'written by the effect' WHERE id = :id"), {"id": req.id})
        if req.subject["text"] == "boom":
            raise RuntimeError("effect failed")
        return "done"

    monkeypatch.setattr(note_kind, "apply_internal", apply_internal)
    ok, boom = _new("fine"), _new("boom")
    operator = Actor.human("ann", "operator")
    done = service.respond(ok.id, "approve", actor=operator)
    assert done.status is S.APPLIED and done.result == "done" and done.note == "written by the effect"
    failed = service.respond(boom.id, "approve", actor=operator)
    assert failed.status is S.FAILED and "effect failed" in (failed.result or "")
    assert failed.note is None  # the effect's write rolled back with it
    assert done.effect_started_at is None  # internal: no crash gap to record


def test_recovery_completes_an_approved_internal_request_and_wakes_once(note_kind):
    from fabrikant.decisions import store

    req = _new("left approved", run_id="r1", blocks=True)
    store.decision_store().transition(req.id, S.APPROVED, response="approve", decided_by="ann")
    woken: list[str] = []
    assert [r.id for r in service.recover(wake=lambda r: woken.append(r.id))] == [req.id]
    assert service.get(req.id).status is S.APPLIED and note_kind.applied == ["left approved"]
    assert service.recover(wake=lambda r: woken.append(r.id)) == [] and woken == [req.id]
