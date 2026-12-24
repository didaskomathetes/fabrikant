"""``scripts/measure-sandbox-exchange.py`` (#148): the exchange measurement builds its repository,
measures every phase and reports failures instead of crashing."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

from fabrikant import sandbox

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


def test_dir_mb_skips_a_file_that_disappears_while_counting(tmp_path, monkeypatch):
    """A file deleted between listing and `stat()` is skipped; the others are still counted."""
    (tmp_path / "keep.bin").write_bytes(b"x" * 1024)
    (tmp_path / "vanish.lock").write_bytes(b"y" * 1024)
    real_stat = Path.stat

    def flaky_stat(self, *args, **kwargs):
        if self.name == "vanish.lock":
            raise FileNotFoundError(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    assert measure._dir_mb(tmp_path) == pytest.approx(1024 / measure.MB)


def test_dir_mb_does_not_hide_other_errors(tmp_path, monkeypatch):
    """Errors other than a missing file still surface."""
    (tmp_path / "file.bin").write_bytes(b"x")
    real_stat = Path.stat

    def failing_stat(self, *args, **kwargs):
        if self.name == "file.bin":
            raise PermissionError(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    with pytest.raises(PermissionError):
        measure._dir_mb(tmp_path)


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


def test_measure_docker_uses_the_given_image_and_reports_failures(tmp_path, capsys, monkeypatch):
    """`--docker IMAGE` runs the image named on the command line (not the default), and a failing
    `docker run` is reported with its exit code and stderr — not swallowed."""
    repo = measure.build_deep_repo(tmp_path / "repo", commits=1, size_kb=1)
    calls: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "docker":  # the run itself fails; everything else (git) is real
            return subprocess.CompletedProcess(argv, 3, b"", b"Error: image not found")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(measure.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(measure.subprocess, "run", fake_run)
    measure.measure_docker(repo, "my-image:1")
    out = capsys.readouterr().out
    docker_calls = [argv for argv in calls if argv[0] == "docker"]
    assert len(docker_calls) == 1
    assert "my-image:1" in docker_calls[0]
    assert sandbox.DEFAULT_IMAGE not in docker_calls[0]  # the image from the command line, not the default
    assert "exited 3" in out
    assert "image not found" in out


def test_measure_k8s_skips_without_a_cluster(capsys, monkeypatch):
    """No `FABRIKANT_K8S_*` configuration: the pod phases are skipped with a message, not an error."""
    monkeypatch.delenv("FABRIKANT_K8S_NAMESPACE", raising=False)
    monkeypatch.delenv("FABRIKANT_K8S_INSTALLATION", raising=False)
    measure.measure_k8s(sandbox.Exchange(tmpdir=Path("/nonexistent"), base="b", ref="r"))
    assert "k8s pod phases skipped" in capsys.readouterr().out


def test_main_k8s_flag_reports_a_skipped_cluster(tmp_path, capsys, monkeypatch):
    """`--k8s` without a reachable cluster: the phase is skipped and the run still exits 0."""
    monkeypatch.setattr(measure.shutil, "which", lambda _: None)  # no Docker here
    monkeypatch.delenv("FABRIKANT_K8S_NAMESPACE", raising=False)
    monkeypatch.delenv("FABRIKANT_K8S_INSTALLATION", raising=False)
    assert measure.main(["--commits", "2", "--size", "8", "--k8s"]) == 0
    assert "k8s pod phases skipped" in capsys.readouterr().out
