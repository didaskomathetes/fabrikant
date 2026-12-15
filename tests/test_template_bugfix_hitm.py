"""The host shell steps of the ``bugfix-hitm`` template, run on a real repository.

They carry the template's promises: the engineer sees the test and the fix, the agreed test cannot move, and the
root-cause stage cannot edit. The agents' part is played by writing files.
"""

from __future__ import annotations

import subprocess

import pytest
import yaml

from fabrikant import config
from fabrikant.context import _substitute

CTX = {"test_pathspec": "tests", "run_id": "r1", "issue_number": 7, "intent_fail_rc": "1"}
STEPS = {
    step["name"]: step
    for step in yaml.safe_load((config.PACKAGE_DIR / "templates" / "bugfix-hitm.loop.yaml").read_text())["loop"][
        "steps"
    ]
}


def _sh(repo, cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", "-c", cmd], cwd=repo, capture_output=True, text=True)


def _step(repo, name: str) -> subprocess.CompletedProcess[str]:
    return _sh(repo, _substitute(STEPS[name]["cmd"], CTX))


def _write(repo, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _write(root, "app.py", "answer = 1\n")
    _write(root, "tests/test_old.py", "def test_old():\n    pass\n")
    done = _sh(
        root,
        "git init -q && git config user.email t@example.com && git config user.name t "
        "&& git add -A && git commit -qm base",
    )
    assert done.returncode == 0, done.stderr
    assert _step(root, "record-base").returncode == 0
    (root / ".fabrikant-notes").mkdir()
    return root


def _commit(repo, message: str = "agent commit") -> None:
    """What an agent on the host could do despite the prompt: commit its own changes."""
    done = _sh(repo, f"git add -A && git commit -qm '{message}'")
    assert done.returncode == 0, done.stderr


def _agree_test(repo, path: str = "tests/test_answer.py") -> None:
    _write(repo, path, "def test_answer():\n    assert False\n")
    done = _sh(repo, "git add -A tests && git commit -qm 'test: reproduce #7'")
    assert done.returncode == 0, done.stderr
    assert _step(repo, "pin-ref").returncode == 0


def test_show_test_prints_new_and_changed_tests(repo):
    _write(repo, "tests/test_new file.py", "assert 'new'\n")
    _write(repo, "tests/test_old.py", "assert 'changed'\n")
    done = _step(repo, "show-test")
    assert done.returncode == 0, done.stderr
    assert "+assert 'new'" in done.stdout and "+assert 'changed'" in done.stdout
    assert (repo / ".fabrikant-notes/intent.diff").read_text() == done.stdout


def test_intent_scope_passes_for_uncommitted_test_changes(repo):
    _write(repo, "tests/test_answer.py", "assert False\n")
    _write(repo, ".fabrikant-notes/intent.md", "note\n")
    done = _step(repo, "intent-scope")
    assert done.returncode == 0, done.stdout


def test_intent_scope_rejects_production_changes(repo):
    _write(repo, "app.py", "answer = 2\n")
    done = _step(repo, "intent-scope")
    assert done.returncode == 1 and "app.py" in done.stdout


def test_an_intent_agent_commit_cannot_hide_production_changes(repo):
    """`git status` is clean after a commit; the recorded base still shows HEAD moved."""
    _write(repo, "app.py", "answer = 2\n")
    _write(repo, "tests/test_answer.py", "assert False\n")
    _commit(repo)
    done = _step(repo, "intent-scope")
    assert done.returncode == 1 and "must not commit" in done.stdout


def test_show_test_diffs_against_the_recorded_base(repo):
    _write(repo, "tests/test_answer.py", "assert 'committed'\n")
    _commit(repo)
    done = _step(repo, "show-test")
    assert done.returncode == 0 and "+assert 'committed'" in done.stdout


def test_pin_ref_refuses_an_extra_commit_below_the_intent_commit(repo):
    _write(repo, "app.py", "answer = 2\n")
    _commit(repo)
    _write(repo, "tests/test_answer.py", "assert False\n")
    _commit(repo, "test: reproduce #7")
    done = _step(repo, "pin-ref")
    assert done.returncode == 1 and "must not commit" in done.stdout
    assert _sh(repo, "git rev-parse -q --verify refs/fabrikant/intent/r1").returncode != 0


def test_show_test_fails_without_a_new_test(repo):
    """A suite that was red before the intent stage would otherwise pin an unrelated commit."""
    done = _step(repo, "show-test")
    assert done.returncode == 1 and "no new or changed test" in done.stdout


def test_show_test_never_reads_through_a_symlink(repo, tmp_path):
    (tmp_path / "host-secret").write_text("do-not-leak\n")
    (repo / "tests/test_link.py").symlink_to(tmp_path / "host-secret")
    done = _step(repo, "show-test")
    assert done.returncode == 0 and "host-secret" in done.stdout and "do-not-leak" not in done.stdout


@pytest.mark.parametrize("path", ["tests/test_answer.py", "tests/test with [glob] space.py"])
def test_pin_intact_notices_a_changed_agreed_test(repo, path):
    _agree_test(repo, path)
    _write(repo, "app.py", "answer = 2\n")
    assert _step(repo, "pin-intact").returncode == 0
    _write(repo, path, "def test_answer():\n    pass\n")
    done = _step(repo, "pin-intact")
    assert done.returncode == 1 and "goalposts" in done.stdout


def test_pin_intact_notices_a_fix_agent_commit(repo):
    _agree_test(repo)
    _write(repo, "app.py", "answer = 2\n")
    _commit(repo)
    done = _step(repo, "pin-intact")
    assert done.returncode == 1 and "must not commit" in done.stdout


def test_pin_intact_fails_without_the_pin(repo):
    done = _step(repo, "pin-intact")
    assert done.returncode == 1 and "is gone" in done.stdout


@pytest.mark.parametrize("edited", ["app.py", "extra.py"])
def test_the_root_cause_stage_may_only_write_notes(repo, edited):
    _agree_test(repo)
    assert _step(repo, "snapshot").returncode == 0
    _write(repo, ".fabrikant-notes/root-cause.md", "because\n")
    assert _step(repo, "root-cause-unchanged").returncode == 0
    assert _step(repo, "snapshot").returncode == 0
    _write(repo, edited, "answer = 3\n")
    done = _step(repo, "root-cause-unchanged")
    assert done.returncode == 1 and edited in done.stdout
    assert _sh(repo, "git diff --cached --name-only").stdout == ""  # the real index is never touched


def test_the_root_cause_stage_may_not_commit(repo):
    _agree_test(repo)
    assert _step(repo, "snapshot").returncode == 0
    _write(repo, ".fabrikant-notes/root-cause.md", "because\n")
    _commit(repo)
    done = _step(repo, "root-cause-unchanged")
    assert done.returncode == 1 and "must not commit" in done.stdout


def test_show_fix_includes_changes_committed_after_the_pin(repo):
    _agree_test(repo)
    _write(repo, "app.py", "answer = 'committed'\n")
    _commit(repo)
    done = _step(repo, "show-fix")
    assert done.returncode == 0 and "+answer = 'committed'" in done.stdout


def test_drop_pin_removes_both_refs(repo):
    _agree_test(repo)
    assert _step(repo, "drop-pin").returncode == 0
    assert _sh(repo, "git for-each-ref refs/fabrikant").stdout == ""


def test_show_fix_prints_the_whole_change_without_the_notes(repo):
    _agree_test(repo)
    _write(repo, "app.py", "answer = 2\n")
    _write(repo, "helper.py", "x = 1\n")
    _write(repo, ".fabrikant-notes/root-cause.md", "note-text\n")
    done = _step(repo, "show-fix")
    assert done.returncode == 0, done.stderr
    assert "+answer = 2" in done.stdout and "+x = 1" in done.stdout and "note-text" not in done.stdout


def _intent_fails_with_rc(repo, rc: int, extra: dict) -> subprocess.CompletedProcess[str]:
    _write(repo, "tests/test_answer.py", "def test_answer():\n    pass\n")
    ctx = {"test_cmd": f"sh -c 'exit {rc}'", **extra}
    return _sh(repo, _substitute(STEPS["intent-fails"]["cmd"], {**CTX, **ctx}))


def test_intent_fails_counts_the_default_code_as_reproduced(repo):
    done = _intent_fails_with_rc(repo, 1, {})
    assert done.returncode == 0, done.stderr


def test_intent_fails_rejects_a_code_outside_the_accepted_set(repo):
    # A pytest crash/collection error (rc 2), not a red test.
    done = _intent_fails_with_rc(repo, 2, {})
    assert done.returncode == 1
    assert "not in the accepted set" in done.stdout


def test_intent_fails_accepts_operator_listed_codes(repo):
    done = _intent_fails_with_rc(repo, 124, {"intent_fail_rc": "1 124"})
    assert done.returncode == 0, done.stderr


def test_intent_fails_passing_suite_is_not_a_reproduction(repo):
    done = _intent_fails_with_rc(repo, 0, {})
    assert done.returncode == 1
    assert "not reproduced" in done.stdout
