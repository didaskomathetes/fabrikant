"""Step: issue — native issue operations via the hosting provider (ADR 0001 §5, 0061).

Replaces `shell` + `gh` in triage/sweep loops (ADR 0001 §5): values go as a
JSON payload to the REST API, never through a shell → no injection via
issue/LLM text. The step talks to the hosting provider (ADR 0062), not the
GitHub API directly: GitHub and GitLab use the same path.

Auth: developer identity (ADR 0010); the token never appears in output/summary and
is additionally covered by secret masking.

GitHub-specific features (native issue dependencies, ADR 0031): `block` and
`duplicate_of` use native "blocked by" relations, which GitLab does not have —
there they raise `HostingNotSupported` (fail-closed).

Pull/merge requests: `number: "{pr_number}"` makes `edit`, `label` and `close` act on the run's pull request.
On GitHub that is the same call (pull requests are issues); on GitLab merge requests are numbered apart from
issues, so the step addresses the merge request instead of the issue that happens to have the same number.

Step def:
    type: issue
    action: create | create_from_file | edit | label | close | list | block
    repo: owner/name
    number: {issue_number}   # required except for create/list (create_from_file: parent number)
    file: issues.json        # create_from_file: JSON array relative to the step workdir
    title: ...               # create (required), edit (optional)
    body: ...                # create/edit; edit + append: true appends to the existing body
    dedup_key: ...           # create: optional key; an open own issue with this key gets a comment instead
    labels: [a, b]           # create/label: add (list or "a,b")
    remove_labels: [c]       # label: remove (missing labels are no error)
    state: open | closed     # edit (optional)
    comment: ...             # close: reason as a comment before closing
    state_reason: ...        # close: completed | not_planned | duplicate (empty = host default)
    duplicate_of: "#12"      # close: close as duplicate + re-hang blocker relations to #12 (ADR 0031, GitHub)
    emit: var                # create: target variable of the new number (default issue_number)
    inherit_labels: [p0, p1] # create: take over these labels if issue `number` carries them
    append: true             # edit: append body to the existing body
    unless_contains: marker  # edit+append: no-op if the body already contains the marker
    only_if: {label: [a, b]} # run only if EVERY variable has one of the values (otherwise no-op)
    skip_if_empty: [var, ...] # no-op if all named variables are empty
    # list (ADR 0031): other issues as prompt context (duplicate/blocker detection)
    state: open | closed     # list: which issues (default open)
    limit: 100               # list: max. count, most recently updated first
    emit: open_issues        # list: target variable (default issues); one line per issue
    # block (ADR 0031): set native "blocked by" dependencies on issue `number`
    blocked_by: "#12, #14"   # references (#N or N, comma/space); foreign text is ignored
All string fields are {vars}-substituted. With `dedup_key` (non-empty after trimming), `create` looks for an open
issue in the same repository authored by the step's own login whose body carries that key as a hidden marker; on a
match it comments the run's title and body there instead of creating a duplicate and emits that issue. `create` sets `issue_number`
(+ `issue_url`; with `emit` only the number in `emit`) in the variable store and registers the issue
in `created_issues` as `repo#N` (the tier gate lists it), `list` the `emit` variable, `block` `blockers`
(actually linked blockers, e.g. "#12, #14").

`create_from_file` files a JSON array of `{title, body, labels, depends_on}` entries as sub-issues of
the parent `number` (default: the run's `issue_number`), with the parent's milestone and native
`blocked_by` links. Hosts without native child/related issues or native dependencies (GitLab) get
explicit `Part of #N` / `Blocked by #N` lines in the created body. `depends_on` entries are earlier
entry indices or existing open issues as `#N`. The file is validated completely before anything is
created. Limits: at most `FILE_MAX_BYTES` bytes, `FILE_MAX_ENTRIES` entries, `FILE_TITLE_MAX_CHARS`
title chars and `FILE_BODY_MAX_CHARS` body chars. Each body carries a marker naming parent and entry,
so a retry recognises existing issues, creates only missing ones and completes missing links.
Created issues are registered in `created_issues`; the parent's `issue_number` is left unchanged.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import re
import urllib.error
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..context import _cond_matches, _substitute, missing_vars, step_workdir
from ..failures import ConfigError, Failure, classify_http, failed
from ..hosting import Provider, get_provider
from ..hosting.base import HostingNotSupported, HostingRefused, Issue
from ..i18n import t
from ..runmodel import FailureKind, register_created_issues
from .issue_lookup import IssueLookup
from .pr import normalize_labels, parse_labels

log = logging.getLogger("fabrikant.issue")

ACTIONS = ("create", "create_from_file", "edit", "label", "close", "list", "block")
_NUMBERLESS = ("create", "list")  # actions without a required `number`
_STATES = ("open", "closed")
_CLOSE_REASONS = ("completed", "not_planned", "duplicate")
_PER_PAGE = 100  # host maximum for list endpoints
LIST_LIMIT = 100  # list: default upper bound (prompt size stays bounded)
LIST_MAX_PAGES = 5  # list: hard upper bound on pagination (≤ 500 issues)
LIST_BODY_CHARS = 200  # list: body excerpt per issue
# block: at most 5 blocked_by (dependencies prompt, ADR 0031); more is LLM noise.
# The prerequisite (`prerequisite`) is added separately and never falls under the limit.
MAX_BLOCKERS = 5
_REF_RE = re.compile(r"#?(\d+)")
PR_NUMBER_REF = "{pr_number}"  # `number:` naming the run's pull request
# create_from_file limits (enforced before anything is created)
FILE_MAX_BYTES = 1_000_000
FILE_MAX_ENTRIES = 100
FILE_TITLE_MAX_CHARS = 256
FILE_BODY_MAX_CHARS = 65_536
_MARKER_LIST_MAX_PAGES = 20  # retry marker lookup: at most 2000 recently updated issues
_FILE_KEYS = frozenset({"title", "body", "labels", "depends_on"})
_TITLE_FORBIDDEN_PREFIX = "#"
_EXISTING_REF_RE = re.compile(r"#(\d+)")
_MARKER_RE = re.compile(r"<!--\s*fabrikant-issue-file parent=(\d+) entry=(\d+)\s*-->")
_DEDUP_LOOKUP_MAX_PAGES = 20  # dedup lookup: at most 2000 recently updated issues
_DEDUP_MARKER_PREFIX = "fabrikant-dedup:"
_DEDUP_MARKER_RE = re.compile(rf"<!--\s*{_DEDUP_MARKER_PREFIX}[^>]*-->")


def _labels(value: object, ctx: Mapping[str, object]) -> list[str]:
    """Label list from a YAML list or comma string (substituted, without empties, deduplicated).

    Scalars (e.g. `labels: 42`) count as one label instead of crashing.
    """
    items = parse_labels(value)
    return normalize_labels(_substitute(str(i), ctx) for i in items)


def _fail(msg: str, failure: Failure | None = None) -> dict:
    """Failed issue action; without specification ``unknown`` — most values (number, title, state, …)
    come by substitution from the run context (often LLM output), not from the spec itself."""
    return failed(f"issue: {msg}", failure or Failure())


def _skip_reason(ctx: dict, step: dict) -> str:
    """Reason for the no-op (`only_if` unmet / `skip_if_empty` all empty) or ''."""
    only_if = step.get("only_if")
    if only_if and not _cond_matches(only_if, ctx):
        return t("steps.issue.only_if_not_satisfied")
    names = step.get("skip_if_empty")
    if names:
        names = [names] if isinstance(names, str) else names
        if not any(str(ctx.get(n) or "").strip() for n in names):
            return f"{', '.join(names)} empty"
    return ""


def _step_issue(ctx: dict, step: dict) -> dict:
    """Executes an issue action; error → ok=False (no token in the text)."""
    skipped = _skip_reason(ctx, step)
    if skipped:
        return {"ok": True, "summary": t("steps.issue.issue_skipped", skipped=skipped)}
    action = str(step.get("action") or "").strip().lower()
    if action not in ACTIONS:
        return _fail(
            t("steps.issue.action_invalid_allowed", action=action, v2=", ".join(ACTIONS)),
            Failure(FailureKind.ENVIRONMENT),
        )
    repo = _substitute(str(step.get("repo") or ""), ctx).strip()
    if not repo:
        raise ConfigError(t("steps.issue.issue_repo_owner_name_missing"))
    number = _substitute(str(step.get("number") or ""), ctx).strip() or str(ctx.get("issue_number") or "").strip()
    if action not in _NUMBERLESS and not number.isdigit():
        return _fail(t("steps.issue.number_cannot_be_resolved_number", number=number))
    provider = get_provider(repo)
    try:
        return _HANDLERS[action](ctx, step, repo, number, provider)
    except HostingRefused as e:
        # the adapter translated a rejected credential into the port error (ADR 0076);
        # the host's diagnostic body rides on the error (``detail``) — the step never
        # reads a raw response
        return _fail(f"{action} failed (HTTP {e.status}): {e.detail}", Failure(FailureKind.ENVIRONMENT))
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):  # body read is best-effort
            detail = e.read().decode()[:300]
        return _fail(f"{action} failed (HTTP {e.code}): {detail}", classify_http(e.code, e.headers))


def _targets_pull_request(step: dict) -> bool:
    """Does `number` name the run's pull request (``{pr_number}``) rather than an issue?"""
    return PR_NUMBER_REF in str(step.get("number") or "")


