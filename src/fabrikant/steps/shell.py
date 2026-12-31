"""Step: shell (sh -c, cwd, env, timeout, variable substitution, secret redaction).

NEVER substitute untrusted values (e.g. LLM output, issue title/body) inline into `cmd`
— quotes/backticks/newlines in the value break the shell semantics
(silent no-op via `if` guard, command substitution). Pass them instead via `env:`
as an environment variable and reference them in the command as "$VAR":

    env:
      criteria: "{acceptance_criteria}"
    cmd: 'if [ -n "$criteria" ]; then …; fi'

The mixed pattern (inline placeholders in cmd that collide with `env:` keys of the same
step) is rejected fail-fast (ok: False) — a warning alone
would be ignorable, the substitution would run anyway.

Trust policy: trusted values (issue_number, run_id, config flags)
may stand inline in `cmd` — even if the same step sets `env:` for untrusted
values, as long as the placeholders do not collide with `env:` keys
(guard). Everything from LLM/issue context belongs in `env:` (ADR 0008).

Timeout: `timeout` (default 600 s). The command runs in its own process group
(`procs.run_group`): on expiry the whole process tree dies, not just `sh`; afterwards
`subprocess.TimeoutExpired` propagates (is caught by the engine). The engine records the
timeout with the step's declared `failure_kind` — status stays `timeout` (ADR 0101, proposed).

Verdict: an output line `::fabrikant-verdict::<word>` (`runmodel.verdict_line`) reports the domain
result of the step (e.g. `fail` of an audit, the step itself stays green). It is removed from output and
summary and lands as `verdict` in the step record; the UI shows it as a badge.
With `done_marker: true` (opt-in, shell steps only), a stdout line `::fabrikant-done::` (exit 0 only)
ends the run successfully after this step — the remaining steps are skipped (gate without work).
Without the key the line is ordinary output (not removed, no effect): output of tests, linters or
echoed PR text must not be able to skip later gates.
Lines `::fabrikant-warning::<text>` (stdout or stderr, also on exit ≠ 0) appear as ⚠ in the
run log and as `WARNING: <text>` at the end of the output — for problems that don't fail the step.
Issue lines `::fabrikant-issue::<url or #N>` (stdout only — unlike warnings, stderr markers are not
honoured) are metadata like the verdict line: out of output/summary; the references join the run's
`created_issues` variable, which the tier gate lists (a tier-gate sign-off shows what the run produced;
step gates keep their step-intent text). Always honoured like the warning marker — only trusted output
may carry them, since a whole marker line in echoed foreign text would register a fake issue in the
sign-off text (same caveat as `done_marker` above).

Failure class (ADR 0035): exit 126/127 → `environment`. Scripts can report their class
themselves (sysexits.h): exit 75 (EX_TEMPFAIL) → `transient`, 78 (EX_CONFIG) →
`environment`. Other exit codes cannot be interpreted by the shell; the spec names the
class for them via `failure_kind` (e.g. `outcome` for a test step), otherwise `unknown`.
A step that hits its `timeout` keeps the declared class as well (default `unknown`,
ADR 0101, proposed).

Identity (ADR 0010): `github_identity: dev|reviewer` makes `gh` (and `git` with `gh` as credential helper)
run as that role, like the agent step. Without it the step keeps the project env.

Every shell step's env carries `FABRIKANT_RUN_ID` (this run's id, unless the step's own `env:`
sets it) — e.g. `pr-status.py review-check` matches the review marker of this run against it.

Sandbox (ADR 0054): `sandboxed: true` runs the command in the agent container when `FABRIKANT_SANDBOX`
is on — for steps that execute repo code (lint, tests). The container gets the scrubbed agent env
(ADR 0050) plus the step's `env:` and, with `github_identity`, only that role's token; file changes
come back through the checked bundle exchange. Without `FABRIKANT_SANDBOX` the step runs on the host.
"""

from __future__ import annotations

