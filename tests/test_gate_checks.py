"""Check snapshots on merge gates (#923): captured once at gate creation and shown in the inbox and CLI."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from fabrikant import cli, engine, hosting
from fabrikant.decisions import service, step_run
from fabrikant.decisions.model import DecisionRequest
from fabrikant.hosting import HostingNotSupported, PullRequest, RequiredChecks
from fabrikant.runmodel import DecisionStatus

HEAD = "a" * 40
PROJECT = "p"
REPO = "o/r"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


class _Host:
    """A code host whose PR has one head and whose required checks answer is fixed (or raises)."""

    def __init__(self, checks=None, *, error=None, head=HEAD, base="main", pr_error=None):
        self.checks = checks
        self.error = error
        self.head = head
        self.base = base
        self.pr_error = pr_error
        self.calls = 0

    def get_pr(self, repo, number):
        if self.pr_error is not None:
            raise self.pr_error
        return PullRequest(number, "t", "", "open", [], "", "feat", self.head, self.base)

    def required_checks(self, repo, number):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.checks


@pytest.fixture
def project(runs_dir, projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        f"""name: {PROJECT}
root: {root}
github: {REPO}
loops:
  critical:
    steps:
      - {{name: gate, type: human_gate, repo: {REPO}}}
      - {{name: merge, type: pr_merge, repo: {REPO}}}
  merge_self:
    steps:
      - {{name: merge, type: pr_merge, repo: {REPO}, approval: true}}
  plain:
    steps:
      - {{name: work, type: shell, cmd: "echo hi", approval: true}}
  bare_merge:
    steps:
      - {{name: merge, type: pr_merge, repo: {REPO}, approval: true}}
