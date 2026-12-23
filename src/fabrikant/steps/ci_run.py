"""Step: ci_run (start a CI run as the project's CI identity and wait for its result).

The credential is a server-side effect capability (:class:`~fabrikant.hosting.CiRunner`, as in ADR 0078
decision 9): the identity's token is minted here, stays in this process and is never handed to an agent, a shell step
or a sandbox. The step always waits for a human first: spec validation requires ``approval: true`` and refuses the
step inside ``verify``, whose checks have no gate of their own; the handler checks it again.

``workflow`` and ``ref`` are literals, so run variables (which may hold agent or issue text) reach the CI run only
as ``ci_inputs``, which the approval card shows. Whether ``workflow`` is required and what names one is the code host's
rule (:meth:`~fabrikant.hosting.CiRunner.workflow_error`), checked at spec load.

Later steps read ``{ci_run_url}`` and ``{ci_conclusion}`` (a :class:`~fabrikant.hosting.CiConclusion` value, the
same on every host, or ``timed_out_waiting`` when the wait ended first), also with ``gate: false``."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping

from .. import cancellation, pushpolicy
from ..context import _substitute, missing_vars
from ..failures import ConfigError, FailureKind, failed
from ..gitauth import project_remote
from ..hosting import CiConclusion, CiRun, CiRunner, HostingError, ci_runner_host, current_spec, repo_host
from ..hosting.select import HOSTING_KEY
from ..i18n import t

IDENTITY_KEY = "ci_identity"
INPUTS_KEY = "ci_inputs"
STEP_TYPE = "ci_run"
DEFAULT_TIMEOUT_S = 3600
POLL_INTERVAL_S = 30
#: ``{ci_conclusion}`` when the wait ended before the run did; not a result of the run.
STILL_RUNNING = "timed_out_waiting"
RUN_URL_VAR = "ci_run_url"
CONCLUSION_VAR = "ci_conclusion"
REF_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")


def _repo(step: Mapping[str, object], spec: Mapping[str, object]) -> str:
    """The step's repository, else the project's; empty if neither names one."""
    return str(step.get("repo") or spec.get("github") or "")


def _host(step: Mapping[str, object], spec: Mapping[str, object]) -> CiRunner | None:
    """The code host that runs the step's CI. Without ``hosting:`` the repository picks it when it is a URL, else
    the project's origin does: a bare ``owner/name`` names no host."""
    repo = _repo(step, spec)
    remote = repo if spec.get(HOSTING_KEY) or repo_host(repo) else project_remote(spec)
    return ci_runner_host(dict(spec), remote)


def _workflow_error(step: Mapping[str, object], spec: Mapping[str, object]) -> str | None:
    """What is wrong with ``workflow``: it is a literal on every host, the rest is the host's rule."""
    workflow = step.get("workflow")
    if workflow is not None and not (isinstance(workflow, str) and workflow.strip() and not missing_vars(workflow, {})):
        return t("steps.ci_run.workflow_literal")
    try:
        host = _host(step, spec)
    except HostingError as e:
        return str(e)
    return host.workflow_error(workflow) if host else None  # a host without the capability is refused by the step


def validate_step(step: Mapping[str, object], spec: Mapping[str, object], where: str) -> list[str]:
    """Spec errors of a ``ci_run`` step."""
    errs = []
    if step.get("approval") is not True:
        errs.append(t("steps.ci_run.needs_approval", where=where))
    if error := _workflow_error(step, spec):
        errs.append(f"{where}: {error}")
    ref = step.get("ref")
    if not (isinstance(ref, str) and REF_RE.fullmatch(ref)):
        errs.append(t("steps.ci_run.ref_literal", where=where))
    if not _repo(step, spec):
        errs.append(t("steps.ci_run.needs_repo", where=where))
    identity = spec.get(IDENTITY_KEY)
    if identity is None:
        errs.append(t("steps.ci_run.needs_identity", where=where, key=IDENTITY_KEY))
    elif error := pushpolicy.identity_name_error(identity, key=IDENTITY_KEY):
        errs.append(f"{where}: {error}")
    elif identity == spec.get(pushpolicy.PUSH_IDENTITY_KEY):
        errs.append(t("steps.ci_run.identity_is_pusher", where=where, key=IDENTITY_KEY))
    return errs


def workflow_label(step: Mapping[str, object]) -> str:
    """The step's workflow for messages and the approval card; ``-`` on a host that needs none."""
    return str(step.get("workflow") or "-")