import logging
import os
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .. import cancellation, config, egress, hosting, pushpolicy, sandbox, step_artifacts
from ..agentenv import build_agent_env
from ..context import _PLACEHOLDER_RE, _cap, _substitute, step_workdir
from ..envvars import RUN_ID_ENV
from ..excerpt import cap_output, failure_reason
from ..execution.port import ExecutionRequest
from ..execution.registry import runtime_for
from ..execution.runner import run as run_execution
from ..failures import classify_exit_code, failed, is_signal_exit, parse_kind
from ..gitops import (
    GH_CLI_TOKEN_VAR,
    GH_IDENTITY_VAR,
    GH_TOKEN_ENV,
    IDENTITY_ENV_VARS,
    cleared_tokens,
    identity_env,
    process_env,
    token_expiry_problem,
)
from ..hosting.gitlab import TOKEN_ENV as GITLAB_TOKEN_ENV
from ..i18n import t
from ..live_output import LiveOutput
from ..runmodel import (
    FailureKind,
    register_created_issues,
    split_done,
    split_issues,
    split_verdict,
    split_warnings,
)
from ..secrets import _redact, register_secret
from ..spec_sources import resolve_helper_paths, resolve_script_references
from ..step_progress import (
    CURRENT_STEP_CTX,
    DEFAULT_REPORT_LOG_PATH,
    REPORT_LOG_KEY,
    STEP_PROGRESS_KIND,
    ReportLogSource,
    StepProgressSampler,
)

_logger = logging.getLogger(__name__)
SANDBOXED_KEY = "sandboxed"  # step key (bool): run the command in the agent container (ADR 0054)
STALE_AFTER_KEY = "stale_after"  # step key (seconds): end a silent, CPU-idle shell step (issue #675)
_TOKEN_VARS = (GH_CLI_TOKEN_VAR, GH_TOKEN_ENV["dev"], GITLAB_TOKEN_ENV)  # only the role token goes into the container
_TAIL_LINES = 8  # output lines the summary is taken from


def run_shell(cmd: str, workdir: str, env: dict, timeout: int) -> subprocess.CompletedProcess:
    """`sh -c cmd` in the workdir (stdout/stderr captured separately); TimeoutExpired propagates."""
    return subprocess.run(["sh", "-c", cmd], cwd=workdir, env=env, capture_output=True, text=True, timeout=timeout)


def container_env(identity_env: dict[str, str] | None, step_env: dict[str, str]) -> dict[str, str]:
    """Env in the container: agent allowlist + the code-host role token (if any) + provider selection + the step's `env:`.

    Code-host token variables never come from the allowlist (`FABRIKANT_AGENT_ENV_EXTRA` could name one):
    a step without `github_identity` gets no token of either host unless its own `env:` sets one. An
    identity on GitHub contributes ``GH_TOKEN``/``GITHUB_TOKEN``; on GitLab it contributes
    ``FABRIKANT_GITLAB_TOKEN``. The identity marker and token-file location are never chosen by `env:`
    either: fabrikant's derived identity (or its absence) wins (#594)."""
    tokens = {k: v for k, v in (identity_env or {}).items() if k in _TOKEN_VARS and v}
    if (identity := (identity_env or {}).get(GH_IDENTITY_VAR)) is not None:
        tokens[GH_IDENTITY_VAR] = identity  # not masked, not a secret: tells an isolated runtime which token to refresh
    inherited = {k: v for k, v in build_agent_env().items() if k not in cleared_tokens() and k not in IDENTITY_ENV_VARS}
    step = {k: v for k, v in step_env.items() if k not in IDENTITY_ENV_VARS}
    return {**inherited, **hosting.subprocess_env(), **tokens, **step}


def _mask_tokens(identity_env: dict[str, str] | None) -> None:
    """Mask the role token (GitHub or GitLab): a rotated or project-file token is not in the startup snapshot."""
    for name in _TOKEN_VARS:
        register_secret((identity_env or {}).get(name, ""))


def run_id_env(ctx: dict) -> dict[str, str]:
    """`{RUN_ID_ENV: run_id}` for this run, or empty when no run id is known (ADR 0094).

    Shell steps and agent steps both carry it, so helpers they call (`pr-status.py post-review`)
    stamp their markers with this run's id — `review-check` matches by it."""
    run_id = str(ctx.get("run_id") or "").strip()
    return {RUN_ID_ENV: run_id} if run_id else {}


