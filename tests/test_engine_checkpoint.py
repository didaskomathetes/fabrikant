"""Engine ↔ durable-checkpoint glue (ADR 0081): the run lifecycle calls the checkpoint
machinery at the right points — WIP ref after every step, failure bundle at the end, and a
retry of the same issue resumes from it. The checkpoint module itself is tested in
test_checkpoint.py; here only the glue (engine.py `_wip_checkpoint`/`_archive_checkpoint`/
`_recover_checkpoint`) is covered.
"""

from __future__ import annotations

import subprocess

from fabrikant.engine import run_loop
from test_engine_worktree import _setup

#: Step 1 leaves uncommitted state behind, step 2 fails the run at the outcome gate.
_STEPS = """\
- {name: w, type: shell, cmd: 'echo dirty > dirty.txt'}
- {name: f, type: shell, cmd: 'exit 1', failure_kind: outcome}"""


def _refs(origin) -> str:
    """The run refs on origin (WIP checkpoints of every run)."""
    done = subprocess.run(
        ["git", "-C", str(origin), "for-each-ref", "--format=%(refname)", "refs/fabrikant/runs/"],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def _run(name: str, issue: str) -> dict:
    """A manual run of loop `s` for `issue` (the recovery key)."""
    return run_loop(name, "s", initial_vars={"issue_number": issue})


def test_failed_run_leaves_wip_ref_and_failure_bundle(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, _STEPS, name="ckpt")
    rec = _run(name, "42")
    assert rec["status"] == "fail"

    # The WIP ref is on origin and carries the uncommitted state of step 1.
    origin = tmp_path / "origin.git"
    wip = f"refs/fabrikant/runs/{rec['id']}-wip"
    assert wip in _refs(origin)
    carried = subprocess.run(
        ["git", "-C", str(origin), "show", f"{wip}:dirty.txt"], capture_output=True, text=True, check=True
    )
    assert carried.stdout == "dirty\n"
    # The failure-path bundle sits next to the log (`<run_id>-<loop>.bundle`).
    assert (runs_dir / name / f"{rec['id']}-s.bundle").is_file()
    log = (runs_dir / name / f"{rec['id']}.log").read_text()
    assert "checkpoint:" in log  # both the WIP-ref and the bundle announce themselves


def test_retry_of_the_same_issue_resumes_and_another_issue_does_not(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, _STEPS, name="ckpt2")
    first = _run(name, "42")
    assert first["status"] == "fail"

    second = _run(name, "42")  # same project/loop/issue → resumes from the first run's state
    log2 = (runs_dir / name / f"{second['id']}.log").read_text()
    assert "wiederhergestellt" in log2  # the engine reports the recovery

    third = _run(name, "43")  # another issue: a foreign checkpoint must NOT resume into it
    log3 = (runs_dir / name / f"{third['id']}.log").read_text()
    assert "wiederhergestellt" not in log3
    # The recovery left the run's own state intact: the worktree was cleaned up as usual.
    assert not (tmp_path / "wt" / name / third["id"]).exists()
