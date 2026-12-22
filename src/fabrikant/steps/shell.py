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

import subprocess
import uuid

from .. import cancellation, hosting, pushpolicy, sandbox, step_artifacts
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
    cleared_tokens,
    github_env,
    process_env,
    token_expiry_problem,
)
from ..i18n import t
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

SANDBOXED_KEY = "sandboxed"  # step key (bool): run the command in the agent container (ADR 0054)
_TOKEN_VARS = (GH_CLI_TOKEN_VAR, GH_TOKEN_ENV["dev"])  # only the role token goes into the container


def run_shell(cmd: str, workdir: str, env: dict, timeout: int) -> subprocess.CompletedProcess:
    """`sh -c cmd` in the workdir (stdout/stderr captured separately); TimeoutExpired propagates."""
    return subprocess.run(["sh", "-c", cmd], cwd=workdir, env=env, capture_output=True, text=True, timeout=timeout)


def container_env(identity_env: dict[str, str] | None, step_env: dict[str, str]) -> dict[str, str]:
    """Env in the container: agent allowlist + the role's token (if any) + the step's `env:`.

    GitHub token variables never come from the allowlist (`FABRIKANT_AGENT_ENV_EXTRA` could name one):
    a step without `github_identity` gets no token unless its own `env:` sets one."""
    tokens = {k: v for k, v in (identity_env or {}).items() if k in _TOKEN_VARS}
    if (identity := (identity_env or {}).get(GH_IDENTITY_VAR)) is not None:
        tokens[GH_IDENTITY_VAR] = identity  # not masked, not a secret: tells an isolated runtime which token to refresh
    inherited = {k: v for k, v in build_agent_env().items() if k not in cleared_tokens()}
    return {**inherited, **tokens, **step_env}


def _mask_tokens(identity_env: dict[str, str] | None) -> None:
    """Mask the role token: a rotated or project-file token is not in the startup secret snapshot."""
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
):
    """Execute the command through the sandbox runtime port (ADR 0075): isolated through the ADR 0054 exchange
    (`sandbox.run_shell`), otherwise on the host in the worktree. Sandbox errors, timeouts and cancellation
    propagate."""
    session_id = f"shell-{uuid.uuid4().hex[:12]}"
    if sandboxed:
        if cancel is None:
            return sandbox.run_shell(session_id, cmd, workdir, env, timeout, tuple(helpers))
        return sandbox.run_shell(session_id, cmd, workdir, env, timeout, tuple(helpers), cancel=cancel)
    request = ExecutionRequest(session_id=session_id, cmd=("sh", "-c", cmd), workdir=workdir, env=env, shell_step=True)
    if cancel is None:
        return run_execution(runtime_for(isolated=False), request, timeout)
    return run_execution(runtime_for(isolated=False), request, timeout, cancel=cancel)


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


def _github_identity_env(role: str, sandboxed: bool, emit) -> tuple[dict | None, dict | None]:
    """The step's GitHub identity env (None without a role) and the failure that stops the step, if any.

    A sandboxed step refuses a token that is about to expire (#534): the container cannot refresh it."""
    if not role:
        return None, None
    try:
        identity_env = github_env(role)
    except (RuntimeError, ValueError) as e:
        msg = t("steps.shell.github_identity_failed", role=role, error=e)
        emit(f"  ERROR: {msg}")
        return None, failed(msg, FailureKind.ENVIRONMENT, exit_code=1, output="", reason="github-identity")
    if sandboxed and (problem := token_expiry_problem(role)):
        emit(f"  ERROR: {problem}")
        return None, failed(problem, FailureKind.TRANSIENT, exit_code=1, output="", reason="github-token-expiry")
    return identity_env, None


