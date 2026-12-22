"""Check snapshots on merge gates (#923): captured once at gate creation and shown in the inbox and CLI."""

from __future__ import annotations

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

    def __init__(self, checks=None, *, error=None, head=HEAD):
        self.checks = checks
        self.error = error
        self.head = head
        self.calls = 0

    def get_pr(self, repo, number):
        return PullRequest(number, "t", "", "open", [], "", "feat", self.head, "main")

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
    assert host.calls == 0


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
