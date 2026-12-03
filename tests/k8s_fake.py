"""In-memory stand-in for the Kubernetes cluster that really runs the pods' processes locally.

A "run pod" is a subprocess running ``python -m fabrikant.remote.worker`` with its own home and
exchange directory; ``exec`` runs ``agentctl`` against that directory. A "sandbox pod" is the
sandbox wait script as a subprocess, with the pod's directories below a temporary root.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fabrikant.k8s.broker import SandboxLayout
from fabrikant.k8s.cluster import AlreadyExists, ClusterError, ExecResult, JobState, PodState
from fabrikant.remote import agentctl
from fabrikant.remote.paths import IoPaths

SRC = Path(__file__).resolve().parents[1] / "src"
STUB_DIR = Path(__file__).parent / "sandbox_stub"
_AGENTCTL = list(agentctl.COMMAND)
_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")


def _worker_path() -> str:
    """PATH without directories that offer an agent CLI: the run pod's image has none."""
    return os.pathsep.join(
        d
        for d in os.environ["PATH"].split(os.pathsep)
        if not any((Path(d) / c).exists() for c in ("claude", "copilot"))
    )


def _matches(labels: dict[str, str], selector: str) -> bool:
    return all(labels.get(k) == v for k, v in (term.split("=", 1) for term in selector.split(",")))


class FakeCluster:
    def __init__(self, root: Path, run_worker: bool = True):
        self.root = root
        self.run_worker = run_worker  # False: the pod stays up and never delivers anything
        self.jobs: dict[str, dict[str, Any]] = {}
        self.pods: dict[str, dict[str, Any]] = {}
        self.deleted_jobs: list[str] = []
        self.created_pods: list[dict] = []
        self.layout = SandboxLayout(str(root / "sandbox-pod"))
        self.pod_phase: str | None = None  # force the run pod's phase, e.g. "Pending"
        self.fail_next: dict[str, int] = {}  # method name -> number of ClusterErrors to raise
        self.worker_logs: dict[str, Path] = {}

    def _maybe_fail(self, method: str) -> None:
        if self.fail_next.get(method, 0) > 0:
            self.fail_next[method] -= 1
            raise ClusterError(f"{method}: API unavailable")

    # ------------------------------------------------------------ jobs
    def create_job(self, manifest: dict) -> JobState:
        self._maybe_fail("create_job")
        name = manifest["metadata"]["name"]
        if name in self.jobs:
            raise AlreadyExists(name)
        base = self.root / name
        # A real pod gets a fresh emptyDir volume per Job — the fake reuses the directory of
        # a deleted Job with the same name (e.g. a resume of the same run): clear it first.
        if base.exists():
            shutil.rmtree(base)
        (base / "home").mkdir(parents=True)
        (base / "io").mkdir()
        container = manifest["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e["value"] for e in container["env"]}
        env = {k: v for k, v in env.items() if k.upper() not in _PROXY_NAMES}
        env.update(
            FABRIKANT_HOME=str(base / "home"),
            HOME=str(base / "home"),
            FABRIKANT_WORKTREES=str(base / "home" / "worktrees"),
            FABRIKANT_IO_DIR=str(base / "io"),
            FABRIKANT_WORKER_PUBLISH_INTERVAL="0.1",
            PYTHONPATH=str(SRC),
            PATH=_worker_path(),
        )
        process = None
        if self.run_worker:
            log = base / "worker.log"
            self.worker_logs[name] = log
            process = subprocess.Popen(
                [sys.executable, "-m", "fabrikant.remote.worker"],
                env=env,
                cwd=base,
                stdout=log.open("wb"),
                stderr=subprocess.STDOUT,
            )
        self.jobs[name] = {
            "manifest": manifest,
            "process": process,
            "io": base / "io",
            "env": env,
            "annotations": dict(manifest["metadata"].get("annotations", {})),
            "created": datetime.now(UTC),
        }
        return self.get_job(name)  # type: ignore[return-value]

    def get_job(self, name: str) -> JobState | None:
        self._maybe_fail("get_job")
        job = self.jobs.get(name)
        if job is None:
            return None
        return JobState(name, f"uid-{name}", dict(job["annotations"]), created=job["created"])

    def list_jobs(self, selector: str) -> list[JobState]:
        self._maybe_fail("list_jobs")
        return [
            self.get_job(n)  # type: ignore[misc]
            for n, j in self.jobs.items()
            if _matches(j["manifest"]["metadata"]["labels"], selector)
        ]

    def annotate_job(self, name: str, annotations: dict[str, str]) -> None:
        self.jobs[name]["annotations"].update(annotations)

    def delete_job(self, name: str) -> None:
        job = self.jobs.pop(name, None)
        if job and job["process"] and job["process"].poll() is None:
            job["process"].kill()
            job["process"].wait()
        self.deleted_jobs.append(name)

    # ------------------------------------------------------------ pods
    def job_pod(self, job: str) -> PodState | None:
        if job not in self.jobs:
            return None
        process = self.jobs[job]["process"]
        code = process.poll() if process else None
        phase = self.pod_phase or ("Running" if code is None else "Succeeded" if code == 0 else "Failed")
        return PodState(f"{job}-pod", phase, "" if phase == "Running" else f"phase {phase}")

    def create_pod(self, manifest: dict) -> None:
        self._maybe_fail("create_pod")
        name = manifest["metadata"]["name"]
        self.created_pods.append(manifest)
        shutil.rmtree(self.layout.root, ignore_errors=True)
        for path in self.layout.mounts().values():
            Path(path).mkdir(parents=True, exist_ok=True)
        command = manifest["spec"]["containers"][0]["command"]
        # PATH with the stand-in agent CLIs, nothing else from the host.
        env = {"PATH": f"{STUB_DIR}:{os.environ['PATH']}"}
        process = subprocess.Popen(command, env=env, start_new_session=True)
        self.pods[name] = {"process": process}

    def get_pod(self, name: str) -> PodState | None:
        pod = self.pods.get(name)
        if pod is None:
            return None
        return PodState(name, "Running" if pod["process"].poll() is None else "Failed", "")

    def delete_pod(self, name: str) -> None:
        pod = self.pods.pop(name, None)
        if pod:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pod["process"].pid, 9)
            pod["process"].wait()

    def pod_log(self, name: str, lines: int) -> str:
        log = self.worker_logs.get(name.removesuffix("-pod"))
        return "\n".join(log.read_text().splitlines()[-lines:]) if log and log.is_file() else ""

    def service_ip(self, name: str) -> str:
        return "10.0.0.1"

    # ------------------------------------------------------------ exec
    def exec(self, pod: str, container: str, argv: list[str], stdin: bytes = b"") -> ExecResult:
        self._maybe_fail("exec")
        if argv[: len(_AGENTCTL)] == _AGENTCTL:
            job = self.jobs.get(pod.removesuffix("-pod"))
            if job is None:
                raise ClusterError(f"no pod {pod}")
            out = io.StringIO()
            code = agentctl.run(argv[len(_AGENTCTL) :], IoPaths(job["io"]), io.BytesIO(stdin), out)
            return ExecResult(code, out.getvalue().encode())
        if pod not in self.pods:
            raise ClusterError(f"no pod {pod}")
        p = subprocess.run(argv, input=stdin, capture_output=True, check=False)
        return ExecResult(p.returncode, p.stdout, p.stderr.decode(errors="replace"))

    def close(self) -> None:
        for name in list(self.pods):
            self.delete_pod(name)
        for name in list(self.jobs):
            self.delete_job(name)