def _build_env(ctx: dict, env_step: dict, identity_env: dict[str, str] | None, sandboxed: bool) -> dict[str, str]:
    """Build the host or sandbox environment with the selected GitHub identity."""
    step_vals = {**run_id_env(ctx), **{str(k): _substitute(str(v), ctx) for k, v in env_step.items()}}
    if sandboxed:
        return container_env(identity_env, step_vals)
    policy = pushpolicy.subprocess_env()  # `python -m fabrikant.push` enforces it (ADR proposal 0078)
    return {**process_env(), **hosting.subprocess_env(), **policy, **(identity_env or {}), **step_vals}


def _execute(
    cmd: str,
    workdir: str,
    env: dict[str, str],
    timeout: int,
    sandboxed: bool,
    helpers: list[str],
    cancel=None,
    progress=None,
    output=None,
):
    """Execute the command through the sandbox runtime port (ADR 0075): isolated through the ADR 0054 exchange
    (`sandbox.run_shell`), otherwise on the host in the worktree. Sandbox errors, timeouts and cancellation
    propagate."""
    session_id = f"shell-{uuid.uuid4().hex[:12]}"
    if sandboxed:
        options = {}
        if cancel is not None:
            options["cancel"] = cancel
        if progress is not None:
            options["progress"] = progress
        if output is not None:
            options["output"] = output
        return sandbox.run_shell(session_id, cmd, workdir, env, timeout, tuple(helpers), **options)
    request = ExecutionRequest(session_id=session_id, cmd=("sh", "-c", cmd), workdir=workdir, env=env, shell_step=True)
    options = {}
    if cancel is not None:
        options["cancel"] = cancel
    if progress is not None:
        options["progress"] = progress
    if output is not None:
        options["output"] = output
    return run_execution(runtime_for(isolated=False), request, timeout, **options)


def _report_log_source(step: dict, workdir: str) -> ReportLogSource | None:
    """Structured test-progress source for an explicitly opted-in shell step (``report_log``)."""
    raw = step.get(REPORT_LOG_KEY, False)
    if raw is False:
        return None
    if raw is True:
        raw = DEFAULT_REPORT_LOG_PATH
    if not isinstance(raw, str) or not raw.strip():
        _logger.warning("%s", t("steps.shell.report_log_invalid_path", key=REPORT_LOG_KEY, path=raw))
        return None
    raw = raw.strip()
    if "\x00" in raw or "\\" in raw:
        _logger.warning("%s", t("steps.shell.report_log_outside_worktree", key=REPORT_LOG_KEY, path=raw))
        return None
    target = Path(raw)
    if not target.is_absolute():
        # A bare file name lives in the session directory (issue #674); other relative paths are workdir-relative.
        target = Path(workdir) / (Path(config.HARNESS_DIR) / target if len(target.parts) == 1 else target)
    real_wd = os.path.realpath(workdir)
    real_target = os.path.realpath(target)
    if real_target == real_wd or os.path.commonpath((real_wd, real_target)) != real_wd:
        _logger.warning("%s", t("steps.shell.report_log_outside_worktree", key=REPORT_LOG_KEY, path=raw))
        return None
    return ReportLogSource(target)


