"""Engine ↔ durable-checkpoint glue (ADR 0082): the run lifecycle calls the checkpoint machinery at the right points —
a checkpoint in the run-artifact store after every step (recorded on the run record), a retry of the same issue
resumes from it, and a finished run deletes it. Runs against both adapters (``directory``, ``database``). The
checkpoint module itself is tested in test_checkpoint.py; here only the glue (engine.py ``_save_checkpoint``/
``_recover_checkpoint``/``_end_checkpoint``) is covered.
"""

from __future__ import annotations

import subprocess
from datetime import timedelta

import pytest
from test_engine_worktree import _setup

from fabrikant import runartifacts
from fabrikant.engine import run_loop
from fabrikant.i18n import t
from fabrikant.runs import get_run

#: The ship step: what makes a loop one that produces changes (a pushing step) — only those checkpoint.
_SHIP = "- {name: ship, type: git, branch: 'fix/{issue_number}', commit: {message: ship}, push: true}"
#: Step 1 leaves uncommitted state behind, step 2 fails the run at the outcome gate (the ship step is never reached).
_STEPS = f"""\
- {{name: w, type: shell, cmd: 'echo dirty > dirty.txt'}}
- {{name: f, type: shell, cmd: 'exit 1', failure_kind: outcome}}
{_SHIP}"""
#: The same loop without its ship step: read-only (a review, a scan) — nothing of its own to lose.
_READ_ONLY_STEPS = """\
- {name: w, type: shell, cmd: 'echo dirty > dirty.txt'}
- {name: f, type: shell, cmd: 'exit 1', failure_kind: outcome}"""
#: A run that ships: its work ends on its branch.
_PASSING_STEPS = f"""\
- {{name: w, type: shell, cmd: 'echo dirty > dirty.txt'}}
{_SHIP}"""
#: A retry that ships the recovered work (the first step must not depend on recovered state).
_RESUMING_STEPS = f"""\
- {{name: w, type: shell, cmd: 'true'}}
{_SHIP}"""
_STEP_ARTIFACT_STEPS = """\
- name: t
  type: shell
  cmd: 'echo cov > coverage.xml'
  artifacts:
    - {kind: coverage, path: coverage.xml}
"""
_FAILING_STEP = "- {name: f, type: shell, cmd: 'exit 1', failure_kind: outcome}\n"
_KIND = runartifacts.ArtifactKind.CHECKPOINT


@pytest.fixture(params=[runartifacts.StoreName.DIRECTORY, runartifacts.StoreName.DATABASE])
def store(request, monkeypatch) -> runartifacts.ArtifactStore:
    monkeypatch.setenv(runartifacts.STORE_ENV, request.param.value)
    return runartifacts.configured_store()


def _run(name: str, issue: str) -> dict:
    """A manual run of loop `s` for `issue` (the recovery key)."""
    return run_loop(name, "s", initial_vars={"issue_number": issue})


def _log(runs_dir, name: str, rec: dict) -> str:
    return (runs_dir / name / f"{rec['id']}.log").read_text()


def _bundle_file(store: runartifacts.ArtifactStore, name: str, run_id: str, tmp_path):
    data = store.get(name, run_id, _KIND)
    assert data is not None
    path = tmp_path / f"{run_id}.bundle"
    path.write_bytes(data)
    return path


