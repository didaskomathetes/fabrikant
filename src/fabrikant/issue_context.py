"""Issue variables of a run: from the scheduler (on_issue) and for manual starts."""

from __future__ import annotations

import re

from .context import ISSUE_VAR_NAMES
from .hosting import Issue, get_provider
from .i18n import t as _t

# Triggers of runs a person starts; their variables come from the caller, not from the scheduler.
MANUAL_TRIGGERS = frozenset({"manual", "cli", "mcp"})

# Dotted slice/task references like #165.6 (parent issue + slice number).
_SLICE_REF_RE = re.compile(r"#(\d+(?:\.\d+)+)\b")


def neutralize_slice_refs(text: str) -> str:
    """Drop the ``#`` from dotted slice references (``#165.6`` → ``165.6``).

    Slice issues are titled ``#<parent>.<n> …``. In a generated PR title or commit
    subject a closing-keyword prefix (``fix:``) directly before ``#165.6`` makes
    GitHub read ``#165`` and close the still-open parent issue on merge. Rendering
    the slice number without ``#`` keeps it readable and matches no issue reference.
    """
    return _SLICE_REF_RE.sub(r"\1", text)


# Conventional Commits type per issue label, the larger version bump first (it wins).
_COMMIT_TYPE_BY_LABEL = (("enhancement", "feat"), ("bug", "fix"), ("hotfix", "fix"), ("documentation", "docs"))
_DEFAULT_COMMIT_TYPE = "chore"


def _issue_commit_type(labels: list | None) -> str:
    """Commit type for an issue's labels (names, or objects with ``name``); ``chore`` if none says."""
    names = {str((lbl.get("name") if isinstance(lbl, dict) else lbl) or "").lower() for lbl in labels or []}
    return next((kind for label, kind in _COMMIT_TYPE_BY_LABEL if label in names), _DEFAULT_COMMIT_TYPE)


def issue_vars(issue: Issue) -> dict:
    """Trigger variables of an on_issue run from an issue (untrusted!).

    ``issue_title`` drops the ``#`` from dotted slice references so generated titles
    and commit subjects cannot close the parent issue through a closing keyword.
    """
    return {
        "issue_number": issue.number,
        "issue_title": neutralize_slice_refs(issue.title),
        "issue_body": issue.body,
        "issue_commit_type": _issue_commit_type(issue.labels),  # fixed set, safe in titles
    }


def _issue_repo(spec: dict, loop: dict) -> str:
    """Repo of the loop's ``on_issue`` trigger, else the project's ``github``."""
    for trig in loop.get("triggers") or []:
        if trig.get("type") == "on_issue" and trig.get("repo"):
            return str(trig["repo"])
    return str(spec.get("github") or "")


def fill_manual_issue_vars(ctx: dict, spec: dict, loop: dict, trigger: str, emit) -> None:
    """Fill missing issue variables of a manual run from the hosting provider (what ``on_issue`` provides).

    Only fills what ``ctx`` lacks (explicit variables win). A failed lookup is logged via ``emit`` and
    never stops the start; an agent/llm step whose prompt uses a still-missing variable then fails and names it."""
    number = str(ctx.get("issue_number") or "").strip()
    if trigger not in MANUAL_TRIGGERS or not number.isdigit() or ctx.keys() >= ISSUE_VAR_NAMES:
        return
    repo = _issue_repo(spec, loop)
    if not repo:
        emit(_t("issue_context.no_repo", number=number))
        return
    try:
        provider = get_provider(repo, spec=spec)
        found = issue_vars(provider.get_issue(repo, int(number)))
    except Exception as e:  # noqa: BLE001 - no token / network / unknown issue must not stop the start
        emit(_t("issue_context.lookup_failed", repo=repo, number=number, error=e))
        return
    ctx.update({k: str(v) for k, v in found.items() if k not in ctx})
