"""scripts/check-adr-numbers.py — collisions, next, fix against a real temp git repo; open PRs (gh mocked)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from helpers import load_script

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check-adr-numbers.py"


@pytest.fixture(scope="module")
def mod():
    return load_script(SCRIPT.name, "check_adr_numbers")


@pytest.fixture(autouse=True)
def open_prs(mod, monkeypatch):
    """Open PRs as a list of `{headRefName, files}` — default: none (never real gh/network)."""
    prs: list[dict] = []
    monkeypatch.setattr(mod, "_gh_open_prs", lambda repo: prs)
    return prs


def _pr(branch: str, *paths: str) -> dict:
    return {"headRefName": branch, "files": [{"path": p} for p in paths]}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Repo with a `pkg/` subdirectory (like fabrikant/), main has ADRs 1, 2, 5 (gap); branch `feat`.
    `origin/main` is a local ref to main."""
    pkg = tmp_path / "pkg"
    adr = pkg / "docs" / "adr"
    adr.mkdir(parents=True)
    for n, name in ((1, "alpha"), (2, "beta"), (5, "gamma")):
        (adr / f"{n:04d}-{name}.md").write_text(f"# ADR {n:04d}: {name}\n")
    (adr / "README.md").write_text("| [0005](0005-gamma.md) |\n")
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "base")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "main")
    _git(tmp_path, "checkout", "-b", "feat")
    monkeypatch.chdir(pkg)
    return pkg


def _add(repo: Path, name: str, text: str | None = None) -> None:
    n = name[:4]
    (repo / "docs" / "adr" / name).write_text(text or f"# ADR {n}: x\n")


def test_no_new_adr_no_collision(mod, repo):
    assert mod.collisions("origin/main") == []
    assert mod.main(["check"]) == 0


def test_next_ignores_gaps(mod, repo, capsys):
    mod.main(["next"])
    assert capsys.readouterr().out.strip() == "0006"


def test_single_collision_detected(mod, repo, capsys):
    _add(repo, "0005-new.md")
    assert mod.main(["check"]) == 1
    assert "docs/adr/0005-new.md" in capsys.readouterr().out


def test_staged_collision_detected(mod, repo, capsys):
    _add(repo, "0005-staged.md")
    _git(repo, "add", "docs/adr/0005-staged.md")
    assert mod.main(["check"]) == 1
    assert "docs/adr/0005-staged.md" in capsys.readouterr().out


def test_gap_number_is_free(mod, repo):
    _add(repo, "0003-fills-gap.md")  # 3 is not taken on main
    assert mod.collisions("origin/main") == []


def test_committed_branch_with_head(mod, repo):
    _add(repo, "0002-new.md")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "adr")
    _git(repo, "update-ref", "refs/heads/head-ref", "HEAD")
    assert mod.collisions("origin/main", "head-ref") == ["docs/adr/0002-new.md"]