def _progress_sampler(ctx: dict, step: dict, emit, *, sandboxed: bool = False) -> StepProgressSampler | None:
    """The step's progress sampler when configured and an observability event emitter is available.

    A sandboxed step runs in a container whose file writes never reach the host worktree, so its
    ``report_log`` is ignored with a warning instead of reading a stale file on the host."""
    if sandboxed and step.get(REPORT_LOG_KEY, False) is not False:
        emit(f"  ⚠ {t('steps.shell.report_log_sandbox_unsupported', key=REPORT_LOG_KEY)}")
    stale_after = step.get(STALE_AFTER_KEY)
    event_emit = getattr(emit, "event", None)
    interval = config.configured_step_progress_interval()
    if stale_after is not None:
        stale_float = float(stale_after)
        interval = min(interval, stale_float / 4) if interval > 0 else max(0.01, stale_float / 4)
    if interval <= 0:
        return None
    step_name = str(ctx.get(CURRENT_STEP_CTX) or step.get("name") or "")

    def emit_progress(attributes: dict) -> None:
        if callable(event_emit):
            event_emit(STEP_PROGRESS_KIND, attributes, step=step_name)

    def warn_cpu_unknown() -> None:
        emit(f"  ⚠ {t('steps.shell.stale_after_cpu_unavailable')}")

    report_source = None if sandboxed else _report_log_source(step, step_workdir(ctx, step))
    return StepProgressSampler(
        emit_progress,
        interval=interval,
        report_source=report_source,
        stale_after=float(stale_after) if stale_after is not None else None,
        idle_cpu_threshold=config.configured_step_idle_cpu_threshold(),
        on_cpu_unknown=warn_cpu_unknown if stale_after is not None else None,
    )


def _inline_placeholder_clash(raw_cmd: str, env_step: dict, emit) -> str | None:
    """Fail-fast guard: an inline placeholder colliding with an env: key of the same step (#62)."""
    if not env_step:
        return None
    # Defensive str() cast: env keys can be non-str from external YAML parsers;
    # the collision check needs consistent types.
    clash = set(_PLACEHOLDER_RE.findall(raw_cmd)) & {str(k) for k in env_step}
    if not clash:
        return None
    msg = t(
        "steps.shell.cmd_contains_inline_placeholders_that",
        v1=", ".join("{" + name + "}" for name in sorted(clash)),
    )
    emit(f"  ERROR: {msg}")
    return msg


def _github_identity_env(role: str, sandboxed: bool, timeout: int, emit) -> tuple[dict | None, dict | None]:
    """The step's GitHub identity env (None without a role) and the failure that stops the step, if any.

    A sandboxed step refuses a token that would expire while it runs (#534)."""
    if not role:
        return None, None
    try:
        identity = identity_env(role)
    except (RuntimeError, ValueError) as e:
        msg = t("steps.shell.github_identity_failed", role=role, error=e)
        emit(f"  ERROR: {msg}")
        return None, failed(msg, FailureKind.ENVIRONMENT, exit_code=1, output="", reason="github-identity")
    if sandboxed and (problem := token_expiry_problem(role, timeout_s=timeout)):
        emit(f"  ERROR: {problem}")
        return None, failed(problem, FailureKind.TRANSIENT, exit_code=1, output="", reason="github-token-expiry")
    return identity, None


def _use_sandbox(step: dict, emit) -> bool:
    """Whether the step runs in the agent container; warns about sandbox keys that have no effect on the host."""
    sandboxed = bool(step.get(SANDBOXED_KEY)) and sandbox.sandbox_enabled()
    if step.get(SANDBOXED_KEY) and not sandboxed:
        emit(f"  ⚠ {t('steps.shell.sandbox_disabled_host_fallback')}")
    if (image := sandbox.step_image_name(step)) and not sandboxed:  # spec validation flags it too (#163)
        emit(f"  ⚠ {t('steps.shell.step_image_ignored_on_host', name=image)}")
    return sandboxed


def _resolve_command(ctx: dict, raw_cmd: str, workdir: str, prefer_worktree: bool, emit) -> str:
    """The substituted command with its script references resolved; every rewrite is logged."""
    resolution = resolve_script_references(
        _substitute(raw_cmd, ctx),
        ctx.get("spec_path"),
        workdir=workdir,
        prefer_worktree=prefer_worktree,
    )
    for rewrite in resolution.rewrites:
        emit(f"  ↪ {t('steps.shell.script_path_rewritten', written=rewrite.written, resolved=rewrite.resolved)}")
        if rewrite.worktree_differs:
            emit(
                f"  ⚠ {t('steps.shell.script_worktree_copy_differs', written=rewrite.written, worktree=rewrite.worktree)}"
            )
    return resolution.command


