"""Step: ci_run (start a CI run as the project's CI identity and wait for its result).

The credential is a server-side effect capability (:class:`~fabrikant.hosting.CiRunner`, as in ADR 0078
decision 9): the identity's token is minted here, stays in this process and is never handed to an agent, a shell step
or a sandbox. The step always waits for a human first: spec validation requires ``approval: true`` and refuses the
step inside ``verify``, whose checks have no gate of their own; the handler checks it again.

``workflow`` and ``ref`` are literals, so run variables (which may hold agent or issue text) reach the CI run only
as ``ci_inputs``, which the approval card shows. Whether ``workflow`` is required and what names one is the code host's
rule (:meth:`~fabrikant.hosting.CiRunner.workflow_error`), checked at spec load.

Later steps read ``{ci_run_url}`` and ``{ci_conclusion}`` (a :class:`~fabrikant.hosting.CiConclusion` value, the
same on every host, or ``timed_out_waiting`` when the wait ended first), also with ``gate: false``.

A step starts at most one CI run, over all attempts of its run: it stores a :class:`StartNote` before and after the
start, and a retry (``retry_of``) or resume that finds one waits for that run. If its inputs differ from the ones that
run got, the run log and the step summary say so. Only a start that was definitely refused leaves no note: a retry then
starts again."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace

from .. import cancellation, pushpolicy
from ..context import _substitute, missing_vars
from ..failures import ConfigError, FailureKind, failed
from ..gitauth import project_remote
from ..hosting import (
    CiConclusion,
    CiRun,
    CiRunner,
    HostingConfigError,
    HostingError,
    HostingRefused,
    ci_runner_host,
    current_spec,
    repo_host,
)
from ..hosting.select import HOSTING_KEY
from ..i18n import t
from ..runs import get_run, linked_runs
from ..steprecords import RUNNING_STEP_CTX, RunningStep
from ..validation import validate_branch_name

IDENTITY_KEY = "ci_identity"
INPUTS_KEY = "ci_inputs"
OPTIONAL_INPUTS_KEY = "optional_inputs"
STEP_TYPE = "ci_run"
DEFAULT_TIMEOUT_S = 3600
POLL_INTERVAL_S = 30
#: Errors after which no run was started, or its state can never be read (see :class:`~fabrikant.hosting.CiRunner`).
DEFINITE_REFUSALS = (HostingRefused, HostingConfigError)
#: ``{ci_conclusion}`` when the wait ended before the run did; not a result of the run.
STILL_RUNNING = "timed_out_waiting"
RUN_URL_VAR = "ci_run_url"
CONCLUSION_VAR = "ci_conclusion"


def _repo(step: Mapping[str, object], spec: Mapping[str, object]) -> str:
    """The step's repository, else the project's; empty if neither names one."""
    return str(step.get("repo") or spec.get("github") or "")


def _host(step: Mapping[str, object], spec: Mapping[str, object]) -> CiRunner:
    """The code host that runs the step's CI. Without ``hosting:`` the repository picks it when it is a URL, else
    the project's origin does: a bare ``owner/name`` names no host. :class:`HostingConfigError` if the host lacks the
    capability: spec validation refuses the step then, before a human approves a run that cannot start."""
    repo = _repo(step, spec)
    remote = repo if spec.get(HOSTING_KEY) or repo_host(repo) else project_remote(spec)
    if (host := ci_runner_host(dict(spec), remote)) is None:
        raise HostingConfigError(t("steps.ci_run.host_unsupported"))
    return host


def _workflow_error(step: Mapping[str, object], spec: Mapping[str, object]) -> str | None:
    """What is wrong with ``workflow`` or its host: a literal on every host, the rest is the host's rule."""
    workflow = step.get("workflow")
    if workflow is not None and not (isinstance(workflow, str) and workflow.strip() and not missing_vars(workflow, {})):
        return t("steps.ci_run.workflow_literal")
    try:
        return _host(step, spec).workflow_error(workflow)
    except HostingError as e:
        return str(e)


def validate_identity(spec: Mapping[str, object]) -> list[str]:
    """Spec errors of the project key ``ci_identity``, checked with or without a ``ci_run`` step."""
    identity = spec.get(IDENTITY_KEY)
    if identity is None:
        return []
    if error := pushpolicy.identity_name_error(identity, key=IDENTITY_KEY):
        return [error]
    if identity == spec.get(pushpolicy.PUSH_IDENTITY_KEY):
        return [t("steps.ci_run.identity_is_pusher", key=IDENTITY_KEY)]
    return []


