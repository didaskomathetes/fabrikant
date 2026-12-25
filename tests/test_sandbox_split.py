"""Sandbox split: extracted sibling modules and the ``fabrikant.sandbox`` facade.

Covers re-export identity, shared module aliases, the facade not carrying moved
implementations inline, and patchable collaborators resolved through the facade.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from fabrikant import sandbox, sandbox_config, sandbox_docker, sandbox_exchange

MODULES = (sandbox_config, sandbox_exchange, sandbox_docker)


def _defined(module) -> set[str]:
    source = Path(str(module.__file__)).read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_moved_names_reexported_identically():
    for module in MODULES:
        for name in _defined(module) - {"_s"}:
            assert getattr(sandbox, name) is getattr(module, name), name
            assert name in sandbox.__all__, name


def test_facade_no_longer_defines_moved_implementation():
    moved = set().union(*(_defined(m) - {"_s"} for m in MODULES))
    assert not ((_defined(sandbox) - {"__all__"}) & moved)
    assert "_s" not in _defined(sandbox)


def test_shared_module_aliases():
    assert sandbox.os is sandbox_config.os is sandbox_exchange.os is sandbox_docker.os
    assert sandbox.config is sandbox_config.config
    assert sandbox.egress is sandbox_config.egress
    assert sandbox.gitstage is sandbox_exchange.gitstage
    assert sandbox.subprocess is sandbox_exchange.subprocess is sandbox_docker.subprocess
    assert sandbox.shutil is sandbox_exchange.shutil


def test_extracted_modules_do_not_import_facade_at_module_load():
    for module in MODULES:
        tree = ast.parse(Path(str(module.__file__)).read_text(encoding="utf-8"))
        imported = {node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.module is not None}
        assert "sandbox" not in imported, module.__name__


def test_exchange_resolves_patch_targets_through_facade(monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(sandbox, "apply_result", lambda ex, wd: calls.append("apply") or False)
    monkeypatch.setattr(sandbox, "discard_exchange", lambda ex, wd: calls.append("discard"))
    ex = sandbox.Exchange(tmp_path, "base", "ref")
    assert sandbox.finish_host(ex, str(tmp_path)) is None
    assert calls == ["apply", "discard"]


def test_config_resolves_patch_targets_through_facade(monkeypatch):
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    assert sandbox.SandboxEnvironment.current({}).enabled is True


def test_docker_collaborators_resolve_through_facade(monkeypatch):
    class Runtime:
        stopped: list[str] = []

        def stop(self, session_id: str) -> None:
            self.stopped.append(session_id)

    runtime = Runtime()
    monkeypatch.setattr(sandbox, "_runtime", lambda: runtime)
    ex = sandbox.Exchange(Path("/x/ex"), "base", "ref", session_id="s1")
    assert sandbox.stop_exchange(ex) is None
    assert Runtime.stopped == ["s1"]
    monkeypatch.setattr(sandbox, "entrypoint_script", lambda *a, **k: "ENTRY")
    cfg = sandbox.SandboxConfig()
    argv = sandbox.render_docker_cmd(cfg, "s1", ["true"], ex, {})
    assert "ENTRY" in argv
    assert sandbox.entrypoint_script() == "ENTRY"


def test_facade_keeps_config_patch_target(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "FABRIKANT_HOME", tmp_path)
    (tmp_path / "scripts").mkdir()
    assert str(tmp_path / "scripts") in sandbox._helper_script_dirs()


def test_agent_label_resolves_through_facade_for_label_and_sweep(monkeypatch):
    monkeypatch.setattr(sandbox, "AGENT_LABEL", "fabrikant.agent=test")
    ex = sandbox.Exchange(Path("/x/ex"), "base", "ref", session_id="s1")
    argv = sandbox.render_docker_cmd(sandbox.SandboxConfig(), "s1", ["true"], ex, {})
    assert argv[argv.index("--label") + 1] == "fabrikant.agent=test"

    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = ""

    def fake_run(args, **kwargs):
        calls.append(args)
        return Result()

    monkeypatch.setattr(sandbox_docker.subprocess, "run", fake_run)
    assert sandbox.sweep_stale_containers() == 0
    assert calls == [["docker", "ps", "-aq", "--filter", "label=fabrikant.agent=test"]]


def test_config_and_git_names_resolve_through_facade(monkeypatch):
    monkeypatch.setattr(sandbox, "WORK_DIR", "/custom-work")
    monkeypatch.setattr(sandbox, "SMALL_TMPFS_SIZE", "64m")
    ex = sandbox.Exchange(Path("/x/ex"), "base", "ref", session_id="s1")
    argv = sandbox.render_docker_cmd(sandbox.SandboxConfig(), "s1", ["true"], ex, {})
    assert "/custom-work:rw,exec,mode=1777,size=2g" in argv
    assert argv[argv.index("-w") + 1] == "/custom-work"
    assert "/home/agent:rw,mode=1777,size=64m" in argv
    assert "/custom-work/repo" in sandbox.entrypoint_script()

    monkeypatch.setattr(sandbox, "HARNESS_PRIVATE_DIR", "private-dir")
    with pytest.raises(sandbox.SandboxResultRejected, match="private-dir"):
        sandbox._reject_unsafe_paths(["private-dir/x"])

    seen: list[dict[str, str]] = []
    monkeypatch.setattr(sandbox, "hardened_git_env", lambda env=None: {**(env or {}), "HARDENED": "1"})

    def fake_run(args, **kwargs):
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(sandbox_exchange.subprocess, "run", fake_run)
    sandbox._run_git("/tmp", "status")
    assert seen[0]["HARDENED"] == "1"