def _helper_mounts(ctx: dict, step: dict, workdir: str, prefer_worktree: bool) -> list[str]:
    """Host files a sandboxed step sees: the scripts its command references plus its `helpers:`.

    Mounts come from the template only: substituted values (issue titles, agent output) must not
    pick which host files the container sees."""
    helpers: list[str] = []
    mounts = resolve_script_references(
        step["cmd"],
        ctx.get("spec_path"),
        workdir=workdir if prefer_worktree else None,
        prefer_worktree=prefer_worktree,
        mounts=helpers,
    )
    declared = resolve_helper_paths(
        step.get("helpers") or [],
        ctx.get("spec_path"),
        workdir=workdir,
        prefer_worktree=prefer_worktree and not mounts.rewrites,
    )
    helpers.extend(path for path in declared if path not in helpers)
    return helpers


@dataclass
class _ArtifactExchange:
    """The step's declared artifacts and, for a sandboxed step, their staging directory.

    Without a run context (`project` and `run_id`) nothing is loaded from or stored in the run."""

    project: str
    run_id: str
    workdir: str
    sandboxed: bool
    outputs: list[step_artifacts.StepArtifact]
    loaded: list[tuple[str, bytes]] = field(default_factory=list)
    stage: Path | None = None
    staged: dict[str, bytes] | None = None

    @classmethod
    def load(cls, ctx: dict, step: dict, workdir: str, sandboxed: bool, emit) -> _ArtifactExchange:
        """Parse the step's declarations and place its input artifacts into the workdir."""
        exchange = cls(
            project=str(ctx.get("project") or ""),
            run_id=str(ctx.get("run_id") or ""),
            workdir=workdir,
            sandboxed=sandboxed,
            outputs=step_artifacts.parse(step, "artifacts"),
        )
        inputs = step_artifacts.parse(step, "inputs")
        if (exchange.outputs or inputs) and not exchange.has_run:
            emit(f"  ⚠ {t('steps.shell.artifact_needs_run_context')}")
        if inputs and exchange.has_run:
            exchange.loaded = step_artifacts.load_inputs(
                exchange.project, exchange.run_id, workdir, inputs, emit, ctx=ctx, step=step
            )
        return exchange

    @property
    def has_run(self) -> bool:
        """Whether the step belongs to a known run."""
        return bool(self.project and self.run_id)

    def prepare(self, cmd: str, emit) -> str:
        """Stage the artifacts of a sandboxed step; returns the command that exchanges them (best effort)."""
        if not self.sandboxed or not (self.loaded or self.outputs):
            return cmd
        token = uuid.uuid4().hex[:12]
        try:
            self.stage, in_pairs, out_pairs = step_artifacts.stage_sandbox_exchange(
                self.workdir, self.loaded, self.outputs, token
            )
        except OSError as e:
            emit(f"  ⚠ {t('steps.shell.artifact_not_staged', error=e)}")
            return cmd
        return step_artifacts.sandbox_command(cmd, token, in_pairs, out_pairs)

    def collect(self) -> None:
        """Read the staged outputs after the command."""
        if self.stage is not None:
            self.staged = step_artifacts.collect_sandbox_outputs(self.stage, self.outputs)

    def cleanup(self) -> None:
        """Remove the staging directory."""
        step_artifacts.cleanup_stage(self.stage)

    def store(self, emit) -> None:
        """Store the declared outputs of a successful step in the run."""
        if self.outputs and self.has_run:
            step_artifacts.store_outputs(
                self.project,
                self.run_id,
                self.workdir,
                self.outputs,
                emit,
                staged=self.staged,
                sandboxed=self.sandboxed,
            )


def _sandbox_failure(error: sandbox.SandboxError, emit) -> dict:
    """The failed result of a sandbox that could not run the command (unavailable: `transient`)."""
    msg = t("steps.shell.sandbox_failed", error=error)
    emit(f"  ERROR: {msg}")
    kind = FailureKind.TRANSIENT if isinstance(error, sandbox.SandboxUnavailable) else FailureKind.ENVIRONMENT
    return failed(msg, kind, exit_code=1, output="", reason="sandbox")


