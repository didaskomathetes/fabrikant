#!/usr/bin/env python3
"""Measure where the time of a sandbox exchange goes (issue #148, ADR 0075 stage 1).

Times the phases of one isolated execution's exchange, on a repository built here (or an existing
one): the full-history bundle the old way shipped, the shallow bundle the exchange ships now, the
Kubernetes transfer payload, the container-side clone the entrypoint performs, and — with Docker
available — the whole `docker run` (client start, mount, clone). With `--k8s` and a reachable
cluster (kubeconfig + `FABRIKANT_K8S_*`, e.g. a kind/k3d cluster from scripts/kind-cluster.sh) it
also times the Kubernetes pod phases — pod create, pod start (schedule + image + container) and
the transfer upload — through the same client functions the runtime uses.

    uv run python scripts/measure-sandbox-exchange.py                    # build a deep repo, measure
    uv run python scripts/measure-sandbox-exchange.py --commits 200 --size 512
    uv run python scripts/measure-sandbox-exchange.py --repo ~/work/myrepo
    uv run python scripts/measure-sandbox-exchange.py --docker fabrikant-sandbox:latest
    uv run python scripts/measure-sandbox-exchange.py --k8s

The repository is built in a temporary directory unless `--repo` names one (then it is only read).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from fabrikant import sandbox
from fabrikant.k8s import client, cluster, manifests
from fabrikant.k8s.request import PodRequest, pod_name
from fabrikant.k8s.settings import K8sSettings, SettingsError

MB = 1024 * 1024
IDENTITY = {
    "GIT_AUTHOR_NAME": "fabrikant-measure",
    "GIT_AUTHOR_EMAIL": "measure@fabrikant.invalid",
    "GIT_COMMITTER_NAME": "fabrikant-measure",
    "GIT_COMMITTER_EMAIL": "measure@fabrikant.invalid",
}


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """git in `cwd`; its stdout, stripped. Raises RuntimeError on failure."""
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False, env={**os.environ, **(env or {})})
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout.decode(errors="replace").strip()


def timed(label: str, fn: Callable[[], Any]) -> tuple[float, Any]:
    """Run `fn`, print the label with its duration, return (seconds, result)."""
    start = time.perf_counter()
    result = fn()
    seconds = time.perf_counter() - start
    print(f"  {label:<40} {seconds * 1000:>9.1f} ms")
    return seconds, result


def _mb(path: Path) -> str:
    return f"{path.stat().st_size / MB:>9.1f} MiB"


def build_deep_repo(path: Path, commits: int, size_kb: int) -> Path:
    """A repository with the shape of #148's deep repository: a long history of incompressible data
    and deleted files — every commit adds `size_kb` KiB of random bytes and removes the previous one."""
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    for i in range(commits):
        (path / "current.dat").write_bytes(os.urandom(size_kb * 1024))
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", f"c{i}", env=IDENTITY)
        if i:
            (path / f"old-{i - 1}.dat").unlink(missing_ok=True)
            _git(path, "add", "-A")
            _git(path, "commit", "-q", "-m", f"rm{i}", env=IDENTITY)
        (path / f"old-{i}.dat").write_bytes(f"content {i}\n".encode())
    return path


def measure_docker(repo: Path, image: str) -> None:
    """The whole `docker run` for `repo`: client start, exchange mount, the entrypoint's clone.
    The image must exist locally (`--pull never`, as at runtime). Failures are reported, not raised."""
    if not shutil.which("docker"):
        print("  docker CLI not on PATH — skipping the docker run measurement")
        return
    ex = sandbox.prepare_exchange("measure-docker", str(repo))
    try:
        cfg = replace(sandbox.SandboxConfig.for_run(), image=image)  # the image named on the command line
        argv = sandbox.render_docker_cmd(cfg, "measure-docker", ["true"], ex, {}, None)
        _, p = timed(
            f"docker run ({image}, end to end)",
            lambda: subprocess.run(argv, capture_output=True, check=False, timeout=600),
        )
        if p.returncode != 0:
            print(f"  docker run exited {p.returncode}: {p.stderr.decode(errors='replace').strip()}")
    except Exception as e:  # noqa: BLE001 - a measurement tool reports, it does not crash
        print(f"  docker run failed: {e}")
    finally:
        sandbox.discard_exchange(ex, str(repo))


def measure_k8s(ex: sandbox.Exchange) -> None:
    """The Kubernetes phases of the exchange: pod create, pod start (schedule + image + container)
    and the transfer upload — timed through the same client functions the runtime uses. Needs the
    configured cluster (kubeconfig + `FABRIKANT_K8S_*`, e.g. a kind/k3d cluster); without one the
    phase is skipped."""
    try:
        settings = K8sSettings.from_env().with_proxy_ip()
        image = sandbox.SandboxConfig.for_run().image
    except (SettingsError, ValueError, OSError) as e:
        print(f"  k8s pod phases skipped: no usable cluster configuration ({e})")
        return
    req = PodRequest(
        session_id="measure-k8s",
        image=image,
        ref=ex.ref,
        cmd=(),
        env_keys=(),
        in_bundle=str(ex.in_bundle),
        out_dir=str(ex.out_dir),
    )
    name = pod_name(req.session_id)
    with tempfile.TemporaryDirectory(prefix="fabrikant-measure-k8s-") as tmp:
        try:
            kube = cluster.cluster_client(settings, tmp)
        except Exception as e:  # noqa: BLE001 - a measurement tool reports, it does not crash
            print(f"  k8s pod phases skipped: cluster not reachable ({e})")
            return
        archive = Path(tmp) / "input.tar"
        timed("k8s input archive (transfer payload)", lambda: client.build_input(req, b"", archive))
        try:
            # the client's own predicate and extract command: the pod behaves as in a real execution
            timed(
                "k8s create_pod",
                lambda: kube.create_pod(manifests.execution_pod(settings, req)),
            )
            timed(
                "k8s wait_pod (pod start)",
                lambda: kube.wait_pod(name, client._started, settings.startup_timeout),
            )
            with archive.open("rb") as f:
                timed(
                    "k8s upload (transfer)",
                    lambda: kube.pod(name, manifests.CONTAINER).upload(f, archive.stat().st_size, client._EXTRACT),
                )
        except cluster.ClusterError as e:
            print(f"  k8s pod phases failed: {e}")
        finally:
            kube.delete_pod(name)


def _dir_mb(path: Path) -> float:
    """Total size of the files under `path`, in MiB.

    A file that disappears between listing and `stat()` (e.g. git maintenance removing a lock
    file) is skipped; any other filesystem error propagates.
    """
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except FileNotFoundError:
            continue
    return total / MB


def measure_repo(repo: Path, docker_image: str | None, k8s: bool = False) -> None:
    """Measure every phase of the exchange for `repo` and print the results."""
    print(f"Repository: {repo}  (.git: {_dir_mb(repo / '.git'):.1f} MiB)")

    # 1. The old way: the worktree's full history as one bundle (what #148 replaced).
    with tempfile.TemporaryDirectory(prefix="fabrikant-measure-") as work:
        full = Path(work) / "full.bundle"
        timed("full-history bundle (old way)", lambda: _git(repo, "bundle", "create", "-q", str(full), "HEAD"))
        print(f"  {'full-history bundle size':<40} {_mb(full)}")

        # 2. The exchange now: the state as one parentless commit plus the refs the step needs.
        _, ex = timed("prepare_exchange (shallow, new way)", lambda: sandbox.prepare_exchange("measure", str(repo)))
        try:
            print(f"  {'shallow bundle size':<40} {_mb(ex.in_bundle)}")

            # 3. The Kubernetes transfer payload: the input archive the client streams in.
            req = PodRequest(
                session_id="measure",
                image="",
                ref=ex.ref,
                cmd=(),
                env_keys=(),
                in_bundle=str(ex.in_bundle),
                out_dir=str(ex.out_dir),
            )
            archive = Path(work) / "input.tar"
            timed("k8s input archive (transfer payload)", lambda: client.build_input(req, b"", archive))
            print(f"  {'k8s input archive size':<40} {_mb(archive)}")

            # 4. The container side: init + fetch of the base ref, what the entrypoint does.
            clone = Path(work) / "clone"
            clone.mkdir()

            def fetch() -> str:
                _git(clone, "init", "-q")
                _git(clone, "fetch", "-q", str(ex.in_bundle), f"+{ex.ref}:refs/heads/base")
                return _git(clone, "rev-list", "--count", "refs/heads/base")

            _, commits = timed("container clone + fetch (host)", fetch)
            print(f"  {'commits in the clone':<40} {commits:>9}")

            # 5. With Kubernetes: the pod phases of one execution (create, start, transfer upload).
            if k8s:
                measure_k8s(ex)
        finally:
            sandbox.discard_exchange(ex, str(repo))

    # 6. With Docker: the whole `docker run` (client start, mount, clone inside the container).
    if docker_image:
        measure_docker(repo, docker_image)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure the phases of a sandbox exchange (#148).")
    parser.add_argument("--repo", type=Path, help="measure an existing repository instead of building one")
    parser.add_argument("--commits", type=int, default=40, help="commits of the built repository (default 40)")
    parser.add_argument("--size", type=int, default=128, help="KiB of random data per commit (default 128)")
    parser.add_argument("--docker", metavar="IMAGE", help="also measure a `docker run` with this sandbox image")
    parser.add_argument(
        "--k8s",
        action="store_true",
        help="also measure the Kubernetes pod phases (needs a reachable cluster: kubeconfig + `FABRIKANT_K8S_*`)",
    )
    args = parser.parse_args(argv)

    if args.repo:
        repo = args.repo.resolve()
        if not repo.is_dir():
            parser.error(f"not a directory: {repo}")
        try:
            measure_repo(repo, args.docker, args.k8s)
        except (sandbox.SandboxError, RuntimeError) as e:
            print(f"exchange failed for {repo}: {e}", file=sys.stderr)
            return 1
        return 0
    with tempfile.TemporaryDirectory(prefix="fabrikant-measure-") as tmp:
        measure_repo(build_deep_repo(Path(tmp) / "repo", args.commits, args.size), args.docker, args.k8s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