class _Item:
    """The issue or pull/merge request that `number` names, for `edit`, `label` and `close`.

    The pull request calls default to the issue calls on hosts where both share one number space (GitHub)."""

    def __init__(self, provider: Provider, step: dict):
        self.provider = provider
        self.pull_request = _targets_pull_request(step)

    def body(self, repo: str, number: int) -> str:
        p = self.provider
        return p.get_pr(repo, number).body if self.pull_request else p.get_issue(repo, number).body

    def edit(self, repo: str, number: int, **changes) -> None:
        (self.provider.edit_pr if self.pull_request else self.provider.edit_issue)(repo, number, **changes)

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        (self.provider.add_pr_labels if self.pull_request else self.provider.add_labels)(repo, number, labels)

    def remove_label(self, repo: str, number: int, label: str) -> bool:
        return (self.provider.remove_pr_label if self.pull_request else self.provider.remove_label)(repo, number, label)

    def comment(self, repo: str, number: int, body: str) -> None:
        (self.provider.create_pr_comment if self.pull_request else self.provider.create_comment)(repo, number, body)


def _text(step: dict, key: str, ctx: dict) -> str | None:
    val = step.get(key)
    return None if val is None else _substitute(str(val), ctx)


def _inherited_labels(step: dict, repo: str, number: str, provider: Provider, ctx: dict) -> list[str]:
    """`inherit_labels`: the listed labels that issue `number` carries (e.g. priority
    for a derived issue) — deliberately a whitelist, so status labels like
    `ready for development` never migrate along."""
    wanted = _labels(step.get("inherit_labels"), ctx)
    if not wanted or not number.isdigit():
        return []
    have = set(provider.get_issue(repo, int(number)).labels)
    return [w for w in wanted if w in have]


