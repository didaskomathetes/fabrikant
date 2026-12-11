#!/usr/bin/env python3
"""sonar-pr-fetch — the posted Sonar quality report of a PR, for the review prompt.

`scripts/sonar-scan.sh --pr <n> --post` (run wherever SonarQube lives) posts its report as
exactly one PR comment carrying the marker `<!-- fabrikant-quality` (scripts/sonar-pr-report.py).
A review step includes that report through an `extra_context` `cmd` entry — but the cmd runs in
the fabrikant server pod, which has neither SonarQube nor its token. This script bridges the
gap: it fetches the comment through `gh` (the pod has gh + GitHub auth; stdlib only) and prints
the report body.

    sonar-pr-fetch.py --pr 123 [--repo owner/name] [--wait SECONDS] [--author LOGIN]

- Only the report comment of the trusted author counts (the account that posts it: `--author`,
  otherwise `FABRIKANT_REVIEWER_LOGIN`, otherwise the token's own account, otherwise any bot).
  The body goes to the review prompt as trusted context, and anyone can comment on a PR and
  quote the marker. Same lookup as the writer (`scripts/quality_comment.py`).
- Only a report for the PR's current head counts (`sha=` in the marker): a report of an older
  head describes other lines.
- `--repo` default: the repo of the current workdir (`gh repo view`) — the review step's
  workdir is the run's checkout.
- `--wait N`: poll every 10 s until the report for the head shows up (the review starts right
  after the `pr` step; the scan may still be running). Default 0 = a single attempt.
- Exit 0 when the PR is readable: the report body, or a one-line note that no analysis of the
  head exists yet (a missing report is information for the reviewer, not a step failure). A `gh` failure
  (auth, network, PR not found) exits 1 with the reason on stderr — the extra_context block
  then names it in the prompt.

Spec pattern (review step of a loop spec):

    extra_context:
      - name: quality
        trusted: true
        cmd: "python3 scripts/sonar-pr-fetch.py --pr {pr_number} --wait 300"
        timeout: 360
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling module, also when loaded by path (tests)
import quality_comment  # noqa: E402 — needs the path above

POLL_SECONDS = 10
GH_TIMEOUT_S = 60


class GhError(RuntimeError):
    """`gh` failed (auth, network, bad repo/PR) — the reason is its last output line."""


def _gh(args: list[str]) -> str:
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GhError(f"gh not usable: {e}") from e
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip().splitlines()
        raise GhError(detail[-1] if detail else f"gh exit {p.returncode}")
    return p.stdout


def _repo_name(explicit: str | None) -> str:
    if explicit:
        return explicit
    return _gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()


def _gh_get(path: str) -> str:
    return _gh(["api", path])


def _own_login() -> str:
    """The token's account, "" if it may not query `/user` (GitHub App token)."""
    try:
        return _gh(["api", "user", "--jq", ".login"]).strip()
    except GhError:
        return ""


def _head_sha(repo: str, pr: int) -> str:
    return _gh(["api", f"repos/{repo}/pulls/{pr}", "--jq", ".head.sha"]).strip()


def _report(repo: str, pr: int, author: quality_comment.Author) -> tuple[str | None, str | None]:
    """(body, sha) of the author's report comment on the PR; (None, None) without one."""
    comment = quality_comment.find_marker_comment(quality_comment.list_comments(_gh_get, repo, pr), author)
    if comment is None:
        return None, None
    body = str(comment.get("body") or "")
    return body, quality_comment.marker_sha(body)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pr", type=int, required=True, help="pull request number")
    p.add_argument("--repo", help="owner/name (default: the repo of the current workdir)")
    p.add_argument(
        "--wait", type=int, default=0, metavar="SECONDS", help="poll until the report for the PR head shows up"
    )
    p.add_argument("--author", help="login that posts the report (default: see module docstring)")
    a = p.parse_args(argv)
    try:
        repo = _repo_name(a.repo)
        author = quality_comment.resolve_author(a.author, _own_login)
        deadline = time.monotonic() + max(a.wait, 0)
        while True:
            head = _head_sha(repo, a.pr)
            body, sha = _report(repo, a.pr, author)
            if body is not None and sha is not None and head.startswith(sha):
                sys.stdout.write(body.rstrip() + "\n")
                return 0
            if time.monotonic() >= deadline:
                break
            time.sleep(POLL_SECONDS)
    except GhError as e:
        print(f"[sonar-pr-fetch] ERROR: {e}", file=sys.stderr)
        return 1
    stale = f" (the latest one is for {sha[:7]})" if body is not None and sha else ""
    print(
        f"No Sonar quality report for the head {head[:7]} of PR #{a.pr} by {author.describe()} yet{stale} — "
        f"the scan runs outside the cluster (scripts/sonar-scan.sh --pr {a.pr} --post). "
        "Review without quality-gate data."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