"""
    )
    return root


def _critical(ctx, step, emit):
    ctx["human_gate_passed"] = "true"
    return {
        "ok": True,
        "needs_approval": True,
        "approval": {"reason": "criticality", "what": "critical: touches docs/adr/"},
        "summary": "human_gate: critical",
    }


def _install(monkeypatch, host):
    monkeypatch.setattr(hosting, "get_provider", lambda repo, spec=None, role="dev": host)
    return host


def _run(loop: str, **variables) -> tuple[dict, DecisionRequest]:
    rec = engine.run_loop(PROJECT, loop, initial_vars=variables)
    assert rec["status"] == "needs_approval", rec
    return rec, service.get(rec["approval"]["decision_request"])


def test_a_merge_gate_before_pr_merge_captures_the_reviewed_heads_check_snapshot(project, monkeypatch):
    monkeypatch.setattr(engine, "_step_human_gate", _critical)
    checks = RequiredChecks(
        head_sha=HEAD,
        passed=("build",),
        failed=("test",),
        pending=("lint",),
        missing=("deploy",),
    )
    host = _install(monkeypatch, _Host(checks))
    rec, req = _run("critical", pr_number="7")

    expected = {
        "head_sha": HEAD,
        "checks": [
            {"name": "build", "state": "green"},
            {"name": "deploy", "state": "not_started"},
            {"name": "lint", "state": "pending"},
            {"name": "test", "state": "red"},
        ],
    }
    assert req.subject["head_checks"] == expected
    assert host.calls == 1

    # A later change on the host does not rewrite the snapshot stored with the request.
    host.checks = RequiredChecks(head_sha=HEAD, passed=("test",))
    assert service.get(req.id).subject["head_checks"] == expected
    assert service.detail(req.id)["review"]["head_checks"] == expected
    assert rec["approval"]["decision_request"] == req.id


def test_an_approval_on_the_merge_step_captures_the_snapshot(project, monkeypatch):
    checks = RequiredChecks(head_sha=HEAD, passed=("build",))
    _install(monkeypatch, _Host(checks))
    _rec, req = _run("merge_self", pr_number="7")
    assert req.subject["head_checks"] == {
        "head_sha": HEAD,
        "checks": [{"name": "build", "state": "green"}],
    }


def test_a_gate_that_does_not_lead_to_a_merge_has_no_snapshot(project, monkeypatch):
    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, passed=("build",))))
    _rec, req = _run("plain", pr_number="7")
    assert "head_checks" not in req.subject
    assert "irreversible" not in req.subject
    assert host.calls == 0


def test_a_merge_gate_marks_irreversible_and_names_the_merge_action(project, monkeypatch):
    monkeypatch.setattr(engine, "_step_human_gate", _critical)
    _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, passed=("build",))))
    _rec, req = _run("critical", pr_number="7")
    assert req.subject["irreversible"] is True
    assert req.subject["merge_action"] == "Merge PR #7 into main (squash)"
    assert req.subject["head_sha"] == HEAD

    _rec2, req2 = _run("merge_self", pr_number="8")
    assert req2.subject["irreversible"] is True
    assert req2.subject["merge_action"] == "Merge PR #8 into main (squash)"


def test_a_merge_gate_names_the_prs_real_base_from_the_host(project, monkeypatch):
    monkeypatch.setattr(engine, "_step_human_gate", _critical)
    _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, passed=("build",)), base="release/1.0"))
    _rec, req = _run("critical", pr_number="7")
    assert req.subject["merge_action"] == "Merge PR #7 into release/1.0 (squash)"

    _rec2, req2 = _run("merge_self", pr_number="8")
    assert req2.subject["merge_action"] == "Merge PR #8 into release/1.0 (squash)"


def test_a_merge_gate_omits_the_base_when_the_host_cannot_report_it(project, monkeypatch):
    monkeypatch.setattr(engine, "_step_human_gate", _critical)
    _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, passed=("build",)), pr_error=RuntimeError("502")))
    _rec, req = _run("critical", pr_number="7", pr_head_sha=HEAD)
    assert req.subject["merge_action"] == "Merge PR #7 (squash)"
    assert "main" not in req.subject["merge_action"]


def test_a_merge_gate_ignores_a_configured_base_when_the_host_read_fails(project, monkeypatch):
    monkeypatch.setattr(engine, "_step_human_gate", _critical)
    _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, passed=("build",)), pr_error=RuntimeError("502")))
    _rec, req = _run("critical", pr_number="7", pr_head_sha=HEAD, base="develop")
    assert req.subject["merge_action"] == "Merge PR #7 (squash)"


@pytest.mark.parametrize(
    ("dep_pr", "action"),
    [
        ("12", "Merge PR #12 into main (squash) — the head shown belongs to PR #7"),
        ("7", "Merge PR #7 into main (squash)"),
        ("", "Merge PR #7 into main (squash)"),
        (None, "Merge PR (squash) — the head shown belongs to PR #7"),
    ],
)
def test_a_merge_gate_names_the_pr_the_step_resolves(project, monkeypatch, dep_pr, action):
    from fabrikant import engine_gates

    _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD)))
    ctx = {"pr_number": "7"} | ({} if dep_pr is None else {"dep_pr": dep_pr})
    spec = {"github": "o/r", "loops": {"l": {"steps": [{"name": "m", "type": "pr_merge", "pr": "{dep_pr}"}]}}}
    rn: Any = SimpleNamespace(ctx=ctx, record={"loop": "l"}, spec=spec, emit=lambda *_a: None)
    approval: Any = SimpleNamespace(step="m", pr="")
    fields = engine_gates._gate_merge_fields(rn, approval, step_index=0)
    assert fields == {"irreversible": True, "merge_action": action}


def test_a_merge_gate_reads_the_base_in_the_repo_of_the_merge_step(monkeypatch):
    from fabrikant import engine_gates

    hosts = {"o/tracker": _Host(base="main"), "o/r": _Host(base="release/1.0")}
    monkeypatch.setattr(hosting, "get_provider", lambda repo, **_kw: hosts[repo])
    merge = {"name": "m", "type": "pr_merge", "repo": "o/r"}
    spec = {"loops": {"l": {"triggers": [{"type": "on_issue", "repo": "o/tracker"}], "steps": [merge]}}}
    rn: Any = SimpleNamespace(ctx={"pr_number": "8"}, record={"loop": "l"}, spec=spec, emit=lambda *_a: None)
    approval: Any = SimpleNamespace(step="m", pr="")
    fields = engine_gates._gate_merge_fields(rn, approval, step_index=0)
    assert fields["merge_action"] == "Merge PR #8 into release/1.0 (squash)"


def test_merge_step_helper_handles_named_steps_and_missing_loops():
    from fabrikant.decisions import gate_checks

    spec = {"loops": {"merge": {"steps": [{"name": "gate"}, {"name": "m", "type": "pr_merge", "method": "rebase"}]}}}
    assert gate_checks.merge_step(spec, "merge", "gate", 1) == {"name": "m", "type": "pr_merge", "method": "rebase"}
    assert gate_checks.merge_step(spec, "missing", "pr_merge", None) == {"name": "pr_merge", "type": "pr_merge"}
    assert gate_checks.merge_step(spec, "missing", "apply", None) is None


@pytest.mark.parametrize(
    "host",
    [
        _Host(error=HostingNotSupported("gitlab: required_checks")),
        _Host(error=RuntimeError("502")),
    ],
    ids=["unsupported", "read-failed"],
)
def test_an_unavailable_check_read_does_not_block_the_gate(project, monkeypatch, capsys, host):
    _install(monkeypatch, host)
    rec, req = _run("merge_self", pr_number="7")
    assert req.subject["head_checks"] == {"head_sha": HEAD, "unavailable": True}

    cli.main(["requests", "show", req.id])
    out = capsys.readouterr().out
    assert HEAD in out and "unavailable" in out


def test_a_snapshot_for_another_head_is_not_used(project, monkeypatch):
    _install(monkeypatch, _Host(RequiredChecks(head_sha="b" * 40, passed=("build",))))
    _rec, req = _run("merge_self", pr_number="7")
    assert req.subject["head_checks"] == {"head_sha": HEAD, "unavailable": True}


def test_a_merge_gate_without_a_pr_opens_with_unavailable(project, monkeypatch):
    _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, passed=("build",))))
    _rec, req = _run("bare_merge")
    assert req.subject["head_checks"] == {"unavailable": True}


def test_cli_requests_show_lists_the_snapshot_and_head(project, monkeypatch, capsys):
    checks = RequiredChecks(head_sha=HEAD, passed=("build",), failed=("test",), pending=("lint",), missing=("deploy",))
    _install(monkeypatch, _Host(checks))
    _rec, req = _run("merge_self", pr_number="7")

    cli.main(["requests", "show", req.id])
    out = capsys.readouterr().out
    assert f"required checks on head {HEAD}:" in out
    assert "  build: green" in out
    assert "  test: red" in out
    assert "  lint: pending" in out
    assert "  deploy: not started" in out
    assert service.get(req.id).status is DecisionStatus.PENDING


def test_the_snapshot_subject_field_is_validated(project):
    valid = {"head_checks": {"head_sha": HEAD, "checks": [{"name": "test", "state": "red"}]}}
    stored = step_run.StepRun().validate(
        {"run_id": "r1", "loop": "l", "step": "s", "gate": "approval", **valid},
        project="p",
        run_id="r1",
    )
    assert stored["head_checks"] == valid["head_checks"]


@pytest.mark.parametrize(
    "head_checks",
    [
        "not-a-map",
        {"head_sha": HEAD, "checks": [], "extra": 1},
        {"head_sha": 42, "checks": []},
        {"head_sha": "x" * (step_run.SHORT_MAX_CHARS + 1), "checks": []},
        {"head_sha": HEAD, "checks": [], "unavailable": "yes"},
        {"head_sha": HEAD, "checks": [{"name": "test", "state": "red"}], "unavailable": True},
        {"checks": []},
        {"head_sha": HEAD, "checks": "nope"},
        {"head_sha": HEAD, "checks": [{"name": "x", "state": "red"}] * (step_run.HEAD_CHECKS_MAX + 1)},
        {"head_sha": HEAD, "checks": ["not-a-map"]},
        {"head_sha": HEAD, "checks": [{"name": "x", "state": "red", "extra": 1}]},
        {"head_sha": HEAD, "checks": [{"name": "", "state": "red"}]},
        {"head_sha": HEAD, "checks": [{"name": "x" * (step_run.SHORT_MAX_CHARS + 1), "state": "red"}]},
        {"head_sha": HEAD, "checks": [{"name": "x", "state": "blue"}]},
    ],
)
def test_an_invalid_head_checks_snapshot_is_refused(project, head_checks):
    from fabrikant.decisions.model import RequestInvalid

    with pytest.raises(RequestInvalid, match="head_checks"):
        step_run.StepRun().validate(
            {"run_id": "r1", "loop": "l", "step": "s", "gate": "approval", "head_checks": head_checks},
            project="p",
            run_id="r1",
        )


def test_a_secret_shaped_check_name_is_refused(project):
    from fabrikant.decisions.model import RequestInvalid

    with pytest.raises(RequestInvalid, match="secret"):
        step_run.StepRun().validate(
            {
                "run_id": "r1",
                "loop": "l",
                "step": "s",
                "gate": "approval",
                "head_checks": {"head_sha": HEAD, "checks": [{"name": "ghp_" + "a" * 36, "state": "red"}]},
            },
            project="p",
            run_id="r1",
        )


def test_an_unavailable_snapshot_accepts_an_empty_checks_list():
    stored = step_run.StepRun().validate(
        {
            "run_id": "r1",
            "loop": "l",
            "step": "s",
            "gate": "approval",
            "head_checks": {"head_sha": HEAD, "checks": [], "unavailable": True},
        },
        project="p",
        run_id="r1",
    )
    assert stored["head_checks"] == {"head_sha": HEAD, "unavailable": True}


def test_a_host_without_a_check_operation_opens_with_unavailable(project, monkeypatch):
    class _NoChecksHost(_Host):
        required_checks = None  # type: ignore[assignment]

    _install(monkeypatch, _NoChecksHost())
    _rec, req = _run("merge_self", pr_number="7")
    assert req.subject["head_checks"] == {"head_sha": HEAD, "unavailable": True}


def test_a_host_reporting_no_check_result_opens_with_unavailable(project, monkeypatch):
    _install(monkeypatch, _Host(None))
    _rec, req = _run("merge_self", pr_number="7")
    assert req.subject["head_checks"] == {"head_sha": HEAD, "unavailable": True}


def test_an_unknown_check_state_is_printed_verbatim(capsys):
    cli._print_head_checks({"head_sha": HEAD, "checks": [{"name": "test", "state": "odd"}]})
    assert "  test: odd" in capsys.readouterr().out


def test_checks_snapshot_is_bounded_to_the_stored_limits():
    checks = RequiredChecks(
        head_sha=HEAD,
        passed=tuple(f"check-{i:03d}" for i in range(step_run.HEAD_CHECKS_MAX + 5)),
        neutral=("a" * (step_run.SHORT_MAX_CHARS + 10),),
    )
    snapshot = step_run.checks_snapshot(checks, HEAD)
    assert len(snapshot["checks"]) == step_run.HEAD_CHECKS_MAX
    assert snapshot["checks"][0] == {"name": "a" * step_run.SHORT_MAX_CHARS, "state": "neutral"}
    assert all(len(c["name"]) <= step_run.SHORT_MAX_CHARS for c in snapshot["checks"])
    stored = step_run.StepRun().validate(
        {"run_id": "r1", "loop": "l", "step": "s", "gate": "approval", "head_checks": snapshot},
        project="p",
        run_id="r1",
    )
    assert stored["head_checks"] == snapshot


def test_an_oversized_host_snapshot_still_opens_the_gate(project, monkeypatch):
    checks = RequiredChecks(
        head_sha=HEAD,
        passed=tuple(f"check-{i:03d}" for i in range(step_run.HEAD_CHECKS_MAX + 5)),
        neutral=("a" * (step_run.SHORT_MAX_CHARS + 10),),
    )
    _install(monkeypatch, _Host(checks))
    _rec, req = _run("merge_self", pr_number="7")
    snapshot = req.subject["head_checks"]
    assert snapshot["head_sha"] == HEAD
    assert len(snapshot["checks"]) == step_run.HEAD_CHECKS_MAX
    assert snapshot["checks"][0]["name"] == "a" * step_run.SHORT_MAX_CHARS


def test_a_neutral_check_is_shown_as_neutral(project, monkeypatch, capsys):
    _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, neutral=("cancelled",))))
    _rec, req = _run("merge_self", pr_number="7")
    assert req.subject["head_checks"]["checks"] == [{"name": "cancelled", "state": "neutral"}]
    cli.main(["requests", "show", req.id])
    assert "  cancelled: neutral" in capsys.readouterr().out


# ── change marker against the current code-host state (#924) ────────────────


def _snapshot(**kwargs) -> dict:
    return {"head_sha": HEAD, "checks": [{"name": "test", "state": "red"}]}


def test_a_moved_head_and_changed_checks_mark_the_gate_while_keeping_the_snapshot(project, monkeypatch, capsys):
    old = RequiredChecks(head_sha=HEAD, passed=("build",), pending=("lint",), failed=("test",), missing=("deploy",))
    host = _install(monkeypatch, _Host(old))
    _rec, req = _run("merge_self", pr_number="7")
    snapshot = req.subject["head_checks"]
    new_head = "b" * 40
    host.checks = RequiredChecks(
        head_sha=new_head,
        passed=("lint", "extra"),
        failed=("build",),
        neutral=("deploy",),
        missing=("test",),
    )

    cli.main(["requests", "show", req.id])
    out = capsys.readouterr().out
    assert f"required checks on head {HEAD}:" in out
    assert f"  head: {HEAD} → {new_head}" in out
    assert "  check build: green → red" in out
    assert "  check lint: pending → green" in out
    assert "  check test: red → not started" in out
    assert "  check deploy: not started → neutral" in out
    assert "  check extra: appeared (green)" in out
    # The stored snapshot is shown unchanged and is not rewritten.
    assert "  test: red" in out
    assert service.get(req.id).subject["head_checks"] == snapshot
    assert service.get(req.id).status is DecisionStatus.PENDING
    assert service.respondable(service.get(req.id))
    assert host.calls == 2


def test_a_disappearing_check_is_marked(project, monkeypatch, capsys):
    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, failed=("gone",), passed=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = RequiredChecks(head_sha=HEAD, passed=("test",))
    review = service.detail(req.id)["review"]
    assert review["head_checks_change"] == {"checks": [{"name": "gone", "snapshot": "red", "current": None}]}
    cli.main(["requests", "show", req.id])
    assert "  check gone: disappeared (was red)" in capsys.readouterr().out


def test_an_unchanged_head_and_check_state_shows_no_marker(project, monkeypatch, capsys):
    checks = RequiredChecks(head_sha=HEAD, passed=("build",), pending=("lint",))
    _install(monkeypatch, _Host(checks))
    _rec, req = _run("merge_self", pr_number="7")
    assert "head_checks_change" not in service.detail(req.id)["review"]
    cli.main(["requests", "show", req.id])
    assert "changed since" not in capsys.readouterr().out


def test_a_pending_to_green_check_stays_pending_and_approvable(project, monkeypatch):
    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = RequiredChecks(head_sha=HEAD, passed=("test",))
    out = service.detail(req.id)
    assert out["review"]["head_checks_change"] == {
        "checks": [{"name": "test", "snapshot": "pending", "current": "green"}]
    }
    assert out["status"] == "pending"
    stored = service.get(req.id)
    assert stored.status is DecisionStatus.PENDING
    assert stored.subject["head_checks"]["checks"] == [{"name": "test", "state": "pending"}]


@pytest.mark.parametrize("error", [HostingNotSupported("required_checks"), RuntimeError("502")])
def test_a_failed_or_unsupported_reread_shows_no_marker(project, monkeypatch, error):
    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = RequiredChecks(head_sha=HEAD, passed=("test",))
    host.error = error
    assert "head_checks_change" not in service.detail(req.id)["review"]
    assert service.get(req.id).status is DecisionStatus.PENDING


def test_missing_or_headless_current_result_shows_no_marker(project, monkeypatch):
    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = None
    assert "head_checks_change" not in service.detail(req.id)["review"]
    host.checks = RequiredChecks(head_sha="", failed=("test",))
    assert "head_checks_change" not in service.detail(req.id)["review"]


def test_an_unavailable_snapshot_is_never_reread(project, monkeypatch):
    host = _install(monkeypatch, _Host(error=HostingNotSupported("required_checks")))
    _rec, req = _run("merge_self", pr_number="7")
    assert req.subject["head_checks"] == {"head_sha": HEAD, "unavailable": True}
    host.error = None
    host.checks = RequiredChecks(head_sha="b" * 40, passed=("test",))
    review = service.detail(req.id)["review"]
    assert "head_checks_change" not in review
    assert host.calls == 1


def test_a_decided_gate_does_not_reread_or_mark(project, monkeypatch):
    from fabrikant.decisions.model import Actor

    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = RequiredChecks(head_sha="b" * 40, passed=("test",))
    service.respond(req.id, "reject", "no", actor=Actor.human("ann", "operator"), wake=lambda _r: None)
    calls = host.calls
    review = service.detail(req.id)["review"]
    assert "head_checks_change" not in review
    assert host.calls == calls


def test_agent_detail_and_other_kinds_do_not_reread(project, monkeypatch):
    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = RequiredChecks(head_sha=HEAD, passed=("test",))
    calls = host.calls
    assert "head_checks_change" not in service.detail_for_agent(req.id)["review"]
    assert host.calls == calls
    from dataclasses import replace

    other = replace(req, kind="human_input", subject=dict(req.subject))
    assert step_run.live_check_change(other) is None


def test_live_check_resolution_and_unresolvable_cases(project, monkeypatch):
    from dataclasses import replace

    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = RequiredChecks(head_sha=HEAD, passed=("test",))
    # No PR link and no trigger key: unresolvable PR number, no re-read.
    early = replace(req, subject={**req.subject, "pr": ""})
    calls = host.calls
    assert step_run.live_check_change(early) is None
    assert host.calls == calls
    # Trigger-key fallback resolves the PR.
    keyed = replace(req, subject={**req.subject, "pr": "", "trigger_key": "pr:o/r#7"})
    assert step_run.live_check_change(keyed) == {
        "checks": [{"name": "test", "snapshot": "pending", "current": "green"}]
    }
    # No project or unknown project: no marker.
    assert step_run.live_check_change(replace(req, project=None)) is None
    assert step_run.live_check_change(replace(req, project="missing")) is None
    # A gate that does not lead to a merge: no marker.
    non_merge = replace(req, subject={**req.subject, "loop": "plain"})
    assert step_run.live_check_change(non_merge) is None
    # A subject without a snapshot or with an unavailable one: no marker.
    assert step_run.live_check_change(replace(req, subject={"run_id": "r"})) is None
    unavailable = replace(req, subject={**req.subject, "head_checks": {"head_sha": HEAD, "unavailable": True}})
    assert step_run.live_check_change(unavailable) is None


def test_provider_without_required_checks_shows_no_marker(project, monkeypatch):

    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.required_checks = None  # type: ignore[assignment]
    assert step_run.live_check_change(req) is None


def test_the_marker_renders_in_german_in_cli(project, monkeypatch, capsys):
    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    new_head = "b" * 40
    host.checks = RequiredChecks(head_sha=new_head, passed=("test",), failed=("extra",))
    monkeypatch.setenv("FABRIKANT_LANG", "de")
    cli.main(["requests", "show", req.id])
    out = capsys.readouterr().out
    assert "seit dieser Anfrage geändert:" in out
    assert f"Head: {HEAD} → {new_head}" in out
    assert "Check test: ausstehend → grün" in out
    assert "Check extra: neu aufgetreten (rot)" in out


def test_gate_checks_helpers_cover_resolution_and_comparison():
    from fabrikant.decisions import gate_checks

    spec = {
        "loops": {
            "with_trigger": {"triggers": [{"type": "on_pr", "repo": "t/r"}], "steps": []},
            "step_repo": {"steps": [{"name": "work", "type": "shell", "repo": "s/r"}]},
            "merge": {"steps": [{"name": "gate", "approval": True}, {"name": "pr_merge"}]},
            "single": {"steps": [{"name": "merge", "type": "pr_merge"}]},
        },
    }
    assert gate_checks.gate_repo(spec, "with_trigger") == "t/r"
    assert gate_checks.gate_repo(spec, "step_repo") == "s/r"
    assert gate_checks.gate_repo(spec, "missing") == ""
    assert gate_checks.gate_repo({**spec, "github": "o/r"}, "missing") == "o/r"
    assert gate_checks.gate_repo({"loops": {}}, "missing") == ""
    assert gate_checks.gate_leads_to_merge(spec, "merge", "gate", 1)
    assert not gate_checks.gate_leads_to_merge(spec, "merge", "nope", None)
    assert gate_checks.gate_leads_to_merge(spec, "merge", "gate", None)
    assert gate_checks.gate_leads_to_merge(spec, "single", "merge", 1)
    assert gate_checks.gate_leads_to_merge(spec, "single", "pr_merge", 99)
    assert not gate_checks.gate_leads_to_merge(spec, "missing", "gate", 1)
    assert gate_checks.gate_pr_number({"pr": "https://github.com/o/r/pull/9"}) == "9"
    assert gate_checks.gate_pr_number({"trigger_key": "pr:o/r#7"}, "o/r") == "7"
    assert gate_checks.gate_pr_number({"trigger_key": "pr:o/r#7"}, "x/y") == ""
    assert gate_checks.gate_pr_number({"trigger_key": "issue:o/r#7"}) == ""
    assert gate_checks.check_change(_snapshot(), _snapshot()) is None
    both = gate_checks.check_change(
        _snapshot(),
        {"head_sha": "b" * 40, "checks": [{"name": "test", "state": "green"}]},
    )
    assert both == {
        "head": {"snapshot": HEAD, "current": "b" * 40},
        "checks": [{"name": "test", "snapshot": "red", "current": "green"}],
    }
    assert gate_checks.check_change(
        _snapshot(), {"head_sha": "b" * 40, "checks": [{"name": "test", "state": "red"}]}
    ) == {"head": {"snapshot": HEAD, "current": "b" * 40}}
    assert gate_checks.check_change(_snapshot(), {"head_sha": HEAD, "checks": []}) == {
        "checks": [{"name": "test", "snapshot": "red", "current": None}]
    }


def test_a_trigger_key_resolves_the_repository_when_the_spec_has_none(project, monkeypatch):
    from dataclasses import replace

    from fabrikant import specs

    host = _install(monkeypatch, _Host(RequiredChecks(head_sha=HEAD, pending=("test",))))
    _rec, req = _run("merge_self", pr_number="7")
    host.checks = RequiredChecks(head_sha=HEAD, passed=("test",))
    monkeypatch.setattr(
        specs,
        "load_project",
        lambda name: {"loops": {"merge_self": {"steps": [{"name": "merge", "type": "pr_merge"}]}}},
    )
    keyed = replace(req, subject={**req.subject, "pr": "", "trigger_key": f"pr:{REPO}#7"})
    assert step_run.live_check_change(keyed) == {
        "checks": [{"name": "test", "snapshot": "pending", "current": "green"}]
    }
