"""Spec validation: metadata, loop/step/trigger checks and step-walking warning helpers.

Extracted from :mod:`fabrikant.specs.core` (loading/saving and the public API stay there). Validation
order, messages and warning behaviour are unchanged; :mod:`fabrikant.specs.core` re-exports every name
from this module and forwards attribute rebinding here so existing patch seams keep reaching live code.
"""

from __future__ import annotations

import logging
import math
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator

from .. import (
    alerts,
    billing,
    branchprotection,
    config,
    datadog,
    pushpolicy,
    pushtarget,
    sandbox,
    slack,
    step_artifacts,
    step_progress,
    webhook,
)
from ..backends import agent_backend_name, known_backends
from ..backends._oneshot import csv_arg
from ..backends.registry import BACKEND_ENV_VAR
from ..capacity import format_cpus, format_memory
from ..execution.registry import KUBERNETES_RUNTIME, configured_runtime, runtime_machine_capacity
from ..failures import SPEC_FAILURE_KINDS
from ..fetch import profiles as access_profiles
from ..gitops import GH_TOKEN_ENV, IDENTITY_ENV_VARS, SPEC_ENV_FILE_KEY
from ..gitops.auth import origin_url, project_remote
from ..hosting import HostingConfigError, registered_providers, repo_host
from ..hosting.gitlab import GITLAB_ROLE_TOKEN_ENV
from ..hosting.select import HOSTING_KEY, resolve_kind
from ..i18n import t as _t
from ..runs import LOCK_KEY_SEP
from ..sandbox import (  # by name: tests/test_spec_key_types.py resolves module constants
    RESTART_ON_LOST_SANDBOX_KEY,
    RESULT_BRANCHES_KEY,
    STEP_IMAGE_KEY,
)
from ..secrets import redact_text
from ..steps import ci_run, extra_context
from ..steps import registry as step_registry
from ..steps.pr_merge import UPDATE_CHECKS_TIMEOUT_KEY
from ..steps.review import _same_model
from . import schema, snapshot, sources


def _validate_approval_when(st: dict, where: str) -> list[str]:
    """`approval_when` (ADR 0017): mapping variable → value | list of values.

    Not combinable with `approval: true` (which always pauses anyway)."""
    cond = st.get("approval_when")
    if cond is None:
        return []
    if st.get("approval"):
        return [_t("specs.approval_and_approval_when_are", where=where)]
    if not isinstance(cond, dict) or not cond:
        return [_t("specs.approval_when_must_be_a", where=where)]
    errs = []
    for var, allowed in cond.items():
        values = allowed if isinstance(allowed, list) else [allowed]
        if not values or not all(isinstance(v, (str, int, bool)) for v in values):
            errs.append(_t("specs.approval_when_must_be_a_2", where=where, var=var))
    return errs


# Pseudo step type in the `worktree: false` error: a plain shell step is fine without a worktree, a sandboxed
# one is not. It is the spec's own wording (`sandboxed`, `shell`), so it is not translated.
SANDBOXED_SHELL_TYPE = "sandboxed shell"


def _worktree_types(steps: list) -> set[str]:
    """Step types that require a worktree, also in (nested) `verify.checks`."""
    found: set[str] = set()
    for st in steps:
        if not isinstance(st, dict):
            continue
        if st.get("type") in step_registry.worktree_types():
            found.add(st["type"])
        if st.get("type") == "shell" and st.get("sandboxed") is True:
            found.add(SANDBOXED_SHELL_TYPE)
        checks = st.get("checks")
        if isinstance(checks, list):
            found |= _worktree_types(checks)
    return found


def _validate_worktree(lname: str, ldef: dict, steps: list) -> list[str]:
    """``worktree: false`` (ADR 0020) only for loops without worktree steps."""
    wt = ldef.get("worktree", True)
    if not isinstance(wt, bool):
        return [_t("specs.loop_worktree_must_be_true", lname=lname, wt=wt)]
    if wt:
        return []
    needs = sorted(_worktree_types(steps))
    if needs:
        return [f"loop {lname}: worktree: false, but steps need the worktree ({', '.join(needs)})"]
    return []


# Step types a `lane: system` loop may use: short, no agent, no worktree, no sandbox. Descriptive (specs are
# operator-authored): what keeps the lane light is its cap (FABRIKANT_SYSTEM_WORKERS) and the shell timeout default.
SYSTEM_LANE_STEP_TYPES = frozenset({"shell", "http", "pr_merge", "issue", "notify", "state", "alert_route"})
LANES = ("default", "system")


def _validate_lane(lname: str, ldef: dict, steps: list) -> list[str]:
    """``lane: system`` only for light, worktree-less loops (they use the bounded system lane, not the worker pool)."""
    lane = ldef.get("lane", "default")
    if lane not in LANES:
        return [_t("specs.loop_lane_invalid", lname=lname, lane=lane, lanes=", ".join(LANES))]
    if lane != "system":
        return []
    errs = []
    if ldef.get("worktree", True) is not False:
        errs.append(_t("specs.loop_lane_system_needs_no_worktree", lname=lname))
    heavy = sorted(
        {str(st.get("type")) for st in steps if isinstance(st, dict) and st.get("type") not in SYSTEM_LANE_STEP_TYPES}
        | {
            "shell (sandboxed)"
            for st in steps
            if isinstance(st, dict) and st.get("type") == "shell" and st.get("sandboxed")
        }
    )
    if heavy:
        errs.append(_t("specs.loop_lane_system_heavy_steps", lname=lname, steps=", ".join(heavy)))
    return errs


def _validate_failure_kind(st: dict, where: str) -> list[str]:
    """`failure_kind` (ADR 0035): only shell steps read it (class for exit codes ≠ 0); value from SPEC_FAILURE_KINDS."""
    if st.get("type") != "shell":
        return [_t("specs.failure_kind_only_applies_to", where=where, v2=st.get("type"))]
    value = st["failure_kind"]
    if not isinstance(value, str) or value not in SPEC_FAILURE_KINDS:
        return [_t("specs.failure_kind_must_be_one", where=where, v2=sorted(SPEC_FAILURE_KINDS), value=value)]
    return []


def _validate_done_marker(st: dict, where: str) -> list[str]:
    """`done_marker` (opt-in for `::fabrikant-done::`): shell steps only, boolean."""
    if st.get("type") != "shell":
        return [_t("specs.done_marker_only_applies_to", where=where, v2=st.get("type"))]
    if not isinstance(st["done_marker"], bool):
        return [_t("specs.done_marker_must_be_bool", where=where, value=st["done_marker"])]
    return []


def _validate_report_log(st: dict, where: str) -> list[str]:
    """Structured shell-step progress report (``report_log``): shell only, boolean or path."""
    key = step_progress.REPORT_LOG_KEY
    if key not in st:
        return []
    if st.get("type") != "shell":
        return [_t("specs.report_log_only_applies_to", where=where, key=key, v2=st.get("type"))]
    value = st[key]
    if not isinstance(value, bool) and not (isinstance(value, str) and value.strip()):
        return [_t("specs.report_log_invalid", where=where, key=key, value=value)]
    return []