def _step_shell(ctx: dict, step: dict, emit) -> dict:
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
    sandboxed = bool(step.get(SANDBOXED_KEY)) and sandbox.sandbox_enabled()
    if step.get(SANDBOXED_KEY) and not sandboxed:
        emit(f"  ⚠ {t('steps.shell.sandbox_disabled_host_fallback')}")
    if (image := sandbox.step_image_name(step)) and not sandboxed:  # spec validation flags it too (#163)
        emit(f"  ⚠ {t('steps.shell.step_image_ignored_on_host', name=image)}")
    role = str(step.get("github_identity") or "").strip()
    # Worktree-first only in the sandbox and only without a token: otherwise the trusted spec-directory
    # helper must run, not a same-named script the PR under test ships (it would get the token).
    worktree_first = workdir if sandboxed and not role else None
    resolution = resolve_script_references(
        _substitute(raw_cmd, ctx),
        ctx.get("spec_path"),
        workdir=workdir,
        prefer_worktree=bool(worktree_first),
    )
    cmd = resolution.command
    for rewrite in resolution.rewrites:
        emit(f"  ↪ {t('steps.shell.script_path_rewritten', written=rewrite.written, resolved=rewrite.resolved)}")
        if rewrite.worktree_differs:
            emit(
                f"  ⚠ {t('steps.shell.script_worktree_copy_differs', written=rewrite.written, worktree=rewrite.worktree)}"
            )
    # Mounts come from the template only: substituted values (issue titles, agent output) must not
    # pick which host files the container sees.
    helpers: list[str] = []
    if sandboxed:
        mounts = resolve_script_references(
            raw_cmd,
            ctx.get("spec_path"),
            workdir=worktree_first,
            prefer_worktree=bool(worktree_first),
            mounts=helpers,
        )
        helpers.extend(
            path
            for path in resolve_helper_paths(
                step.get("helpers") or [],
                ctx.get("spec_path"),
                workdir=workdir,
                prefer_worktree=bool(worktree_first) and not mounts.rewrites,
            )
            if path not in helpers
        )
    identity_env, identity_failure = _github_identity_env(role, sandboxed, emit)
    if identity_failure is not None:
        return identity_failure
    _mask_tokens(identity_env)
    env = _build_env(ctx, env_step, identity_env, sandboxed)
    timeout = int(step.get("timeout", 600))
    # Log the template (with {placeholders}), NOT the substituted command:
    # substituted values can contain secrets/untrusted text.
    emit(f"  $ {raw_cmd}  (cwd={workdir}, timeout={timeout}s{', sandbox' if sandboxed else ''})")
    project, run_id = ctx.get("project"), ctx.get("run_id")
    artifact_entries = step_artifacts.parse(step, "artifacts")
    input_entries = step_artifacts.parse(step, "inputs")
    if (artifact_entries or input_entries) and not (project and run_id):
        emit(f"  ⚠ {t('steps.shell.artifact_needs_run_context')}")
    loaded: list[tuple[str, bytes]] = []
    if input_entries and project and run_id:
        loaded = step_artifacts.load_inputs(str(project), str(run_id), workdir, input_entries, emit)
    stage = None
    exec_cmd = cmd
    if sandboxed and (loaded or artifact_entries):
        token = uuid.uuid4().hex[:12]
        try:
            stage, in_pairs, out_pairs = step_artifacts.stage_sandbox_exchange(workdir, loaded, artifact_entries, token)
        except OSError as e:
            emit(f"  ⚠ {t('steps.shell.artifact_not_staged', error=e)}")
            stage = None
        else:
            exec_cmd = step_artifacts.sandbox_command(cmd, token, in_pairs, out_pairs)
    cancel = (lambda: cancellation.requested(str(project), str(run_id))) if project and run_id else None
    staged = None
    try:
        p = _execute(exec_cmd, workdir, env, timeout, sandboxed, helpers, cancel)
    except sandbox.SandboxError as e:
        step_artifacts.cleanup_stage(stage)
        msg = t("steps.shell.sandbox_failed", error=e)
        emit(f"  ERROR: {msg}")
        kind = FailureKind.TRANSIENT if isinstance(e, sandbox.SandboxUnavailable) else FailureKind.ENVIRONMENT
        return failed(msg, kind, exit_code=1, output="", reason="sandbox")
    except BaseException:
        step_artifacts.cleanup_stage(stage)
        raise
    if stage is not None:
        staged = step_artifacts.collect_sandbox_outputs(stage, artifact_entries)
        step_artifacts.cleanup_stage(stage)
    # Secret redaction (defense in depth): stdout/stderr can contain secrets
    # (e.g. if the command echoes an env value). The step masks output/summary itself;
    # the engine additionally masks at record write (observability.redact_run_record).
    # Verdict line (`::fabrikant-verdict::<word>`) is metadata, not output: out of output/summary.
    stdout, verdict = split_verdict(p.stdout or "")
    # Issue lines (`::fabrikant-issue::<url or #N>`, stdout only) are metadata too: out of output/summary;
    # the references join the run's `created_issues` variable (listed at the tier gate),
    # also when the step fails later — the issues were created before the failure.
    stdout, created = split_issues(stdout)
    if created:
        register_created_issues(ctx, created)
    # `::fabrikant-done::` ends the run successfully — honoured only with the explicit opt-in
    # `done_marker: true`: otherwise any output (test/lint output, echoed PR text) could skip later gates.
    stdout, done = split_done(stdout) if step.get("done_marker") is True else (stdout, False)
    stdout, warnings = split_warnings(stdout)
    stderr, err_warnings = split_warnings(p.stderr or "")
    warnings = [_redact(w) for w in (*warnings, *err_warnings)]
    for w in warnings:
        emit(f"  ⚠ {w}")
    out = _redact(
        stdout
        + ("\n[stderr]\n" + stderr if stderr else "")
        + ("\n[warnings]\n" + "\n".join(f"WARNING: {w}" for w in warnings) if warnings else "")
    )
    # Tail: last lines of stdout, else stderr, else the warnings (a step whose only output is a
    # warning must not be summarised as "no output").
    tail_src = stdout.strip() or stderr.strip() or "\n".join(f"WARNING: {w}" for w in warnings)
    tail = _redact("\n".join(tail_src.splitlines()[-8:]))
    if p.returncode != 0:
        # Last failure marker (e.g. `red: <package>`, `1 failed`) instead of blindly the last stdout line:
        # that can be a green partial result ("851 passed") and is misleading.
        reason = failure_reason(out) or (tail.splitlines()[-1] if tail else "no output")
        return failed(
            f"exit {p.returncode}: {reason}",
            _exit_kind(p.returncode, step),
            exit_code=p.returncode,
            output=cap_output(out),
            command=_redact(cmd),  # the executed command, for a gate-fix prompt (ADR 0097)
        )
    if artifact_entries and project and run_id:
        step_artifacts.store_outputs(
            str(project),
            str(run_id),
            workdir,
            artifact_entries,
            emit,
            staged=staged if sandboxed else None,
            sandboxed=sandboxed,
        )
    res = {"ok": True, "exit_code": 0, "output": _cap(out), "summary": (tail.splitlines()[-1] if tail else "ok")}
    return res | ({"verdict": verdict} if verdict else {}) | ({"done": True} if done else {})


def _exit_kind(code: int, step: dict) -> FailureKind:
    """Class of an exit code ≠ 0: fixed codes (126/127/75/78) first, otherwise `step.failure_kind`
    (default unknown). Death by signal stays unknown: an OOM kill is not a red test result."""
    if is_signal_exit(code):
        return FailureKind.UNKNOWN
    kind = classify_exit_code(code)
    return kind if kind is not FailureKind.UNKNOWN else parse_kind(step.get("failure_kind"))
