"""The run's push branch: a run pushes to exactly one branch, bound by the engine (ADR proposal 0078, decision 8).

Every pushing step of a loop names the same branch template (:func:`loop_template`, checked at spec load by
:func:`validate_loop`):

- a ``git`` step with ``push: true`` pushes the branch of the last ``git`` step with a ``branch`` up to and including
  itself, else the worktree's branch (``{branch}``);
- a ``pr_review`` step with fix rounds pushes the same branch, or the pull request's head (``{pr_head_ref}``) when no
  ``git`` step named one before it.

A loop without pushing steps takes its last ``git`` ``branch`` template, else the pull request's head for an
``on_pr`` loop; agents pushing with ``python -m fabrikant.push`` push to it.

The engine resolves the template with the run's start variables — trigger data and ``initial_vars``, before any step
ran — and stores the result on the run record at once (:data:`PUSH_BRANCH_FIELD`; the run store refuses to change it
once set). A resumed run never resolves it: its variables include what steps, LLMs and agents produced, which must not
choose the branch. A template that does not resolve at start leaves the run unbound (its pushes are refused), except
for the pull request's head: the ``pr_review`` step binds it from the code host's answer
(:meth:`RunTarget.bind_pr_head`), also after a resume.

Start variables are only as trusted as whoever can start runs: a manual, API or MCP start passes ``initial_vars`` and
so picks the branch within the template (protected branches still apply). :func:`template_warnings` names templates
that use variables a loop's triggers do not provide.

The push policy (:func:`fabrikant.pushpolicy.evaluate`) reads the binding by run id from the run record: in-process
through :func:`bound_branch` (the engine names the running run with :func:`run_context`), for ``git_push`` requests
through the run they must name (:func:`run_branch`). A subprocess of a run (``python -m fabrikant.push``) gets it with
the rest of the policy (:func:`fabrikant.pushpolicy.subprocess_env`, cooperative until issue #338). Outside a run (a
human at a terminal) nothing is bound and nothing is checked here.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .context import _PLACEHOLDER_RE, _substitute, missing_vars
from .failures import GitError
from .i18n import t
from .runmodel import PUSH_BRANCH_FIELD
from .validation import validate_branch_name

WORKDIR_TEMPLATE = "{branch}"  # the worktree's branch, set by the engine
PR_HEAD_TEMPLATE = "{pr_head_ref}"  # the head branch of the run's pull request (on_pr trigger or host answer)
PR_HEAD_BRANCH_TEMPLATE = "{pr_head_branch}"  # start variable naming the same head branch (PR-branch loops)


# ── the loop's template ──────────────────────────────────────────────────────


def _fix_rounds(step: Mapping[str, object]) -> bool:
    """Whether a ``pr_review`` step may push fixes (``max_rounds`` > 0, default 2; a template string counts)."""
    rounds = step.get("max_rounds", 2)
    if isinstance(rounds, bool):
        return bool(rounds)
    if isinstance(rounds, int):
        return rounds > 0
    return not (isinstance(rounds, str) and rounds.strip() == "0")


def _steps(loop: Mapping[str, object]) -> list[tuple[str, Mapping[str, object]]]:
    """``(step name, step)`` of every mapping step of ``loop``, in order."""
    steps = loop.get("steps")
    return [
        (str(step.get("name") or f"step-{i}"), step)
        for i, step in enumerate(steps if isinstance(steps, list) else [])
        if isinstance(step, Mapping)
    ]


def _pushes(step: Mapping[str, object]) -> bool:
    return (
        bool(step.get("push")) if step.get("type") == "git" else step.get("type") == "pr_review" and _fix_rounds(step)
    )


def pushing_steps(loop: Mapping[str, object]) -> list[tuple[str, str]]:
    """``(step name, branch template)`` of every step of ``loop`` that pushes, in order."""
    out: list[tuple[str, str]] = []
    current: str | None = None
    for name, step in _steps(loop):
        if step.get("type") == "git" and isinstance(step.get("branch"), str) and str(step["branch"]).strip():
            current = str(step["branch"]).strip()
        if _pushes(step):
            out.append((name, current or (WORKDIR_TEMPLATE if step.get("type") == "git" else PR_HEAD_TEMPLATE)))
    return out


def produces_changes(loop: Mapping[str, object]) -> bool:
    """Whether runs of ``loop`` can produce work of their own: a pushing step, or an ``agent`` step in a loop with
    a push target (a ``git`` branch or an ``on_pr`` head — the push happens inside the agent step via the
    sandbox/host git credentials). A read-only loop (review, scan) has neither."""
    has_agent = any(step.get("type") == "agent" for _name, step in _steps(loop))
    return bool(pushing_steps(loop)) or (has_agent and loop_template(loop) is not None)


def is_pr_head_loop(loop: Mapping[str, object]) -> bool:
    """Whether runs of ``loop`` push to a pull request's head branch (a template using ``pr_head_ref`` or
    ``pr_head_branch``)."""
    template = loop_template(loop) or ""
    return PR_HEAD_TEMPLATE in template or PR_HEAD_BRANCH_TEMPLATE in template


def _detached_pushes(loop: Mapping[str, object]) -> list[tuple[str, str]]:
    """``(pushing step, detach step)`` for every pushing step after a ``git`` ``detach: true`` checkout with no
    checkout of a branch in between: it would push the detached HEAD, which has no branch."""
    out: list[tuple[str, str]] = []
    detached: str | None = None
    for name, step in _steps(loop):
        if step.get("type") == "git" and step.get("branch"):
            detached = name if step.get("detach") else None
        if detached and _pushes(step) and name != detached:
            out.append((name, detached))
    return out


def _last_git_branch(loop: Mapping[str, object]) -> str | None:
    steps = loop.get("steps")
    found = None
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, Mapping) and step.get("type") == "git" and isinstance(step.get("branch"), str):
            found = str(step["branch"]).strip() or found
    return found


def _on_pr(loop: Mapping[str, object]) -> bool:
    triggers = loop.get("triggers")
    return isinstance(triggers, list) and any(isinstance(tr, Mapping) and tr.get("type") == "on_pr" for tr in triggers)


def loop_template(loop: Mapping[str, object]) -> str | None:
    """The branch template every push of a run of ``loop`` goes to (``None``: the loop has none)."""
    templates = list(dict.fromkeys(tpl for _name, tpl in pushing_steps(loop)))
    if templates:
        return templates[0]
    return _last_git_branch(loop) or (PR_HEAD_TEMPLATE if _on_pr(loop) else None)


def validate_loop(name: str, loop: Mapping[str, object]) -> list[str]:
    """Errors if the pushing steps of ``loop`` name different branch templates (a run pushes to one branch), or if a
    step pushes after a detached checkout (``detach: true``: no branch to push)."""
    errs = [t("pushtarget.detached_push", loop=name, step=s, detach=d) for s, d in _detached_pushes(loop)]
    steps = pushing_steps(loop)
    if len({tpl for _step, tpl in steps}) > 1:
        detail = ", ".join(f"{step} → {tpl}" for step, tpl in steps)
        errs.append(t("pushtarget.several_branches", loop=name, steps=detail))
    return errs


# Variables the engine sets for every run before any step (engine._build_ctx), and those each trigger type passes.
# ``None``: the trigger passes caller-chosen variables (any name). Kept in sync by tests/test_push_binding.py.
ENGINE_VARS = frozenset(
    {"project", "root", "spec_path", "workdir", "loop", "trigger", "note", "run_id", "fabrikant_home"}
    | {"fabrikant_scripts", "fabrikant_python", "branch", "head"}
)
TRIGGER_VARS: dict[str, frozenset[str] | None] = {
    "cron": frozenset(),
    "on_file": frozenset(),
    "on_issue": frozenset({"issue_number", "issue_title", "issue_body", "issue_commit_type"}),
    "on_pr": frozenset(
        {"pr_number", "pr_title", "pr_url", "pr_author", "pr_head_ref", "pr_head_sha", "pr_updated_at", "pr_body"}
    ),
    "on_slack": frozenset({"alert_text", "alert_channel", "alert_ts"}),
    "on_webhook": None,
    "on_alert": None,
    "manual": None,
}


def template_warnings(name: str, loop: Mapping[str, object], spec: Mapping[str, object]) -> list[str]:
    """Warnings for a pushing loop whose branch template uses variables one of its triggers does not provide: runs
    that trigger starts stay unbound (their pushes are refused). Not an error: a manual, API or MCP start may pass
    them as ``initial_vars``."""
    template = loop_template(loop)
    if not template or not pushing_steps(loop):
        return []
    env = spec.get("env")
    known = ENGINE_VARS | (set(map(str, env)) if isinstance(env, Mapping) else set())
    used = sorted(set(_PLACEHOLDER_RE.findall(template)) - known)
    triggers = loop.get("triggers")
    out = []
    for trigger in triggers if isinstance(triggers, list) else []:
        kind = str(trigger.get("type")) if isinstance(trigger, Mapping) else ""
        provided = TRIGGER_VARS.get(kind)
        if provided is not None and (missing := [v for v in used if v not in provided]):
            out.append(
                t("pushtarget.vars_not_triggered", loop=name, template=template, vars=", ".join(missing), trigger=kind)
            )
    return list(dict.fromkeys(out))


def resolve(template: str | None, ctx: Mapping[str, object]) -> str:
    """``template`` expanded with ``ctx`` (``""`` if a variable is missing or the result is no valid branch name)."""
    if not template or missing_vars(template, ctx):
        return ""
    branch = _substitute(template, ctx).strip()
    try:
        return validate_branch_name(branch)
    except ValueError:
        return ""


# ── the binding of a run ─────────────────────────────────────────────────────


@dataclass
class RunTarget:
    """The running run (``project``, ``run_id``) and its loop's push branch ``template``; ``record`` is the engine's
    in-memory run record. The binding itself lives in the run store (:func:`run_branch`)."""

    project: str
    run_id: str
    template: str | None
    record: dict

    @property
    def branch(self) -> str:
        """The bound branch (``""`` while unbound)."""
        value = self.record.get(PUSH_BRANCH_FIELD)
        return value if isinstance(value, str) else ""

    def bind(self, branch: str) -> None:
        """Bind ``branch`` once, in the record and the store at once (the store refuses another one later)."""
        if self.branch == branch:
            return
        if self.branch:
            msg = t("pushtarget.other_branch", branch=branch, bound=self.branch)
            raise GitError(msg, msg)
        from .runstore import STORE

        STORE.update_fields(self.project, self.run_id, {PUSH_BRANCH_FIELD: branch})
        self.record[PUSH_BRANCH_FIELD] = branch

    def bind_pr_head(self, head_ref: str) -> None:
        """Bind the pull request's head branch as the code host reports it, if that is the loop's target and the run
        is still unbound (an on_pr trigger binds it at run start)."""
        if not self.branch and self.template == PR_HEAD_TEMPLATE and (branch := resolve("{h}", {"h": head_ref})):
            self.bind(branch)


def start(
    project: str,
    run_id: str,
    record: dict,
    loop: Mapping[str, object],
    ctx: Mapping[str, object],
    *,
    resuming: bool = False,
) -> RunTarget:
    """The run's target at run start or resume: the stored binding, else — at start only — the loop template resolved
    with ``ctx``, the start variables. A resumed run's ``ctx`` is rebuilt from its record, which holds step, LLM and
    agent outputs: an unbound run stays unbound then (only :meth:`RunTarget.bind_pr_head` binds it, from the code
    host's answer)."""
    target = RunTarget(project, run_id, loop_template(loop), record)
    if not resuming and not target.branch and (branch := resolve(target.template, ctx)):
        target.bind(branch)
    return target


_current: ContextVar[RunTarget | None] = ContextVar("fabrikant_push_target", default=None)


@contextmanager
def run_context(target: RunTarget) -> Iterator[RunTarget]:
    """Name the running run for the push policy (entered by the engine around the steps)."""
    token = _current.set(target)
    try:
        yield target
    finally:
        _current.reset(token)


def current() -> RunTarget | None:
    """The running run's target (``None`` outside a run, in this process)."""
    return _current.get()


def run_branch(project: str, run_id: str) -> str:
    """The push branch stored on the run ``run_id`` of ``project`` (``""`` if the run is unknown or unbound)."""
    from .runstore import STORE

    record = STORE.get_record(run_id, project) or {}
    branch = record.get(PUSH_BRANCH_FIELD)
    return branch if isinstance(branch, str) else ""


def bound_branch() -> str | None:
    """The running run's bound branch from the run store (``""``: unbound); ``None`` outside a run."""
    target = current()
    return None if target is None else run_branch(target.project, target.run_id)