def _ref_error(ref: object) -> str | None:
    """Why ``ref`` is no literal name that git accepts, ``None`` if it is one. The rules are those of a branch name."""
    try:
        validate_branch_name(ref if isinstance(ref, str) else "")
    except ValueError as e:
        return str(e)
    return None


def _optional_names(step: Mapping[str, object]) -> list[str]:
    """The input names in ``optional_inputs``."""
    names = step.get(OPTIONAL_INPUTS_KEY)
    return [str(name) for name in names] if isinstance(names, list) else []


def _unknown_optional_names(step: Mapping[str, object]) -> list[str]:
    """The ``optional_inputs`` that name no input, e.g. a typo: the input meant would fail the step when unset."""
    inputs = step.get(INPUTS_KEY)
    known = {str(name) for name in inputs} if isinstance(inputs, Mapping) else set()
    return [name for name in _optional_names(step) if name not in known]


def validate_step(step: Mapping[str, object], spec: Mapping[str, object], where: str) -> list[str]:
    """Spec errors of a ``ci_run`` step. Those of the identity itself: :func:`validate_identity`."""
    errs = []
    if step.get("approval") is not True:
        errs.append(t("steps.ci_run.needs_approval", where=where))
    if error := _workflow_error(step, spec):
        errs.append(f"{where}: {error}")
    if error := _ref_error(step.get("ref")):
        errs.append(t("steps.ci_run.ref_literal", where=where, error=error))
    if unknown := _unknown_optional_names(step):
        errs.append(t("steps.ci_run.optional_unknown", where=where, names=", ".join(unknown)))
    if not _repo(step, spec):
        errs.append(t("steps.ci_run.needs_repo", where=where))
    if spec.get(IDENTITY_KEY) is None:
        errs.append(t("steps.ci_run.needs_identity", where=where, key=IDENTITY_KEY))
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
    raw = step.get(INPUTS_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):  # also an empty list, which is no "no inputs"
        raise ConfigError(t("steps.ci_run.inputs_mapping"))
    names = _optional_names(step)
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


def _inputs_digest(inputs: Mapping[str, str]) -> str:
    """A digest that tells whether two starts had the same inputs, without storing their values."""
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class StartNote:
    """What the step durably records about its start, as its output: before the start without a run, then with it.

    A retry or resume that finds the note waits for its run, or refuses when the start's outcome is unknown."""

    repo: str
    workflow: str
    ref: str
    inputs_digest: str = ""
    run_id: str = ""
    url: str = ""

    def to_output(self) -> str:
        return json.dumps({STEP_TYPE: asdict(self)})

    @classmethod
    def from_output(cls, output: str) -> StartNote | None:
        """The note in a step's output; ``None`` if it holds none."""
        try:
            return cls(**json.loads(output)[STEP_TYPE])
        except (ValueError, KeyError, TypeError):
            return None

    def same_start(self, other: StartNote) -> bool:
        """Whether both start the same workflow. Inputs do not count, as they may name the attempt (``{run_id}``):
        a difference is reported (:func:`_wait_for_earlier`), but starts no second run."""
        return (self.repo, self.workflow, self.ref) == (other.repo, other.workflow, other.ref)


def _earlier_start(ctx: Mapping[str, object], step: RunningStep, wanted: StartNote) -> StartNote | None:
    """The start this step already made, in this run or in the nearest run it retries."""
    project, run_id = str(ctx["project"]), str(ctx["run_id"])
    own = get_run(run_id, project)
    for record in ([own] if own else []) + linked_runs(run_id, project, "retry_of"):
        note = StartNote.from_output(step.output_in(record))
        if note and note.same_start(wanted):
            return note
    return None


def _result(ctx: dict, run: CiRun) -> dict:
    """Step result of a completed run. Only ``failure`` is the CI run's own verdict (``outcome``).

    The summary shows the host's own word, which says more than ``other``."""
    conclusion = run.conclusion or CiConclusion.OTHER
    ctx[CONCLUSION_VAR] = conclusion.value
    summary = t("steps.ci_run.finished", conclusion=run.raw_conclusion or conclusion.value, url=run.url)
    if conclusion is CiConclusion.SUCCESS:
        return {"ok": True, "summary": summary}
    return failed(summary, FailureKind.OUTCOME if conclusion is CiConclusion.FAILURE else FailureKind.ENVIRONMENT)