def _dedup_marker(key: str) -> str:
    """Hidden body marker for ``key``; base64url keeps spaces/HTML comment chars out of the comment."""
    token = base64.urlsafe_b64encode(key.encode("utf-8")).decode("ascii").rstrip("=")
    return f"<!-- {_DEDUP_MARKER_PREFIX}{token} -->"


def _strip_dedup_markers(text: str) -> str:
    """Remove dedup markers quoted in ``text``: only the step itself marks an issue. Repeated until nothing changes,
    because removing a nested marker can leave a valid one behind."""
    while (stripped := _DEDUP_MARKER_RE.sub("", text)) != text:
        text = stripped
    return text


def _find_dedup_issue(provider: Provider, repo: str, marker: str, author: str) -> Issue | None:
    """Most recently updated open issue by ``author`` carrying ``marker``; warns if lookup truncates."""
    candidates = IssueLookup(
        provider,
        repo,
        state="open",
        per_page=_PER_PAGE,
        max_pages=_DEDUP_LOOKUP_MAX_PAGES,
        author=author,
    )
    for item in candidates:
        if item.state == "open" and marker in (item.body or ""):
            return item
    if candidates.truncated:
        log.warning(
            t("steps.issue.issue_dedup_lookup_d_pages_d"),
            _DEDUP_LOOKUP_MAX_PAGES,
            _DEDUP_LOOKUP_MAX_PAGES * _PER_PAGE,
        )
    return None


def _emit_created(ctx: dict, step: dict, issue: Issue) -> None:
    """Set the create action's emit variables from ``issue``."""
    emit = str(step.get("emit") or "issue_number")
    ctx[emit] = str(issue.number)
    if emit == "issue_number" and issue.url:
        ctx["issue_url"] = issue.url


def _comment_on_duplicate(
    ctx: dict, step: dict, repo: str, provider: Provider, marker: str, title: str, body: str
) -> dict | None:
    """Comment this run's title and body on the open issue carrying ``marker``: the step result, or ``None`` when
    there is no such issue and a new one is to be created."""
    try:
        login = provider.authenticated_login().strip()
    except HostingNotSupported:
        login = ""
    if not login:
        return _fail(t("steps.issue.issue_dedup_login_unknown"), Failure(FailureKind.ENVIRONMENT))
    existing = _find_dedup_issue(provider, repo, marker, login)
    if existing is None:
        return None
    provider.create_comment(repo, existing.number, f"{title}\n\n{body}" if body else title)
    _emit_created(ctx, step, existing)
    summary = t("steps.issue.issue_dedup_commented", number=existing.number, url=existing.url)
    return {"ok": True, "summary": summary.strip()}


