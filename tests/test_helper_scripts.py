"""Packaged helper scripts (`{fabrikant_scripts}`): bundled templates only use shipped scripts, and the
older spellings (`scripts/…`, `{fabrikant_home}/scripts/…`) keep working."""

from __future__ import annotations

import subprocess
import sys

import pytest
from helpers import SCRIPTS_DIR, load_script

from fabrikant import config
from fabrikant.spec_sources import resolve_script_paths, resolve_script_references

SHIM = SCRIPTS_DIR / "pr-status.py"
PACKAGED = config.SCRIPTS_DIR / "pr-status.py"
CHECK = load_script("check-bundled-helpers.py", "check_bundled_helpers")


def _run(script, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("args", [("--help",), ("escalation-check", "--help"), ()])
def test_checkout_shim_behaves_like_the_packaged_script(args):
    shim, packaged = _run(SHIM, *args), _run(PACKAGED, *args)
    assert (shim.returncode, shim.stdout, shim.stderr) == (packaged.returncode, packaged.stdout, packaged.stderr)


def test_bundled_templates_reference_only_packaged_scripts():
    referenced = CHECK.referenced_helpers(CHECK.bundled_templates())
    assert "pr-status.py" in referenced
    assert all((config.SCRIPTS_DIR / name).is_file() for name in referenced)


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("python3 {fabrikant_home}/scripts/pr-status.py", "checkout"),
        ("bash scripts/helper.sh", "checkout"),
        ("make test\n# {fabrikant_scripts}/only-in-a-comment.py", "tests nothing"),
    ],
)
def test_helper_check_rejects_unshippable_templates(tmp_path, command, error):
    template = tmp_path / f"x{config.TEMPLATE_SUFFIX}"
    template.write_text(command, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        CHECK.referenced_helpers([template])


@pytest.mark.parametrize(
    ("name", "content", "error"),
    [
        ("missing.py", None, "not installed"),
        ("helper.rb", "", "no runner"),
        ("broken.py", "raise SystemExit(3)", None),
        ("fine.py", "", None),
    ],
)
def test_helper_check_runs_every_referenced_helper(monkeypatch, tmp_path, name, content, error):
    if content is not None:
        (tmp_path / name).write_text(content, encoding="utf-8")
    monkeypatch.setattr(config, "SCRIPTS_DIR", tmp_path)
    monkeypatch.setattr(CHECK, "referenced_helpers", lambda _templates: {name})
    if error:
        with pytest.raises(SystemExit, match=error):
            CHECK.main()
    elif name == "broken.py":
        with pytest.raises(subprocess.CalledProcessError):
            CHECK.main()
    else:
        CHECK.main()


def test_relative_script_path_falls_back_to_the_packaged_script(monkeypatch, tmp_path):
    """Installed wheel: neither the spec nor FABRIKANT_HOME has scripts/, the package does."""
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "home")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    cmd = resolve_script_paths("python3 scripts/pr-status.py threads 1", tmp_path / "x.fabrikant.yaml")
    assert cmd == f"python3 {PACKAGED} threads 1"


def test_substituted_packaged_path_is_not_rewritten(tmp_path):
    cmd = f'python3 "{config.SCRIPTS_DIR}/pr-status.py" --help'
    assert resolve_script_paths(cmd, tmp_path / "x.fabrikant.yaml") == cmd


def test_resolution_reports_rewrite_and_worktree_difference(tmp_path):
    """Host rewrite reports the trusted path and flags a same-named worktree copy with other content."""
    spec = tmp_path / "project"
    (spec / "scripts").mkdir(parents=True)
    (spec / "scripts" / "x.sh").write_text("spec copy\n")
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    work_script = work / "scripts" / "x.sh"
    work_script.write_text("worktree copy\n")

    result = resolve_script_references("sh scripts/x.sh", spec / "spec.yaml", workdir=work)
    assert result.command == f"sh {spec / 'scripts' / 'x.sh'}"
    assert result.rewrites[0].written == "scripts/x.sh"
    assert result.rewrites[0].worktree_differs is True
    assert result.rewrites[0].worktree == str(work_script)

    work_script.write_text("spec copy\n")
    same = resolve_script_references("sh scripts/x.sh", spec / "spec.yaml", workdir=work)
    assert same.rewrites[0].worktree_differs is False


def test_missing_script_is_not_reported_as_rewrite(tmp_path):
    result = resolve_script_references("sh scripts/missing.sh", tmp_path / "spec.yaml", workdir=tmp_path)
    assert result.command == "sh scripts/missing.sh" and result.rewrites == ()


def test_pwd_script_path_is_left_for_the_worktree(tmp_path):
    """`$PWD/scripts/...` opts into the worktree's copy: the resolver must not rewrite it."""
    result = resolve_script_references("bash $PWD/scripts/lint.sh", tmp_path / "spec.yaml", workdir=tmp_path)
    assert result.command == "bash $PWD/scripts/lint.sh" and result.rewrites == ()
