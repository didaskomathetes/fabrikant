#!/usr/bin/env python3
"""wait-ci — wait for a PR head's required checks, with an authoritative check-run conclusion.

A required check is satisfied when its conclusion is ``success``, ``neutral`` or ``skipped``,
independently of its ``status`` field. GitHub can leave a check-run in ``in_progress`` while its
conclusion is already a passing value; the conclusion is written when the job ends, so it is the
authoritative signal. A satisfied check whose status is not ``completed`` is reported as a visible
anomaly note. A check whose conclusion is any other terminal value fails the wait; a required
check without a check-run on the head is still pending (missing).

A PR that conflicts with its base fails at once, before waiting for checks that cannot run. A
required check that still has no run some minutes after the head commit was pushed while other
checks have started is reported by name and fails the wait; the known missing-trigger case (a PR
opened without a ``pull/N/head`` ref, e.g. GitHub not starting CodeQL default setup) is retried
once by pushing an empty commit to the PR branch, then the new head is waited on as usual.

Usage:
    wait-ci.py <pr> --repo OWNER/NAME [--base BRANCH] --checks NAME[,NAME...] [--sha SHA]
               [--timeout SECONDS] [--interval SECONDS]

The compatibility form ``wait-ci.py OWNER/NAME <pr> <base> [checks...]`` is also accepted.

Exit codes: 0 all required checks satisfied; 1 a check has a failing conclusion, the timeout
expired, or the input/GitHub call failed. Progress lines and anomaly notes go to stdout.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, TextIO

DEFAULT_TIMEOUT_S = 42 * 60  # 42-minute CI budget of the develop loop
DEFAULT_INTERVAL_S = 15.0
PAGE_SIZE = 100
SATISFIED_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
EXIT_OK = 0
EXIT_FAIL = 1
MISSING_CHECK_GRACE_S = 5 * 60  # a required check absent this long after the push is missing, not pending
EMPTY_COMMIT_MESSAGE = "chore: re-trigger CI checks"
CONFLICTING = "CONFLICTING"


class CheckState(StrEnum):
    """What one required check currently means for the wait."""

    SATISFIED = "satisfied"
    PENDING = "pending"
    MISSING = "missing"
    FAILED = "failed"


@dataclass(frozen=True)
class CheckVerdict:
    """Classification of one required check-run (or its absence)."""

    name: str
    state: CheckState
    detail: str
    anomaly: bool = False


@dataclass(frozen=True)
class PrState:
    """Mergeability and head branch of the PR (as far as the host reports them)."""

    mergeable: str = ""
    head_ref: str = ""
    head_committed_at: float | None = None


@dataclass(frozen=True)
class HeadCommit:
    """The head commit's push timestamp and tree, from the host's commit API."""

    pushed_at: float | None = None
    tree_sha: str = ""


@dataclass(frozen=True)
class WaitArgs:
    """Parsed command-line input of the helper."""

    repo: str
    pr: int
    base: str
    checks: tuple[str, ...]
    sha: str | None
    timeout_s: float
    interval_s: float


class GhError(RuntimeError):
    """A `gh` invocation failed."""


def gh_json(*args: str) -> Any:
    """Run ``gh <args>`` and decode its stdout as JSON; failure raises :class:`GhError`."""
    p = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)  # noqa: S603
    if p.returncode != 0:
        detail = " ".join((p.stderr or p.stdout or "").split())[:500]
        raise GhError(f"gh {args[0] if args else ''} failed (exit {p.returncode}): {detail}")
    try:
        return json.loads(p.stdout or "null")
    except json.JSONDecodeError as exc:
        raise GhError(f"gh {args[0] if args else ''} returned invalid JSON: {exc}") from exc


def resolve_head(repo: str, pr: int, sha: str | None = None, *, gh: Callable[..., Any] = gh_json) -> tuple[str, str]:
    """Return ``(head_sha, base_branch)`` for the PR, unless the caller supplied ``sha``."""
    if sha:
        return sha, ""
    data = gh("pr", "view", str(pr), "--repo", repo, "--json", "headRefOid,baseRefName")
    if not isinstance(data, dict):
        raise GhError("gh pr view returned an unexpected payload")
    head = str(data.get("headRefOid") or "")
    if not head:
        raise GhError(f"PR #{pr} in {repo} has no head commit")
    return head, str(data.get("baseRefName") or "")


def _parse_timestamp(value: Any) -> float | None:
    """Parse an ISO-8601 timestamp from GitHub JSON into a Unix timestamp, or ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def fetch_pr_state(repo: str, pr: int, *, gh: Callable[..., Any] = gh_json, include_commits: bool = True) -> PrState:
    """Read the PR's mergeability and head branch (plus the head commit timestamp when requested)."""
    fields = "mergeable,headRefName,commits" if include_commits else "mergeable,headRefName"
    data = gh("pr", "view", str(pr), "--repo", repo, "--json", fields)
    if not isinstance(data, dict):
        raise GhError("gh pr view returned an unexpected payload")
    raw_mergeable = data.get("mergeable")
    if isinstance(raw_mergeable, bool):
        mergeable = "MERGEABLE" if raw_mergeable else CONFLICTING
    else:
        mergeable = str(raw_mergeable or "").strip().upper()
    committed_at: float | None = None
    commits = data.get("commits")
    if isinstance(commits, list) and commits:
        last = commits[-1]
        if isinstance(last, dict):
            committed_at = _parse_timestamp(last.get("committedDate") or last.get("authoredDate"))
    return PrState(mergeable, str(data.get("headRefName") or ""), committed_at)