def _create(ctx: dict, step: dict, repo: str, number: str, provider: Provider) -> dict:
    title = (_text(step, "title", ctx) or "").strip()
    if not title:
        return _fail(t("steps.issue.create_title_missing"))
    body = _strip_dedup_markers(_text(step, "body", ctx) or "")
    dedup_key = _text(step, "dedup_key", ctx) or ""
    if dedup_key.strip():
        if missing := missing_vars(str(step["dedup_key"]), ctx):
            # A literal placeholder would be one constant key that merges unrelated findings.
            return _fail(t("steps.issue.issue_dedup_key_unresolved", names=", ".join(missing)))
        marker = _dedup_marker(dedup_key)
        done = _comment_on_duplicate(ctx, step, repo, provider, marker, title, body)
        if done is not None:
            return done
        body = f"{body}\n\n{marker}" if body else marker
    labels = _labels(step.get("labels"), ctx) + _inherited_labels(step, repo, number, provider, ctx)
    issue = provider.create_issue(repo, title, body, list(dict.fromkeys(labels)) if labels else None)
    register_created_issues(ctx, [f"{repo}#{issue.number}"])  # tier gate
    _emit_created(ctx, step, issue)
    return {"ok": True, "summary": f"Issue #{issue.number} created {issue.url}".strip()}


@dataclass(frozen=True)
class _Dependency:
    """One `depends_on` item: an earlier file entry or an existing issue number."""

    index: int | None = None
    issue_number: int | None = None


@dataclass(frozen=True)
class _FileEntry:
    """A validated entry of a create_from_file JSON file."""

    index: int
    title: str
    body: str
    labels: list[str]
    depends_on: list[_Dependency]


def _file_error(msg: str) -> ValueError:
    return ValueError(t("steps.issue.file_invalid", msg=msg))


def _read_issue_file(step: dict, ctx: dict) -> str:
    """Read the relative issue file from the step workdir, enforcing path and size limits."""
    raw = _text(step, "file", ctx) or ""
    if not raw.strip():
        raise _file_error(t("steps.issue.file_missing"))
    rel = Path(raw)
    if rel.is_absolute():
        raise _file_error(t("steps.issue.file_absolute_not_allowed", v1=raw))
    root = Path(step_workdir(ctx, step)).resolve()
    path = (root / rel).resolve()
    if path == root or root not in path.parents:
        raise _file_error(t("steps.issue.file_leaves_workdir", v1=raw))
    try:
        size = path.stat().st_size
        if size > FILE_MAX_BYTES:
            raise _file_error(t("steps.issue.file_too_large", v1=size, v2=FILE_MAX_BYTES))
        data = path.read_bytes()
    except ValueError:
        raise
    except OSError as e:
        raise _file_error(t("steps.issue.file_unreadable", v1=raw, v2=e.strerror or str(e))) from e
    if len(data) > FILE_MAX_BYTES:
        raise _file_error(t("steps.issue.file_too_large", v1=len(data), v2=FILE_MAX_BYTES))
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise _file_error(t("steps.issue.file_not_utf8")) from e


def _parse_labels(raw: object, index: int) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        raise _file_error(t("steps.issue.file_labels_invalid", index=index))
    return normalize_labels(raw)


def _parse_depends_on(raw: object, index: int) -> list[_Dependency]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _file_error(t("steps.issue.file_depends_invalid", index=index))
    out: list[_Dependency] = []
    seen: set[tuple[str, int]] = set()
    for item in raw:
        if type(item) is int:
            if item < 0 or item >= index:
                raise _file_error(t("steps.issue.file_depends_bad_index", index=index, dep=item))
            key = ("entry", item)
            dep = _Dependency(index=item)
        elif isinstance(item, str):
            match = _EXISTING_REF_RE.fullmatch(item)
            if not match or int(match.group(1)) <= 0:
                raise _file_error(t("steps.issue.file_depends_bad_ref", index=index, dep=item))
            issue_number = int(match.group(1))
            key = ("issue", issue_number)
            dep = _Dependency(issue_number=issue_number)
        else:
            raise _file_error(t("steps.issue.file_depends_bad_ref", index=index, dep=item))
        if key in seen:
            raise _file_error(t("steps.issue.file_depends_duplicate", index=index, dep=item))
        seen.add(key)
        out.append(dep)
    return out