@dataclass(frozen=True)
class _ShellOutput:
    """The output of a finished command, redacted and without its metadata lines.

    Secret redaction is defense in depth: stdout/stderr can contain secrets (e.g. if the command
    echoes an env value). The step masks output/summary itself; the engine additionally masks at
    record write (observability.redact_run_record)."""

    text: str
    tail: str
    verdict: str  # "" without one
    done: bool
    created_issues: list[str]
    warnings: list[str]

    @classmethod
    def parse(cls, stdout: str, stderr: str, *, done_marker: bool) -> _ShellOutput:
        """Split the marker lines (module docstring) off the raw output and assemble text and tail."""
        stdout, verdict = split_verdict(stdout)
        stdout, created = split_issues(stdout)
        # Honoured only with the explicit opt-in `done_marker: true`: otherwise any output
        # (test/lint output, echoed PR text) could skip later gates.
        stdout, done = split_done(stdout) if done_marker else (stdout, False)
        stdout, out_warnings = split_warnings(stdout)
        stderr, err_warnings = split_warnings(stderr)
        warnings = [_redact(w) for w in (*out_warnings, *err_warnings)]
        warning_text = "\n".join(f"WARNING: {w}" for w in warnings)
        text = stdout
        if stderr:
            text += "\n[stderr]\n" + stderr
        if warnings:
            text += "\n[warnings]\n" + warning_text
        # Tail: last lines of stdout, else stderr, else the warnings (a step whose only output is a
        # warning must not be summarised as "no output").
        tail_src = stdout.strip() or stderr.strip() or warning_text
        tail = "\n".join(tail_src.splitlines()[-_TAIL_LINES:])
        return cls(_redact(text), _redact(tail), verdict, done, created, warnings)

    def last_line(self, default: str) -> str:
        """The last line of the tail, or `default` without output."""
        return self.tail.splitlines()[-1] if self.tail else default

    def failure(self, code: int, step: dict, cmd: str) -> dict:
        """The step result of exit code `code` ≠ 0."""
        # Last failure marker (e.g. `red: <package>`, `1 failed`) instead of blindly the last stdout line:
        # that can be a green partial result ("851 passed") and is misleading.
        reason = failure_reason(self.text) or self.last_line("no output")
        return failed(
            f"exit {code}: {reason}",
            _exit_kind(code, step),
            exit_code=code,
            output=cap_output(self.text),
            command=_redact(cmd),  # the executed command, for a gate-fix prompt (ADR 0097)
        )

    def success(self) -> dict:
        """The step result of exit code 0."""
        res: dict = {"ok": True, "exit_code": 0, "output": _cap(self.text), "summary": self.last_line("ok")}
        if self.verdict:
            res["verdict"] = self.verdict
        if self.done:
            res["done"] = True
        return res


def _cancel_check(ctx: dict) -> Callable[[], bool] | None:
    """Callable telling whether this run was asked to cancel, or None without a run context."""
    project, run_id = ctx.get("project"), ctx.get("run_id")
    if not (project and run_id):
        return None
    return lambda: cancellation.requested(str(project), str(run_id))


def _egress_failure(sandboxed: bool, emit) -> dict | None:
    """Ensure the local egress proxy before a sandboxed shell step; return a step failure or None."""
    if not sandboxed:
        return None
    try:
        egress.ensure_sandbox_proxy(egress.AGENT_PROFILE)
    except egress.EgressProxyError as e:
        msg = t("steps.shell.sandbox_failed", error=e)
        emit(f"  ERROR: {msg}")
        return failed(msg, FailureKind.ENVIRONMENT, exit_code=1, output="", reason="egress-proxy")
    return None