def fetch_head_commit(repo: str, sha: str, *, gh: Callable[..., Any] = gh_json) -> HeadCommit:
    """Read the head commit's push timestamp and tree SHA; unknown fields stay empty."""
    try:
        data = gh("api", f"repos/{repo}/commits/{sha}")
    except GhError:
        return HeadCommit()
    if not isinstance(data, dict):
        return HeadCommit()
    tree_sha = ""
    commit = data.get("commit")
    if isinstance(commit, dict):
        tree = commit.get("tree")
        if isinstance(tree, dict) and isinstance(tree.get("sha"), str):
            tree_sha = str(tree["sha"])
    pushed_at = None
    if isinstance(commit, dict):
        for role in ("committer", "author"):
            person = commit.get(role)
            if isinstance(person, dict):
                pushed_at = _parse_timestamp(person.get("date"))
                if pushed_at is not None:
                    break
    if pushed_at is None:
        pushed_at = _parse_timestamp(data.get("pushed_at"))
    return HeadCommit(pushed_at, tree_sha)


def fetch_check_runs(repo: str, sha: str, *, gh: Callable[..., Any] = gh_json) -> list[dict[str, Any]]:
    """All check-runs of the commit ``sha`` (paginated REST endpoint)."""
    runs: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = gh("api", f"repos/{repo}/commits/{sha}/check-runs?per_page={PAGE_SIZE}&page={page}")
        if not isinstance(payload, dict) or not isinstance(payload.get("check_runs"), list):
            raise GhError("check-runs response has no check_runs list")
        batch = payload["check_runs"]
        runs.extend(run for run in batch if isinstance(run, dict))
        total = payload.get("total_count")
        if len(batch) < PAGE_SIZE or (isinstance(total, int) and len(runs) >= total):
            return runs
        page += 1