def _parse_entry(raw: object, index: int) -> _FileEntry:
    if not isinstance(raw, dict):
        raise _file_error(t("steps.issue.file_entry_not_object", index=index))
    unknown = sorted(set(raw) - _FILE_KEYS)
    if unknown:
        raise _file_error(t("steps.issue.file_unknown_key", index=index, key=unknown[0]))
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise _file_error(t("steps.issue.file_title_missing", index=index))
    title = title.strip()
    if title.startswith(_TITLE_FORBIDDEN_PREFIX):
        raise _file_error(t("steps.issue.file_title_hashes", index=index))
    if len(title) > FILE_TITLE_MAX_CHARS:
        raise _file_error(t("steps.issue.file_title_too_long", index=index, v1=len(title), v2=FILE_TITLE_MAX_CHARS))
    body = raw.get("body", "")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise _file_error(t("steps.issue.file_body_not_string", index=index))
    if len(body) > FILE_BODY_MAX_CHARS:
        raise _file_error(t("steps.issue.file_body_too_long", index=index, v1=len(body), v2=FILE_BODY_MAX_CHARS))
    return _FileEntry(
        index=index,
        title=title,
        body=body,
        labels=_parse_labels(raw.get("labels"), index),
        depends_on=_parse_depends_on(raw.get("depends_on"), index),
    )


def _parse_issue_file(text: str) -> list[_FileEntry]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise _file_error(t("steps.issue.file_json_invalid", v1=e.msg)) from e
    if not isinstance(data, list):
        raise _file_error(t("steps.issue.file_not_array"))
    if len(data) > FILE_MAX_ENTRIES:
        raise _file_error(t("steps.issue.file_too_many_entries", v1=len(data), v2=FILE_MAX_ENTRIES))
    return [_parse_entry(raw, index) for index, raw in enumerate(data)]


def _existing_dependency(repo: str, entry_index: int, issue_number: int, provider: Provider) -> Issue:
    """Validate an existing `#N` dependency (exists, open, not a PR) before any creation."""
    try:
        dep = provider.get_issue(repo, issue_number)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise _file_error(t("steps.issue.file_depends_missing", index=entry_index, ref=f"#{issue_number}")) from e
        raise
    if dep.is_pr:
        raise _file_error(t("steps.issue.file_depends_pr", index=entry_index, ref=f"#{issue_number}"))
    if dep.state != "open":
        raise _file_error(t("steps.issue.file_depends_closed", index=entry_index, ref=f"#{issue_number}"))
    return dep


def _marker(parent: str, entry_index: int) -> str:
    return f"<!-- fabrikant-issue-file parent={parent} entry={entry_index} -->"


def _marked_body(body: str, parent: str, entry_index: int) -> str:
    marker = _marker(parent, entry_index)
    return f"{body}\n\n{marker}" if body else marker


def _find_existing(repo: str, parent: int, provider: Provider) -> dict[int, Issue]:
    """Issues already created for this parent from a file, keyed by entry index."""
    found: dict[int, Issue] = {}
    candidates = IssueLookup(
        provider,
        repo,
        state="all",
        per_page=_PER_PAGE,
        max_pages=_MARKER_LIST_MAX_PAGES,
    )
    for item in candidates:
        for match in _MARKER_RE.finditer(item.body or ""):
            if int(match.group(1)) == parent:
                found.setdefault(int(match.group(2)), item)
    return found


def _issue_id(provider: Provider, repo: str, issue: Issue) -> int | None:
    if issue.id is not None:
        return issue.id
    return provider.get_issue(repo, issue.number).id


def _with_body_lines(body: str, lines: list[str]) -> tuple[str, int]:
    """Add missing explicit fallback lines, keeping the file marker at the end. Returns (body, added)."""
    present = set(body.splitlines())
    missing = [line for line in lines if line not in present]
    if not missing:
        return body, 0
    addition = "\n".join(missing)
    marker_pos = body.rfind("<!-- fabrikant-issue-file ")
    if marker_pos >= 0:
        before = body[:marker_pos].rstrip()
        after = body[marker_pos:]
        return (f"{before}\n\n{addition}\n\n{after}" if before else f"{addition}\n\n{after}"), len(missing)
    return (f"{body}\n\n{addition}" if body else addition), len(missing)


def _dep_targets(entry: _FileEntry, created: dict[int, Issue], existing_deps: dict[int, Issue]) -> list[Issue]:
    targets: list[Issue] = []
    for dep in entry.depends_on:
        if dep.index is not None:
            targets.append(created[dep.index])
        else:
            assert dep.issue_number is not None
            targets.append(existing_deps[dep.issue_number])
    return targets


