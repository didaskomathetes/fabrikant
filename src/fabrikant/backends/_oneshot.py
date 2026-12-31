"""OneShotCliBackend: shared one-shot CLI mechanics for CLI adapters.

Bundles what `claude_code`, `codex` and `copilot` need identically:
session registry, `Popen` (prompt via stdin, own process group), the
`poll` liveness/staleness loop and `killpg` cancel. Adapters (subclasses)
only define the differences:

  - `name`            class attribute (backend identifier)
  - `_cli()`          binary name for `health()` (looked up where the session runs)
  - `_build_cmd()`    argv WITHOUT prompt (prompt goes via stdin)
  - `_parse(out, err, rc)` → {status, text, tokens, cost, tools}

A `failed` result additionally carries `exit_code` and `stderr_tail` (the last
`STDERR_TAIL_CHARS` characters of stderr): `_parse` truncates its `text` to the beginning, but on
a crash (CLI crash banner, Python traceback) the cause is at the end. A failed result also carries
`sandbox_not_started: True` only when the execution's optional `not_started()` capability, read
before `finish()`, proves out of band that the runtime never started the command (#1016) and the
result's exit code is `EX_UNAVAILABLE`; command output and other exit codes are never trusted for it.

Optional hooks: `_env()` (additional process env), `_env_drop()` (server-wide names to
keep out of it), `_sid_prefix()`,
`_stale_after()` (the step's `stale_after`; ≤ 0 disables the staleness check).
`extra_env` (set by the agent step, e.g. the GitHub identity) overlays
the process env of all adapters.

The prompt is always written as BYTES (no `text=True`) — uniform
across all adapters; `poll` decodes stdout/stderr.

From the spawn on, stdout/stderr are drained by a daemon thread (`_PipeDrain`).
If they were read only after the process ended, large output (e.g. copilot JSONL)
would fill the pipe buffer (~64 KiB), the CLI would block on
writing and discard the rest on shutdown (copilot:
`Timed out dispose: PromptMode.stdout`) — including the final `result` event.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict, cast

from .. import cancellation, egress, procs, sandbox
from ..agentenv import build_agent_env
from ..billing import Billing
from ..execution.port import (
    DIAGNOSTICS_MARKER,
    EX_UNAVAILABLE,
    Execution,
    ExecutionRequest,
    SalvageableExecution,
)
from ..execution.registry import KUBERNETES_RUNTIME, configured_runtime, runtime_for
from ..failures import ENVIRONMENT_EXIT_CODES, github_auth_excerpt, is_strong_github_auth_failure
from ..i18n import t
from ..runmodel import FailureKind
from ..secrets import _redact
from ..tokens import TokenCounts

# Tail of stderr carried by a `failed` result — large enough for a crash banner including
# stack (Bun panic, Python traceback), small enough for run record and run log.
STDERR_TAIL_CHARS = 4000
# Tail of stdout carried alongside: on a hang/timeout the CLI's last JSONL events are
# the evidence that used to be discarded unflushed with the drain buffer (#427).
STDOUT_TAIL_CHARS = 4000
# Bounded, redacted evidence of a GitHub auth failure kept on a tool call (so the agent step can tell that a
# deliverable never landed even when the final answer looks successful, #534).
AUTH_OUTPUT_TAIL_CHARS = 500
# Seconds to wait for a killed process's pipes to reach EOF when refreshing the partial
# snapshot in `cancel()` — a grandchild holding the pipe must not stall the cancel.
_CANCEL_DRAIN_JOIN_S = 2.0
# Best-effort takeover of a timed-out sandbox session: signal only the agent, let the entrypoint
# export the result bundle and wait for the client to deliver it — all bounded.
# The limit is generous: the entrypoint needs up to about 3 s to stop the agent, and staging, bundling and
# copying out (on Kubernetes through the API server) grow with the change. It is only used up when the
# result does not come back.
SALVAGE_TIMEOUT_S = 60.0
STOP_AGENT_TIMEOUT_S = 5.0
# When stop_agent fails with an error, a client that finished on its own may still deliver its result:
# wait this short while (within the salvage deadline) before discarding, enough to copy a usual bundle out.
# A stop that only timed out may still have signalled the agent, so the client gets the whole takeover limit.
_SALVAGE_STOP_SETTLE_S = 3.0
# Tick of the takeover waits (client exit, sandbox finish, bounded calls); cancellation is read at the
# normal polling rate of the run store, not on every tick.
_WAIT_POLL_S = 0.05
_SALVAGE_METHODS = ("stop_agent", "finish_sandbox", "finish_host")
log = logging.getLogger(__name__)
TOOL_ARG_MAX = 300  # characters per tool argument value in the trace
# Minimum effective staleness window for backends that can be silent while working
# (a long tool execution, a slow first token): claude_code/opencode_cli opt into it.
SILENT_TOOL_STALE_FLOOR_S = 1800
# Stable exception name the Kubernetes runtime client writes on stderr when the exec session/pod was lost.
_EXEC_LOST_MARKER = "ClusterExecLost"


class PartialOutput(TypedDict, total=False):
    """What a one-shot session has printed so far, plus liveness and execution diagnostics."""

    stdout_tail: str
    stderr_tail: str
    idle_s: float
    output_bytes: int
    execution_diagnostics: str


class _SalvageCanceled(Exception):
    """A cancel request arrived before the host apply: discard the exchange instead of applying it."""


@dataclass(frozen=True)
class _StopResult:
    """Outcome of stopping the sandbox agent: warning reason (None on success) and whether it timed out."""

    warning: str | None
    timed_out: bool = False


@dataclass(frozen=True)
class _BoundedResult:
    """Outcome of a bounded call whose wait may end early on a cancel request."""

    finished: bool
    value: Any = None
    error: BaseException | None = None
    canceled: bool = False


def _pod_diagnostics_from_stderr(err: str) -> str:
    """The pod-diagnostics block the Kubernetes client appended to stderr, or "".

    Read from the *untruncated* stderr: in the bounded `stderr_tail` the marker and
    the status summary (OOMKilled/restartCount) can fall outside the tail when the
    pod-log part is long, and re-querying the pod after the client deleted it would
    only add misleading `… unavailable` lines (ADR 0081)."""
    # The last occurrence: the client appends after the CLI's own output, which may quote the marker.
    idx = err.rfind(DIAGNOSTICS_MARKER)
    return err[idx + len(DIAGNOSTICS_MARKER) :].strip("\n") if idx >= 0 else ""


def cap_tool_arg(value: object) -> object:
    """Cap long string values of a tool argument (the trace is for orientation, not for payloads)."""
    if isinstance(value, str) and len(value) > TOOL_ARG_MAX:
        return value[:TOOL_ARG_MAX] + "…"
    return value


def csv_arg(value: object) -> str:
    """Step value (list or comma-separated string) → comma-separated string for a CLI flag."""
    if isinstance(value, list | tuple):
        return ",".join(str(v).strip() for v in value if str(v).strip())
    text = str(value or "").strip()
    # Only separators (" , ") count as empty; otherwise unchanged — commas may sit inside a rule.
    return text if text.strip(", ") else ""


def _tail(text: str, limit: int = STDERR_TAIL_CHARS) -> str:
    """Last `limit` characters of `text`, starting at a line boundary (if there is one in the excerpt)."""
    text = text.rstrip()
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    newline = cut.find("\n")
    return cut[newline + 1 :] if newline != -1 else cut


def _decoded(data: object) -> str:
    """A drained stream as decoded text (bytes from real pipes, str from test fakes)."""
    if isinstance(data, bytes):
        return data.decode(errors="replace")
    return data if isinstance(data, str) else ""


def _without_diagnostics(err: str) -> str:
    """The CLI's own stderr: drop the pod-diagnostics block the Kubernetes client appended, if any."""
    return err.rsplit(DIAGNOSTICS_MARKER, 1)[0] if _pod_diagnostics_from_stderr(err) else err