def latest_check_runs(check_runs: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Latest check-run per name (a re-run supersedes an older run with the same name)."""
    latest: dict[str, tuple[tuple[str, int], dict[str, Any]]] = {}
    for run in check_runs:
        name = str(run.get("name") or "")
        if not name:
            continue
        raw_id = run.get("id")
        key = (str(run.get("started_at") or ""), raw_id if isinstance(raw_id, int) else 0)
        if name not in latest or key >= latest[name][0]:
            latest[name] = (key, run)
    return {name: run for name, (_, run) in latest.items()}


def classify_check(name: str, run: dict[str, Any] | None) -> CheckVerdict:
    """Classify one required check from its latest check-run, if any.

    The conclusion is authoritative: a passing conclusion satisfies the check even while
    ``status`` still says ``in_progress`` (flagged as an anomaly); a failing conclusion fails it.
    """
    if run is None:
        return CheckVerdict(name, CheckState.MISSING, "no check-run")
    status = str(run.get("status") or "").strip().lower()
    conclusion = str(run.get("conclusion") or "").strip().lower()
    if conclusion:
        if conclusion in SATISFIED_CONCLUSIONS:
            anomaly = status != "completed"
            detail = f"status={status or '?'} conclusion={conclusion}" if anomaly else conclusion
            return CheckVerdict(name, CheckState.SATISFIED, detail, anomaly=anomaly)
        return CheckVerdict(name, CheckState.FAILED, f"status={status or '?'} conclusion={conclusion}")
    if status == "completed":
        return CheckVerdict(name, CheckState.PENDING, "status=completed without a conclusion")
    return CheckVerdict(name, CheckState.PENDING, f"status={status or 'queued'}")


def evaluate_checks(required: Sequence[str], check_runs: Sequence[dict[str, Any]]) -> list[CheckVerdict]:
    """Evaluate every required check name against the head's check-runs, in order."""
    runs = latest_check_runs(check_runs)
    return [classify_check(name, runs.get(name)) for name in required]


def resolve_head_branch(repo: str, pr: int, *, gh: Callable[..., Any] = gh_json) -> str:
    """Resolve the PR head branch name (for pushing the re-trigger commit)."""
    try:
        data = gh("api", f"repos/{repo}/pulls/{pr}")
    except GhError:
        return ""
    if not isinstance(data, dict):
        return ""
    head = data.get("head")
    return str(head.get("ref") or "") if isinstance(head, dict) else ""


def retrigger_checks(repo: str, head: str, branch: str, tree_sha: str, *, gh: Callable[..., Any] = gh_json) -> str:
    """Push an empty commit onto ``branch`` (same tree, parent ``head``) and return its SHA."""
    if not branch:
        raise GhError("cannot re-trigger checks: the PR head branch is unknown")
    if not tree_sha:
        raise GhError("cannot re-trigger checks: the head commit tree is unknown")
    created = gh(
        "api",
        "--method",
        "POST",
        f"repos/{repo}/git/commits",
        "-f",
        f"message={EMPTY_COMMIT_MESSAGE}",
        "-f",
        f"tree={tree_sha}",
        "-f",
        f"parents[]={head}",
    )
    new_sha = created.get("sha") if isinstance(created, dict) else None
    if not isinstance(new_sha, str) or not new_sha:
        raise GhError("re-triggering checks returned no new commit SHA")
    gh(
        "api",
        "--method",
        "PATCH",
        f"repos/{repo}/git/refs/heads/{branch}",
        "-f",
        f"sha={new_sha}",
    )
    return new_sha


def wait_ci(
    repo: str,
    pr: int,
    checks: Sequence[str],
    *,
    base: str = "",
    sha: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    interval_s: float = DEFAULT_INTERVAL_S,
    gh: Callable[..., Any] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    out: TextIO = sys.stdout,
) -> int:
    """Poll until all required checks are satisfied; return 0, or 1 on failure/timeout."""
    run_gh = gh or gh_json
    ordered = list(dict.fromkeys(checks))
    head, detected_base = resolve_head(repo, pr, sha, gh=run_gh)
    base = base or detected_base
    target = f"PR #{pr} of {repo}" + (f" (base {base})" if base else "")
    print(f"wait-ci: {target}, head {head}, required checks: {', '.join(ordered)}", file=out)
    wait_started = clock()
    deadline = wait_started + timeout_s
    noted: set[str] = set()
    branch = ""
    retriggered = False
    head_commit: HeadCommit | None = None
    head_committed_at: float | None = None
    age_base = 0.0
    age_observed = wait_started
    age_from_commit_head: str | None = None
    while True:
        pr_state = fetch_pr_state(repo, pr, gh=run_gh, include_commits=head_committed_at is None)
        if pr_state.head_ref and not branch:
            branch = pr_state.head_ref
        if pr_state.mergeable == CONFLICTING:
            base_note = f" (base {base})" if base else ""
            print(
                f"wait-ci: PR #{pr} of {repo} conflicts with its base{base_note} — no pull_request checks "
                "can run; resolve the conflict",
                file=out,
            )
            return EXIT_FAIL
        now = clock()
        if head_committed_at is None and pr_state.head_committed_at is not None:
            head_committed_at = pr_state.head_committed_at
        runs = fetch_check_runs(repo, head, gh=run_gh)
        verdicts = evaluate_checks(ordered, runs)
        failed = [v for v in verdicts if v.state is CheckState.FAILED]
        for v in failed:
            print(f"wait-ci: check {v.name} failed ({v.detail})", file=out)
        if failed:
            return EXIT_FAIL
        for v in verdicts:
            if v.anomaly and v.name not in noted:
                noted.add(v.name)
                print(
                    f"wait-ci: NOTE: check-run {v.name!r} reports {v.detail} — treating it as satisfied "
                    "(GitHub anomaly: conclusion is authoritative)",
                    file=out,
                )
        pending = [v for v in verdicts if v.state in (CheckState.PENDING, CheckState.MISSING)]
        if not pending:
            anomalies = [v.name for v in verdicts if v.anomaly]
            extra = f" ({', '.join(anomalies)} stuck in_progress with a passing conclusion)" if anomalies else ""
            print(f"wait-ci: all {len(verdicts)} required checks satisfied{extra}", file=out)
            return EXIT_OK
        missing = [v for v in verdicts if v.state is CheckState.MISSING]
        others_started = bool(runs) or any(v.state is not CheckState.MISSING for v in verdicts)
        if missing and others_started:
            if head_committed_at is None and head_commit is None:
                head_commit = fetch_head_commit(repo, head, gh=run_gh)
                head_committed_at = head_commit.pushed_at
            if head_committed_at is not None and age_from_commit_head != head:
                age_base = max(0.0, time.time() - head_committed_at)
                age_observed = now
                age_from_commit_head = head
            age = max(0.0, age_base + max(0.0, now - age_observed))
            if age >= MISSING_CHECK_GRACE_S:
                names = ", ".join(f"{v.name} ({v.state.value}: {v.detail})" for v in missing)
                if not retriggered:
                    try:
                        if not branch:
                            branch = resolve_head_branch(repo, pr, gh=run_gh)
                        tree_sha = head_commit.tree_sha if head_commit is not None else ""
                        if not tree_sha:
                            head_commit = fetch_head_commit(repo, head, gh=run_gh)
                            tree_sha = head_commit.tree_sha
                        new_head = retrigger_checks(repo, head, branch, tree_sha, gh=run_gh)
                    except GhError as exc:
                        print(f"wait-ci: re-trigger failed: {exc}", file=out)
                        print(
                            f"wait-ci: required check(s) never started after "
                            f"{MISSING_CHECK_GRACE_S / 60:g} minutes: {names} — other checks have started",
                            file=out,
                        )
                        return EXIT_FAIL
                    retriggered = True
                    print(
                        f"wait-ci: NOTE: re-triggering checks once with an empty commit on {branch} "
                        f"({head[:12]} -> {new_head[:12]}); missing: {', '.join(v.name for v in missing)}",
                        file=out,
                    )
                    head = new_head
                    head_commit = None
                    head_committed_at = None
                    age_base = 0.0
                    age_observed = clock()
                    age_from_commit_head = None
                    continue
                print(
                    f"wait-ci: required check(s) never started after {MISSING_CHECK_GRACE_S / 60:g} minutes: "
                    f"{names} — other checks have started",
                    file=out,
                )
                return EXIT_FAIL
        remaining = deadline - clock()
        waiting = ", ".join(f"{v.name} ({v.state.value}: {v.detail})" for v in pending)
        print(f"wait-ci: waiting for {waiting}; {max(remaining, 0.0):.0f}s left", file=out)
        if remaining <= 0:
            print(f"wait-ci: required checks not green after {timeout_s / 60:g} minutes", file=out)
            return EXIT_FAIL
        sleep(min(interval_s, remaining))


def _checks(values: Sequence[str]) -> tuple[str, ...]:
    """Flatten comma-separated/repeated check names, preserving order and dropping duplicates."""
    out: list[str] = []
    for value in values:
        for name in value.split(","):
            name = name.strip()
            if name and name not in out:
                out.append(name)
    return tuple(out)


def _parse_args(argv: Sequence[str] | None = None) -> WaitArgs:
    """Parse the CLI; ``OWNER/NAME <pr> <base> [checks...]`` is accepted for shell compatibility."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("items", nargs="*", help="<pr> [checks...] or OWNER/NAME <pr> <base> [checks...]")
    parser.add_argument("--repo", help="OWNER/NAME (or pass it as the first positional argument)")
    parser.add_argument("--base", default="", help="base branch (default: the PR's baseRefName)")
    parser.add_argument("--checks", action="append", default=[], help="required check name(s), repeatable")
    parser.add_argument("--sha", help="head SHA (default: resolve the PR's headRefOid)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="budget in seconds (default 2520)")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="poll interval in seconds")
    args = parser.parse_intermixed_args(argv)
    items = list(args.items)
    repo = args.repo
    positional_repo = False
    if repo is None and items and "/" in items[0]:
        repo = items.pop(0)
        positional_repo = True
    if not repo:
        parser.error("--repo OWNER/NAME is required")
    if not items:
        parser.error("PR number is required")
    try:
        pr = int(items.pop(0))
    except ValueError:
        parser.error("PR number must be an integer")
    if pr <= 0:
        parser.error("PR number must be positive")
    base = args.base
    if positional_repo and not base and len(items) >= 2:
        base = items.pop(0)
    checks = _checks([*args.checks, *items])
    if not checks:
        parser.error("at least one required check is required")
    if args.timeout < 0:
        parser.error("--timeout must be >= 0")
    if args.interval < 0:
        parser.error("--interval must be >= 0")
    return WaitArgs(repo, pr, base, checks, args.sha, args.timeout, args.interval)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry: run the wait, reporting errors as a normal failure (exit 1)."""
    try:
        args = _parse_args(argv)
        return wait_ci(
            args.repo,
            args.pr,
            args.checks,
            base=args.base,
            sha=args.sha,
            timeout_s=args.timeout_s,
            interval_s=args.interval_s,
        )
    except (GhError, OSError) as exc:
        print(f"wait-ci: ERROR: {exc}", file=sys.stderr)
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