def test_failed_run_leaves_a_recorded_checkpoint(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    name = _setup(projects_dir, tmp_path, monkeypatch, _STEPS, name="ckpt")
    rec = _run(name, "42")
    assert rec["status"] == "fail"

    stored = get_run(rec["id"], name) or {}
    assert stored["checkpoint_store"] == store.name.value  # the record names the store…
    sha = stored["checkpoint_sha"]
    bundle = _bundle_file(store, name, rec["id"], tmp_path)
    heads = subprocess.run(
        ["git", "-C", str(tmp_path / "repo"), "bundle", "list-heads", str(bundle)], capture_output=True, text=True
    ).stdout
    assert heads.split()[0] == sha  # …and the sha the stored bundle carries
    assert "checkpoint:" in _log(runs_dir, name, rec)
    # Nothing went to origin: the checkpoint stays in the installation's store.
    refs = subprocess.run(
        ["git", "-C", str(tmp_path / "origin.git"), "for-each-ref", "refs/fabrikant/"], capture_output=True, text=True
    )
    assert refs.stdout == ""


def test_retry_of_the_same_issue_resumes_and_another_issue_does_not(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    name = _setup(projects_dir, tmp_path, monkeypatch, _STEPS, name="ckpt2")
    first = _run(name, "42")
    assert first["status"] == "fail"

    second = _run(name, "42")  # same project/loop/issue → resumes from the first run's state
    assert "wiederhergestellt" in _log(runs_dir, name, second)  # the engine reports the recovery
    # The recovering run carries the work on: the source's checkpoint is gone, its own is recorded.
    assert not store.exists(name, first["id"], _KIND)
    assert not (get_run(first["id"], name) or {}).get("checkpoint_sha")
    assert store.exists(name, second["id"], _KIND)

    third = _run(name, "43")  # another issue: a foreign checkpoint must NOT resume into it
    assert "wiederhergestellt" not in _log(runs_dir, name, third)
    assert not (tmp_path / "wt" / name / third["id"]).exists()  # the worktree was cleaned up as usual


def test_switching_the_store_keeps_old_checkpoints_findable(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    """The run record names the store: a retry after the operator switched the mode still recovers."""
    name = _setup(projects_dir, tmp_path, monkeypatch, _STEPS, name="ckpt3")
    first = _run(name, "42")
    other = next(n for n in runartifacts.StoreName if n is not store.name)
    monkeypatch.setenv(runartifacts.STORE_ENV, other.value)

    second = _run(name, "42")

    assert "wiederhergestellt" in _log(runs_dir, name, second)
    assert (get_run(second["id"], name) or {})["checkpoint_store"] == other.value  # new checkpoints: the new store
    assert not store.exists(name, first["id"], _KIND)  # the old one is consumed


def test_shipped_retry_carries_no_snapshot_commit_and_cleans_up(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    """The recovered snapshot becomes uncommitted changes again: the shipped branch carries no "run checkpoint"
    commit (fixed 1970 dates), and a run that ships deletes its own checkpoint and the one it recovered."""
    name = _setup(projects_dir, tmp_path, monkeypatch, _STEPS, name="ckpt4")
    first = _run(name, "42")
    spec = projects_dir / f"{name}.fabrikant.yaml"
    body = "\n".join("      " + ln for ln in _RESUMING_STEPS.strip().splitlines())
    spec.write_text(spec.read_text().split("    steps:\n")[0] + f"    steps:\n{body}\n")

    second = _run(name, "42")

    assert second["status"] == "pass", _log(runs_dir, name, second)
    log = subprocess.run(
        ["git", "-C", str(tmp_path / "origin.git"), "log", "--format=%s|%at", "main..fix/42"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert [ln.split("|")[0] for ln in log] == ["ship"]  # the dirty file is committed by ship, no snapshot commit
    assert all(int(ln.split("|")[1]) > 0 for ln in log)
    shipped = subprocess.run(
        ["git", "-C", str(tmp_path / "origin.git"), "show", "fix/42:dirty.txt"], capture_output=True, text=True
    )
    assert shipped.stdout == "dirty\n"  # the recovered work shipped
    assert not store.exists(name, first["id"], _KIND)
    assert not store.exists(name, second["id"], _KIND)
    assert not (get_run(second["id"], name) or {}).get("checkpoint_sha")


def test_successful_run_deletes_its_checkpoint(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    name = _setup(projects_dir, tmp_path, monkeypatch, _PASSING_STEPS, name="ckpt5")

    rec = _run(name, "42")

    assert rec["status"] == "pass"
    log = _log(runs_dir, name, rec)
    assert f"({store.name.value})" in log  # a checkpoint was stored after step w…
    assert not store.exists(name, rec["id"], _KIND)  # …and deleted at the successful end: the work is on its branch
    assert not (get_run(rec["id"], name) or {}).get("checkpoint_sha")


def test_github_identity_loop_is_checkpointed_even_without_push_step():
    """A loop whose agent acts on GitHub itself must preserve finished work for a fresh-token retry (#534)."""
    from fabrikant.engine_checkpoint import _produces_changes

    spec = {
        "loops": {
            "identity": {"steps": [{"type": "agent", "github_identity": "dev"}]},
            "review": {"steps": [{"type": "shell", "cmd": "true"}]},
        }
    }
    assert _produces_changes(spec, "identity") is True
    assert _produces_changes(spec, "review") is False


def test_read_only_loop_writes_no_checkpoint(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    """A loop without a pushing step (review, scan) has no work of its own to lose: no checkpoint."""
    name = _setup(projects_dir, tmp_path, monkeypatch, _READ_ONLY_STEPS, name="ckpt6")

    rec = _run(name, "42")

    assert rec["status"] == "fail"
    assert not store.exists(name, rec["id"], _KIND)
    assert not (get_run(rec["id"], name) or {}).get("checkpoint_sha")


def test_protected_path_discards_the_recovery_with_a_warning(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    """A checkpoint that touches a protected path (push policy) is not recovered: the run log says why, the run
    starts from scratch."""
    name = _setup(projects_dir, tmp_path, monkeypatch, _STEPS, name="ckpt7")
    spec = projects_dir / f"{name}.fabrikant.yaml"
    spec.write_text(spec.read_text() + "protected_paths:\n  - {paths: [dirty.txt], action: block}\n")
    first = _run(name, "42")
    assert store.exists(name, first["id"], _KIND)  # stored: the store is fabrikant's own, not origin

    second = _run(name, "42")

    log = _log(runs_dir, name, second)
    assert "verworfen" in log and "protected_paths" in log and "dirty.txt" in log
    assert "wiederhergestellt" not in log


#: A run that pauses at an approval gate after step w stored its checkpoint.
_GATED_STEPS = f"""\
- {{name: w, type: shell, cmd: 'echo dirty > dirty.txt'}}
- {{name: g, type: shell, cmd: 'true', approval: true}}
{_SHIP}"""


def test_rejecting_a_paused_run_deletes_its_checkpoint(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    """A run rejected while paused at a gate ends outside the run loop (reject_run): its checkpoint is deleted from
    the store and cleared on the record — find_checkpoint never recovers past a rejected run, so it would be an
    orphan."""
    from fabrikant.engine import reject_run

    name = _setup(projects_dir, tmp_path, monkeypatch, _GATED_STEPS, name="ckpt8")
    paused = _run(name, "42")
    assert paused["status"] == "needs_approval", _log(runs_dir, name, paused)
    assert store.exists(name, paused["id"], _KIND)  # stored after step w

    lines: list[str] = []
    rejected = reject_run(name, get_run(paused["id"], name) or {}, "tester", lines.append, note="no")

    assert rejected["status"] == "rejected"
    assert not store.exists(name, paused["id"], _KIND)
    assert not (get_run(paused["id"], name) or {}).get("checkpoint_sha")
    assert not rejected.get("checkpoint_sha")
    assert any(paused["id"] in ln for ln in lines)  # the deletion is logged


@pytest.mark.parametrize("failing", [False, True], ids=["pass", "fail"])
def test_run_end_deletes_step_artifacts(runs_dir, projects_dir, tmp_path, monkeypatch, store, failing):
    steps = _STEP_ARTIFACT_STEPS + (_FAILING_STEP if failing else "")
    name = _setup(projects_dir, tmp_path, monkeypatch, steps, name=f"ckpt-art-{'fail' if failing else 'pass'}")

    rec = _run(name, "42")

    assert rec["status"] == ("fail" if failing else "pass")
    assert not store.exists(name, rec["id"], runartifacts.step_kind("coverage"))
    assert t("engine.step_artifacts_dropped", run_id=rec["id"], count=1) in _log(runs_dir, name, rec)


def test_paused_run_keeps_step_artifacts_and_reject_deletes_them(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    from fabrikant.engine import reject_run

    steps = _STEP_ARTIFACT_STEPS + "- {name: g, type: shell, cmd: 'true', approval: true}\n"
    name = _setup(projects_dir, tmp_path, monkeypatch, steps, name="ckpt-art-reject")
    paused = _run(name, "42")
    kind = runartifacts.step_kind("coverage")
    assert paused["status"] == "needs_approval"
    assert store.exists(name, paused["id"], kind)  # kept while the run can still resume

    lines: list[str] = []
    reject_run(name, get_run(paused["id"], name) or {}, "tester", lines.append, note="no")

    assert not store.exists(name, paused["id"], kind)


def test_drop_step_artifacts_store_error_is_logged(monkeypatch):
    from fabrikant.engine import _drop_step_artifacts

    monkeypatch.setattr(
        runartifacts,
        "configured_store",
        lambda *a, **k: (_ for _ in ()).throw(runartifacts.ArtifactStoreError("boom")),
    )
    logs: list[str] = []
    _drop_step_artifacts("proj", "run-1", logs.append)
    assert any("boom" in line for line in logs)


def test_agent_loop_saves_and_recovers_checkpoint_by_pr_head_branch(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    """An agent-push loop with a git branch target checkpoints like a pushing loop; a fresh run for the same PR
    head branch consumes the recovered checkpoint through its git step, while another PR branch of the same issue
    does not recover it."""
    steps = """\
- {name: prep, type: git, branch: '{pr_head_branch}'}
- {name: w, type: shell, cmd: 'echo dirty > dirty.txt'}
- {name: f, type: shell, cmd: 'exit 1', failure_kind: outcome}
- {name: reply, type: agent, prompt: x}
"""
    name = _setup(projects_dir, tmp_path, monkeypatch, steps, name="ckpt-agent")
    branch = "fabrikant/k8s/573"
    first = run_loop(name, "s", initial_vars={"pr_head_branch": branch, "issue_number": "42"})
    assert first["status"] == "fail"
    stored = get_run(first["id"], name) or {}
    assert stored["checkpoint_store"] == store.name.value
    assert stored["checkpoint_sha"] and store.exists(name, first["id"], _KIND)

    retry_steps = """\
- {name: prep, type: git, branch: '{pr_head_branch}'}
- {name: check, type: shell, cmd: 'test -f dirty.txt'}
- {name: f, type: shell, cmd: 'exit 1', failure_kind: outcome}
- {name: reply, type: agent, prompt: x}
"""
    spec = projects_dir / f"{name}.fabrikant.yaml"
    body = "\n".join("      " + ln for ln in retry_steps.strip().splitlines())
    spec.write_text(spec.read_text().split("    steps:\n")[0] + f"    steps:\n{body}\n")

    second = run_loop(name, "s", initial_vars={"pr_head_branch": branch, "issue_number": "42"})
    assert "wiederhergestellt" in _log(runs_dir, name, second)
    assert not store.exists(name, first["id"], _KIND)
    assert store.exists(name, second["id"], _KIND)
    second_steps = {s["name"]: s for s in (get_run(second["id"], name) or {})["steps"]}
    assert "from checkpoint" in second_steps["prep"]["summary"]
    assert "uncommitted changes restored" in second_steps["prep"]["summary"]
    assert second_steps["check"]["status"] == "pass"  # the recovered file is in the recovery run

    third = run_loop(name, "s", initial_vars={"pr_head_branch": "fabrikant/k8s/other", "issue_number": "42"})
    assert "wiederhergestellt" not in _log(runs_dir, name, third)
    third_steps = {s["name"]: s for s in (get_run(third["id"], name) or {})["steps"]}
    assert third_steps["check"]["status"] == "fail"  # another PR branch of the same issue starts fresh


def test_pushed_workspace_target_ignores_an_applied_push_without_a_pushed_sha(monkeypatch):
    """An applied ``git_push`` without the server-set pushed SHA is not a reconciliation target (#339)."""
    from types import SimpleNamespace

    from fabrikant import engine_checkpoint
    from fabrikant.decisions import git_push, service
    from fabrikant.runmodel import DecisionStatus

    rn = SimpleNamespace(record={"approval": {"decision_request": "dr_test"}})
    req = SimpleNamespace(
        kind=git_push.KIND,
        status=DecisionStatus.APPLIED,
        subject={"branch": "work"},
        context={},
    )
    monkeypatch.setattr(service, "get", lambda request_id: req)

    assert engine_checkpoint._pushed_workspace_target(rn) is None  # type: ignore[arg-type]

    req.context[git_push.PUSHED_SHA_CONTEXT] = "abc123"
    assert engine_checkpoint._pushed_workspace_target(rn) == ("work", "abc123", "")  # type: ignore[arg-type]

    def unavailable(_request_id):
        raise RuntimeError("decision store unavailable")

    monkeypatch.setattr(service, "get", unavailable)
    with pytest.raises(RuntimeError, match="decision store unavailable"):
        engine_checkpoint._pushed_workspace_target(rn)  # type: ignore[arg-type]


_ART_PUSH_STEPS = (
    """\
- name: t
  type: shell
  cmd: 'echo cov > coverage.xml'
  artifacts:
    - {kind: coverage, path: coverage.xml}
- {name: g, type: shell, cmd: 'true', approval: true}
"""
    + _SHIP
)
_ART_PUSH_COMPLETE = (
    """\
- name: t
  type: shell
  cmd: 'echo cov > coverage.xml'
  artifacts:
    - {kind: coverage, path: coverage.xml}
"""
    + _SHIP
)


def test_terminal_push_run_promotes_step_artifacts_to_branch_scope(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    name = _setup(projects_dir, tmp_path, monkeypatch, _ART_PUSH_COMPLETE, name="ckpt-promote")
    rec = _run(name, "42")
    kind = runartifacts.step_kind("coverage")
    assert rec["status"] == "pass"
    assert not store.exists(name, rec["id"], kind)
    assert store.get_branch(name, "fix/42", kind)


def test_reject_promotes_step_artifacts_to_branch_scope(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    from fabrikant.engine import reject_run

    name = _setup(projects_dir, tmp_path, monkeypatch, _ART_PUSH_STEPS, name="ckpt-promote-rej")
    paused = _run(name, "42")
    kind = runartifacts.step_kind("coverage")
    assert paused["status"] == "needs_approval"
    assert store.exists(name, paused["id"], kind)  # paused keeps run scope, promotes nothing
    assert not store.exists_branch(name, "fix/42", kind)
    reject_run(name, get_run(paused["id"], name) or {}, "tester", lambda _: None, note="no")
    assert not store.exists(name, paused["id"], kind)
    assert store.get_branch(name, "fix/42", kind)


def test_cancel_promotes_step_artifacts_to_branch_scope(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    from fabrikant import cancellation

    name = _setup(projects_dir, tmp_path, monkeypatch, _ART_PUSH_STEPS, name="ckpt-promote-cancel")
    paused = _run(name, "42")
    kind = runartifacts.step_kind("coverage")
    cancellation.request_cancel(name, paused["id"], actor="tester")
    assert not store.exists(name, paused["id"], kind)
    assert store.get_branch(name, "fix/42", kind)


def test_failed_promotion_is_logged_and_run_copies_still_deleted(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    name = _setup(projects_dir, tmp_path, monkeypatch, _ART_PUSH_STEPS, name="ckpt-promote-fail")

    def boom(self, project, branch, kind, data, created_at=None):
        raise runartifacts.ArtifactStoreError("branch write failed")

    monkeypatch.setattr(type(store), "put_branch", boom)
    paused = _run(name, "42")
    from fabrikant.engine import reject_run

    lines: list[str] = []
    reject_run(name, get_run(paused["id"], name) or {}, "tester", lines.append, note="no")
    kind = runartifacts.step_kind("coverage")
    assert not store.exists(name, paused["id"], kind)
    assert any("branch write failed" in line for line in lines)


def test_failed_promotion_on_cancel_is_logged_and_run_copies_still_deleted(
    runs_dir, projects_dir, tmp_path, monkeypatch, store, logs
):
    from fabrikant import cancellation

    name = _setup(projects_dir, tmp_path, monkeypatch, _ART_PUSH_STEPS, name="ckpt-promote-cancel-fail")
    paused = _run(name, "42")

    def boom(self, project, branch, kind, data, created_at=None):
        raise runartifacts.ArtifactStoreError("branch write failed")

    monkeypatch.setattr(type(store), "put_branch", boom)
    logs()
    cancellation.request_cancel(name, paused["id"], actor="tester")
    kind = runartifacts.step_kind("coverage")
    assert not store.exists(name, paused["id"], kind)
    assert "branch write failed" in logs()


def test_orphan_sweep_promotes_step_artifacts_and_respects_producer_order(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    from helpers import put_run

    from fabrikant.scheduler import Scheduler

    project, run_id = "sweep-promote", "r-sweep-promote"
    kind = runartifacts.step_kind("coverage")
    now = runartifacts.config.utcnow()
    put_run(
        project,
        {
            "id": run_id,
            "project": project,
            "status": "pass",
            "push_branch": "fix/7",
            "started": (now - timedelta(hours=1)).isoformat(),
        },
    )
    store.put(project, run_id, kind, b"older")
    store.put_branch(project, "fix/7", kind, b"newer", created_at=now)
    Scheduler._sweep_orphan_artifacts()
    assert not store.exists(project, run_id, kind)
    assert store.get_branch(project, "fix/7", kind) == b"newer"


def test_orphan_sweep_promotes_step_artifacts_to_empty_branch_scope(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    from helpers import put_run

    from fabrikant.scheduler import Scheduler

    project, run_id = "sweep-promote-new", "r-sweep-promote-new"
    kind = runartifacts.step_kind("coverage")
    put_run(
        project,
        {
            "id": run_id,
            "project": project,
            "status": "canceled",
            "push_branch": "fix/8",
            "started": runartifacts.config.utcnow().isoformat(),
        },
    )
    store.put(project, run_id, kind, b"cov")
    Scheduler._sweep_orphan_artifacts()
    assert not store.exists(project, run_id, kind)
    assert store.get_branch(project, "fix/8", kind) == b"cov"