def auth_output_tail(output: object) -> str:
    """Bounded, redacted part of tool output that shows a GitHub auth failure; ``""`` when it reports none.

    Only auth failures are retained on tool calls, so the trace dicts stay unchanged for ordinary output."""
    if output is None:
        return ""
    # Redacted before the cut: half a secret at the edge would no longer be recognized.
    return github_auth_excerpt(_redact(output if isinstance(output, str) else str(output)), AUTH_OUTPUT_TAIL_CHARS)


class _PipeDrain:
    """Reads a process's stdout/stderr in the background,
    so the CLI never blocks on a full pipe buffer.

    The streams are read incrementally (one reader thread per stream) instead of
    via `communicate()`, so a snapshot of what the process has printed *so far* —
    tails, last-activity time, byte count — is available while it still runs: on a
    hang or timeout that partial output is the only evidence (issue #427), and the
    time since the last byte is the liveness signal for staleness. Processes without
    readable `stdout`/`stderr` attributes (test fakes) fall back to `communicate()`.

    Only the snapshot tails are bounded. Both streams are retained in full until the
    session ends, deliberately: `_parse` needs the whole stdout, and the error and
    diagnostics detection read the whole stderr (as `communicate()` did)."""

    def __init__(self, proc: subprocess.Popen, output=None):
        self._output = output
        self._lock = threading.Lock()
        self._out = bytearray()
        self._err = bytearray()
        self._fallback: tuple = (b"", b"")
        self._used_fallback = False
        self._error: BaseException | None = None
        self._last_activity = time.monotonic()
        self._output_bytes = 0
        self._thread = threading.Thread(target=self._run, args=(proc,), daemon=True)
        self._thread.start()

    @property
    def last_activity(self) -> float:
        """`time.monotonic()` of the last byte read on either stream (spawn time until the first byte)."""
        with self._lock:
            return self._last_activity

    @property
    def output_bytes(self) -> int:
        """Total bytes read on both streams so far."""
        with self._lock:
            return self._output_bytes

    def _append(self, err: bool, chunk: bytes) -> None:
        if self._output is not None:
            self._output.feed("stderr" if err else "stdout", chunk)
        with self._lock:
            (self._err if err else self._out).extend(chunk)
            self._last_activity = time.monotonic()
            self._output_bytes += len(chunk)

    def flush_output(self) -> None:
        """Flush the live-output sink (end, timeout, cancel) if one is attached."""
        if self._output is not None:
            self._output.flush()

    def _read_stream(self, stream, err: bool) -> None:
        read1 = getattr(stream, "read1", stream.read)
        try:
            while chunk := read1(65536):
                self._append(err, chunk)
        except BaseException as e:  # noqa: BLE001 — re-raised by `result()`
            # Without this the thread would die alone and truncated output would pass as complete.
            self._error = e
        finally:
            # communicate() closed the pipes after EOF; do the same so the
            # process's pipe ends are released promptly.
            close = getattr(stream, "close", None)
            if callable(close):
                close()

    def _run(self, proc: subprocess.Popen) -> None:
        try:
            out_stream, err_stream = getattr(proc, "stdout", None), getattr(proc, "stderr", None)
            if out_stream is None or err_stream is None:
                self._used_fallback = True
                self._fallback = proc.communicate()
                out_b, err_b = self._fallback
                if out_b:
                    self._append(False, out_b if isinstance(out_b, bytes) else str(out_b).encode())
                if err_b:
                    self._append(True, err_b if isinstance(err_b, bytes) else str(err_b).encode())
                return
            readers = [
                threading.Thread(target=self._read_stream, args=(out_stream, False), daemon=True),
                threading.Thread(target=self._read_stream, args=(err_stream, True), daemon=True),
            ]
            for reader in readers:
                reader.start()
            for reader in readers:
                reader.join()
            proc.wait()
        except BaseException as e:  # noqa: BLE001 — re-raise in the caller thread
            self._error = e
        finally:
            self.flush_output()

    def snapshot(self) -> PartialOutput:
        """Partial output so far: tails of both streams plus liveness (`idle_s`, `output_bytes`).

        Safe to call while the process runs; the tails are bounded to
        :data:`STDOUT_TAIL_CHARS`/`:data:`STDERR_TAIL_CHARS`."""
        with self._lock:
            # Slice the bounded tail inside the lock: copying the whole buffer on
            # every poll would grow with the session's total output.
            out = bytes(self._out[-STDOUT_TAIL_CHARS * 4 :])
            err = bytes(self._err[-STDERR_TAIL_CHARS * 4 :])
            idle_s = time.monotonic() - self._last_activity
            total = self._output_bytes
        return {
            "stdout_tail": _tail(out.decode(errors="replace"), STDOUT_TAIL_CHARS),
            "stderr_tail": _tail(err.decode(errors="replace"), STDERR_TAIL_CHARS),
            "idle_s": round(idle_s, 1),
            "output_bytes": total,
        }

    def stderr_text(self) -> str:
        """The full stderr read so far (untruncated — for the pod-diagnostics marker check)."""
        with self._lock:
            return bytes(self._err).decode(errors="replace")

    def stdout_text(self) -> str:
        """The full stdout read so far (untruncated — for the incremental parse in `poll`)."""
        with self._lock:
            return bytes(self._out).decode(errors="replace")

    def join(self, timeout: float | None = None) -> bool:
        """Wait `timeout` s for the drain thread; True when it finished."""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def result(self) -> tuple:
        """Waits for EOF on both streams → `(stdout, stderr)`."""
        self._thread.join()
        if self._error is not None:
            raise self._error
        if self._used_fallback:
            return self._fallback
        with self._lock:
            return bytes(self._out), bytes(self._err)


