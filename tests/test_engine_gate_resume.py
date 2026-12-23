"""Resuming a run approved at an `approval: true` gate (ADR 0015, ADR proposal 0078 decision 6).

Two regressions found in the 0.3.0 release e2e run:

- an approved gate on a `git` step with `push` skipped the whole step (no branch, commit or push) and still
  reported it passed: the engine handed the step its own `step_run` gate request under ``DECISION_CTX``, which the
  git step took for the outcome of a `git_push` request of its own;
- a `gate: false` step that failed before the gate made the resume start at that step again, so the gate was
  reached once more as a fresh step and opened a second request instead of running.
"""

from __future__ import annotations

import subprocess

from helpers import approve_gate
from test_engine_worktree import _setup

from fabrikant.engine import run_loop
from fabrikant.runs import get_run

_BRANCH = "fix/gate"
_SHIP = f"- {{name: ship, type: git, approval: true, branch: '{_BRANCH}', commit: {{message: ship}}, push: true}}"
_WORK = "- {name: w, type: shell, cmd: 'echo done > out.txt'}"
#: A failing step that does not stop the run: the run ends `fail`, but its later steps (and the gate) still run.
_TOLERATED_FAILURE = "- {name: red, type: shell, cmd: 'exit 1', gate: false}"


def _origin_file(tmp_path, path: str) -> str | None:
    """`path` on the work branch in origin, or None if the branch (or the file) is not there."""
    shown = subprocess.run(
        ["git", "-C", str(tmp_path / "origin.git"), "show", f"{_BRANCH}:{path}"], capture_output=True, text=True
    )
    return shown.stdout if shown.returncode == 0 else None


def _approve_and_resume(name: str, paused: dict) -> dict:
    assert paused["status"] == "needs_approval" and paused["waiting_step"] == "ship"
    approve_gate(name, paused["id"])
    return run_loop(name, "s", resume_id=paused["id"])


def test_create_from_file_long_preview_still_pauses(runs_dir, projects_dir, tmp_path, monkeypatch):
    import json
    import subprocess

    from helpers import gate_context

    from fabrikant.decisions.runlink import waiting_on
    from fabrikant.decisions.step_run import TEXT_MAX_CHARS

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    step = json.dumps(
        {
            "name": "create",
            "type": "issue",
            "action": "create_from_file",
            "repo": "o/r",
            "number": "10",
            "file": "issues.json",
            "approval": True,
        }
    )
    name = _setup(projects_dir, tmp_path, monkeypatch, f"- {step}", name="issue_gate_long")
    entries = [{"title": f"entry-{i} " + "x" * 240, "depends_on": [i - 1] if i else []} for i in range(8)]
    repo = tmp_path / "repo"
    (repo / "issues.json").write_text(json.dumps(entries))
    for args in (("add", "issues.json"), ("commit", "-qm", "issues"), ("push", "-q", "origin", "HEAD:refs/heads/main")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

    paused = run_loop(name, "s")

    assert paused["status"] == "needs_approval", paused
    assert paused["waiting_step"] == "create"
    what = gate_context(paused)["what"]
    assert len(what) <= TEXT_MAX_CHARS
    assert "issues.json" in what and "entry-0" in what and "entry 0" in what
    assert waiting_on(paused)


def test_an_approved_git_gate_commits_and_pushes(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, f"{_WORK}\n{_SHIP}", name="gate_push")

    resumed = _approve_and_resume(name, run_loop(name, "s"))

    assert resumed["status"] == "pass"
    assert _origin_file(tmp_path, "out.txt") == "done\n"  # the step ran: branch, commit and push


def test_resume_after_a_tolerated_failure_runs_the_gate_step_once(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, f"{_TOLERATED_FAILURE}\n{_WORK}\n{_SHIP}", name="gate_tol")
    paused = run_loop(name, "s")

    resumed = _approve_and_resume(name, paused)

    assert resumed["id"] == paused["id"]
    assert resumed["status"] == "fail"  # the gate: false failure before the pause still counts
    assert [s["status"] for s in get_run(resumed["id"], name)["steps"]] == ["fail", "pass", "pass"]
    assert _origin_file(tmp_path, "out.txt") == "done\n"


def test_resume_clears_stale_approval_queued_marker_before_a_later_gate(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant.runstore import STORE

    steps = (
        "- {name: g1, type: shell, cmd: 'true', approval: true}\n- {name: g2, type: shell, cmd: 'true', approval: true}"
    )
    name = _setup(projects_dir, tmp_path, monkeypatch, steps, name="gate_stale_marker")
    paused = run_loop(name, "s")
    approve_gate(name, paused["id"])
    stored = get_run(paused["id"], name)
    assert stored is not None
    STORE.mark_approval_queued(name, paused["id"], stored, "ann")

    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "needs_approval" and resumed["waiting_step"] == "g2"
    assert not resumed.get("approval_queued")
    assert resumed["approved_by"] == "ann"


def test_a_rejected_git_gate_pushes_nothing(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.decisions.runlink import waiting_on

    name = _setup(projects_dir, tmp_path, monkeypatch, f"{_WORK}\n{_SHIP}", name="gate_rej")
    paused = run_loop(name, "s")
    request_id = waiting_on(get_run(paused["id"], name) or {})
    service.respond(request_id, "reject", actor=Actor.human("ann", "operator"), note="not now")

    ended = run_loop(name, "s", resume_id=paused["id"])

    assert ended["status"] == "rejected" and ended["rejected_by"] == "ann"
    assert _origin_file(tmp_path, "out.txt") is None
