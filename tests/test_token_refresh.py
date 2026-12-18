"""The shared ``gh`` wrapper: runtime PATH resolution, stripping bin_dir at every position, recursion guard."""

from __future__ import annotations

import subprocess
from pathlib import Path

from fabrikant import token_refresh


def _fake_gh(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    gh = directory / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s|%s|%s\\n" "$GH_TOKEN" "$GITHUB_TOKEN" "$PATH" > "$GH_OUT"\n')
    gh.chmod(0o755)
    return gh


def _run(wrapper: Path, path: str, out: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": path, "GH_OUT": str(out), "GH_TOKEN": "static", "GITHUB_TOKEN": "static", **extra}
    return subprocess.run([str(wrapper)], env=env, text=True, capture_output=True, timeout=5, check=False)


def test_prepended_venv_path_runs_the_runtime_resolved_fake_gh_once_with_the_token(tmp_path):
    """A directory before bin_dir in PATH (uv run's .venv/bin) does not make the wrapper loop."""
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = tmp_path / "real"
    fake = _fake_gh(real)
    token = tmp_path / "token"
    token.write_text("tok-1")
    script = token_refresh.gh_wrapper_script(str(token), str(bin_dir))
    assert str(fake) not in script  # resolved inside the sandbox at runtime, never baked from the host
    wrapper = bin_dir / "gh"
    wrapper.write_text(script)
    wrapper.chmod(0o755)
    out = tmp_path / "out"
    result = _run(wrapper, f"{venv}:{bin_dir}:{real}", out)
    assert result.returncode == 0, result.stderr
    data = out.read_text()
    assert data.startswith("tok-1|tok-1|")
    assert str(bin_dir) not in data.split("|")[2].split(":")
    assert str(venv) in data.split("|")[2].split(":")


def test_bin_dir_twice_and_missing_token_file_preserves_the_process_env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = tmp_path / "real"
    _fake_gh(real)
    token = tmp_path / "token"  # does not exist yet: GH_TOKEN/GITHUB_TOKEN stay untouched
    wrapper = bin_dir / "gh"
    wrapper.write_text(token_refresh.gh_wrapper_script(str(token), str(bin_dir)))
    wrapper.chmod(0o755)
    out = tmp_path / "out"
    result = _run(wrapper, f"{bin_dir}:{real}:{bin_dir}", out)
    assert result.returncode == 0, result.stderr
    fields = out.read_text().strip().split("|")
    assert fields[:2] == ["static", "static"]
    assert str(bin_dir) not in fields[2].split(":")


def test_no_real_gh_anywhere_exits_nonzero_with_a_clear_message(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "gh"
    wrapper.write_text(token_refresh.gh_wrapper_script(str(tmp_path / "token"), str(bin_dir)))
    wrapper.chmod(0o755)
    result = _run(wrapper, str(bin_dir), tmp_path / "out")
    assert result.returncode == 127
    assert "no executable gh found" in result.stderr


def test_recursion_guard_marker_exits_127_without_running_gh(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = tmp_path / "real"
    _fake_gh(real)
    wrapper = bin_dir / "gh"
    wrapper.write_text(token_refresh.gh_wrapper_script(str(tmp_path / "token"), str(bin_dir)))
    wrapper.chmod(0o755)
    out = tmp_path / "out"
    result = _run(wrapper, str(real), out, **{token_refresh._GH_WRAPPER_GUARD: "1"})
    assert result.returncode == 127
    assert "recursion" in result.stderr
    assert not out.exists()


def test_empty_path_entries_are_preserved(tmp_path):
    """Leading and trailing empty PATH entries (the current directory) survive the bin_dir strip."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = tmp_path / "real"
    _fake_gh(real)
    token = tmp_path / "token"
    token.write_text("tok-1")
    wrapper = bin_dir / "gh"
    wrapper.write_text(token_refresh.gh_wrapper_script(str(token), str(bin_dir)))
    wrapper.chmod(0o755)
    out = tmp_path / "out"
    result = _run(wrapper, f":{bin_dir}:{real}:", out)
    assert result.returncode == 0, result.stderr
    assert out.read_text().strip().split("|")[2] == f":{real}:"


def test_glob_characters_in_path_entries_are_not_expanded(tmp_path):
    """The PATH rebuild disables pathname expansion, so glob entries stay literal."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = tmp_path / "real"
    _fake_gh(real)
    (tmp_path / "glob*").mkdir()
    (tmp_path / "globX").mkdir()
    token = tmp_path / "token"
    token.write_text("tok-1")
    wrapper = bin_dir / "gh"
    wrapper.write_text(token_refresh.gh_wrapper_script(str(token), str(bin_dir)))
    wrapper.chmod(0o755)
    out = tmp_path / "out"
    result = _run(wrapper, f"{bin_dir}:{real}:{tmp_path}/glob*", out)
    assert result.returncode == 0, result.stderr
    entries = out.read_text().strip().split("|")[2].split(":")
    assert entries == [str(real), f"{tmp_path}/glob*"]


def test_wrapper_keeps_noglob_enabled_when_invoked_with_dash_f(tmp_path):
    """The wrapper restores the caller's noglob state instead of enabling pathname expansion."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = tmp_path / "real"
    _fake_gh(real)
    token = tmp_path / "token"
    token.write_text("tok-1")
    wrapper = bin_dir / "gh"
    wrapper.write_text(token_refresh.gh_wrapper_script(str(token), str(bin_dir)))
    wrapper.chmod(0o755)
    out = tmp_path / "out"
    env = {"PATH": f"{bin_dir}:{real}", "GH_OUT": str(out), "GH_TOKEN": "static", "GITHUB_TOKEN": "static"}
    result = subprocess.run(["/bin/sh", "-f", str(wrapper)], env=env, text=True, capture_output=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert out.read_text().startswith("tok-1|tok-1|")