def _wait(ctx: dict, step: Mapping[str, object], host: CiRunner, note: StartNote, emit) -> dict:
    """Poll the run of ``note``, at once and then at intervals, until it completes, it can never be read or ``timeout``
    seconds passed."""
    ctx[RUN_URL_VAR], ctx[CONCLUSION_VAR] = note.url, STILL_RUNNING
    identity = str(current_spec()[IDENTITY_KEY])
    timeout = int(str(step.get("timeout", DEFAULT_TIMEOUT_S)))
    deadline = time.monotonic() + timeout
    while True:
        try:
            run = host.ci_run(note.repo, identity, note.run_id)
            if run.completed:
                return _result(ctx, run)
        except DEFINITE_REFUSALS as e:
            return failed(t("steps.ci_run.poll_refused", error=e, url=note.url), FailureKind.ENVIRONMENT)
        except (HostingError, OSError) as e:
            emit(t("steps.ci_run.poll_failed", error=e))
        if time.monotonic() >= deadline:
            return failed(t("steps.ci_run.timeout", timeout=timeout, url=note.url), FailureKind.ENVIRONMENT)
        cancellation.wait(POLL_INTERVAL_S, project=ctx["project"], run_id=ctx["run_id"], deadline=deadline)


def _wait_for_earlier(
    ctx: dict, step: Mapping[str, object], host: CiRunner, earlier: StartNote, digest: str, emit
) -> dict:
    """Wait for the run of ``earlier``. The approval card showed this attempt's inputs (``digest``), so if that run got
    other ones, the run log and the summary say whose result this is."""
    emit(t("steps.ci_run.resumed", workflow=workflow_label(step), url=earlier.url))
    if earlier.inputs_digest == digest:
        return _wait(ctx, step, host, earlier, emit)
    notice = t("steps.ci_run.other_inputs")
    emit(f"  {notice}")
    result = _wait(ctx, step, host, earlier, emit)
    return {**result, "summary": f"{result['summary']} - {notice}"}


def _step_ci_run(ctx: dict, step: dict, emit) -> dict:
    """Start the CI run, or find the one an interrupted attempt started, and wait for it."""
    spec = current_spec()
    if errors := validate_step(step, spec, STEP_TYPE) + validate_identity(spec):
        raise ConfigError("; ".join(errors))
    host, running = _host(step, spec), ctx[RUNNING_STEP_CTX]
    inputs = _inputs_to_send(step, ctx)  # before the search: an unknown variable is an error on every attempt
    note = StartNote(_repo(step, spec), str(step.get("workflow") or ""), step["ref"], _inputs_digest(inputs))
    if earlier := _earlier_start(ctx, running, note):
        running.save_output(earlier.to_output())  # the next attempt finds it here too
        if not earlier.run_id:
            return _kept(failed(t("steps.ci_run.start_unknown"), FailureKind.ENVIRONMENT), earlier)
        return _kept(_wait_for_earlier(ctx, step, host, earlier, note.inputs_digest, emit), earlier)
    cancellation.wait(0, project=ctx["project"], run_id=ctx["run_id"])  # a cancel before the side effect wins
    # Stored before the start: a process that dies in between leaves a trace, so no attempt starts a second run.
    running.save_output(note.to_output())
    try:
        run = host.start_ci_run(note.repo, str(spec[IDENTITY_KEY]), step.get("workflow"), note.ref, inputs)
    except DEFINITE_REFUSALS as e:
        running.save_output("")  # certainly no run: without the note, a retry starts again
        return failed(t("steps.ci_run.refused", error=e), FailureKind.ENVIRONMENT)
    except (HostingError, OSError) as e:
        # Never tried again: the host may have started the run before the connection broke.
        return _kept(failed(t("steps.ci_run.not_started", error=e), FailureKind.ENVIRONMENT), note)
    note = replace(note, run_id=run.id, url=run.url)
    running.save_output(note.to_output())
    emit(t("steps.ci_run.started", workflow=workflow_label(step), url=run.url))
    return _kept(_wait(ctx, step, host, note, emit), note)


def _kept(result: dict, note: StartNote) -> dict:
    """``result`` with ``note`` as its output, which the engine would otherwise clear on a failure."""
    return {**result, "output": note.to_output()}