def _link_parent(provider: Provider, repo: str, parent: int, issue_id: int, is_new: bool) -> bool:
    """Link the issue to the parent; return False when the host has no native parent relation."""
    try:
        provider.add_sub_issue(repo, parent, sub_issue_id=issue_id)
    except HostingNotSupported:
        return False
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):  # endpoint not available on this host → body fallback
            return False
        # A retry may find the sub-issue link already present.
        if is_new or e.code not in (400, 409, 422):
            raise
    return True


def _link_dependencies(
    provider: Provider,
    repo: str,
    issue: Issue,
    targets: list[Issue],
    is_new: bool,
    native_deps: bool | None,
) -> tuple[bool | None, int, list[str], int | None]:
    """Link ``targets`` natively or return explicit body lines; also returns an unresolved target number."""
    fallback_lines: list[str] = []
    linked_count = 0
    if native_deps is False:
        current_deps: set[int] = set()
    elif is_new:
        current_deps = set()
    else:
        try:
            current_deps = {b.number for b in provider.issue_dependencies(repo, issue.number)}
        except HostingNotSupported:
            native_deps = False
            current_deps = set()
    for target in targets:
        if native_deps is False:
            fallback_lines.append(f"Blocked by #{target.number}")
            continue
        if target.number in current_deps:
            continue
        target_id = _issue_id(provider, repo, target)
        if target_id is None:
            return native_deps, linked_count, fallback_lines, target.number
        try:
            provider.add_issue_dependency(repo, issue.number, blocker_id=target_id)
        except HostingNotSupported:
            native_deps = False
            fallback_lines.append(f"Blocked by #{target.number}")
            continue
        current_deps.add(target.number)
        linked_count += 1
    return native_deps, linked_count, fallback_lines, None


def _write_fallback_body(provider: Provider, repo: str, issue: Issue, body: str, fallback_lines: list[str]) -> int:
    """Add explicit fallback lines to ``issue``'s body when missing; returns how many lines were added."""
    if not fallback_lines:
        return 0
    new_body, added = _with_body_lines(body, fallback_lines)
    if added:
        provider.edit_issue(repo, issue.number, body=new_body)
    return added


def _create_from_file(ctx: dict, step: dict, repo: str, number: str, provider: Provider) -> dict:
    """Create issues from a validated JSON file, idempotently, linked to the parent."""
    try:
        entries = _parse_issue_file(_read_issue_file(step, ctx))
        parent = int(number)
        parent_milestone = provider.issue_milestone(repo, parent)
        existing_deps: dict[int, Issue] = {}
        for entry in entries:
            for dep in entry.depends_on:
                if dep.issue_number is not None and dep.issue_number not in existing_deps:
                    existing_deps[dep.issue_number] = _existing_dependency(
                        repo, entry.index, dep.issue_number, provider
                    )
    except ValueError as e:
        return _fail(str(e), Failure(FailureKind.OUTCOME))

    existing = _find_existing(repo, parent, provider)
    created: dict[int, Issue] = {}
    created_count = 0
    linked_count = 0
    native_parent: bool | None = None
    native_deps: bool | None = None
    for entry in entries:
        targets = _dep_targets(entry, created, existing_deps)
        existing_issue = existing.get(entry.index)
        fallback_before = []
        if native_parent is False:
            fallback_before.append(f"Part of #{parent}")
        if native_deps is False:
            fallback_before.extend(f"Blocked by #{target.number}" for target in targets)
        if existing_issue is None:
            initial_body = _marked_body(entry.body, number, entry.index)
            if fallback_before:
                initial_body, _ = _with_body_lines(initial_body, fallback_before)
            issue = provider.create_issue(
                repo,
                entry.title,
                initial_body,
                entry.labels or None,
                milestone=parent_milestone,
            )
            is_new = True
            created_count += 1
        else:
            issue = existing_issue
            is_new = False
            if parent_milestone is not None and issue.milestone != parent_milestone:
                provider.set_issue_milestone(repo, issue.number, parent_milestone)
        created[entry.index] = issue
        register_created_issues(ctx, [f"{repo}#{issue.number}"])
        issue_id = _issue_id(provider, repo, issue)
        if issue_id is None:
            return _fail(t("steps.issue.file_issue_without_id", number=issue.number), Failure(FailureKind.OUTCOME))

        fallback_lines: list[str] = []
        if native_parent is None or native_parent:
            native_parent = _link_parent(provider, repo, parent, issue_id, is_new)
        if native_parent is False:
            fallback_lines.append(f"Part of #{parent}")

        native_deps, linked, fallback_deps, missing = _link_dependencies(
            provider, repo, issue, targets, is_new, native_deps
        )
        linked_count += linked
        fallback_lines.extend(fallback_deps)
        if missing is not None:
            return _fail(t("steps.issue.file_issue_without_id", number=missing), Failure(FailureKind.OUTCOME))
        body = initial_body if is_new else issue.body
        linked_count += _write_fallback_body(provider, repo, issue, body, fallback_lines)
    summary = t(
        "steps.issue.file_created",
        v1=created_count,
        v2=len(entries),
        v3=len(existing) if existing else 0,
        v4=linked_count,
    )
    return {"ok": True, "summary": summary}


