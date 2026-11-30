"""The server's side of sandboxed commands: one pod per request of the run pod (ADR 0073).

The sandbox pod has no credentials and no route to the run pod; the server carries the request
(command, environment, worktree bundle, stdin) there and the output and result bundle back.
Nothing here blocks: :meth:`SandboxBroker.tick` advances every request by one step.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from .. import sandbox
from ..remote import relay
from ..remote.paths import IoPaths
from ..secrets import scrub_text
from .cluster import AlreadyExists, Cluster, ClusterError, JobState
from .manifests import SANDBOX_CONTAINER, sandbox_pod
from .settings import RunnerSettings
from .transfer import AgentChannel, SandboxChannel

log = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 64 * 1024 * 1024
OUTPUT_CHUNK_BYTES = 192 * 1024  # read per stream and poll
# A session is given up after this many consecutive failed steps that also span the time window
# (the API may be briefly unavailable).
MAX_CONSECUTIVE_ERRORS = 5
ERROR_WINDOW_S = 60.0
# A run executes its steps one after another: more than a few pods at once, or this many in total,
# means the run pod is misbehaving.
MAX_ACTIVE_SANDBOXES = 4
MAX_SANDBOXES_PER_RUN = 500
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_STREAMS = ("stdout", "stderr")


@dataclass(frozen=True)
class SandboxLayout:
    """Directories of a sandbox pod (emptyDir volumes); tests move them below a temporary root."""

    root: str = ""

    @property
    def io(self) -> str:
        return f"{self.root}/io"

    @property
    def in_dir(self) -> str:
        return f"{self.root}/in"

    @property
    def out(self) -> str:
        return f"{self.root}/out"

    @property
    def work(self) -> str:
        return f"{self.root}{sandbox.WORK_DIR}"

    def mounts(self) -> dict[str, str]:
        home = sandbox.SANDBOX_ENV_OVERRIDES["HOME"]
        return {
            "io": self.io,
            "in": self.in_dir,
            "out": self.out,
            "work": self.work,
            "tmp": f"{self.root}/tmp",  # nosec B108 - emptyDir of the sandbox pod
            "home": f"{self.root}{home}",
        }


def command_script(request: relay.SandboxRequest, layout: SandboxLayout) -> str:
    """``cmd.sh``: load the environment, then run the same entrypoint as the Docker sandbox."""
    entrypoint = sandbox.entrypoint_script(layout.work, f"{layout.in_dir}/base.bundle", layout.out)
    helpers = f"{layout.work}/{relay.HELPERS_SUBDIR}"
    command = [arg.replace(relay.HELPERS_DIR, helpers) for arg in request.command]
    argv = ["sh", "-c", entrypoint, "fabrikant-sandbox", request.ref, *command]
    return f". {shlex.quote(layout.io)}/env\nexec {shlex.join(argv)}\n"


def env_file(env: dict[str, str]) -> str:
    """Shell assignments for the pod's environment; names that are not shell identifiers are dropped."""
    return "".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items() if _ENV_NAME_RE.match(k))


class SandboxFailed(ClusterError):
    """The sandbox cannot produce a result; retrying would not help."""


class _Stage(StrEnum):
    NEW = "new"
    CREATED = "created"
    RUNNING = "running"
    FAILED = "failed"  # the run pod does not know yet
    DONE = "done"


@dataclass
class _Session:
    name: str  # pod name
    stage: _Stage = _Stage.NEW
    request: relay.SandboxRequest | None = None
    files: dict[str, bytes] = field(default_factory=dict)
    offsets: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_STREAMS, 0))
    deadline: float = 0.0
    errors: int = 0
    first_error: float = 0.0
    failure: str = ""