def _input_text(value: object) -> str:
    """An input value as the text a CI run gets: a string as it is, a boolean or number as JSON (``true``, ``0.5``).

    ``str`` would send Python's ``True``, which a boolean workflow input does not accept."""
    return value if isinstance(value, str) else json.dumps(value)


def _input_templates(step: Mapping[str, object], ctx: Mapping[str, object]) -> dict[str, str]:
    """The inputs of this run, not filled in yet: without each ``optional_inputs`` one whose variable is unset."""
    raw = step.get(INPUTS_KEY) or {}
    if not isinstance(raw, Mapping):
        raise ConfigError(t("steps.ci_run.inputs_mapping"))
    optional = step.get("optional_inputs")
    names = optional if isinstance(optional, list) else []
    templates = {str(k): _input_text(v) for k, v in raw.items()}
    return {k: v for k, v in templates.items() if k not in names or not missing_vars(v, ctx)}


def filled_inputs(step: Mapping[str, object], ctx: Mapping[str, object]) -> dict[str, str]:
    """The inputs with run variables filled in, without the empty ones; an unknown variable stays as written.

    The approval card and the started run both use this, so a human approves exactly what is sent."""
    filled = {name: _substitute(template, ctx).strip() for name, template in _input_templates(step, ctx).items()}
    return {name: value for name, value in filled.items() if value}


def _inputs_to_send(step: Mapping[str, object], ctx: Mapping[str, object]) -> dict[str, str]:
    """:func:`filled_inputs`, but an unknown variable is refused."""
    for name, template in _input_templates(step, ctx).items():
        if missing := missing_vars(template, ctx):
            raise ConfigError(t("steps.ci_run.unknown_vars", name=name, names=", ".join(missing)))
    return filled_inputs(step, ctx)


def _result(ctx: dict, run: CiRun) -> dict:
    """Step result of a completed run. Only ``failure`` is the CI run's own verdict (``outcome``).

    The summary shows the host's own word, which says more than ``other``."""
    conclusion = run.conclusion or CiConclusion.OTHER
    ctx[CONCLUSION_VAR] = conclusion.value
    summary = t("steps.ci_run.finished", conclusion=run.raw_conclusion or conclusion.value, url=run.url)
    if conclusion is CiConclusion.SUCCESS:
        return {"ok": True, "summary": summary}
    return failed(summary, FailureKind.OUTCOME if conclusion is CiConclusion.FAILURE else FailureKind.ENVIRONMENT)


def _step_ci_run(ctx: dict, step: dict, emit) -> dict:
    """Start the CI run, then poll it until it completes or ``timeout`` seconds passed."""
    spec = current_spec()
    if errors := validate_step(step, spec, STEP_TYPE):
        raise ConfigError("; ".join(errors))
    host = _host(step, spec)
    if host is None:
        raise ConfigError(t("steps.ci_run.host_unsupported"))
    repo, identity = _repo(step, spec), str(spec[IDENTITY_KEY])
    timeout = int(step.get("timeout", DEFAULT_TIMEOUT_S))
    inputs = _inputs_to_send(step, ctx)
    run_ref = {"project": ctx.get("project"), "run_id": ctx.get("run_id")}
    cancellation.wait(0, **run_ref)  # a cancel recorded before the side effect wins
    try:
        run = host.start_ci_run(repo, identity, step.get("workflow"), step["ref"], inputs)
    except (HostingError, OSError) as e:
        # Never retried automatically: the host may have started the run before the connection broke.
        return failed(t("steps.ci_run.not_started", error=e), FailureKind.ENVIRONMENT)
    ctx[RUN_URL_VAR], ctx[CONCLUSION_VAR] = run.url, STILL_RUNNING
    emit(t("steps.ci_run.started", workflow=workflow_label(step), url=run.url))
    deadline = time.monotonic() + timeout
    while not run.completed:
        if time.monotonic() >= deadline:
            return failed(t("steps.ci_run.timeout", timeout=timeout, url=run.url), FailureKind.ENVIRONMENT)
        cancellation.wait(POLL_INTERVAL_S, **run_ref, deadline=deadline)
        try:
            run = host.ci_run(repo, identity, run.id)
        except (HostingError, OSError) as e:
            emit(t("steps.ci_run.poll_failed", error=e))
    return _result(ctx, run)