def _validate_stale_after(st: dict, where: str) -> list[str]:
    """Shell-step idle rule (``stale_after``, issue #675): off other step types, finite number > 0 seconds."""
    if st.get("type") != "shell" or "stale_after" not in st:
        return []
    value = st["stale_after"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return [_t("steps.shell.stale_after_invalid", value=value)]
    return []


def _validate_helpers(st: dict, where: str) -> list[str]:
    """`helpers`: extra script paths mounted next to `cmd` references, sandboxed shell steps only."""
    if st.get("type") != "shell" or st.get("sandboxed") is not True:
        return [_t("specs.helpers_only_for_sandboxed_shell", where=where, v2=st.get("type"))]
    helpers = st["helpers"]
    if not isinstance(helpers, list) or not all(isinstance(h, str) and h.strip() for h in helpers):
        return [_t("specs.helpers_must_be_a", where=where, helpers=helpers)]
    return []


def _fix_round_int(value: object) -> int | None:
    """Integer >= 1 from an int or an integer string (``vars:`` substitution); otherwise None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed >= 1 else None
    return None


def _validate_fix_round(st: dict, where: str) -> list[str]:
    """`fix_round` (ADR 0097): shell steps only; `agent` a non-empty string; `max`/`timeout`
    integers (or integer strings from `vars:`) >= 1."""
    if st.get("type") != "shell":
        return [_t("specs.fix_round_only_applies_to", where=where, v2=st.get("type"))]
    fr = st.get("fix_round")
    if not isinstance(fr, dict):
        return []  # the schema reports a non-object; nothing further to check here
    errs: list[str] = []
    agent = fr.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        errs.append(_t("specs.fix_round_agent_must_be_a", where=where, value=agent))
    for key in ("max", "timeout"):
        if key in fr and _fix_round_int(fr.get(key)) is None:
            errs.append(_t("specs.fix_round_must_be_int", where=where, key=key, value=fr.get(key)))
    return errs


def _validate_backend(st: dict, key: str, where: str, label: str) -> list[str]:
    """Check a step's backend field ``key`` against the adapter registry (empty = env default)."""
    value = st.get(key)
    known = known_backends()
    if value in (None, "") or value in known:
        return []
    return [_t("specs.unknown_available", where=where, label=label, value=value, v4=", ".join(known))]


def _validate_int_field(st: dict, key: str, where: str, minimum: int) -> list[str]:
    """Optional int field ``key`` (e.g. ``max_rounds``): int >= ``minimum``, not a bool."""
    value = st.get(key)
    if value is None:
        return []
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return [_t("specs.must_be_int_is", where=where, key=key, minimum=minimum, value=value)]
    return []


def _validate_pr_review_mentions(st: dict, where: str) -> list[str]:
    """``allowed_mentions`` (untrusted agent text): list of non-empty logins."""
    mentions = st.get("allowed_mentions")
    if mentions is not None and (
        not isinstance(mentions, list) or not all(isinstance(m, str) and m.strip() for m in mentions)
    ):
        errs = [_t("specs.allowed_mentions_must_be_a", where=where, mentions=mentions)]
    else:
        errs = []
    return errs


def _validate_pr_review_fix(st: dict, where: str) -> list[str]:
    """pr_review fix rounds: ``fix_variant`` string, ``fix_timeout``/``fix_check_timeout`` int >= 1,
    ``fix_checks`` list of non-empty strings."""
    errs = _validate_int_field(st, "fix_timeout", where, 1) + _validate_int_field(st, "fix_check_timeout", where, 1)
    if st.get("fix_variant") is not None and not isinstance(st["fix_variant"], str):
        errs.append(_t("specs.fix_variant_must_be_a", where=where, v2=st["fix_variant"]))
    checks = st.get("fix_checks")
    if checks is not None and (
        not isinstance(checks, list) or not all(isinstance(c, str) and c.strip() for c in checks)
    ):
        errs.append(_t("specs.fix_checks_must_be_a", where=where, checks=checks))
    return errs


def _validate_retry_block(raw: object, where: str) -> list[str]:
    """Validate a ``retry:`` block (ADR 0036) via :meth:`RetryPolicy.parse`.

    ``max: 0`` is not an error (disables retry); broken blocks are reported."""
    from ..retry import RetryPolicy

    errs: list[str] = []
    RetryPolicy.parse(raw, where, errs)
    return errs


log = logging.getLogger("fabrikant.specs")
_logged_retry_warnings: set[str] = set()


def _validate_retry_cron(spec: dict, lname: str, ldef: dict) -> list[str]:
    """Cron interval validation (ADR 0036, decision 2) for a loop.

    Check the effective policy (loop ``retry`` replaces the project block) against the
    cron interval: backoff value ≥ interval → error; the whole chain
    longer than the interval → warning (no spec error). Specs are reloaded on
    every scheduler tick and request — each warning is therefore logged only
    once per process. Logged (stderr), not printed: stdout carries the
    protocol of ``fabrikant list --json`` and ``fabrikant mcp``."""
    from ..retry_chains import policy_for, validate_retry_cron

    policy = policy_for(spec, lname)
    errs, warns = validate_retry_cron(spec, lname, ldef, policy)
    for w in warns:
        msg = f"{spec.get('name', '?')}: {w}"
        if msg not in _logged_retry_warnings:
            _logged_retry_warnings.add(msg)
            log.warning("[fabrikant] %s", msg)
    return errs


# Step types that honour `github_identity: dev|reviewer` (ADR 0010).
IDENTITY_STEP_TYPES = frozenset({"agent", "shell"})


_logged_identity_warnings: set[str] = set()
# Intended lifetime: the process. Each (project, identity, root, rules) is probed at most once so that a spec
# reload on every tick/request does not re-check the installation. The key deliberately omits the remote URL,
# the set is never pruned, and a key is recorded before the check runs: a changed remote or a fixed installation
# is re-checked after a restart, not in-process (issue #791). Keep this cache small and non-authoritative.
_checked_push_identities: set[tuple[str, str, str, str]] = set()


def _walk_step(step: dict, where: str) -> Iterator[tuple[str, dict]]:
    """``(location, step)`` for ``step`` and its (nested) ``verify.checks``."""
    yield where, step
    yield from _walk_steps(step.get("checks"), f"{where}: verify-Check")


def _walk_steps(steps: object, prefix: str) -> Iterator[tuple[str, dict]]:
    """``(location, step)`` for every step, including (nested) ``verify.checks``."""
    if not isinstance(steps, list):
        return
    for i, st in enumerate(steps):
        if isinstance(st, dict):
            yield from _walk_step(st, f"{prefix} {i}")


def _walk_spec_steps(spec: dict) -> Iterator[tuple[str, dict]]:
    """:func:`_walk_steps` over every loop of ``spec``, located as ``loop <name> step <i>``."""
    for lname, ldef in (spec.get("loops") or {}).items():
        yield from _walk_steps(ldef.get("steps") if isinstance(ldef, dict) else None, f"loop {lname} step")


@dataclass(frozen=True)
class _ImageUse:
    """One image name the spec uses: the spec's ``sandbox.image`` (``where`` "") or a step's ``image`` (#163)."""

    name: str
    where: str = ""

    def unconfigured(self, *, error: bool) -> str:
        """The message for a name this environment does not configure: a spec error (sandbox on) or a warning."""
        fields = {"name": self.name, "env_var": sandbox.image_name_env_var(self.name)}
        if self.where and error:
            return _t("specs.step_image_not_configured", where=self.where, **fields)
        if self.where:
            return _t("specs.step_image_unconfigured_warning", where=self.where, **fields)
        if error:
            return _t("specs.sandbox_image_name_not_configured", **fields)
        return _t("specs.sandbox_image_name_unconfigured_warning", **fields)


def _image_uses(spec: dict) -> list[_ImageUse]:
    """Every image name the spec uses: ``sandbox.image``, then each step's ``image`` (#163) with its location."""
    block = spec.get(sandbox.SANDBOX_SPEC_KEY)
    project = block.get("image") if isinstance(block, dict) else None
    uses = [_ImageUse(project.strip())] if isinstance(project, str) and project.strip() else []
    return uses + [
        _ImageUse(name, where) for where, st in _walk_spec_steps(spec) if (name := sandbox.step_image_name(st))
    ]


def _unconfigured_sandbox_images(spec: dict) -> list[_ImageUse]:
    """The image uses of the spec (:func:`_image_uses`) this process's deployment config has no reference for.

    The answer depends on the environment, not on the spec alone: where the spec is validated without the
    deployment's ``FABRIKANT_SANDBOX_IMAGE_<NAME>`` (a developer machine, a target repository's CI) or with
    the sandbox off, the name is unconfigured but harmless; :func:`_validate_spec` makes it an error only
    when the sandbox is on, :func:`identity_warnings` reports it otherwise. A run still fails closed
    (:meth:`fabrikant.sandbox.SandboxOverrides.apply`)."""
    return [use for use in _image_uses(spec) if not sandbox.image_reference_for(use.name)]


def _image_ignored_on_host(st: dict) -> bool:
    """A shell step names an ``image`` but runs on the host (no ``sandboxed: true``), where no image applies."""
    return st.get("type") == "shell" and bool(sandbox.step_image_name(st)) and st.get("sandboxed") is not True


def _image_may_be_ignored_by_legacy_agent(st: dict) -> bool:
    """An agent step names an ``image`` but may run its legacy ``cmd`` on the host: no backend in the step or
    ``FABRIKANT_AGENT_BACKEND`` and no ``connection``. Only a guess at validation time: a default connection
    can still supply the backend, so this is a warning, never an error."""
    return (
        st.get("type") == "agent"
        and bool(sandbox.step_image_name(st))
        and bool(st.get("cmd"))
        and not agent_backend_name(st)
        and not st.get("connection")
    )


def _image_ignored_by_unsandboxed_agent(st: dict) -> bool:
    """An agent step with a backend names an ``image`` while the sandbox is off: it then runs its backend CLI on
    the host, where no image applies (#163). The legacy-``cmd`` case has its own warning
    (:func:`_image_may_be_ignored_by_legacy_agent`)."""
    return (
        st.get("type") == "agent"
        and bool(sandbox.step_image_name(st))
        and not sandbox.sandbox_enabled()
        and not _image_may_be_ignored_by_legacy_agent(st)
    )


def push_identity_warnings(spec: dict) -> list[str]:
    """Check a spec's push identity installation against its repository when it has a ``decide`` rule
    (:func:`fabrikant.pushpolicy.push_identity_warnings`); warning-only, never a validation error."""
    root = spec.get("root")
    if not isinstance(root, str) or not Path(root).is_dir():
        return []
    policy = pushpolicy.PushPolicy.from_spec(spec)
    if not policy.decides or not policy.identity:
        return []
    try:
        remote = origin_url(Path(root), push=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [_t("pushpolicy.identity_check_failed", identity=policy.identity, error=redact_text(str(e)))]
    return pushpolicy.push_identity_warnings(spec, remote=remote)


def identity_warnings(spec: dict, *, check_push: bool = True) -> list[str]:
    """Deprecated step-level ``protected`` key (protected branches are a project setting now:
    ``protected_branches``); push branch templates with variables a trigger does not provide
    (:func:`fabrikant.pushtarget.template_warnings`); a ``sandbox.image`` or step ``image`` name this environment
    does not configure while the sandbox is off; a step ``image`` a host execution would ignore
    (:func:`_host_image_warnings`); spec-directory helper scripts that differ from the packaged copy
    (:func:`fabrikant.sources.script_drift_warnings`); a push identity whose installation does not reach the
    project repository with the permissions it needs (:func:`push_identity_warnings`); a ``pr_review``
    ``escalate_on_fix_failure`` without an escalation loop that starts for the pull request
    (:func:`fabrikant.specs.fix_escalation.fix_escalation_warnings`); a ``review`` or ``pr_review`` with the same
    known model as the last ``agent`` step before it (:func:`_review_model_warnings`); on GitLab, an unbalanced
    pair of role tokens (one set, the other falling back to the general token) and a sandboxed step opting into a
    static GitLab token (:func:`_gitlab_identity_warnings`); settings left unset although their
    default changed or will change (:mod:`fabrikant.specs.changing_defaults`). Warnings only, never validation errors.

    The ``github_identity`` token-readable warning is a validation error since 0.3.0
    (see :func:`_validate_step_common`); it is no longer listed here."""
    from .changing_defaults import changing_default_warnings  # local: these modules need this one
    from .fix_escalation import fix_escalation_warnings

    found: list[str] = []
    for lname, ldef in (spec.get("loops") or {}).items():
        if isinstance(ldef, dict):
            found += pushtarget.template_warnings(lname, ldef, spec)
        steps = ldef.get("steps") if isinstance(ldef, dict) else None
        for where, st in _walk_steps(steps, f"loop {lname} step"):
            if "protected" in st:
                found.append(
                    _t("specs.step_protected_deprecated", where=where, key=branchprotection.PROTECTED_BRANCHES_KEY)
                )
    if not sandbox.sandbox_enabled():
        found += [use.unconfigured(error=False) for use in _unconfigured_sandbox_images(spec)]
    if isinstance(path := spec.get("_path"), str) and path:
        found += sources.script_drift_warnings(path)
    if check_push:
        found += push_identity_warnings(spec)
    return (
        found
        + _host_image_warnings(spec)
        + fix_escalation_warnings(spec)
        + _review_model_warnings(spec)
        + _gitlab_identity_warnings(spec)
        + changing_default_warnings(spec)
    )


def _gitlab_identity_warnings(spec: dict) -> list[str]:
    """GitLab-only identity warnings (ADR 0062 amendment 2026-12-24, ADR 0093):

    - Exactly one of the builder/reviewer role token variables is set: the other role falls back to the general
      ``FABRIKANT_GITLAB_TOKEN``.
    - An agent step, or a shell step with ``sandboxed: true``, has ``github_identity`` and
      ``allow_agent_token: true``: the sandbox receives a static GitLab project access token that stays valid
      until someone rotates it.

    GitHub projects get none of these, and no warning contains a token value."""
    try:
        kind = resolve_kind(spec=spec)
    except HostingConfigError:  # an error of :func:`_validate_spec_hosting`
        return []
    if kind != "gitlab":
        return []
    found: list[str] = []
    set_vars = {var for var in GITLAB_ROLE_TOKEN_ENV.values() if os.environ.get(var, "").strip()}
    if len(set_vars) == 1:
        (missing_role, missing_var) = next(
            (role, var) for role, var in GITLAB_ROLE_TOKEN_ENV.items() if var not in set_vars
        )
        found.append(_t("specs.gitlab_role_token_fallback_warning", role=missing_role, missing=missing_var))
    for where, st in _walk_spec_steps(spec):
        sandbox_exposes_token = (
            (st.get("type") == "agent" or (st.get("type") == "shell" and st.get("sandboxed") is True))
            and bool(st.get("github_identity"))
            and st.get("allow_agent_token") is True
        )
        if sandbox_exposes_token:
            found.append(_t("specs.gitlab_sandbox_static_token_warning", where=where))
    return found


def _review_model_warnings(spec: dict) -> list[str]:
    """``review``/``pr_review`` steps whose known model equals the last top-level ``agent`` step's known model.

    Static counterpart of the runtime cold-critic check (reusing :func:`_same_model`); only warns when both
    models are declared in the spec. An unknown model (e.g. from ``FABRIKANT_AGENT_MODEL`` or a connection)
    stays silent, because the run-time check still catches it when the model is resolved. Like the run-time
    tracking in :func:`fabrikant.engine._step_pass`, only top-level ``agent`` steps update the builder model;
    review steps nested in ``verify.checks`` are still compared with the current builder.

    Limit: an ``agent`` step without any backend runs its legacy ``cmd`` and leaves the run's builder model
    unchanged, but the backend can come from the environment, so this check treats such a step like any other."""
    found: list[str] = []
    for lname, ldef in (spec.get("loops") or {}).items():
        if not isinstance(ldef, dict):
            continue
        steps = ldef.get("steps")
        builder_model = ""
        for i, st in enumerate(steps if isinstance(steps, list) else []):
            if not isinstance(st, dict):
                continue
            if st.get("type") == "agent":
                builder_model = str(st.get("model") or "")
            for where, sub in _walk_step(st, f"loop {lname} step {i}"):
                model = str(sub.get("model") or "")
                if sub.get("type") in ("review", "pr_review") and _same_model(model, builder_model):
                    found.append(
                        _t("specs.review_model_equals_builder_model_warning", where=where, model=model.strip())
                    )
    return found


def _host_image_warnings(spec: dict) -> list[str]:
    """Steps whose ``image`` would be ignored because they run on the host (#163). With the sandbox on, the shell
    case is a validation error instead (:func:`_validate_step_common`)."""
    found: list[str] = []
    for where, st in _walk_spec_steps(spec):
        if _image_ignored_on_host(st) and not sandbox.sandbox_enabled():
            found.append(_t("specs.step_image_on_host_warning", where=where))
        if _image_may_be_ignored_by_legacy_agent(st):
            found.append(_t("specs.step_image_legacy_agent_warning", where=where, env_var=BACKEND_ENV_VAR))
        if _image_ignored_by_unsandboxed_agent(st):
            found.append(_t("specs.step_image_agent_sandbox_off_warning", where=where))
    return found


def _log_identity_warnings(projects: dict[str, dict]) -> None:
    """Log :func:`identity_warnings` once per process: specs are reloaded on every tick and request.

    A push identity's installation is asked at most once per (project, identity, root, rules) per process.
    Logged (stderr), not printed: stdout carries the protocol of ``fabrikant mcp``."""
    for name, spec in projects.items():
        policy = pushpolicy.PushPolicy.from_spec(spec)
        key = (name, policy.identity, str(spec.get("root") or ""), repr(policy.to_json()))
        check_push = key not in _checked_push_identities
        if check_push:
            _checked_push_identities.add(key)
        for warning in identity_warnings(spec, check_push=check_push):
            msg = f"{name}: {warning}"
            if msg not in _logged_identity_warnings:
                _logged_identity_warnings.add(msg)
                log.warning("[fabrikant] %s", msg)


def _is_flag_of(st: dict, key: str, step_type: str) -> bool:
    """False if the boolean step key ``key`` is set on another step type or is not a boolean."""
    return key not in st or (st.get("type") == step_type and isinstance(st[key], bool))


# Keys of the replaced step-level push gate (ADR proposal 0078: project-level protected_paths/push_identity now).
_STEP_PUSH_GATE_KEYS = ("approval_paths", "push_identity")


# Step types whose executions run in a sandbox image, so they may name one (`image:`, #163).
_IMAGE_STEP_TYPES = frozenset({"shell", "agent"})


def _validate_pr_review_flags(st: dict, where: str) -> list[str]:
    """Boolean step keys that are only valid on ``pr_review`` steps."""
    errs = []
    if not _is_flag_of(st, "fix_checks_sandboxed", "pr_review"):
        errs.append(_t("specs.fix_checks_sandboxed_only_for_pr_review", where=where))
    if not _is_flag_of(st, "escalate_on_fix_failure", "pr_review"):
        errs.append(_t("specs.escalate_on_fix_failure_only_for_pr_review", where=where))
    if not _is_flag_of(st, "comment_only", "pr_review"):
        errs.append(_t("specs.comment_only_only_for_pr_review", where=where))
    return errs


def _validate_github_identity(st: dict, where: str) -> list[str]:
    """``github_identity`` (ADR 0010): a known token env name on a step type that may hold tokens, and
    ``allow_agent_token`` opt-in when untrusted code runs in the step."""
    gid = st.get("github_identity")
    if gid is None:
        return []
    if st.get("type") not in IDENTITY_STEP_TYPES:
        return [_t("specs.github_identity_only_for_step_types", where=where, v2=sorted(IDENTITY_STEP_TYPES))]
    if gid not in GH_TOKEN_ENV:
        return [_t("specs.github_identity_must_be_one", where=where, v2=sorted(GH_TOKEN_ENV), gid=gid)]
    exposed = st.get("type") == "agent" or (st.get("type") == "shell" and st.get("sandboxed") is True)
    if exposed and not st.get("allow_agent_token"):
        return [_t("specs.github_identity_requires_opt_in", where=where)]
    return []


def _validate_step_common(st: dict, where: str) -> list[str]:
    """Cross-type step fields: `sandboxed` (shell only, ADR 0054), `result_branches` (agent only, #581) and `github_identity` (ADR 0010).

    Checked for every step, so a key on a step type that ignores it fails validation instead of
    being dropped silently at runtime."""
    errs = []
    if not _is_flag_of(st, "sandboxed", "shell"):
        errs.append(_t("specs.sandboxed_only_for_shell", where=where))
    errs += _validate_pr_review_flags(st, where)
    # The step-level push gate of an unreleased stage-1 build: refused, so that such a spec does not push unguarded.
    errs += [_t("specs.step_push_gate_replaced", where=where, key=k) for k in _STEP_PUSH_GATE_KEYS if k in st]
    errs += _validate_step_image(st, where)
    if RESULT_BRANCHES_KEY in st and st.get("type") != "agent":
        errs.append(_t("specs.result_branches_only_for_agent", where=where))
    if RESTART_ON_LOST_SANDBOX_KEY in st:
        if st.get("type") != "agent":
            errs.append(_t("specs.restart_on_lost_sandbox_only_for_agent", where=where))
        elif not isinstance(st[RESTART_ON_LOST_SANDBOX_KEY], bool):
            errs.append(_t("specs.restart_on_lost_sandbox_must_be_bool", where=where))
    if "allow_agent_token" in st and not isinstance(st["allow_agent_token"], bool):
        errs.append(_t("specs.allow_agent_token_must_be_bool", where=where))
    if "helpers" in st:
        errs += _validate_helpers(st, where)
    errs += _validate_github_identity(st, where)
    return errs


def _validate_step_image(st: dict, where: str) -> list[str]:
    """A step's ``image`` (#163): a non-empty name, only on shell/agent steps, and (sandbox on) not on a shell step
    that runs on the host, where it would be ignored silently."""
    if STEP_IMAGE_KEY not in st:
        return []
    if st.get("type") not in _IMAGE_STEP_TYPES:
        return [_t("specs.step_image_wrong_step_type", where=where, types=sorted(_IMAGE_STEP_TYPES))]
    if not sandbox.step_image_name(st):
        return [_t("specs.step_image_not_a_name", where=where)]
    if _image_ignored_on_host(st) and sandbox.sandbox_enabled():
        return [_t("specs.step_image_on_host", where=where)]
    return []


def _validate_shell_env(st: dict, where: str) -> list[str]:
    """A shell step's ``env:`` must not choose the GitHub identity or token-file location (#594)."""
    env = st.get("env")
    if not isinstance(env, dict):
        return []
    return [_t("specs.shell_env_forbidden_key", where=where, key=key) for key in IDENTITY_ENV_VARS if key in env]


def _validate_step_shell(st: dict, where: str, spec: dict) -> list[str]:
    errs = _validate_shell_env(st, where)
    if not st.get("cmd"):
        errs.append(_t("specs.shell_without_cmd", where=where))
    return errs + step_artifacts.validate_step_artifacts(st, where)


def _validate_step_http(st: dict, where: str, spec: dict) -> list[str]:
    if not st.get("url"):
        return [_t("specs.http_without_url", where=where)]
    return []


def _validate_step_llm(st: dict, where: str, spec: dict) -> list[str]:
    if not st.get("prompt"):
        return [_t("specs.llm_without_prompt", where=where)]
    return billing.validate(st, where)


def _validate_step_state(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if st.get("action") not in ("get", "set", "add"):
        errs.append(_t("specs.state_action_must_be_get", where=where, v2=st.get("action")))
    if not st.get("key"):
        errs.append(_t("specs.state_without_key", where=where))
    return errs


def _validate_verify_check(chk: object, where: str, spec: dict) -> list[str]:
    """Errors of one ``verify`` check: a known type, the common step keys and the nested rules of its type."""
    t = chk.get("type") if isinstance(chk, dict) else None
    errs = []
    if t not in step_registry.known_types():
        errs.append(_t("specs.needs_type_in_is", cwhere=where, v2=list(step_registry.known_types()), t=t))
    if not isinstance(chk, dict):
        return errs
    # extra_context also applies to checks (effective_step, ADR 0008): only for LLM step types.
    if extra_context.KEY in chk:
        errs += extra_context.validate(chk[extra_context.KEY], where, t)
    errs += _validate_step_common(chk, where)
    if t == "pr_review":  # nested pr_review needs repo or project github too
        errs += _validate_step_pr_review(chk, where, spec)
    elif t == "verify":  # nested verify: validate its checks recursively
        errs += _validate_step_verify(chk, where, spec)
    elif t == "shell":  # nested shell check: same identity env restriction (#594)
        errs += _validate_shell_env(chk, where)
    elif t == ci_run.STEP_TYPE:  # a check has no approval gate of its own
        errs.append(_t("steps.ci_run.not_in_verify", where=where))
    elif t == "git":  # nested git: same rules as a top-level git step (detach)
        errs += _validate_step_git(chk, where, spec)
    return errs


def _validate_step_verify(st: dict, where: str, spec: dict) -> list[str]:
    checks = st.get("checks")
    if not isinstance(checks, list):
        return [_t("specs.verify_needs_checks_as_a", where=where)]
    errs = []
    for j, chk in enumerate(checks):
        errs += _validate_verify_check(chk, f"{where}: verify-Check {j}", spec)
    return errs


def _validate_agent_tool_lists(st: dict, where: str) -> list[str]:
    """`tools` / `allowed_tools`: a string or list of strings, not empty."""
    errs = []
    for key in ("tools", "allowed_tools"):  # claude_code: --tools / --allowedTools (copilot: tools)
        val = st.get(key)
        if val is None:
            continue
        if not (isinstance(val, str) or (isinstance(val, list) and all(isinstance(v, str) for v in val))):
            errs.append(_t("specs.agent_tool_list_must_be", where=where, key=key, v2=val))
        elif not csv_arg(val):
            # Empty would silently mean "no restriction" (no flag passed) — fail closed instead.
            errs.append(_t("specs.agent_tool_list_empty", where=where, key=key))
    return errs


def _validate_step_agent(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if not (st.get("prompt") or st.get("prompt_file")):
        errs.append(_t("specs.agent_without_prompt_prompt_file", where=where))
    errs += _validate_backend(st, "backend", where, "agent backend")
    errs += billing.validate(st, where)
    if st.get("variant") is not None and not isinstance(st["variant"], str):
        errs.append(_t("specs.agent_variant_must_be_a", where=where, v2=st["variant"]))
    errs += _validate_agent_tool_lists(st, where)
    if st.get("workdir") is not None and not isinstance(st["workdir"], str):
        errs.append(_t("specs.agent_workdir_must_be_a", where=where))
    if st.get("timeout") is not None:
        try:
            t = int(st["timeout"])
            if t <= 0:
                raise ValueError
        except (TypeError, ValueError):
            errs.append(_t("specs.agent_timeout_must_be_a", where=where))
    return errs


def _validate_step_review(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if not st.get("model"):
        errs.append(_t("specs.review_without_model_required_builder", where=where))
    errs += _validate_backend(st, "backend", where, "review backend")
    return errs


# Step types whose `repo` defaults to the project-level `github:`.
REPO_STEP_TYPES = frozenset({"pr", "pr_review", "pr_merge", "issue", "human_gate", "escalation", "ci_run"})


def with_default_repo(spec: dict, step: dict) -> dict:
    """Step with `repo` filled from the project's `github:` when the step has none.

    Recurses into the checks of a `verify` step."""
    if step.get("type") == "verify" and isinstance(step.get("checks"), list):
        checks = [with_default_repo(spec, c) if isinstance(c, dict) else c for c in step["checks"]]
        return {**step, "checks": checks}
    if step.get("type") in REPO_STEP_TYPES and not step.get("repo") and spec.get("github"):
        return {**step, "repo": spec["github"]}
    return step


def _validate_step_alert_route(st: dict, where: str, spec: dict) -> list[str]:
    return alerts.validate_route_step(st, spec, where)


def _validate_step_ci_run(st: dict, where: str, spec: dict) -> list[str]:
    return ci_run.validate_step(st, spec, where) + _validate_int_field(st, "timeout", where, 1)


def _validate_step_pr_review(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if not (st.get("repo") or spec.get("github")):
        errs.append(_t("specs.pr_review_without_repo_owner", where=where))
    if not st.get("model"):
        errs.append(_t("specs.pr_review_without_model_required", where=where))
    errs += _validate_backend(st, "backend", where, "pr_review backend")
    errs += _validate_backend(st, "fix_backend", where, "pr_review fix_backend")
    # max_rounds 0 = review-only (no fix rounds); max_findings >= 1 (ADR 0039).
    errs += _validate_int_field(st, "max_rounds", where, 0)
    errs += _validate_int_field(st, "max_findings", where, 1)
    errs += _validate_pr_review_fix(st, where)
    # Untrusted agent text: only these logins keep their `@mention` in the posted review.
    errs += _validate_pr_review_mentions(st, where)
    return errs


def _validate_step_pr_merge(st: dict, where: str, spec: dict) -> list[str]:
    # update_branch_checks_timeout: seconds to wait for checks/review blockers; 0 = merge at once.
    return _validate_int_field(st, UPDATE_CHECKS_TIMEOUT_KEY, where, 0)


def _validate_step_git(st: dict, where: str, spec: dict) -> list[str]:
    if not st.get("detach"):
        return []
    errs = [] if st.get("branch") else [_t("specs.git_detach_needs_branch", where=where)]
    if st.get("commit") or st.get("push"):
        errs.append(_t("specs.git_detach_no_commit_push", where=where))
    if st.get("track") is False:  # detach reads the branch on origin; track: false means "not from origin"
        errs.append(_t("specs.git_detach_needs_track", where=where))
    return errs


# Step type → validation helper (error list). New step types attach
# an entry + helper here — `_validate_spec` itself does not grow any further.
# `spec` is the whole project def (for step types that need context,
# e.g. `alert_route` checks the route chain across all loops).
_STEP_VALIDATORS: dict[str, Callable[[dict, str, dict], list[str]]] = {
    "shell": _validate_step_shell,
    "git": _validate_step_git,
    "http": _validate_step_http,
    "llm": _validate_step_llm,
    "state": _validate_step_state,
    "verify": _validate_step_verify,
    "agent": _validate_step_agent,
    "review": _validate_step_review,
    "pr_review": _validate_step_pr_review,
    "pr_merge": _validate_step_pr_merge,
    alerts.STEP_TYPE: _validate_step_alert_route,
    ci_run.STEP_TYPE: _validate_step_ci_run,
}


def _validate_step_type(stype: object, where: str) -> list[str]:
    """The step type must be built in or a registered plugin (ADR 0069); the schema only checks `string`."""
    if not isinstance(stype, str) or stype in step_registry.known_types():
        return []
    return [_t("specs.needs_type_in_is", cwhere=where, v2=list(step_registry.known_types()), t=stype)]


def _validate_plugin_step(st: dict, where: str) -> list[str]:
    """Validate a plugin step against the JSON-schema fragment its plugin registered (if any)."""
    stype = st.get("type")
    plugin = step_registry.get_step(stype) if isinstance(stype, str) else None
    if plugin is None or plugin.schema is None:
        return []
    validator = Draft202012Validator(plugin.schema)
    return [
        f"{where}: {'/'.join(str(p) for p in e.absolute_path) or '<step>'}: {e.message}"
        for e in sorted(validator.iter_errors(st), key=lambda e: list(e.absolute_path))
    ]


def _validate_push_policy(spec: dict, *, check_root: bool) -> list[str]:
    """`protected_paths` / `push_identity` (ADR proposal 0078, decision 8); the origin of the project root picks the
    code host whose capability a `decide` rule needs, when `hosting:` does not name it."""
    if spec.get(pushpolicy.PROTECTED_PATHS_KEY) is None and spec.get(pushpolicy.PUSH_IDENTITY_KEY) is None:
        return []
    return pushpolicy.validate(spec, remote=project_remote(spec) if check_root else None)


def _validate_loop_step(spec: dict, lname: str, i: int, st: dict) -> list[str]:
    """Validate the common fields and the type-specific validator of one loop step."""
    errs = []
    where = f"loop {lname} step {i}"
    errs += _validate_approval_when(st, where)
    if extra_context.KEY in st:
        errs += extra_context.validate(st[extra_context.KEY], where, st.get("type"))
    if "approval_reason" in st and not isinstance(st["approval_reason"], str):
        errs.append(_t("specs.approval_reason_must_be_a", where=where))
    if "failure_kind" in st:
        errs += _validate_failure_kind(st, where)
    if "done_marker" in st:
        errs += _validate_done_marker(st, where)
    errs += _validate_report_log(st, where)
    errs += _validate_stale_after(st, where)
    if "fix_round" in st:
        errs += _validate_fix_round(st, where)
    stype = st.get("type")
    errs += _validate_step_type(stype, where)
    errs += _validate_step_common(st, where)
    validator = _STEP_VALIDATORS.get(stype) if isinstance(stype, str) else None
    if validator is not None:
        errs += validator(st, where, spec)
    errs += _validate_plugin_step(st, where)
    return errs


def _validate_spec_lock_keys(spec: dict) -> list[str]:
    """Project and loop names must not contain the lock-key separator (ADR 0020)."""
    errs = []
    for what, value in [("name", spec.get("name"))] + [("loop", ln) for ln in (spec.get("loops") or {})]:
        if isinstance(value, str) and LOCK_KEY_SEP in value:
            errs.append(_t("specs.must_not_contain_lock_key", what=what, value=value, v3=LOCK_KEY_SEP))
    return errs


def _validate_spec_paths(spec: dict, *, check_root: bool) -> list[str]:
    """Check ``root`` exists (unless skipped) and ``env_file`` is a non-empty absolute path."""
    errs = []
    if not spec.get("root") or (check_root and not Path(spec["root"]).is_dir()):
        errs.append(_t("specs.root_missing_or_does_not", v1=spec.get("root")))
    gef = spec.get(SPEC_ENV_FILE_KEY)
    # The schema checks the type (string); only the empty/absolute check here, so errors are not reported twice.
    if isinstance(gef, str) and not gef.strip():
        errs.append(_t("specs.must_be_a_path_string", v1=SPEC_ENV_FILE_KEY, gef=gef))
    elif isinstance(gef, str) and not Path(os.path.expandvars(gef)).expanduser().is_absolute():
        errs.append(_t("specs.must_be_an_absolute_path", v1=SPEC_ENV_FILE_KEY, gef=gef))
    return errs


def _validate_spec_hosting(spec: dict) -> list[str]:
    """A string ``hosting`` must name a registered provider; a ``github`` URL must have a readable host
    (the schema checks non-strings)."""
    hosting_name = spec.get(HOSTING_KEY)
    # The schema type-checks non-strings; only here: a string must be a registered provider.
    if isinstance(hosting_name, str) and hosting_name.strip().lower() not in registered_providers():
        return [_t("specs.must_be_registered_provider", v1=HOSTING_KEY, v2=registered_providers(), name=hosting_name)]
    github_ref = spec.get("github")
    if isinstance(github_ref, str):
        try:
            repo_host(github_ref)
        except HostingConfigError:
            return [_t("specs.github_url_unreadable_host")]
    return []


_MEMORY_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(?:([kmgt])([ib])?)?", re.IGNORECASE)
_CPU_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(m?)")


def _memory_bytes(size: str) -> Decimal | None:
    """A memory quantity in bytes; None: another format.

    Binary forms are 1024-based: ``*i`` suffixes (``4Gi``) and Docker-style lowercase bare suffixes
    (``4g``, what :func:`fabrikant.k8s.manifests.quantity` rewrites to ``4Gi``). A bare uppercase
    suffix (``500M``, ``2G``) is Kubernetes decimal SI, 1000-based — the two must not be conflated,
    or a decimal request would be compared as if it were larger than it is."""
    m = _MEMORY_RE.fullmatch(size)
    if not m:
        return None
    value, suffix, marker = Decimal(m[1]), m[2], m[3]
    if suffix is None:
        return value
    power = " kmgt".index(suffix.lower())
    base = 1000 if marker is None and suffix.isupper() else 1024
    return value * base**power


def _cpu_cores(cpus: str) -> Decimal | None:
    """A CPU quantity (``2``, ``0.5``, ``500m``) in cores; None: another format."""
    m = _CPU_RE.fullmatch(cpus)
    return Decimal(m[1]) / (1000 if m[2] else 1) if m else None


def _validate_sandbox_requests(spec: dict) -> list[str]:
    """A Kubernetes request above its limit: the API server refuses such a pod.

    The limit is the spec's own, else the deployment's when this process runs its steps on Kubernetes.
    An overridden limit without an explicit request is also the request; fields without an override
    keep the manifest defaults. Values in a format the parsers do not know are left to the schema
    (requests) and the runtime (limits)."""
    overrides = sandbox.SandboxOverrides.from_spec(spec)
    memory, cpus = overrides.memory, overrides.cpus
    on_kubernetes = sandbox.sandbox_enabled() and configured_runtime() == KUBERNETES_RUNTIME
    if on_kubernetes:
        deployment = sandbox.SandboxConfig.from_env()
        memory, cpus = memory or deployment.memory, cpus or deployment.cpus
    # A resource override without an explicit request reserves the override itself (#414); the
    # manifest default stays only for fields the spec does not override.
    default_requests = {
        "cpu_request": overrides.cpus or sandbox.RESOURCE_REQUESTS["cpu"],
        "memory_request": overrides.memory or sandbox.RESOURCE_REQUESTS["memory"],
    }
    errs = []
    for key, request, limit_key, limit, parse in (
        ("cpu_request", overrides.cpu_request, "cpus", cpus, _cpu_cores),
        ("memory_request", overrides.memory_request, "memory", memory, _memory_bytes),
    ):
        effective = request or (default_requests[key] if on_kubernetes else "")
        wanted, allowed = parse(effective), parse(limit)
        if wanted is not None and allowed is not None and wanted > allowed:
            errs.append(
                _t(
                    "specs.sandbox_request_over_limit",
                    key=key,
                    request=effective,
                    limit_key=limit_key,
                    limit=limit,
                )
            )
    if overrides.memory:
        work_size = sandbox.SandboxConfig.from_env().work_size
        limit_bytes, work_bytes = _memory_bytes(overrides.memory), _memory_bytes(work_size)
        if limit_bytes is not None and work_bytes is not None and limit_bytes < work_bytes:
            errs.append(
                _t("specs.sandbox_memory_below_work_size", memory=overrides.memory, work_size=work_size),
            )
    capacity = (
        runtime_machine_capacity() if sandbox.sandbox_enabled() and (overrides.memory or overrides.cpus) else None
    )
    if capacity is not None:
        if overrides.memory and capacity.memory_bytes is not None:
            limit_bytes = _memory_bytes(overrides.memory)
            if limit_bytes is not None and limit_bytes > capacity.memory_bytes:
                errs.append(
                    _t(
                        "specs.sandbox_memory_exceeds_machine",
                        memory=overrides.memory,
                        available=format_memory(capacity.memory_bytes),
                    )
                )
        if overrides.cpus and capacity.cpus is not None:
            limit_cpus = _cpu_cores(overrides.cpus)
            if limit_cpus is not None and limit_cpus > capacity.cpus:
                errs.append(
                    _t(
                        "specs.sandbox_cpus_exceeds_machine",
                        cpus=overrides.cpus,
                        available=format_cpus(capacity.cpus),
                    )
                )
    return errs


def _validate_spec_scalars(spec: dict) -> list[str]:
    """``max_parallel``, the sandbox requests and the configured sandbox images (with the sandbox on)."""
    errs = []
    mp = spec.get("max_parallel")
    if mp is not None and (isinstance(mp, bool) or not isinstance(mp, int) or mp < 1):
        errs.append(_t("specs.max_parallel_must_be_int", mp=mp))
    errs += _validate_sandbox_requests(spec)
    # `sandbox.image` and a step's `image` name an operator-configured image (#163, ADR 0054 amendment): with
    # the sandbox on, an unconfigured name is a spec error; with it off the image is never used, so only a warning
    # (identity_warnings).
    if sandbox.sandbox_enabled():
        errs += [use.unconfigured(error=True) for use in _unconfigured_sandbox_images(spec)]
    return errs


def _validate_spec_policies(spec: dict, *, check_root: bool) -> list[str]:
    """Project-level policies: extra_context, push policy, identity, branches and loop access."""
    errs = []
    if extra_context.KEY in spec:
        errs += extra_context.validate(spec[extra_context.KEY], "project", allow_false=False)
    errs += _validate_push_policy(spec, check_root=check_root)
    errs += ci_run.validate_identity(spec)
    errs += branchprotection.validate(spec)
    errs += access_profiles.validate_loop_access(spec)  # loop access: granted/forbidden, built-ins (ADR 0060 §4a)
    return errs


def _validate_spec_metadata(spec: dict, *, check_root: bool) -> list[str]:
    """Validate the spec-level fields outside the loops (names, paths, provider, policies, retry)."""
    errs = _validate_spec_lock_keys(spec)
    errs += _validate_spec_paths(spec, check_root=check_root)
    errs += _validate_spec_hosting(spec)
    errs += _validate_spec_policies(spec, check_root=check_root)
    errs += _validate_spec_scalars(spec)
    if spec.get("retry") is not None:
        errs += _validate_retry_block(spec["retry"], "retry")
    return errs


def _validate_loop_triggers(lname: str, ldef: dict, spec: dict) -> list[str]:
    """Webhook, trigger mapping and per-trigger rules of one loop."""
    errs = []
    triggers = ldef.get("triggers") or []
    for ti, trig in enumerate(triggers):
        if isinstance(trig, dict) and trig.get("type") == "on_webhook":
            errs += webhook.validate_trigger(trig, f"loop {lname} trigger {ti}")
    for i, trig in enumerate(triggers):
        if not isinstance(trig, dict):
            errs.append(_t("specs.loop_trigger_mapping_expected", lname=lname, i=i))
            continue
        errs.extend(_validate_trigger(lname, i, trig, spec))
    return errs


def _validate_loop(lname: str, ldef: dict, spec: dict) -> list[str]:
    """Validate one loop definition (steps presence, triggers, loop options and steps)."""
    steps = ldef.get("steps")
    if not isinstance(steps, list) or not steps:
        return [_t("specs.loop_steps_missing", lname=lname)]
    errs = _validate_loop_triggers(lname, ldef, spec)
    errs += _validate_worktree(lname, ldef, steps)
    errs += _validate_lane(lname, ldef, steps)
    errs += pushtarget.validate_loop(lname, ldef)  # a run pushes to one branch (ADR proposal 0078)
    if "retry" in ldef:
        errs += _validate_retry_block(ldef["retry"], f"loop {lname}.retry")
    errs += datadog.validate_loop(ldef.get("triggers") or [], f"loop {lname}")
    group = ldef.get("exclusive_group")
    # The schema checks the type (string); only the empty check here, so errors are not reported twice.
    if isinstance(group, str) and not group.strip():
        errs.append(_t("specs.loop_exclusive_group_must_be", lname=lname, group=group))
    errs += _validate_retry_cron(spec, lname, ldef)
    for i, st in enumerate(steps):
        if isinstance(st, dict):
            errs += _validate_loop_step(spec, lname, i, st)
    return errs


def _validate_loops(spec: dict) -> list[str]:
    """At least one loop, each a mapping with steps (and its loop-level rules)."""
    loops = spec.get("loops")
    if not isinstance(loops, dict) or not loops:
        return [_t("specs.loops_at_least_one_loop")]
    errs = []
    for lname, ldef in loops.items():
        if not isinstance(ldef, dict):
            errs.append(_t("specs.loop_mapping_expected", lname=lname))
            continue
        errs += _validate_loop(lname, ldef, spec)
    return errs


def _validate_spec(spec: dict, *, check_root: bool = True) -> None:
    # Structural schema (issue #131): types/enums/required fields from
    # src/fabrikant/fabrikant-spec.schema.json; semantic checks follow below.
    errs = schema.validate_spec(spec)
    errs += _validate_spec_metadata(spec, check_root=check_root)
    errs += _validate_loops(spec)
    # Spec snapshot (ADR 0075 stage 2): a referenced file that cannot be part of the run's snapshot
    # (missing prompt, outside the spec directory, symlink, oversized…) refuses the spec at load time
    # instead of failing as "No such file" in a pod that never had the server's spec directory.
    errs += snapshot.load_snapshot_errors(spec)
    if errs:
        raise ValueError(_t("specs.spec_invalid") + "\n  ".join(errs))


def _as_number(value: object) -> float:
    """Number or number string (from `vars`) as float; bool/other → NaN."""
    if isinstance(value, bool):
        return math.nan
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return math.nan


def _validate_poll(value: object, where: str) -> list[str]:
    """Optional `poll` interval: finite number >= 0 (also as a number string from `vars`), no bool.

    The scheduler computes with `float(poll)`; invalid values would otherwise only show up in the
    tick as ValueError or let a NaN interval never/always fire."""
    if value is None:
        return []
    seconds = _as_number(value)
    if not math.isfinite(seconds) or seconds < 0:
        return [_t("specs.poll_must_be_a_finite", where=where, value=value)]
    return []


def _validate_positive_int(trig: dict, key: str, where: str) -> list[str]:
    """Optional trigger field `key`: integer >= 1 (also as a number string from `vars`), no bool."""
    value = trig.get(key)
    if value is None:
        return []
    number = _as_number(value)
    if not math.isfinite(number) or number < 1 or not number.is_integer():
        return [_t("specs.must_be_an_integer_1", where=where, key=key, value=value)]
    return []


def _validate_alert_trigger(lname: str, i: int, trig: dict) -> list[str]:
    """`on_alert`: polled Datadog triggers and push-source triggers have separate validators."""
    validate = datadog.validate_trigger if datadog.is_datadog(trig) else alerts.validate_trigger
    return validate(trig, f"loop {lname} trigger {i}")


def _validate_trigger_skip_blocked(trig: dict, ttype: object, lname: str, i: int) -> list[str]:
    """``skip_blocked`` only with issue reconciliation (event mode would otherwise lose blocked issues)."""
    if trig.get("skip_blocked") and not (ttype == "on_issue" and trig.get("reconcile")):
        # Event mode fires each issue only once — a blocked issue would be
        # lost instead of starting after the blocker is closed (ADR 0031).
        return [_t("specs.loop_trigger_skip_blocked_only", lname=lname, i=i)]
    return []


def _validate_trigger_exclude_labels(trig: dict, ttype: object, lname: str, i: int) -> list[str]:
    """``exclude_labels``: only non-empty string lists on issue/PR triggers."""
    exclude = trig.get("exclude_labels")
    if exclude is not None and (
        ttype not in ("on_issue", "on_pr")
        or not isinstance(exclude, list)
        or not all(isinstance(x, str) and x for x in exclude)
    ):
        return [_t("specs.loop_trigger_exclude_labels", lname=lname, i=i, exclude=exclude)]
    return []


def _validate_trigger_start_forks(trig: dict, ttype: object, lname: str, i: int) -> list[str]:
    """``on_start`` (cron only) and ``forks`` (on_pr only), both booleans."""
    errs = []
    on_start = trig.get("on_start")
    if on_start is not None and (ttype != "cron" or not isinstance(on_start, bool)):
        errs.append(_t("specs.loop_trigger_on_start_only", lname=lname, i=i, on_start=on_start))
    forks = trig.get("forks")
    if forks is not None and (ttype != "on_pr" or not isinstance(forks, bool)):
        errs.append(_t("specs.loop_trigger_forks_only", lname=lname, i=i, forks=forks))
    return errs


def _validate_trigger_common(trig: dict, ttype: object, lname: str, i: int) -> list[str]:
    """Trigger flags: skip_blocked, exclude_labels, on_start and forks."""
    errs = _validate_trigger_skip_blocked(trig, ttype, lname, i)
    errs += _validate_trigger_exclude_labels(trig, ttype, lname, i)
    errs += _validate_trigger_start_forks(trig, ttype, lname, i)
    return errs


def _validate_trigger_on_pr(trig: dict, lname: str, i: int) -> list[str]:
    """``on_pr`` filters: ``states`` and ``reconcile``."""
    errs = []
    states = trig.get("states")
    if states is not None and (
        not isinstance(states, list) or not states or any(s not in config.PR_STATES for s in states)
    ):
        errs.append(_t("specs.loop_trigger_on_pr_states", lname=lname, i=i, v3=list(config.PR_STATES), states=states))
    rec = trig.get("reconcile")
    if rec is not None and not isinstance(rec, bool) and rec not in config.RECONCILE_MODES:
        errs.append(
            _t("specs.loop_trigger_on_pr_reconcile", lname=lname, i=i, v3=list(config.RECONCILE_MODES), rec=rec)
        )
    return errs


def _validate_trigger(lname: str, i: int, trig: dict, spec: dict) -> list[str]:
    """Validates a trigger def; returns a list of error messages.

    `on_issue`/`on_pr` need a repo (trigger or spec level) — without a
    repo the trigger would silently never fire (config error instead of silent no-op).
    """
    errs = []
    ttype = trig.get("type")
    if ttype not in config.TRIGGER_TYPES:
        return errs  # unknown type: reported by the schema (enum), no duplicate here
    where = f"loop {lname} trigger {i}"
    if ttype == "on_slack":
        errs += slack.validate_trigger(trig, where)
        for key in ("max_pages", "max_alert_chars"):
            errs += _validate_positive_int(trig, key, where)
    if ttype in config.POLL_TRIGGER_TYPES:
        errs += _validate_poll(trig.get("poll"), where)
    if ttype in ("on_issue", "on_pr") and not (trig.get("repo") or spec.get("github")):
        errs.append(_t("specs.loop_trigger_without_repo_trigger", lname=lname, i=i, ttype=ttype))
    if ttype == alerts.TRIGGER_TYPE:
        errs += _validate_alert_trigger(lname, i, trig)
    errs += _validate_trigger_common(trig, ttype, lname, i)
    if ttype == "on_pr":
        errs += _validate_trigger_on_pr(trig, lname, i)
    return errs
