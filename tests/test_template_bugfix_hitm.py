"""The host shell steps of the ``bugfix-hitm`` template, run on a real repository.

They carry the template's promises: the engineer sees the test and the fix, the agreed test cannot move, and the
root-cause stage cannot edit. The agents' part is played by writing files.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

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


def _sh(repo: Path, cmd: str) -> subprocess.CompletedProcess[str]:
    # A timeout: a hanging snippet (e.g. a FIFO handed to git diff --no-index) must fail the test at the
    # step instead of hanging until the outer CI timeout.
    return subprocess.run(["sh", "-c", cmd], cwd=repo, capture_output=True, text=True, timeout=120)


def _step(repo: Path, name: str) -> subprocess.CompletedProcess[str]:
    return _sh(repo, _substitute(STEPS[name]["cmd"], CTX))


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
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


def _commit(repo: Path, message: str = "agent commit") -> None:
    """What an agent on the host could do despite the prompt: commit its own changes."""
    done = _sh(repo, f"git add -A && git commit -qm '{message}'")
    assert done.returncode == 0, done.stderr


def _agree_test(repo: Path, path: str = "tests/test_answer.py") -> None:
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


def test_drop_pin_removes_all_three_refs(repo):
    _agree_test(repo)
    # The snapshot ref is the third ref drop-pin deletes; create it via the real step so its
    # deletion is proven, not just the intent/base refs from pin-ref (round-4 review point 4).
    assert _step(repo, "snapshot").returncode == 0
    refs_before = _sh(repo, "git for-each-ref refs/fabrikant").stdout
    assert refs_before.count("refs/fabrikant/") == 3, refs_before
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


def test_show_fix_lists_an_ignored_helper_by_name_and_filters_bytecode(repo):
    # Round-5 review point 4 (symmetric with show-test): an ignored helper the fix imports is invisible
    # at gate 3 and never ships — the informational ignored listing names it at gate 3, while bytecode
    # (__pycache__/*.pyc and stray *.pyc) stays filtered out of the listing.
    # Round-6 review point 1: the listing names paths, it never diffs contents — see the cache test below.
    _agree_test(repo)
    _write(repo, ".gitignore", "helper_*.py\n**/__pycache__/\nloose.pyc\n")
    _write(repo, "app.py", "answer = 2\n")
    _write(repo, "helper_secret.py", "ANSWER = 42\n")
    _write(repo, "tests/__pycache__/test_old.cpython-312.pyc", "stale bytecode\n")
    _write(repo, "loose.pyc", "stray bytecode\n")
    done = _step(repo, "show-fix")
    assert done.returncode == 0, done.stderr
    assert "helper_secret.py" in done.stdout  # the ignored helper is named for gate 3
    assert "stale bytecode" not in done.stdout and "stray bytecode" not in done.stdout


def test_show_fix_ignored_listing_never_diffs_generated_contents(repo):
    # Round-6 review point 1: the check stage leaves ignored tool caches and generated trees behind
    # (.ruff_cache, coverage output, .tox, htmlcov, .mypy_cache). The ignored listing must name paths
    # only — diffing their contents flooded fix.diff with generated files. A generated cache file must
    # not enter fix.diff while an ignored source helper is still named (its contents stay out too).
    _agree_test(repo)
    _write(
        repo,
        ".gitignore",
        ".ruff_cache/\ncoverage.xml\nhelper_*.py\n",
    )
    _write(repo, "app.py", "answer = 2\n")
    _write(repo, ".ruff_cache/0/1a2b3c.json", '{"cache": "generated by the lint run"}\n')
    _write(repo, "coverage.xml", "<coverage generated-by-the-test-run/>\n")
    _write(repo, "helper_secret.py", "ANSWER = 42\n")
    done = _step(repo, "show-fix")
    assert done.returncode == 0, done.stderr
    assert "generated by the lint run" not in done.stdout
    assert "generated-by-the-test-run" not in done.stdout
    assert "helper_secret.py" in done.stdout  # the ignored source helper is still named
    assert "ANSWER = 42" not in done.stdout  # ... but its contents are not diffed either
    assert "helper_secret.py" in done.stdout.split("# Ignored files", 1)[1]


def test_clean_notes_removes_the_notes_directory(repo):
    # Round-6 nit 3: clean-notes is the only host shell step without a direct test; assert its effect
    # (notes gone after the step) in the drop-pin style.
    _agree_test(repo)
    _write(repo, "app.py", "answer = 2\n")
    assert _step(repo, "show-fix").returncode == 0
    assert (repo / ".fabrikant-notes" / "fix.diff").is_file()
    done = _step(repo, "clean-notes")
    assert done.returncode == 0, done.stderr
    assert not (repo / ".fabrikant-notes").exists()


def _intent_fails_with_rc(repo: Path, rc: int, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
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


def test_intent_fails_refuses_when_the_notes_path_is_a_file(repo):
    # Round-5 review point 1: with `.fabrikant-notes` planted as a regular file, mkdir/rm fail and the
    # log redirect fails with rc 2 — an operator listing 2 in intent_fail_rc must NOT get exit 0
    # without the test command ever having run (verified by execution in the review).
    (repo / ".fabrikant-notes").rmdir()  # the fixture created it as a directory
    _write(repo, ".fabrikant-notes", "planted\n")
    done = _intent_fails_with_rc(repo, 2, {"intent_fail_rc": "1 2"})
    assert done.returncode == 1
    assert "cannot create .fabrikant-notes" in done.stdout


def test_intent_fails_accepts_operator_listed_codes(repo):
    done = _intent_fails_with_rc(repo, 124, {"intent_fail_rc": "1 124"})
    assert done.returncode == 0, done.stderr


def test_intent_fails_passing_suite_is_not_a_reproduction(repo):
    done = _intent_fails_with_rc(repo, 0, {})
    assert done.returncode == 1
    assert "not reproduced" in done.stdout


@pytest.mark.parametrize("rc", [126, 127])
def test_intent_fails_treats_126_127_as_environment_before_the_accepted_set(repo, rc):
    # The precedence is pinned: 126/127 always mean "command not found / not executable", even when the
    # operator lists them in intent_fail_rc (the step exits with the code; the engine classifies it).
    done = _intent_fails_with_rc(repo, rc, {"intent_fail_rc": f"1 {rc}"})
    assert done.returncode == rc
    assert "not in the accepted set" not in done.stdout


def test_intent_fails_with_an_empty_accepted_set_rejects_every_red_code(repo):
    done = _intent_fails_with_rc(repo, 1, {"intent_fail_rc": ""})
    assert done.returncode == 1
    assert "not in the accepted set" in done.stdout


def test_intent_fails_never_writes_through_a_symlinked_log(repo, tmp_path):
    # The log file is removed before the redirect: a symlink planted by an agent must not leak the test
    # output through it (round-2 review, code-quality point 2).
    secret = tmp_path / "secret.log"
    secret.write_text("old\n")
    (repo / ".fabrikant-notes").mkdir(exist_ok=True)
    (repo / ".fabrikant-notes/intent-test.log").symlink_to(secret)
    done = _intent_fails_with_rc(repo, 1, {})
    assert done.returncode == 0, done.stderr
    assert secret.read_text() == "old\n"  # untouched: the symlink was replaced, not written through
    assert not (repo / ".fabrikant-notes/intent-test.log").is_symlink()


def test_show_test_lists_an_ignored_test_under_the_pathspec(repo):
    # An ignored test never reaches the commit (git add skips it), but gate 1 must still see it
    # (round-2 review point 2 — the blind spot of `--exclude-standard`). The listing comes after the
    # emptiness guard (round-4 review code-quality point 1), so a real test must exist first. Names
    # only (round-7 review point 2, symmetric with show-fix): an ignored test never ships, so the
    # name is the signal; its contents stay out of intent.diff and the judge context.
    _write(repo, ".gitignore", "tests/ignored_*.py\n")
    _write(repo, "tests/ignored_secret.py", "assert 'ignored but shown'\n")
    _write(repo, "tests/test_real.py", "assert 'real'\n")
    done = _step(repo, "show-test")
    assert done.returncode == 0, done.stderr
    assert "tests/ignored_secret.py" in done.stdout  # the ignored test is named for gate 1
    assert "+assert 'ignored but shown'" not in done.stdout  # its contents never enter intent.diff


def test_show_test_ignored_listing_never_diffs_generated_contents(repo):
    # Round-7 review point 2, symmetric with the round-6 show-fix fix: intent-fails ran the test
    # command just before this step, so ignored non-bytecode artifacts under the pathspec (a
    # coverage file, generated fixtures) can flood intent.diff — and the intent-judge context —
    # the same way caches flooded gate 3. The listing must name paths only, never contents, while
    # a real ignored source file is still named.
    _write(repo, ".gitignore", "tests/ignored_*.py\ntests/coverage.xml\n")
    _write(repo, "tests/ignored_secret.py", "assert 'ignored'\n")
    _write(repo, "tests/test_real.py", "assert 'real'\n")
    _write(repo, "tests/coverage.xml", "<coverage>" * 500 + "\n")
    done = _step(repo, "show-test")
    assert done.returncode == 0, done.stderr
    assert "tests/ignored_secret.py" in done.stdout  # the ignored source file is named
    assert "<coverage>" not in done.stdout  # the generated contents never enter intent.diff


def test_show_test_guard_rejects_an_ignored_only_diff(repo):
    # A test run leaves bytecode behind and __pycache__ is usually ignored: an ignored-only listing must
    # NOT satisfy "there is a new test" (round-4 review code-quality point 1, verified by execution).
    _write(repo, ".gitignore", "**/__pycache__/\n")
    _write(repo, "tests/__pycache__/test_old.cpython-312.pyc", "stale bytecode\n")
    done = _step(repo, "show-test")
    assert done.returncode == 1
    assert "no new or changed test" in done.stdout


def test_show_test_guard_rejects_an_ignored_source_only_diff(repo):
    # Companion case (round-5 review point 3): the bytecode category above is filtered from the listing
    # anyway, so it passes whatever the guard order is. An ignored tests/*.py SOURCE is NOT filtered —
    # only this case proves the listing runs after the emptiness guard (the old order listed it and
    # passed the step).
    _write(repo, ".gitignore", "tests/ignored_*.py\n")
    _write(repo, "tests/ignored_secret.py", "assert 'ignored'\n")
    done = _step(repo, "show-test")
    assert done.returncode == 1
    assert "no new or changed test" in done.stdout


def test_show_test_ignored_listing_skips_bytecode(repo):
    # The informational ignored-files listing filters __pycache__/*.pyc and stray *.pyc: a test run
    # leaves bytecode behind and a names-only listing that included it would still name the flood
    # (round-4 review point 5), while a genuinely ignored source file is still named (round-7 review
    # point 2: names only, contents never). Both ignored files below are ACTUALLY ignored (round-5
    # review point 3: the secret file must not pass via the untracked diff, which would prove nothing
    # about the listing).
    _write(repo, ".gitignore", "**/__pycache__/\ntests/ignored_*.py\nloose.pyc\n")
    _write(repo, "tests/__pycache__/test_old.cpython-312.pyc", "stale bytecode\n")
    _write(repo, "tests/loose.pyc", "stray bytecode\n")
    _write(repo, "tests/ignored_secret.py", "assert 'ignored but shown'\n")
    _write(repo, "tests/test_real.py", "assert 'real'\n")
    done = _step(repo, "show-test")
    assert done.returncode == 0, done.stderr
    assert "tests/ignored_secret.py" in done.stdout  # the ignored source file is named
    assert "+assert 'ignored but shown'" not in done.stdout  # contents never enter intent.diff
    assert "stale bytecode" not in done.stdout
    assert "stray bytecode" not in done.stdout
    assert "test_old.cpython-312.pyc" not in done.stdout  # bytecode is filtered from the listing
    assert "loose.pyc" not in done.stdout


@pytest.mark.parametrize("step_name", ["intent-fails", "show-test", "show-fix"])
def test_late_planted_symlinked_notes_directory_is_rejected(repo, tmp_path, step_name):
    # intent-scope rejects a symlinked .fabrikant-notes, but an agent can plant one afterwards; every
    # step that writes through the notes path re-checks (round-4 review residual point 4).
    if step_name == "show-fix":
        _agree_test(repo)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo / ".fabrikant-notes").rmdir()
    (repo / ".fabrikant-notes").symlink_to(elsewhere, target_is_directory=True)
    done = _intent_fails_with_rc(repo, 1, {}) if step_name == "intent-fails" else _step(repo, step_name)
    assert done.returncode == 1
    assert "symlink" in done.stdout
    assert list(elsewhere.iterdir()) == []  # nothing was written through it


def test_pin_intact_fails_when_diff_tree_cannot_read_the_pin(repo):
    # The temp-file list keeps diff-tree's own status visible: a pin whose commit object is gone must
    # fail the step, not pass with an empty file list (round-4 review test nit 5).
    _agree_test(repo)
    sha = _sh(repo, "git rev-parse refs/fabrikant/intent/r1").stdout.strip()
    (repo / ".git" / "objects" / sha[:2] / sha[2:]).unlink()  # rev-parse still resolves the ref; the tree is unreadable
    done = _step(repo, "pin-intact")
    assert done.returncode == 1
    assert "diff-tree failed" in done.stdout


def test_intent_scope_rejects_a_symlinked_notes_directory(repo, tmp_path):
    # The notes path is agent-writable: a symlinked directory would let host steps write through it.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo / ".fabrikant-notes").rmdir()
    (repo / ".fabrikant-notes").symlink_to(elsewhere, target_is_directory=True)
    done = _step(repo, "intent-scope")
    assert done.returncode == 1 and "symlink" in done.stdout


def test_intent_scope_fails_when_git_status_fails(repo):
    # A corrupt index must fail the step, not pass with an empty change list (fail-closed, round-2 review
    # code-quality point 1).
    (repo / ".git/index").write_bytes(b"garbage")
    done = _step(repo, "intent-scope")
    assert done.returncode == 1 and "git status failed" in done.stdout
