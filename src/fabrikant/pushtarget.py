"""The run's push branch: a run pushes to exactly one branch, bound by the engine (ADR proposal 0078, decision 8).

Every pushing step of a loop names the same branch template (:func:`loop_template`, checked at spec load by
:func:`validate_loop`):

- a ``git`` step with ``push: true`` pushes the branch of the last ``git`` step with a ``branch`` up to and including
  itself, else the worktree's branch (``{branch}``);
- a ``pr_review`` step with fix rounds pushes the same branch, or the pull request's head (``{pr_head_ref}``) when no
  ``git`` step named one before it.

A loop without pushing steps takes its last ``git`` ``branch`` template, else the pull request's head for an
``on_pr`` loop; agents pushing with ``python -m fabrikant.push`` push to it.

The engine resolves the template with the run's start variables — trusted trigger data, before any step ran — and
stores the result on the run record at once (:data:`PUSH_BRANCH_FIELD`; the run store refuses to change it once set).
A template that does not resolve then leaves the run unbound (its pushes are refused), except for the pull request's
head: the ``pr_review`` step binds it from the code host's answer (:meth:`RunTarget.bind_pr_head`).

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

from .context import _substitute, missing_vars
from .failures import GitError
from .i18n import t
from .runmodel import PUSH_BRANCH_FIELD
from .validation import validate_branch_name

WORKDIR_TEMPLATE = "{branch}"  # the worktree's branch, set by the engine
PR_HEAD_TEMPLATE = "{pr_head_ref}"  # the head branch of the run's pull request (on_pr trigger or host answer)


# ── the loop's template ──────────────────────────────────────────────────────


def _fix_rounds(step: Mapping[str, object]) -> bool:
    """Whether a ``pr_review`` step may push fixes (``max_rounds`` > 0, default 2; a template string counts)."""
    rounds = step.get("max_rounds", 2)
    if isinstance(rounds, bool):
        return bool(rounds)
    if isinstance(rounds, int):
        return rounds > 0
    return not (isinstance(rounds, str) and rounds.strip() == "0")


def pushing_steps(loop: Mapping[str, object]) -> list[tuple[str, str]]:
    """``(step name, branch template)`` of every step of ``loop`` that pushes, in order."""
    steps = loop.get("steps")
    out: list[tuple[str, str]] = []
    current: str | None = None
    for i, step in enumerate(steps if isinstance(steps, list) else []):
        if not isinstance(step, Mapping):
            continue
        name = str(step.get("name") or f"step-{i}")
        if step.get("type") == "git":
            if isinstance(step.get("branch"), str) and step["branch"].strip():
                current = str(step["branch"]).strip()
            if step.get("push"):
                out.append((name, current or WORKDIR_TEMPLATE))
        elif step.get("type") == "pr_review" and _fix_rounds(step):
            out.append((name, current or PR_HEAD_TEMPLATE))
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
    """Error if the pushing steps of ``loop`` name different branch templates (a run pushes to one branch)."""
    steps = pushing_steps(loop)
    if len({tpl for _step, tpl in steps}) <= 1:
        return []
    detail = ", ".join(f"{step} → {tpl}" for step, tpl in steps)
    return [t("pushtarget.several_branches", loop=name, steps=detail)]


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


def start(project: str, run_id: str, record: dict, loop: Mapping[str, object], ctx: Mapping[str, object]) -> RunTarget:
    """The run's target at run start or resume: the stored binding, else the loop template resolved with ``ctx``."""
    target = RunTarget(project, run_id, loop_template(loop), record)
    if not target.branch and (branch := resolve(target.template, ctx)):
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