def _edit(ctx: dict, step: dict, repo: str, number: str, provider: Provider) -> dict:
    title = _text(step, "title", ctx)
    state = _text(step, "state", ctx)
    if state is not None:
        state = state.strip().lower()
        if state not in _STATES:
            return _fail(t("steps.issue.state_invalid_allowed", state=state, v2=", ".join(_STATES)))
    item = _Item(provider, step)
    body = _text(step, "body", ctx)
    if body is not None and step.get("append"):
        current = item.body(repo, int(number))
        marker = _text(step, "unless_contains", ctx)
        if marker and marker in current:
            return {"ok": True, "summary": t("steps.issue.issue_unchanged_marker_already_present", number=number)}
        body = f"{current}\n\n{body}" if current else body
    if title is None and body is None and state is None:
        return _fail(t("steps.issue.edit_nothing_to_change_title"))
    item.edit(repo, int(number), title=title, body=body, state=state)
    changed = [k for k, v in (("title", title), ("body", body), ("state", state)) if v is not None]
    return {"ok": True, "summary": t("steps.issue.issue_changed", number=number, v2=", ".join(changed))}


def _label(ctx: dict, step: dict, repo: str, number: str, provider: Provider) -> dict:
    add = _labels(step.get("labels"), ctx)
    remove = _labels(step.get("remove_labels"), ctx)
    if not add and not remove:
        return _fail(t("steps.issue.label_labels_or_remove_labels"))
    item = _Item(provider, step)
    if add:  # GitHub creates unknown labels automatically when adding them
        item.add_labels(repo, int(number), add)
    for name in remove:
        item.remove_label(repo, int(number), name)  # 404 → idempotent (Provider)
    return {"ok": True, "summary": f"Issue #{number} Labels +{add} -{remove}"}


def _close(ctx: dict, step: dict, repo: str, number: str, provider: Provider) -> dict:
    reason = (_text(step, "state_reason", ctx) or "").strip().lower()
    if reason and reason not in _CLOSE_REASONS:
        return _fail(t("steps.issue.state_reason_invalid_allowed", reason=reason, v2=", ".join(_CLOSE_REASONS)))
    originals = _refs(_text(step, "duplicate_of", ctx) or "", number)
    duplicate_id: int | None = None
    moved: list[str] = []
    if originals:
        original = provider.get_issue(repo, originals[0])
        if original.is_pr:
            return _fail(t("steps.issue.close_duplicate_of_is_a", v1=originals[0]))
        duplicate_id = int(original.raw["id"])
        # Before closing: if re-hanging fails, the issue stays open.
        moved = _move_dependents(provider, repo, number, original)
        reason = "duplicate"
    item = _Item(provider, step)
    comment = (_text(step, "comment", ctx) or "").strip()
    if comment:
        item.comment(repo, int(number), comment)
    # GitHub: `duplicate_issue_id` sets the native duplicate relation (ADR 0031);
    # GitLab ignores the field (no duplicate concept, ADR 0062).
    item.edit(repo, int(number), state="closed", state_reason=reason or None, duplicate_issue_id=duplicate_id)
    summary = f"Issue #{number} closed" + (f" ({reason})" if reason else "")
    if moved:
        summary += t("steps.issue.blockers_moved_to", v1=originals[0], v2=", ".join(moved))
    return {"ok": True, "summary": summary}


def _move_dependents(provider: Provider, repo: str, number: str, original) -> list[str]:
    """Issues that `number` blocks are blocked by the original instead.

    Otherwise they would be stuck on a blocker closed as `duplicate` (which does not
    count as done, ADR 0031). Idempotent: existing relations stay.
    """
    me = provider.get_issue(repo, int(number))
    moved = []
    for dep in provider.issue_dependencies(repo, int(number), kind="blocking"):
        dep_no = dep.number
        # If the original itself hung on the duplicate, the relation is only removed
        # (no self-block).
        if dep_no != original.number:
            if original.number not in {b.number for b in provider.issue_dependencies(repo, dep_no)}:
                provider.add_issue_dependency(repo, dep_no, blocker_id=original.raw["id"])
            moved.append(f"#{dep_no}")
        provider.remove_issue_dependency(repo, dep_no, blocker_id=me.raw["id"])
    return moved