class SandboxBroker:
    """Sandbox pods of one run."""

    def __init__(
        self,
        cluster: Cluster,
        settings: RunnerSettings,
        run_id: str,
        job: JobState,
        worker: AgentChannel,
        proxy_url: str,
        layout: SandboxLayout | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cluster = cluster
        self.settings = settings
        self.run_id = run_id
        self.job = job
        self.worker = worker
        self.proxy_url = proxy_url
        self.layout = layout or SandboxLayout()
        self.clock = clock
        self._sessions: dict[str, _Session] = {}

    def tick(self, pending: tuple[relay.PendingSandbox, ...]) -> None:
        """Advance every request the run pod reports."""
        for item in pending:
            relay.request_dir(IoPaths(Path()), item.session)  # the name comes from the pod: reject unsafe ones
            digest = hashlib.sha256(f"{self.run_id}/{item.session}".encode()).hexdigest()[:20]
            session = self._sessions.setdefault(item.session, _Session(f"fab-sbx-{digest}"))
            if session.stage is _Stage.DONE:
                continue
            if item.cancelled:
                self._end(session)
            elif session.stage is _Stage.FAILED:
                self._report(item.session, session)
            else:
                self._step(item, session)

    def _step(self, item: relay.PendingSandbox, session: _Session) -> None:
        try:
            self._advance(item, session)
            session.errors = 0
        except SandboxFailed as e:
            self._fail(item.session, session, str(e))
        except ClusterError as e:
            log.warning("sandbox %s of run %s: %s", item.session, self.run_id, e)
            if not session.errors:
                session.first_error = self.clock()
            session.errors += 1
            if session.errors >= MAX_CONSECUTIVE_ERRORS and self.clock() - session.first_error >= ERROR_WINDOW_S:
                self._fail(item.session, session, str(e))

    def close(self) -> None:
        """Delete every sandbox pod that may still exist."""
        for session in self._sessions.values():
            if session.stage in (_Stage.CREATED, _Stage.RUNNING):
                self._end(session)

    def _delete_pod(self, session: _Session) -> None:
        if session.stage in (_Stage.CREATED, _Stage.RUNNING):
            try:
                self.cluster.delete_pod(session.name)
            except ClusterError as e:  # the Job's owner reference removes it later
                log.warning("cannot delete sandbox pod %s: %s", session.name, e)

    def _end(self, session: _Session) -> None:
        self._delete_pod(session)
        session.stage = _Stage.DONE
        session.files.clear()

    def _advance(self, item: relay.PendingSandbox, session: _Session) -> None:
        if session.stage is _Stage.NEW:
            if item.ready:
                if reason := self._over_limit():
                    self._fail(item.session, session, reason)
                else:
                    self._create(item.session, session)
        elif session.stage is _Stage.CREATED:
            self._start(session)
        else:
            self._collect(item.session, session)

    def _create(self, name: str, session: _Session) -> None:
        directory = f"sandbox/{name}"
        if self.worker.has(f"{directory}/{relay.RESPONSE_DIR}/exit"):
            session.stage = _Stage.DONE  # answered before a server restart: do not run it again
            return
        session.request = relay.SandboxRequest.from_json(self.worker.get(f"{directory}/{relay.REQUEST_NAME}").decode())
        wanted = [relay.BUNDLE_NAME, relay.STDIN_NAME]
        if session.request.has_helpers:
            wanted.append(relay.HELPERS_NAME)
        session.files = {f: self.worker.get(f"{directory}/{f}") for f in wanted}
        manifest = sandbox_pod(
            self.settings,
            session.name,
            self.run_id,
            (self.job.name, self.job.uid),
            self.proxy_url,
            self.layout.io,
            self.layout.work,
            self.layout.mounts(),
        )
        with contextlib.suppress(AlreadyExists):  # an earlier attempt, or before a server restart
            self.cluster.create_pod(manifest)
        session.stage = _Stage.CREATED
        session.deadline = self.clock() + self.settings.startup_timeout_seconds

    def _over_limit(self) -> str:
        active = sum(s.stage in (_Stage.CREATED, _Stage.RUNNING) for s in self._sessions.values())
        if active < MAX_ACTIVE_SANDBOXES and len(self._sessions) <= MAX_SANDBOXES_PER_RUN:
            return ""
        return f"the run asks for too many sandbox pods ({len(self._sessions)}, {active} active)"

    def _channel(self, session: _Session) -> SandboxChannel:
        return SandboxChannel(self.cluster, session.name, SANDBOX_CONTAINER)

    def _start(self, session: _Session) -> None:
        pod = self.cluster.get_pod(session.name)
        if pod is None or pod.ended:
            raise SandboxFailed(f"sandbox pod ended before it started: {pod.reason if pod else 'gone'}")
        if pod.phase != "Running":
            if self.clock() > session.deadline:
                raise SandboxFailed(f"sandbox pod did not start in time: {pod.reason or pod.phase}")
            return
        request = session.request
        assert request is not None
        channel, layout = self._channel(session), self.layout
        if channel.size(f"{layout.io}/start") >= 0:  # started before a server restart
            session.files.clear()
            session.stage = _Stage.RUNNING
            return
        channel.put(f"{layout.in_dir}/base.bundle", session.files[relay.BUNDLE_NAME])
        channel.put(f"{layout.io}/stdin", session.files[relay.STDIN_NAME])
        channel.put(f"{layout.io}/env", env_file(dict(request.env)).encode())
        channel.put(f"{layout.io}/cmd.sh", command_script(request, layout).encode())
        if request.has_helpers:
            archive = f"{layout.io}/{relay.HELPERS_NAME}"
            channel.put(archive, session.files[relay.HELPERS_NAME])
            script = 'mkdir -p "$1" && tar -xzf "$2" -C "$1"'
            channel.check(["sh", "-c", script, "helpers", f"{layout.work}/{relay.HELPERS_SUBDIR}", archive])
        channel.check(["sh", "-c", ': >"$1"', "start", f"{layout.io}/start"])
        session.files.clear()
        session.stage = _Stage.RUNNING

    def _collect(self, name: str, session: _Session) -> None:
        channel, layout = self._channel(session), self.layout
        pod = self.cluster.get_pod(session.name)
        if pod is None or pod.ended:
            raise SandboxFailed(f"sandbox pod ended unexpectedly: {pod.reason if pod else 'gone'}")
        exit_code = channel.read_from(f"{layout.io}/exit", 0, 16)  # before the output: nothing is missed
        complete = True
        for stream in _STREAMS:
            data = channel.read_from(f"{layout.io}/{stream}", session.offsets[stream], OUTPUT_CHUNK_BYTES)
            if data:
                self.worker.write(f"sandbox/{name}/{relay.RESPONSE_DIR}/{stream}", session.offsets[stream], data)
                session.offsets[stream] += len(data)
            complete = complete and len(data) < OUTPUT_CHUNK_BYTES
            if session.offsets[stream] > MAX_OUTPUT_BYTES:
                raise SandboxFailed(f"sandbox {stream} exceeds {MAX_OUTPUT_BYTES} bytes")
        if not exit_code.endswith(b"\n") or not complete:
            return
        self._send_result(name, channel)
        self.worker.write(f"sandbox/{name}/{relay.RESPONSE_DIR}/exit", 0, exit_code)
        self._end(session)

    def _send_result(self, name: str, channel: SandboxChannel) -> None:
        path = f"{self.layout.out}/{sandbox.RESULT_BUNDLE_NAME}"
        size = channel.size(path)
        if size < 0:
            return
        if size > sandbox.MAX_BUNDLE_BYTES:
            raise SandboxFailed(f"sandbox result bundle too large: {size} bytes")
        target = f"sandbox/{name}/{relay.RESPONSE_DIR}/{sandbox.RESULT_BUNDLE_NAME}"
        for offset in range(0, max(size, 1), OUTPUT_CHUNK_BYTES):
            self.worker.write(target, offset, channel.read_from(path, offset, OUTPUT_CHUNK_BYTES))

    def _fail(self, name: str, session: _Session, reason: str) -> None:
        """Report an infrastructure failure to the run as a sandbox that could not exchange its result."""
        self._delete_pod(session)
        session.stage = _Stage.FAILED
        session.failure = reason
        session.files.clear()
        self._report(name, session)

    def _report(self, name: str, session: _Session) -> None:
        """Tell the run pod about the failure; tried again on the next tick until it arrives."""
        response = f"sandbox/{name}/{relay.RESPONSE_DIR}"
        message = f"sandbox pod: {scrub_text(session.failure)}\n".encode()
        try:
            self.worker.write(f"{response}/stderr", session.offsets["stderr"], message)
            self.worker.write(f"{response}/exit", 0, f"{sandbox.EX_EXCHANGE}\n".encode())
        except ClusterError as e:
            log.warning("cannot report the sandbox failure of run %s: %s", self.run_id, e)
            return
        session.stage = _Stage.DONE
