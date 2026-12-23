"""Step: workflow_dispatch (start a CI workflow as the project's dispatch identity and wait for its result).

The credential is a server-side effect capability (:class:`~fabrikant.hosting.WorkflowDispatch`, as in ADR 0078
decision 9): the identity's token is minted here, stays in this process and is never handed to an agent, a shell step
or a sandbox. The step always waits for a human first: spec validation requires ``approval: true`` and refuses the
step inside ``verify``, whose checks have no gate of their own; the handler checks it again.

``workflow`` and ``ref`` are literals, so run variables (which may hold agent or issue text) reach the workflow only
as ``workflow_inputs``, which the approval card shows.

Later steps read ``{workflow_run_url}`` and ``{workflow_conclusion}`` (the host's value, ``timed_out_waiting`` when the
wait ended first), also with ``gate: false``."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping

from .. import cancellation, pushpolicy
from ..context import _substitute, missing_vars
from ..failures import ConfigError, FailureKind, failed
from ..hosting import HostingError, WorkflowRun, current_spec, workflow_dispatch_host
from ..i18n import t

IDENTITY_KEY = "dispatch_identity"
STEP_TYPE = "workflow_dispatch"
DEFAULT_TIMEOUT_S = 3600
POLL_INTERVAL_S = 30
CONCLUSION_SUCCESS = "success"
CONCLUSION_FAILURE = "failure"
STILL_RUNNING = "timed_out_waiting"
RUN_URL_VAR = "workflow_run_url"
CONCLUSION_VAR = "workflow_conclusion"
#: A workflow file name, not a path; the host resolves it below its workflow directory.
WORKFLOW_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.ya?ml")
REF_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")


def _is_literal(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate_step(step: Mapping[str, object], spec: Mapping[str, object], where: str) -> list[str]:
    """Spec errors of a ``workflow_dispatch`` step."""
    errs = []
    if step.get("approval") is not True:
        errs.append(t("steps.workflow_dispatch.needs_approval", where=where))
    if not _is_literal(step.get("workflow"), WORKFLOW_RE):
        errs.append(t("steps.workflow_dispatch.workflow_literal", where=where))
    if not _is_literal(step.get("ref"), REF_RE):
        errs.append(t("steps.workflow_dispatch.ref_literal", where=where))
    if not (step.get("repo") or spec.get("github")):
        errs.append(t("steps.workflow_dispatch.needs_repo", where=where))
    identity = spec.get(IDENTITY_KEY)
    if identity is None:
        errs.append(t("steps.workflow_dispatch.needs_identity", where=where, key=IDENTITY_KEY))
    elif error := pushpolicy.identity_name_error(identity, key=IDENTITY_KEY):
        errs.append(f"{where}: {error}")
    elif identity == spec.get(pushpolicy.PUSH_IDENTITY_KEY):
        errs.append(t("steps.workflow_dispatch.identity_is_pusher", where=where, key=IDENTITY_KEY))
    return errs


def input_templates(step: Mapping[str, object], ctx: Mapping[str, object]) -> dict[str, str]:
    """The inputs this run sends, not filled in yet: without each ``optional_inputs`` one whose variable is unset.

    Also the source of the approval card, so the card and the dispatch agree on what is left out."""
    raw = step.get("workflow_inputs") or {}
    if not isinstance(raw, Mapping):
        raise ConfigError(t("steps.workflow_dispatch.inputs_mapping"))
    optional = step.get("optional_inputs")
    names = optional if isinstance(optional, list) else []
    return {str(k): str(v) for k, v in raw.items() if k not in names or not missing_vars(str(v), ctx)}


def _inputs(step: Mapping[str, object], ctx: Mapping[str, object]) -> dict[str, str]:
    """The workflow inputs with run variables filled in; an empty value is left out, an unknown variable refused."""
    values = {}
    for name, template in input_templates(step, ctx).items():
        if missing := missing_vars(template, ctx):
            raise ConfigError(t("steps.workflow_dispatch.unknown_vars", name=name, names=", ".join(missing)))
        if value := _substitute(template, ctx).strip():
            values[name] = value
    return values


def _result(ctx: dict, run: WorkflowRun) -> dict:
    """Step result of a completed run. Only ``failure`` is the workflow's own verdict (``outcome``)."""
    ctx[CONCLUSION_VAR] = run.conclusion
    summary = t("steps.workflow_dispatch.finished", conclusion=run.conclusion or "?", url=run.url)
    if run.conclusion == CONCLUSION_SUCCESS:
        return {"ok": True, "summary": summary}
    return failed(summary, FailureKind.OUTCOME if run.conclusion == CONCLUSION_FAILURE else FailureKind.ENVIRONMENT)


def _step_workflow_dispatch(ctx: dict, step: dict, emit) -> dict:
    """Start the workflow, then poll its run until it completes or ``timeout`` seconds passed."""
    spec = current_spec()
    if errors := validate_step(step, spec, STEP_TYPE):
        raise ConfigError("; ".join(errors))
    host = workflow_dispatch_host(spec)
    if host is None:
        raise ConfigError(t("steps.workflow_dispatch.host_unsupported"))
    repo, identity = str(step.get("repo") or spec.get("github")), str(spec[IDENTITY_KEY])
    timeout = int(step.get("timeout", DEFAULT_TIMEOUT_S))
    inputs = _inputs(step, ctx)
    run_ref = {"project": ctx.get("project"), "run_id": ctx.get("run_id")}
    cancellation.wait(0, **run_ref)  # a cancel recorded before the side effect wins
    try:
        run = host.dispatch_workflow(repo, identity, step["workflow"], step["ref"], inputs)
    except (HostingError, OSError) as e:
        # Never retried automatically: the host may have started the run before the connection broke.
        return failed(t("steps.workflow_dispatch.not_started", error=e), FailureKind.ENVIRONMENT)
    ctx[RUN_URL_VAR], ctx[CONCLUSION_VAR] = run.url, STILL_RUNNING
    emit(t("steps.workflow_dispatch.started", workflow=step["workflow"], url=run.url))
    deadline = time.monotonic() + timeout
    while not run.completed:
        if time.monotonic() >= deadline:
            return failed(t("steps.workflow_dispatch.timeout", timeout=timeout, url=run.url), FailureKind.ENVIRONMENT)
        cancellation.wait(POLL_INTERVAL_S, **run_ref, deadline=deadline)
        try:
            run = host.workflow_run(repo, identity, run.id)
        except (HostingError, OSError) as e:
            emit(t("steps.workflow_dispatch.poll_failed", error=e))
    return _result(ctx, run)