def test_fix_renumbers_consecutively_and_updates_references(mod, repo):
    _add(repo, "0005-one.md", "# ADR 0005: one\nSee ADR 0005.\n")
    _add(repo, "0001-two.md", "# ADR 0001: two\n")
    (repo / "README.md").write_text("old\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "readme")
    (repo / "README.md").write_text("old\nSee ADR 0005 and 0005-one.md\n")
    (repo / "docs" / "adr" / "README.md").write_text("| [0005](0005-gamma.md) |\n| [0005](0005-one.md) |\n")

    moves = mod.fix("origin/main")

    assert sorted(new for _, new in moves) == ["docs/adr/0006-two.md", "docs/adr/0007-one.md"]
    one = (repo / "docs/adr/0007-one.md").read_text()
    assert one == "# ADR 0007: one\nSee ADR 0007.\n"
    assert (repo / "docs/adr/0006-two.md").read_text() == "# ADR 0006: two\n"
    assert (repo / "README.md").read_text() == "old\nSee ADR 0007 and 0007-one.md\n"
    index = (repo / "docs/adr/README.md").read_text()
    assert "[0005](0005-gamma.md)" in index and "[0007](0007-one.md)" in index
    assert mod.collisions("origin/main") == []


def test_fix_keeps_base_adrs_and_old_references_untouched(mod, repo):
    (repo / "docs" / "adr" / "0002-beta.md").write_text("# ADR 0002: beta\nedited\n")  # base ADR modified
    _git(repo, "stash", "push", "-u", "-m", "adr-test-wip")
    _git(repo, "checkout", "main")
    (repo / "NOTES.md").write_text("Old ADR 0005 (main).\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "notes")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "checkout", "feat")
    _git(repo, "rebase", "main")
    _git(repo, "stash", "pop")
    _add(repo, "0005-new.md")
    (repo / "NOTES.md").write_text("Old ADR 0005 (main).\nNew ADR 0005.\n")

    mod.fix("origin/main")

    assert (repo / "NOTES.md").read_text() == "Old ADR 0005 (main).\nNew ADR 0006.\n"
    assert (repo / "docs/adr/0005-gamma.md").read_text() == "# ADR 0005: gamma\n"
    assert (repo / "docs/adr/0002-beta.md").read_text() == "# ADR 0002: beta\nedited\n"


def test_fix_without_collision_is_noop(mod, repo, capsys):
    _add(repo, "0009-fine.md")
    assert mod.main(["fix"]) == 0
    assert capsys.readouterr().out == ""
    assert (repo / "docs/adr/0009-fine.md").exists()


def test_duplicate_numbers_among_new_adrs(mod, repo):
    _add(repo, "0009-a.md")
    _add(repo, "0009-b.md")
    assert mod.collisions("origin/main") == ["docs/adr/0009-b.md"]
    mod.fix("origin/main")
    assert (repo / "docs/adr/0010-b.md").exists() and (repo / "docs/adr/0009-a.md").exists()


def test_fix_renumbers_staged_collision(mod, repo):
    _add(repo, "0005-staged.md", "# ADR 0005: staged\n")
    _git(repo, "add", "docs/adr/0005-staged.md")
    assert "docs/adr/0005-staged.md" in mod.added_lines("origin/main")

    moves = mod.fix("origin/main")

    assert moves == [("docs/adr/0005-staged.md", "docs/adr/0006-staged.md")]
    assert not (repo / "docs/adr/0005-staged.md").exists()
    assert (repo / "docs/adr/0006-staged.md").read_text() == "# ADR 0006: staged\n"
    assert mod.main(["check"]) == 0  # fix → check: the index shows no old number anymore


def test_fix_updates_untracked_but_not_ignored_reference_files(mod, repo):
    (repo / ".gitignore").write_text("generated/\n")
    generated = repo / "generated"
    generated.mkdir()
    ignored = generated / "report.md"
    ignored.write_text("See ADR 0005 and 0005-new.md\n")
    untracked = repo / "notes.md"
    untracked.write_text("See ADR 0005 and 0005-new.md\n")
    _add(repo, "0005-new.md", "# ADR 0005: new\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore generated reports")

    mod.fix("origin/main")

    assert ignored.read_text() == "See ADR 0005 and 0005-new.md\n"
    assert untracked.read_text() == "See ADR 0006 and 0006-new.md\n"


def test_fix_skips_large_ignored_cache_directory(mod, repo, monkeypatch):
    """An ignored cache (e.g. .uv-cache with thousands of wheels) is never walked or read."""
    (repo / ".gitignore").write_text(".uv-cache/\n")
    cache = repo / ".uv-cache"
    cache.mkdir()
    for i in range(2000):
        (cache / f"package-{i}.whl").write_bytes(b"wheel")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore uv cache")
    _add(repo, "0005-new.md")
    original_read_text = Path.read_text

    def guarded_read_text(self, *args, **kwargs):
        if self.resolve().is_relative_to(cache.resolve()):
            raise AssertionError(f"read ignored cache file {self}")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    assert mod.fix("origin/main") == [("docs/adr/0005-new.md", "docs/adr/0006-new.md")]


# ---------------------------------------------------------------- open PRs (renumbering 2026-10-20)
def test_next_counts_open_prs_but_not_own_branch_or_other_dirs(mod, repo, open_prs, capsys):
    open_prs += [
        _pr("other", "pkg/docs/adr/0008-other.md", "pkg/src/x.py"),
        _pr("feat", "pkg/docs/adr/0012-mine.md"),  # PR of the current branch
        _pr("elsewhere", "otherproject/docs/adr/0040-x.md", "pkg/docs/adr/README.md"),
    ]
    mod.main(["next"])
    assert capsys.readouterr().out.strip() == "0009"
    mod.main(["next", "--no-prs"])
    assert capsys.readouterr().out.strip() == "0006"


def _fail_gh(monkeypatch, mod, exc: Exception) -> None:
    """Make the open-PR lookup raise `exc` (overrides the default empty-PR fixture)."""

    def boom(repo):
        raise exc

    monkeypatch.setattr(mod, "_gh_open_prs", boom)


def test_next_fails_when_pr_lookup_fails(mod, repo, monkeypatch, capsys):
    _fail_gh(monkeypatch, mod, subprocess.CalledProcessError(1, ["gh"], stderr="ghp_secrettoken"))
    assert mod.main(["next"]) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "exit" in out.err and "ghp_secrettoken" not in out.err


def test_next_fails_when_gh_missing(mod, repo, monkeypatch, capsys):
    _fail_gh(monkeypatch, mod, FileNotFoundError(2, "No such file or directory", "gh"))
    assert mod.main(["next"]) == 2
    assert "not found" in capsys.readouterr().err


def test_next_fails_when_gh_cannot_run(mod, repo, monkeypatch, capsys):
    _fail_gh(monkeypatch, mod, PermissionError(13, "Permission denied"))
    assert mod.main(["next"]) == 2
    assert "could not run gh" in capsys.readouterr().err


def test_fix_fails_when_pr_lookup_times_out(mod, repo, monkeypatch, capsys):
    _fail_gh(monkeypatch, mod, subprocess.TimeoutExpired(["gh", "pr", "list"], 30))
    _add(repo, "0005-new.md")
    assert mod.main(["fix"]) == 2
    out = capsys.readouterr()
    assert out.out == "" and "timed out" in out.err
    assert (repo / "docs/adr/0005-new.md").exists()  # nothing renamed


def test_fix_fails_on_bad_gh_json(mod, repo, monkeypatch, capsys):
    _fail_gh(monkeypatch, mod, json.JSONDecodeError("Expecting value", "{oops", 0))
    assert mod.main(["fix"]) == 2
    assert "JSON" in capsys.readouterr().err


def test_no_prs_bypasses_failing_lookup(mod, repo, monkeypatch, capsys):
    _fail_gh(monkeypatch, mod, subprocess.CalledProcessError(1, ["gh"]))
    _add(repo, "0005-new.md")
    assert mod.main(["next", "--no-prs"]) == 0
    assert capsys.readouterr().out.strip() == "0006"
    assert mod.main(["fix", "--no-prs"]) == 0
    assert (repo / "docs/adr/0006-new.md").exists()


def test_check_unaffected_by_pr_lookup_failure(mod, repo, monkeypatch, capsys):
    _fail_gh(monkeypatch, mod, subprocess.CalledProcessError(1, ["gh"]))
    _add(repo, "0005-new.md")
    assert mod.main(["check"]) == 1
    assert "Warning" not in capsys.readouterr().err


def test_fix_skips_numbers_reserved_by_open_prs(mod, repo, open_prs):
    open_prs.append(_pr("other", "pkg/docs/adr/0006-other.md", "pkg/docs/adr/0007-other2.md"))
    _add(repo, "0005-new.md")
    assert mod.main(["fix"]) == 0
    assert (repo / "docs/adr/0008-new.md").exists()


def test_fix_never_rewrites_runtime_dirs(mod, repo):
    """Run transcripts (runs/, ignored) stay history, even if they name the old number."""
    (repo / ".gitignore").write_text("runs/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore runs")
    record = repo / "runs" / "p" / "r.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"log": "ADR 0005 and 0005-new.md"}))
    _add(repo, "0005-new.md")
    mod.fix("origin/main")
    assert "ADR 0005 and 0005-new.md" in record.read_text()


def test_gh_open_prs_parses_json(mod, monkeypatch):
    monkeypatch.undo()  # real _gh_open_prs, only subprocess mocked
    calls = []

    def fake_run(cmd, check, capture_output, text, timeout):
        calls.append((cmd, timeout))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([_pr("b", "pkg/docs/adr/0001-x.md")]))

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod._gh_open_prs("o/r") == [_pr("b", "pkg/docs/adr/0001-x.md")]
    assert calls[0][0][:5] == ["gh", "pr", "list", "--repo", "o/r"]
    assert calls[0][1] == mod.DEFAULT_SUBPROCESS_TIMEOUT_S


def test_git_uses_subprocess_timeout(mod, monkeypatch):
    monkeypatch.delenv(mod.SUBPROCESS_TIMEOUT_ENV, raising=False)
    calls = []

    def fake_run(cmd, check, capture_output, text, timeout):
        calls.append(timeout)
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    mod._git("status")
    assert calls == [mod.DEFAULT_SUBPROCESS_TIMEOUT_S]


def test_subprocess_timeout_env_override(mod, monkeypatch):
    monkeypatch.setenv(mod.SUBPROCESS_TIMEOUT_ENV, "5")
    assert mod.subprocess_timeout() == 5.0
    monkeypatch.setenv(mod.SUBPROCESS_TIMEOUT_ENV, "0")
    assert mod.subprocess_timeout() == mod.DEFAULT_SUBPROCESS_TIMEOUT_S
    monkeypatch.setenv(mod.SUBPROCESS_TIMEOUT_ENV, "not-a-number")
    assert mod.subprocess_timeout() == mod.DEFAULT_SUBPROCESS_TIMEOUT_S


def test_pr_numbers_raises_on_timeout(mod, monkeypatch):
    monkeypatch.undo()
    monkeypatch.delenv(mod.SUBPROCESS_TIMEOUT_ENV, raising=False)

    def fake_run(cmd, check, capture_output, text, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    with pytest.raises(mod.PrLookupError, match="timed out"):
        mod.pr_numbers("o/r")


def test_fix_skips_undecodable_files_under_adr_dir(mod, repo):
    """A binary file under docs/adr/ must not break `fix`: an ADR-named one is skipped by
    its number, a non-ADR-named one hits the read_text guard."""
    _add(repo, "0005-new.md")
    (repo / "docs/adr/0003-bin.md").write_bytes(b"\xff\xfe\x00binary")
    (repo / "docs/adr/notes.md").write_bytes(b"\xff\xfe\x00binary")
    assert mod.fix("origin/main") == [("docs/adr/0005-new.md", "docs/adr/0006-new.md")]
    assert (repo / "docs/adr/0003-bin.md").exists()
    assert (repo / "docs/adr/notes.md").exists()


# ---------------------------------------------------------- in-progress operations (issue #707)
@pytest.mark.parametrize("state", ["MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD"])
def test_fix_refuses_while_merge_rebase_cherry_pick_or_revert_in_progress(mod, repo, capsys, state):
    """`fix` must not renumber while an operation mixes both sides of the working tree."""
    _add(repo, "0005-new.md")
    marker = repo.parent / ".git" / state
    if state.startswith("rebase-"):
        marker.mkdir()
    else:
        marker.write_text("0" * 40)
    try:
        assert mod.main(["fix"]) == 2
        assert "merge" in capsys.readouterr().err
        with pytest.raises(mod.MergeInProgressError):
            mod.fix("origin/main")
        assert (repo / "docs/adr/0005-new.md").exists()  # nothing renamed
    finally:
        if marker.is_dir():
            marker.rmdir()
        else:
            marker.unlink()
    assert mod.main(["fix"]) == 0
    assert (repo / "docs/adr/0006-new.md").exists()


# ------------------------------------------------------- references in the renamed ADR (issue #707)
def test_fix_renumbers_hyphenated_and_parenthesized_references(mod, repo):
    _add(repo, "0005-new.md", "# ADR 0005: new\nSee ADR-0005 and (0005-new.md).\n")
    mod.fix("origin/main")
    assert (repo / "docs/adr/0006-new.md").read_text() == "# ADR 0006: new\nSee ADR-0006 and (0006-new.md).\n"


def test_fix_never_touches_base_adrs_referencing_the_renamed_one(mod, repo):
    """ADR 0032: ADRs of the base are never touched — a reference inside one to the
    renumbered ADR stays and is checked in review, not rewritten by `fix`."""
    _git(repo, "checkout", "main")
    (repo / "docs/adr/0002-beta.md").write_text("# ADR 0002: beta\n\nAmended by ADR 0005 and ADR-0005 (0005-new.md).\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "amendment note")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "checkout", "feat")
    _git(repo, "rebase", "main")  # feat carries the amendment note from base
    _add(repo, "0005-new.md", "# ADR 0005: new\n")

    mod.fix("origin/main")

    assert (repo / "docs/adr/0002-beta.md").read_text() == (
        "# ADR 0002: beta\n\nAmended by ADR 0005 and ADR-0005 (0005-new.md).\n"
    )  # base ADR untouched — the ambiguous reference stays for review (ADR 0032)
    assert (repo / "docs/adr/0005-gamma.md").read_text() == "# ADR 0005: gamma\n"  # own number kept
    assert (repo / "docs/adr/0006-new.md").read_text() == "# ADR 0006: new\n"