class OneShotCliBackend:
    """Base for one-shot CLI adapters (one subprocess per task, runs to completion)."""

    name = "oneshot"

    def __init__(self, endpoint: str = "", model: str = "", stale_after: int = 900):
        # endpoint is irrelevant for CLI adapters (interface compatibility with the port).
        self.model = model
        self.stale_after = stale_after
        self.extra_env: dict[str, str] = {}
        # Host refs an isolated result may descend from besides the base (#581; set by the agent step).
        self.result_refs: tuple[str, ...] = ()
        # Whether a retryable result rejection restarts the session (#595; the agent step clears it for a
        # step whose agent acts on GitHub: a fresh session would repeat its pushes and replies).
        self.retry_rejected_result = True
        # Egress profile of an isolated session (`sandbox.EGRESS_AGENT`; the chat copilot sets `EGRESS_CHAT`).
        self.egress = sandbox.EGRESS_AGENT
        self._sessions: dict[str, dict] = {}

    # ------------------------------------------------------------------ Hooks
    def _cli(self) -> str:
        raise NotImplementedError

    def _build_cmd(self) -> list[str]:
        raise NotImplementedError

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        raise NotImplementedError

    def _parse_partial(self, out: str, err: str) -> dict:
        """Cumulative-so-far view of a still-running session: `{text, tokens, cost, tools,
        tool_calls, ...}` from the output printed so far, in the same cumulative shape
        `_parse` returns at the end (so per-poll deltas stay monotonic).

        `poll` exposes it while running, so live consumers (agent-step metrics: tool
        calls, token deltas, time-to-first-token) see progress instead of only the
        terminal result. The default (adapters without a streamable format) sees
        nothing until the end."""
        return {}

    # Keys of a `_parse_partial` result that `poll` may expose while running.
    _LIVE_PARTIAL_KEYS = (
        "text",
        "tokens",
        "cost",
        "tools",
        "tool_calls",
        "premium_requests",
        "step_finishes",
        "model_calls",
    )

    # Re-parse bound for the live view: small outputs are re-parsed whenever they grew;
    # beyond `_LIVE_REPARSE_FREE_BYTES` only once the output grew by `_LIVE_REPARSE_GROWTH`
    # since the last parse. Geometric growth keeps the total parse work linear in the
    # session output (re-parsing on every poll would be quadratic); the live view lags by
    # at most that growth, the terminal result is always parsed in full.
    _LIVE_REPARSE_FREE_BYTES = 64 * 1024
    _LIVE_REPARSE_GROWTH = 1.25

    def _live_partial(self, s: dict) -> dict:
        """The session's cumulative-so-far view (see `_parse_partial`), cached per output size.

        Re-parses only when new output arrived and, for large outputs, grew enough
        (see `_LIVE_REPARSE_GROWTH`); a partial parse must never fail the poll, so any
        error yields the empty view."""
        drain = cast("_PipeDrain | None", s.get("drain"))
        if drain is None:
            return {}
        try:
            nbytes = drain.output_bytes
            last = s.get("_live_partial_bytes")
            if isinstance(s.get("_live_partial"), dict) and isinstance(last, int):
                reparse_due = nbytes <= self._LIVE_REPARSE_FREE_BYTES or nbytes >= last * self._LIVE_REPARSE_GROWTH
                if last == nbytes or not reparse_due:
                    return dict(s["_live_partial"])
            parsed = self._parse_partial(drain.stdout_text(), drain.stderr_text())
        except Exception:  # noqa: BLE001 - a partial view must never break the poll loop
            return {}
        filtered = {k: parsed[k] for k in self._LIVE_PARTIAL_KEYS if k in parsed} if isinstance(parsed, dict) else {}
        s["_live_partial_bytes"] = nbytes
        s["_live_partial"] = filtered
        return dict(filtered)

    def billing(self) -> Billing:
        """Billing kind derived from the passed auth (``fabrikant.billing``); default: not derivable."""
        return Billing.UNKNOWN

    def _env(self) -> dict | None:
        """Additional env variables for the subprocess (overlay on the agent env allowlist,
        ADR 0050). The base `os.environ` is NOT part of it — the allowlist (`agentenv`)
        provides the base."""
        return None

    def _env_drop(self) -> Callable[[str], bool] | None:
        """Names to keep out of the server-wide part of the agent env (``build_agent_env(drop=…)``), even when
        ``FABRIKANT_AGENT_ENV_EXTRA`` lists them; None = keep the allowlist as is. ``_env()`` and
        ``extra_env`` are laid over afterwards and are not affected."""
        return None

    def _sid_prefix(self) -> str:
        return f"{self.name}-"

    # Minimum effective staleness window (s); 0 = the step's `stale_after` verbatim.
    # Backends that can be silent while working (long tool executions, slow first
    # token — claude_code/opencode_cli, which previously opted out entirely) raise it
    # to :data:`SILENT_TOOL_STALE_FLOOR_S` so a merely silent-but-working session is
    # not killed and restarted into the same long silent step.
    _stale_after_min = 0

    def _stale_after(self) -> int | None:
        """Byte-level staleness bound (s without output = stalled, ADR 0081); None disables it.

        Every one-shot backend uses it — including opencode/claude_code (#466): a model that
        is merely slow but keeps printing is never stale, only a silent session is, and that
        fails `retryable` so the agent step restarts it. An operator who wants no staleness
        check at all sets the step's `stale_after` to 0 (explicit opt-out, not a backend default);
        a larger `stale_after` (above the longest expected silent tool/first token) extends the
        window, and backends with `_stale_after_min` never go below that floor."""
        if self.stale_after <= 0:
            return None
        return max(self.stale_after, self._stale_after_min)

    def stale_window(self) -> int | None:
        """The effective staleness window (s) `poll` applies, floor included; None when disabled."""
        return self._stale_after()

    @staticmethod
    def _execution_diagnostics(execution: Execution | None) -> str:
        """Best-effort execution diagnostics (pod status) captured before the execution ends.

        Optional port extension (ADR 0081): runtimes that can report why their sandbox ended
        implement `diagnostics()` on the execution; others (host, Docker) simply have none.
        Never raises — diagnostics must not fail the step they diagnose."""
        fn = getattr(execution, "diagnostics", None)
        if not callable(fn):
            return ""
        try:
            return str(fn() or "")
        except Exception:  # noqa: BLE001 - best effort, see docstring
            return ""

    @staticmethod
    def _execution_not_started(execution: Execution | None) -> bool:
        """Whether the runtime proved the command never started (#1016).

        Optional port extension read before `finish()` removes the exchange; a missing capability,
        `False` or any error counts as may have started (uncertain status must never trigger a
        restart with a GitHub identity). Never inferred from output the command could forge."""
        fn = getattr(execution, "not_started", None)
        if not callable(fn):
            return False
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001 - best effort, see docstring
            return False

    def _egress_host(self) -> str:
        """The host the session's model calls go to, for the egress refusal hint (``403 Filtered``): "" when
        the backend does not know one — the hint then names only the setting that controls the allowlist.
        Adapters whose API host is not on the built-in allowlist override it."""
        return ""

    # ------------------------------------------------------------- Mechanics
    def health(self) -> bool:
        return self._cli_problem() is None

    def diagnose(self) -> str | None:
        return self._cli_problem()

    def unhealthy_kind(self) -> FailureKind:
        return FailureKind.ENVIRONMENT  # unhealthy here means: CLI missing, or the sandbox runtime misconfigured

    def health_verified(self) -> bool:
        """Can :meth:`health` actually see the CLI? False under an isolated runtime, which takes the CLI
        from its image and cannot look into it before a session runs: there ``health()`` is True unchecked.
        Used by the connection test (Settings → Test) so it does not report an unchecked CLI as available."""
        try:
            return runtime_for(sandbox.sandbox_enabled()).has_program(self._cli()) is not None
        except sandbox.SandboxError:
            return True  # health() already reports this misconfiguration

    def _cli_problem(self) -> str | None:
        """Why the CLI cannot be started where the session will run, or None.

        Asked through the sandbox runtime port (ADR 0075): on the host the server's PATH decides; an
        isolated runtime takes the CLI from its image, which it cannot look into before the session runs
        (no requirement on the server's PATH; a CLI missing there fails the session in `poll`)."""
        cli = self._cli()
        try:
            runtime = runtime_for(sandbox.sandbox_enabled())
        except sandbox.SandboxError as e:
            return f"{self.name}: {e}"
        if runtime.has_program(cli) is False:
            return t("backends._oneshot.backend_cli_not_in_path", v1=self.name, cli=cli)
        return None

    def create_task(self, workdir: str, title: str, permissions: list | None = None) -> str:
        sid = f"{self._sid_prefix()}{uuid.uuid4().hex[:12]}"
        self._sessions[sid] = {"proc": None, "workdir": workdir, "started": time.time()}
        return sid

    def send_prompt(self, session_id: str, prompt: str, directory: str) -> None:
        s = self._sessions[session_id]
        if s["proc"] is not None:
            raise RuntimeError(t("backends._oneshot.one_shot_backend_exactly_one", v1=self.name))
        kwargs: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "start_new_session": True,  # own process group — cancel() can kill the group
        }
        env = build_agent_env({**(self._env() or {}), **self.extra_env}, drop=self._env_drop())
        # Sandbox runtime port (ADR 0075): on the host directly in `directory`, or isolated (ADR 0054) in a
        # hardened container or pod; the worktree state goes in via git bundle and the result comes back
        # in poll() (no mount of the worktree).
        runtime = runtime_for(sandbox.sandbox_enabled())
        extra_refs: tuple[str, ...] = ()
        if runtime.isolated:
            # Like sandboxed shell steps: the repo's own diff-based checks (`git merge-base origin/main HEAD`)
            # and agent hooks need the default branch in the clone.
            sandbox.reject_escaping_symlinks(directory)  # before git follows the path to a worktree
            extra_refs = sandbox.default_branch_refs(directory)
        request = ExecutionRequest(
            session_id=session_id,
            cmd=tuple(self._build_cmd()),
            workdir=directory,
            env=env,
            egress=self.egress,
            extra_refs=extra_refs,
            result_refs=self.result_refs,
        )
        execution = runtime.start(request)
        kwargs.update(cwd=execution.cwd, env=execution.env)
        try:
            proc = subprocess.Popen(execution.argv, **kwargs)
        except OSError:
            execution.discard()
            raise
        s["execution"] = execution  # poll() finishes it, cancel() discards it
        s["isolated"] = runtime.isolated
        procs.track(proc)  # Server end terminates the group too (own session: no Ctrl+C)
        if proc.stdin is None:  # pragma: no cover — stdin=PIPE, type safety only
            raise RuntimeError(t("backends._oneshot.popen_without_stdin", v1=self.name))
        proc.stdin.write(prompt.encode())
        proc.stdin.close()
        # stdin is closed (EOF for the CLI). Set to None so poll()'s
        # proc.communicate() does not try to flush the closed stream again
        # (otherwise: ValueError: flush of closed file).
        proc.stdin = None
        s["proc"] = proc
        s["drain"] = _PipeDrain(proc, s.get("output"))

    def set_output_sink(self, session_id: str, output) -> None:
        """Attach a live-output sink (``feed(stream, bytes)`` / ``flush()``) to a session before it starts."""
        s = self._sessions.get(session_id)
        if s is not None:
            s["output"] = output

    def _flush_output(self, s: dict) -> None:
        """Flush a session's live output sink once (idempotent)."""
        drain = s.get("drain")
        if drain is not None and callable(getattr(drain, "flush_output", None)):
            drain.flush_output()
            return
        output = s.get("output")
        if output is not None:
            output.flush()

    def poll(self, session_id: str, directory: str) -> dict:
        """→ {status: running|done|failed, text, tokens, cost, tools}

        Liveness/staleness is here; the terminal evaluation (done/failed,
        text, tokens, cost) is delegated to `_parse`. A failed result from an
        execution that proved out of band that the command never started also
        carries `sandbox_not_started: True` (#1016), read before `finish()`
        removes the exchange — never inferred from command output or exit code
        alone.
        """
        s = self._sessions[session_id]
        proc = s["proc"]
        base = {"tokens": TokenCounts().as_poll(), "cost": 0.0, "tools": []}
        if proc is None:
            return {**base, "status": "running", "text": ""}
        rc = proc.poll()
        if rc is None:
            return self._poll_running(s, session_id, directory, base)
        return self._poll_finished(s, proc, rc, base)

    @staticmethod
    def _idle_seconds(s: dict) -> float:
        """Seconds since the drain last saw a byte (session age as fallback for fakes without one)."""
        drain = s.get("drain")
        if drain:
            return time.monotonic() - drain.last_activity
        return time.time() - s["started"]

    def _poll_running(self, s: dict, session_id: str, directory: str, base: dict) -> dict:
        """A still-running session: expose live progress, or fail it once stale."""
        stale = self._stale_after()
        if stale is not None:
            # Liveness is byte-level (#427): idle = time since the drain last saw a
            # byte on stdout/stderr, not the session's total age — a CLI that keeps
            # printing (tool calls, reasoning) is alive however long it runs, a
            # silent one is stalled however young.
            idle = self._idle_seconds(s)
            if idle > stale:
                return self._stale_failure(s, session_id, directory, base, idle)
        # Running: expose the cumulative-so-far text/tools/tokens (see
        # `_parse_partial`) so live metrics and progress see the session
        # work, not only its terminal result.
        live = self._live_partial(s)
        return {**base, **live, "status": "running", "text": str(live.get("text") or "")}

    def _stale_failure(self, s: dict, session_id: str, directory: str, base: dict, idle: float) -> dict:
        """The failed result for a session that went silent past `stale_after`.

        Leaves the session running for the caller: the agent step either restarts the session (cancel
        and discard as before) or ends the step, which salvages a sandbox session's work (#1077); chat
        calls cancel it before returning."""
        drain = s.get("drain")
        partial = drain.snapshot() if drain else self._empty_partial(idle)
        # `retryable`: a hanging CLI is transient — a fresh session heals it (agent step retry, ADR 0035).
        # Keep the live tokens/tools counted so far (not the live text — the failure text below names the cause).
        live = {k: v for k, v in self._live_partial(s).items() if k != "text"}
        return {
            **base,
            **live,
            "status": "failed",
            "retryable": True,
            "stale": True,
            "text": t("backends._oneshot.inactive_for_s_no_activity", v1=self.name, v2=int(idle)),
            **partial,
        }

    def _poll_finished(self, s: dict, proc: object, rc: int, base: dict) -> dict:
        procs.untrack(cast(subprocess.Popen, proc))
        drain = s.get("drain") or _PipeDrain(cast(subprocess.Popen, proc), s.get("output"))
        out_b, err_b = drain.result()
        self._flush_output(s)
        out, err = _decoded(out_b), _decoded(err_b)
        execution: Execution | None = s.pop("execution", None)
        not_started = self._execution_not_started(execution)
        partial = self._partial_with_diagnostics(execution, err, rc, drain.snapshot())
        if execution is not None:
            # Take over the execution's result into the worktree — also on exit ≠ 0 (like an agent on the
            # host whose changes remain after an error). As before the port, a missing result is not an
            # error of its own here: the agent's exit code and output decide.
            failed = self._finish_execution(s, execution, rc, err, base, partial, not_started)
            if failed is not None:
                return failed
        if s.get("isolated") and rc in ENVIRONMENT_EXIT_CODES:
            return self._environment_exit_failure(s, rc, err, base, partial, not_started)
        parsed = self._annotate_refusal(self._parse(out, _without_diagnostics(err), rc))
        if parsed.get("status") == "failed":
            parsed = {**parsed, **{k: v for k, v in partial.items() if v}}
        return self._with_exit(parsed, rc, err, sandbox_not_started=not_started)

    def _partial_with_diagnostics(
        self, execution: Execution | None, err: str, rc: int, partial: PartialOutput
    ) -> PartialOutput:
        """Capture pod/execution diagnostics before finish() discards the sandbox (ADR 0081).

        The Kubernetes client usually already wrote them to stderr before deleting its pod —
        extract them from the *untruncated* stderr into the separate diagnostics key, so the
        status summary survives even when the bounded `stderr_tail` cuts it off; only when the
        client wrote none do we ask the still-live execution (a second read of a deleted pod
        would only add misleading `… unavailable` lines)."""
        if rc == 0:
            return partial
        diagnostics = _pod_diagnostics_from_stderr(err) or (
            self._execution_diagnostics(execution) if execution is not None else ""
        )
        if not diagnostics:
            return partial
        return {**partial, "execution_diagnostics": diagnostics}

    def _finish_execution(
        self,
        s: dict,
        execution: Execution,
        rc: int,
        err: str,
        base: dict,
        partial: PartialOutput,
        not_started: bool,
    ) -> dict | None:
        """Take over the execution's result; None when it succeeded (continue with parse)."""
        try:
            execution.finish()
        except sandbox.SandboxError as e:
            return self._sandbox_failed(s, e, rc, err, base, partial, not_started)
        return None

    def _sandbox_failed(
        self,
        s: dict,
        e: sandbox.SandboxError,
        rc: int,
        err: str,
        base: dict,
        partial: PartialOutput,
        not_started: bool,
    ) -> dict:
        """The failed result for a sandbox whose result could not be taken over."""
        # The failed session still consumed tokens — merge the cumulative live view
        # (tokens/cost/tools, as the idle path does) so the run record does not book a session
        # that burned tokens as zero (the `_parse` below never runs on this path, and the
        # agent-step carry would accumulate zeros).
        live = {k: v for k, v in self._live_partial(s).items() if k != "text"}
        res = {
            **base,
            **live,
            "status": "failed",
            "text": f"{self.name}: Sandbox — {e}",
            **partial,
        }
        if isinstance(e, sandbox.SandboxResultRejected):
            res["result_rejected"] = True  # the cause; the CLI's exit code says nothing about it
            if e.retryable:
                res = self._rejected_retry(res)
        return self._with_exit(res, rc, err, sandbox_not_started=not_started)

    def _rejected_retry(self, res: dict) -> dict:
        """Mark a retryable result rejection retryable, or fail it as outcome when restarts are withheld."""
        if self.retry_rejected_result:
            # e.g. a history rewrite: a fresh session from the same base can heal it (ADR 0035)
            return {**res, "retryable": True}
        # #595: the agent acted on GitHub; a restart would redo that — fail as an outcome.
        text = res["text"] + " — " + t("backends._oneshot.result_rejected_not_restarted")
        return {**res, "text": text, "failure_kind": FailureKind.OUTCOME.value}

    def _environment_exit_failure(
        self, s: dict, rc: int, err: str, base: dict, partial: PartialOutput, not_started: bool
    ) -> dict:
        """The failed result when the execution's shell could not start the CLI (exit 126/127)."""
        # The shell in the execution could not start the CLI (`health` cannot check an isolated image).
        text = t("backends._oneshot.cli_not_started", v1=self.name, cli=self._cli(), code=rc, var=sandbox.IMAGE_VAR)
        # Same as the SandboxError path: keep the tokens consumed before the CLI died.
        live = {k: v for k, v in self._live_partial(s).items() if k != "text"}
        failure = {
            **base,
            **live,
            "status": "failed",
            "text": text,
            "failure_kind": FailureKind.ENVIRONMENT.value,
            **partial,
        }
        return self._with_exit(failure, rc, err, sandbox_not_started=not_started)

    @staticmethod
    def _empty_partial(idle: float) -> PartialOutput:
        """An empty snapshot for a session without a drain (injected fake proc)."""
        return {"stdout_tail": "", "stderr_tail": "", "idle_s": round(float(idle), 1), "output_bytes": 0}

    @staticmethod
    def _with_exit(res: dict, returncode: int, err: str, *, sandbox_not_started: bool = False) -> dict:
        """Add `exit_code` and `stderr_tail` to a `failed` result (module docstring); a `done` result keeps a
        `stderr_tail` only when stderr reports a GitHub auth failure (#534).

        A failed result with exit code :data:`EX_UNAVAILABLE` and the execution's out-of-band never-started
        proof becomes `sandbox_not_started` (#1016); other exit codes or statuses never do.
        Exit :data:`EX_UNAVAILABLE` whose stderr names a lost exec session (``ClusterExecLost``) becomes
        `sandbox_lost`, so the summary reports the lost sandbox before the agent's own output."""
        if sandbox_not_started and res.get("status") == "failed" and returncode == EX_UNAVAILABLE:
            res = {**res, "sandbox_not_started": True}
        if res.get("status") == "failed":
            res = {**res, "exit_code": returncode, "stderr_tail": _tail(err)}
            if returncode == EX_UNAVAILABLE and _EXEC_LOST_MARKER in err:
                res = {**res, "sandbox_lost": True}
        if res.get("status") == "done" and is_strong_github_auth_failure(err):
            return {**res, "stderr_tail": github_auth_excerpt(_redact(err), STDERR_TAIL_CHARS)}
        return res

    def _annotate_refusal(self, res: dict) -> dict:
        """A failed result whose text shows a proxy refusal gets the hint it needs
        (:func:`fabrikant.egress.proxy_refusal_hint`): the host (when the backend knows one,
        :meth:`_egress_host`) and the setting that controls the allowlist of the session's egress profile
        (:attr:`egress`) in the configured runtime. The one annotation point of every one-shot CLI — the
        adapters keep their `_parse` plain."""
        if res.get("status") != "failed":
            return res
        text = str(res.get("text") or "")
        annotated = egress.annotate_proxy_refusal(
            text,
            self._egress_host(),
            egress.profile_for(self.egress),
            kubernetes=configured_runtime() == KUBERNETES_RUNTIME,
        )
        return {**res, "text": annotated} if annotated != text else res

    def transcript(self, session_id: str, directory: str) -> list[dict]:
        """One-shot CLIs have no retrievable dialog → empty.

        The final output is in `poll()`'s `text`; `_step_agent_backend`
        emits it into the run log (`agent final: …`) and the session-log
        DB (message event)."""
        return []

    def partial_output(self, session_id: str) -> PartialOutput:
        """What the session printed before it ended/was cancelled (issue #427).

        The drain's live snapshot when available, otherwise the snapshot `cancel()`
        stashed. Empty dicts/strings mean the CLI printed nothing — that absence is
        itself the evidence (a silent hang)."""
        s = self._sessions.get(session_id)
        if not s:
            return {}
        drain = s.get("drain")
        snap: PartialOutput = (
            drain.snapshot() if drain is not None else cast(PartialOutput, dict(s.get("partial") or {}))
        )
        if not snap.get("output_bytes") and s.get("partial"):
            stored = s["partial"]
            snap = cast(PartialOutput, {**stored, **{k: v for k, v in snap.items() if v}})
        # Pod/execution diagnostics captured by cancel() before the discard (ADR 0081) are
        # not part of the drain snapshot — always carry them along.
        if stored_diag := (s.get("partial") or {}).get("execution_diagnostics"):
            snap["execution_diagnostics"] = stored_diag
        return snap

    @staticmethod
    def _wait_until(
        done: Callable[[], bool],
        deadline: float,
        cancel_requested: Callable[[], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> bool:
        """Wait until ``done()`` is true or ``deadline`` passes; True when a cancel request ended it.

        ``cancel_requested`` is read at the normal cancellation polling rate; ``sleep`` waits between
        checks, bounded by the poll tick and the remaining time before ``deadline``."""
        next_cancel_check = time.monotonic() + _WAIT_POLL_S
        while not done() and time.monotonic() < deadline:
            now = time.monotonic()
            if cancel_requested is not None and now >= next_cancel_check:
                if cancel_requested():
                    return True
                next_cancel_check = now + cancellation.POLL_INTERVAL_S
            sleep(min(_WAIT_POLL_S, max(0.0, deadline - now)))
        return False

    @classmethod
    def _bounded_call(
        cls,
        fn: Callable[[], Any],
        timeout: float,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> _BoundedResult:
        """Run ``fn`` in a daemon thread and wait at most ``timeout``.

        A cancel request observed while waiting ends the wait early (``canceled=True``); the store is
        read at the normal cancellation polling rate."""
        values: list[Any] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                values.append(fn())
            except BaseException as e:  # noqa: BLE001 - handed back to the bounded caller
                errors.append(e)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        canceled = cls._wait_until(
            lambda: not worker.is_alive(),
            time.monotonic() + max(0.0, timeout),
            cancel_requested,
            sleep=worker.join,
        )
        if canceled:
            return _BoundedResult(finished=False, canceled=True)
        if worker.is_alive():
            return _BoundedResult(finished=False)
        if errors:
            return _BoundedResult(finished=True, error=errors[0])
        return _BoundedResult(finished=True, value=values[0] if values else None)

    @staticmethod
    def _is_salvageable(execution: Execution | None) -> bool:
        """Whether the isolated execution offers the whole takeover capability (all three methods)."""
        if execution is None or not isinstance(execution, SalvageableExecution):
            return False
        return all(callable(getattr(execution, name, None)) for name in _SALVAGE_METHODS)

    @classmethod
    def _stop_sandbox_agent(
        cls,
        execution: SalvageableExecution,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> _StopResult:
        """Signal the sandbox entrypoint to stop the agent, bounded; warning reason or None.

        An error raised at or after the stop limit is how the adapters report their own timeout, so it
        counts as a timeout too. Raises ``_SalvageCanceled`` when a cancel request ends the wait."""
        started = time.monotonic()
        result = cls._bounded_call(
            lambda: execution.stop_agent(STOP_AGENT_TIMEOUT_S), STOP_AGENT_TIMEOUT_S, cancel_requested
        )
        if result.canceled:
            raise _SalvageCanceled
        timed_out = not result.finished or (
            result.error is not None and time.monotonic() - started >= STOP_AGENT_TIMEOUT_S
        )
        if timed_out:
            return _StopResult(t("backends._oneshot.sandbox_stop_agent_timeout"), timed_out=True)
        if result.error is not None:
            return _StopResult(t("backends._oneshot.sandbox_stop_agent_failed", error=result.error))
        return _StopResult(None)

    @classmethod
    def _salvage_stop_and_wait(
        cls,
        execution: SalvageableExecution,
        proc: object,
        deadline: float,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> str | None:
        """Stop the sandbox agent unless the client already finished, then wait for the client.

        A client that exited on its own has its result ready: skip ``stop_agent`` and take it over.
        When stopping fails with an error, wait briefly within the salvage deadline for a client that
        exits anyway; after a stop that timed out the client gets the whole salvage deadline. A cancel
        request during the stop or wait ends it at once by raising ``_SalvageCanceled``. Returns the
        warning reason, or None when the client delivered its result."""
        if proc is None:
            return cls._stop_sandbox_agent(execution, cancel_requested).warning
        client = cast(subprocess.Popen, proc)
        if client.poll() is not None:
            return None
        stop = cls._stop_sandbox_agent(execution, cancel_requested)
        wait_until = deadline
        if stop.warning is not None and not stop.timed_out:
            wait_until = min(deadline, time.monotonic() + _SALVAGE_STOP_SETTLE_S)
        if cls._wait_until(lambda: client.poll() is not None, wait_until, cancel_requested):
            raise _SalvageCanceled
        if client.poll() is None:
            return stop.warning or t("backends._oneshot.sandbox_result_timeout")
        return None

    @classmethod
    def _salvage_finish(
        cls,
        execution: SalvageableExecution,
        timeout: float,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> str | None:
        """Take over the exported result: bound only stopping the sandbox/copying the bundle out.

        The host's check and apply (``finish_host``) run without a time limit once the sandbox part
        (``finish_sandbox``) succeeded, so a started apply is never abandoned halfway (which would
        race the fallback discard). A cancel request seen while waiting for or before the host apply
        discards the exchange instead (raises ``_SalvageCanceled``). Warning reason or None on success."""
        result = cls._bounded_call(execution.finish_sandbox, timeout, cancel_requested)
        if result.canceled:
            raise _SalvageCanceled
        if not result.finished:
            return t("backends._oneshot.sandbox_result_timeout")
        if result.error is not None:
            return str(result.error)
        if not result.value:
            return t("backends._oneshot.sandbox_result_missing")
        if cancel_requested is not None and cancel_requested():
            raise _SalvageCanceled
        try:
            execution.finish_host()
        except Exception as e:  # noqa: BLE001 - best effort takeover: reason goes to the run log
            return str(e)
        return None

    @classmethod
    def _salvage_discard(cls, execution: Execution, proc: object, drain: object) -> None:
        """Fallback after failed salvage: kill the client, stop the sandbox, discard the exchange."""
        if proc is not None:
            if cast(subprocess.Popen, proc).poll() is None:
                procs.kill_group(cast(subprocess.Popen, proc))
            procs.untrack(cast(subprocess.Popen, proc))
        if drain is not None:
            cast("_PipeDrain", drain).join(timeout=_CANCEL_DRAIN_JOIN_S)
        result = cls._bounded_call(execution.discard, STOP_AGENT_TIMEOUT_S)
        if not result.finished:
            log.warning(t("backends._oneshot.sandbox_discard_timeout"))
        elif result.error is not None:
            log.warning(t("backends._oneshot.sandbox_discard_failed", error=result.error))

    @classmethod
    def _salvage_diagnostics(cls, execution: Execution, drain: object) -> str:
        """Pod/execution diagnostics captured before the sandbox is discarded (ADR 0081)."""
        stderr_text = getattr(drain, "stderr_text", None) if drain is not None else None
        full_err = str(stderr_text() or "") if callable(stderr_text) else ""
        return _pod_diagnostics_from_stderr(full_err) or cls._execution_diagnostics(execution)

    @classmethod
    def _salvage_cleanup(
        cls,
        session: dict,
        execution: Execution,
        proc: object,
        drain: object,
        failure: str | None,
        canceled: bool,
        diagnostics: str,
    ) -> None:
        """Discard a failed/canceled takeover or untrack the delivered client; keep the diagnostics."""
        if failure is not None or canceled:
            cls._salvage_discard(execution, proc, drain)
        elif proc is not None:
            procs.untrack(cast(subprocess.Popen, proc))
        if drain is not None:
            cast("_PipeDrain", drain).flush_output()
            session["partial"] = cast("_PipeDrain", drain).snapshot()
        if diagnostics:
            session["partial"] = {**(session.get("partial") or {}), "execution_diagnostics": diagnostics}

    @classmethod
    def _salvage_takeover(
        cls,
        session: dict,
        execution: Execution,
        proc: object,
        drain: object,
        cancel_requested: Callable[[], bool] | None,
    ) -> str | None:
        """Stop the agent, take over its result and clean up; unexpected errors still discard."""
        discarded = False
        try:
            if drain is not None:
                session["partial"] = cast("_PipeDrain", drain).snapshot()
            deadline = time.monotonic() + SALVAGE_TIMEOUT_S
            salvage = cast(SalvageableExecution, execution)
            failure: str | None = None
            canceled = False
            try:
                failure = cls._salvage_stop_and_wait(salvage, proc, deadline, cancel_requested)
            except _SalvageCanceled:
                canceled = True
            diagnostics = cls._salvage_diagnostics(execution, drain)
            if failure is None and not canceled:
                try:
                    failure = cls._salvage_finish(salvage, deadline - time.monotonic(), cancel_requested)
                except _SalvageCanceled:
                    canceled = True
            discarded = failure is not None or canceled
            cls._salvage_cleanup(session, execution, proc, drain, failure, canceled, diagnostics)
            return failure
        except BaseException:
            if not discarded:
                cls._salvage_discard(execution, proc, drain)
            raise

    def salvage_timeout(
        self,
        session_id: str,
        directory: str,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> str | None:
        """On a step timeout, stop only the sandbox agent and take over its work (best effort).

        Unlike :meth:`cancel` (a cancelled run or a session restarted within the step, which discards
        the exchange), an isolated agent session has its entrypoint stop the agent and its process
        tree, export the result bundle as after a normal end, and the result is taken over with the
        regular checks before the container or pod is removed. A cancel request seen during the stop
        or wait or before ``finish_host`` discards the exchange without applying it. Returns a warning
        line for the run log when the work could not be taken over (failures or timeouts end as
        before: discarded)."""
        s = self._sessions.get(session_id)
        if not s:
            return None
        execution: Execution | None = s.get("execution")
        if not s.get("isolated") or execution is None or not self._is_salvageable(execution):
            self.cancel(session_id, directory)
            return None
        # From here poll() must no longer take over the result.
        s.pop("execution", None)
        return self._salvage_takeover(s, execution, s.get("proc"), s.get("drain"), cancel_requested)

    def cancel(self, session_id: str, directory: str) -> None:
        s = self._sessions.get(session_id)
        if not s:
            return
        # First: poll() must no longer take over the result of a cancelled run.
        execution: Execution | None = s.pop("execution", None)
        # Flush before the kill (#427): snapshot what the CLI printed so far —
        # after the kill/discarding the buffer is gone for good.
        drain = s.get("drain")
        if drain is not None:
            s["partial"] = drain.snapshot()
        proc = s["proc"]
        if proc is not None and proc.poll() is None:
            procs.kill_group(proc)
            procs.untrack(proc)
        if drain is not None and drain.join(timeout=_CANCEL_DRAIN_JOIN_S):
            # EOF after the kill: refresh so bytes printed during shutdown are kept too.
            s["partial"] = drain.snapshot()
        self._flush_output(s)
        # Capture pod/execution diagnostics before discard deletes the pod (ADR 0081, #466):
        # OOMKilled/restart status is gone with it. The client may already
        # have written them to stderr (cancel after a failed poll — the pod is gone by now):
        # read them from the untruncated stderr (the tail can cut the marker/summary off)
        # and only ask the still-live execution when the client wrote none.
        full_err = drain.stderr_text() if drain is not None and callable(getattr(drain, "stderr_text", None)) else ""
        diagnostics = _pod_diagnostics_from_stderr(full_err) or self._execution_diagnostics(execution)
        if execution is not None:
            # killpg only terminates the runtime's client process — the container or pod keeps running
            # until the execution is discarded through its own runtime.
            execution.discard()
        if diagnostics:
            s["partial"] = {**(s.get("partial") or {}), "execution_diagnostics": diagnostics}
