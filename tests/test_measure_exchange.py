"""``scripts/measure-sandbox-exchange.py`` (#148): the exchange measurement builds its repository,
measures every phase and reports failures instead of crashing."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "measure-sandbox-exchange.py"
_spec = importlib.util.spec_from_file_location("measure_sandbox_exchange", SCRIPT)
assert _spec and _spec.loader
measure = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(measure)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout.decode().strip()


def test_build_deep_repo_has_the_shape_of_148(tmp_path):
    """Every commit adds data and deletes the previous one's file: 2*n-1 commits, only the newest
    `old-*.dat` and `current.dat` remain in the worktree."""
    repo = measure.build_deep_repo(tmp_path / "repo", commits=3, size_kb=1)
    assert _git(repo, "rev-list", "--count", "HEAD") == "5"
    files = _git(repo, "ls-files").split()
    assert files == ["current.dat"]  # the older `old-*.dat` were committed and deleted again
    assert (repo / "old-2.dat").exists()  # the newest one is in the worktree, uncommitted
    assert int(_git(repo, "rev-list", "--count", "HEAD", "--", "old-0.dat")) >= 1  # it is still in the history


def test_main_measures_a_built_repository(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(measure.shutil, "which", lambda _: None)  # no Docker here: the phase is skipped
    assert measure.main(["--commits", "2", "--size", "8"]) == 0
    out = capsys.readouterr().out
    for line in (
        "full-history bundle (old way)",
        "prepare_exchange (shallow, new way)",
        "shallow bundle size",
        "k8s input archive (transfer payload)",
        "container clone + fetch (host)",
        "commits in the clone",
    ):
        assert line in out
    assert "skipping the docker run measurement" not in out  # --docker not given: no Docker phase at all


def test_main_reports_a_repository_without_exchange(tmp_path, capsys):
    """A directory that is no git worktree: reported, exit 1 — no traceback."""
    empty = tmp_path / "empty"
    empty.mkdir()
    assert measure.main(["--repo", str(empty)]) == 1
    assert "exchange failed" in capsys.readouterr().err


def test_main_refuses_a_missing_repository(tmp_path):
    with pytest.raises(SystemExit) as excinfo:
        measure.main(["--repo", str(tmp_path / "nope")])
    assert excinfo.value.code == 2
