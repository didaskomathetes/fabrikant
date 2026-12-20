"""Packaged helper scripts (`{fabrikant_scripts}`): bundled templates only use shipped scripts, and the
older spellings (`scripts/…`, `{fabrikant_home}/scripts/…`) keep working."""

from __future__ import annotations

import subprocess
import sys

import pytest
from helpers import SCRIPTS_DIR, load_script

from fabrikant import config
from fabrikant.spec_sources import (
    helper_rel_candidates,
    resolve_helper_paths,
    resolve_script_paths,
    resolve_script_references,
)

SHIM = SCRIPTS_DIR / "pr-status.py"
PACKAGED = config.SCRIPTS_DIR / "pr-status.py"
CHECK = load_script("check-bundled-helpers.py", "check_bundled_helpers")


def _run(script, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("args", [("--help",), ("escalation-check", "--help"), ()])
def test_checkout_shim_behaves_like_the_packaged_script(args):
    shim, packaged = _run(SHIM, *args), _run(PACKAGED, *args)
    assert (shim.returncode, shim.stdout, shim.stderr) == (packaged.returncode, packaged.stdout, packaged.stderr)


def _shim_module():
    return load_script("pr-status.py", "pr_status_shim")


def test_shim_minimum_python_matches_the_package():
    tomllib = pytest.importorskip("tomllib")
    pyproject = tomllib.loads((SCRIPTS_DIR.parent / "pyproject.toml").read_text(encoding="utf-8"))
    need = ".".join(map(str, _shim_module().MIN_PYTHON))
    assert pyproject["project"]["requires-python"] == f">={need}"


def test_shim_source_parses_on_old_pythons():
    ast = pytest.importorskip("ast")
    ast.parse(SHIM.read_text(encoding="utf-8"), feature_version=(3, 8))


def test_shim_reexecs_an_old_python_with_the_checkout_venv(tmp_path, monkeypatch):
    shim = _shim_module()
    venv_python = tmp_path / ".venv" / "bin" / "python3"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")
    venv_python.chmod(0o755)
    monkeypatch.setattr(shim, "CHECKOUT", tmp_path)
    calls = []
    monkeypatch.setattr(shim.os, "execv", lambda path, args: calls.append((path, args)))
    shim.main(["threads", "7"], version_info=(3, 9, 6))
    assert calls == [(str(venv_python), [str(venv_python), str(shim.PACKAGED_SCRIPT), "threads", "7"])]


def test_shim_without_a_venv_explains_and_exits_ex_config(tmp_path, monkeypatch, capsys):
    shim = _shim_module()
    monkeypatch.setattr(shim, "CHECKOUT", tmp_path)
    with pytest.raises(SystemExit) as exc:
        shim.main([], version_info=(3, 9, 6))
    assert exc.value.code == shim.EX_CONFIG
    assert "needs Python 3.11+ (this is 3.9)" in capsys.readouterr().err


def test_bundled_templates_reference_only_packaged_scripts():
    referenced = CHECK.referenced_helpers(CHECK.bundled_templates())
    assert "pr-status.py" in referenced
    assert all((config.shipped_scripts_dir() / name).is_file() for name in referenced)


def test_shipped_scripts_dir_contains_all_helpers_in_a_checkout():
    assert config.shipped_scripts_dir() == SCRIPTS_DIR
    assert (config.shipped_scripts_dir() / "lint.sh").is_file()
    assert (config.shipped_scripts_dir() / "pr-status.py").is_file()


def test_helper_check_finds_repository_helpers_in_a_source_checkout(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    (checkout / "src" / "fabrikant").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("")
    helper = checkout / "scripts" / "helper.py"
    helper.parent.mkdir()
    helper.write_text("print('ok')\n")
    monkeypatch.setattr(config, "SCRIPTS_DIR", config.PACKAGE_DIR / "scripts")
    monkeypatch.setattr(config, "_CHECKOUT_ROOT", checkout)
    assert config.shipped_scripts_dir() == checkout / "scripts"
    monkeypatch.setattr(CHECK, "referenced_helpers", lambda _templates: {"helper.py"})
    CHECK.main()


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


def test_helper_candidates_accept_named_and_bare_scripts_and_refuse_escapes():
    assert helper_rel_candidates("./scripts/a.py") == ["scripts/a.py"]
    assert helper_rel_candidates("a.py") == ["scripts/a.py"]
    assert helper_rel_candidates("./a.py") == ["a.py"]
    assert helper_rel_candidates("lib/a.py") == ["lib/a.py"]
    assert helper_rel_candidates("../secret") == []
    assert helper_rel_candidates("scripts/../secret") == []
    assert helper_rel_candidates("/etc/passwd") == []
    assert helper_rel_candidates("") == []


def test_resolve_helper_paths_prefers_spec_dir_and_handles_bare_names(tmp_path):
    spec = tmp_path / "spec"
    (spec / "scripts").mkdir(parents=True)
    written = spec / "scripts" / "probe.py"
    written.write_text("print(1)\n")
    (spec / "root.py").write_text("print(2)\n")
    work = tmp_path / "work"
    work.mkdir()
    assert resolve_helper_paths(
        ["scripts/probe.py", "probe.py", "./root.py", "root.py"], spec / "spec.yaml", workdir=work
    ) == [str(written), str(written), str(spec / "root.py")]


def test_resolve_helper_paths_worktree_first_skips_mounted_copy(tmp_path):
    spec = tmp_path / "spec"
    (spec / "scripts").mkdir(parents=True)
    written = spec / "scripts" / "probe.py"
    written.write_text("spec\n")
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    (work / "scripts" / "probe.py").write_text("work\n")
    assert resolve_helper_paths(["scripts/probe.py"], spec / "spec.yaml", workdir=work, prefer_worktree=True) == []
    assert resolve_helper_paths(["scripts/probe.py"], spec / "spec.yaml", workdir=work, prefer_worktree=False) == [
        str(written)
    ]
    # A worktree-running script never looks at a spec-only helper: no mount either.
    (work / "scripts" / "probe.py").unlink()
    assert resolve_helper_paths(["scripts/probe.py"], spec / "spec.yaml", workdir=work, prefer_worktree=True) == []


def test_resolve_helper_paths_skips_missing_absolute_and_dotdot(tmp_path):
    spec = tmp_path / "spec"
    (spec / "scripts").mkdir(parents=True)
    (spec / "secret.env").write_text("TOKEN=x\n")
    assert (
        resolve_helper_paths(
            ["scripts/missing.py", "scripts/../secret.env", "/etc/passwd"], spec / "spec.yaml", workdir=tmp_path
        )
        == []
    )