def _issue_line(it) -> str:
    """Compact prompt line: `#N [labels] title — body excerpt` (single line)."""
    labels = ", ".join(it.labels)
    body = " ".join(it.body.split())[:LIST_BODY_CHARS]
    line = f"#{it.number}" + (f" [{labels}]" if labels else "") + f" {it.title}"
    return f"{line} — {body}" if body else line


def _list(ctx: dict, step: dict, repo: str, number: str, provider: Provider) -> dict:
    """Other issues (without PRs and without issue `number`) as a text list in `emit`."""
    state = (_text(step, "state", ctx) or "open").strip().lower()
    if state not in _STATES:
        return _fail(t("steps.issue.state_invalid_allowed", state=state, v2=", ".join(_STATES)))
    limit = max(1, int(step.get("limit", LIST_LIMIT)))
    labels = _labels(step.get("labels"), ctx)
    lines: list[str] = []
    for page in range(1, LIST_MAX_PAGES + 1):
        items = provider.list_issues(
            repo, state=state, labels=labels or None, sort="updated", direction="desc", page=page, per_page=_PER_PAGE
        )
        lines += [_issue_line(it) for it in items if not it.is_pr and str(it.number) != number]
        if len(lines) >= limit or len(items) < _PER_PAGE:
            break
    var = str(step.get("emit") or "issues")
    ctx[var] = "\n".join(lines[:limit])
    return {"ok": True, "summary": f"{min(len(lines), limit)} Issues ({state}) → {var}"}


def _refs(text: str, own: str) -> list[int]:
    """Issue numbers from `#12, 14 #15`; tokens that are not a pure reference and the
    own issue are ignored (LLM text is untrusted). Order is preserved."""
    out: list[int] = []
    for tok in re.split(r"[\s,;]+", text):
        m = _REF_RE.fullmatch(tok)
        if m and m.group(1) != own and int(m.group(1)) not in out:
            out.append(int(m.group(1)))
    return out


def _block(ctx: dict, step: dict, repo: str, number: str, provider: Provider) -> dict:
    """Sets native "blocked by" dependencies (ADR 0031), idempotent.


    `blocked_by` (LLM text) is limited to MAX_BLOCKERS, `prerequisite` (the newly
    created prerequisite) is always added on top.
    Non-existent references, PRs and closed issues are skipped
    (block nothing). Other API errors (e.g. 422 on cycles) abort the step
    — fail closed: the refine run then does not label the issue.
    """
    blocked_by = _refs(_text(step, "blocked_by", ctx) or "", number)
    dropped = blocked_by[MAX_BLOCKERS:]
    refs = blocked_by[:MAX_BLOCKERS]
    refs += [n for n in _refs(_text(step, "prerequisite", ctx) or "", number) if n not in refs]
    if not refs:
        return {"ok": True, "summary": t("steps.issue.issue_no_blockers", number=number)}
    existing = {b.number for b in provider.issue_dependencies(repo, int(number))}
    linked, skipped = [], [t("steps.issue.over_limit", n=n, v2=MAX_BLOCKERS) for n in dropped]

    for ref in refs:
        if ref in existing:
            linked.append(f"#{ref}")
            continue
        try:
            blocker = provider.get_issue(repo, ref)
        except urllib.error.HTTPError as e:
            if e.code not in (404, 410):  # deleted/not present → hallucinated reference
                raise
            skipped.append(t("steps.issue.not_found", ref=ref))
            continue
        if blocker.is_pr or blocker.state != "open":
            skipped.append(f"#{ref} ({'PR' if blocker.is_pr else 'closed'})")
            continue
        provider.add_issue_dependency(repo, int(number), blocker_id=int(blocker.raw["id"]))
        linked.append(f"#{ref}")
    ctx["blockers"] = ", ".join(linked)
    summary = f"Issue #{number} blocked by: {', '.join(linked) or '—'}"
    if skipped:
        summary += t("steps.issue.skipped", v1=", ".join(skipped))
    return {"ok": True, "summary": summary}


_HANDLERS = {
    "create": _create,
    "create_from_file": _create_from_file,
    "edit": _edit,
    "label": _label,
    "close": _close,
    "list": _list,
    "block": _block,
}