def _execute_prepared(
    ctx: dict,
    step: dict,
    cmd: str,
    workdir: str,
    env: dict[str, str],
    timeout: int,
    sandboxed: bool,
    helpers: list[str],
    emit,
) -> tuple[subprocess.CompletedProcess[str], _ArtifactExchange]:
    """Run the prepared command with optional progress sampling; clean up artifacts on every outcome."""
    artifacts = _ArtifactExchange.load(ctx, step, workdir, sandboxed, emit)
    exec_cmd = artifacts.prepare(cmd, emit)
    progress = _progress_sampler(ctx, step, emit, sandboxed=sandboxed)
    if progress is not None:
        progress.start()
    try:
        exec_options = {}
        if progress is not None:
            exec_options["progress"] = progress
        output = LiveOutput(emit)
        p = _execute(
            exec_cmd, workdir, env, timeout, sandboxed, helpers, _cancel_check(ctx), output=output, **exec_options
        )
        artifacts.collect()
    finally:
        if progress is not None:
            progress.stop()
            progress.finish()
        artifacts.cleanup()
    return p, artifacts


def _step_shell(ctx: dict, step: dict, emit) -> dict:
    """Run a shell step: guard, resolve, execute (host or sandbox), then turn the output into the result."""
    raw_cmd = step["cmd"]
    env_step = step.get("env") or {}
    # Guard (issue #62): fail fast only on real danger — an
    # inline placeholder in cmd that collides with an env: key of the same step.
    # This is the mixed pattern that led to shell injection/no-ops:
    # the placeholder is substituted from the (potentially untrusted) context
    # while the env: value is ignored. Fail fast instead of just a
    # WARN: a warning can be overlooked, a failed step cannot.
    # Trusted placeholders ({issue_number}, {run_id}, …) without
    # collision with env: keys stay allowed (trust policy, ADR 0008).
    # _PLACEHOLDER_RE is the shared syntax from context.py (== _substitute):
    # only real identifiers ({name}) trigger, literal braces ({123}, JSON)
    # do not — no false positive, and no placeholder is missed.
    if msg := _inline_placeholder_clash(raw_cmd, env_step, emit):
        return failed(msg, FailureKind.ENVIRONMENT, exit_code=1, output="", reason="placeholder-env-clash")
    workdir = step_workdir(ctx, step)
    sandboxed = _use_sandbox(step, emit)
    if (egress_failure := _egress_failure(sandboxed, emit)) is not None:
        return egress_failure
    role = str(step.get("github_identity") or "").strip()
    # Worktree-first only in the sandbox and only without a token: otherwise the trusted spec-directory
    # helper must run, not a same-named script the PR under test ships (it would get the token).
    prefer_worktree = bool(workdir) and sandboxed and not role
    cmd = _resolve_command(ctx, raw_cmd, workdir, prefer_worktree, emit)
    helpers = _helper_mounts(ctx, step, workdir, prefer_worktree) if sandboxed else []
    timeout = int(step.get("timeout", 600))
    identity_env, identity_failure = _github_identity_env(role, sandboxed, timeout, emit)
    if identity_failure is not None:
        return identity_failure
    _mask_tokens(identity_env)
    env = _build_env(ctx, env_step, identity_env, sandboxed)
    # Log the template (with {placeholders}), NOT the substituted command:
    # substituted values can contain secrets/untrusted text.
    emit(f"  $ {raw_cmd}  (cwd={workdir}, timeout={timeout}s{', sandbox' if sandboxed else ''})")
    try:
        p, artifacts = _execute_prepared(ctx, step, cmd, workdir, env, timeout, sandboxed, helpers, emit)
    except sandbox.SandboxError as e:
        return _sandbox_failure(e, emit)
    out = _ShellOutput.parse(p.stdout or "", p.stderr or "", done_marker=step.get("done_marker") is True)
    if out.created_issues:  # also when the step failed: the issues were created before the failure
        register_created_issues(ctx, out.created_issues)
    for w in out.warnings:
        emit(f"  ⚠ {w}")
    if p.returncode != 0:
        return out.failure(p.returncode, step, cmd)
    artifacts.store(emit)
    return out.success()


def _exit_kind(code: int, step: dict) -> FailureKind:
    """Class of an exit code ≠ 0: fixed codes (126/127/75/78) first, otherwise `step.failure_kind`
    (default unknown). Death by signal stays unknown: an OOM kill is not a red test result."""
    if is_signal_exit(code):
        return FailureKind.UNKNOWN
    kind = classify_exit_code(code)
    return kind if kind is not FailureKind.UNKNOWN else parse_kind(step.get("failure_kind"))
