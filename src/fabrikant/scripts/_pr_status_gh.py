"""`gh` transport for pr-status: subprocess calls with retries, pagination, warnings, login
normalization and review-thread fetching."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

PAGE_SIZE = 100
THREADS_LIMIT = 100  # GraphQL page; more open threads per PR is not a realistic case

THREADS_QUERY = """
query($owner: String!, $name: String!, $num: Int!, $first: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $num) {
      reviewThreads(first: $first) {
        nodes {
          id isResolved path line
          comments(first: 100) { nodes { databaseId body author { login } } }
        }
      }
    }
  }
}"""
RESOLVE_MUTATION = "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"

# Catch network blips (DNS, resets) at the source (like fabrikant.netretry; the script runs without the
# fabrikant package). Reading calls retry on every network error, writing calls only if no connection
# was established — otherwise a comment could land twice. Sum < step timeout (120 s).
GH_RETRY_DELAYS_S: tuple[float, ...] = (3.0, 10.0, 30.0)
EX_TEMPFAIL = 75  # sysexits: the shell step classifies this as `transient` → run retry (ADR 0035)
_GH_NO_CONNECTION_RE = re.compile(
    r"error connecting to|no such host|server misbehaving|temporary failure in name resolution"
    r"|could not resolve|connection refused|network is unreachable",
    re.IGNORECASE,
)
_GH_TRANSIENT_RE = re.compile(
    _GH_NO_CONNECTION_RE.pattern + r"|i/o timeout|connection reset|tls handshake timeout|unexpected eof"
    r"|HTTP 50[234]|HTTP 429",
    re.IGNORECASE,
)
_READ_METHODS = frozenset({"GET", "HEAD"})


class GhError(subprocess.CalledProcessError):
    """Failed `gh` call; unlike CalledProcessError, with gh's error message in the text."""

    def __str__(self) -> str:
        detail = " ".join(str(self.stderr or "").split())[:500]
        return f"gh {' '.join(self.cmd[1:3])} failed (exit {self.returncode}): {detail}"

    @property
    def transient(self) -> bool:
        return bool(_GH_TRANSIENT_RE.search(str(self.stderr or "")))


def _gh_is_write(args: tuple[str, ...]) -> bool:
    """Does the call change something on GitHub? (`gh api` with fields/body and no method is a POST.)"""
    if not args or args[0] != "api":
        return args[:2] not in {("pr", "view"), ("pr", "diff"), ("issue", "view")}
    if "graphql" in args:
        return any("mutation" in a for a in args)
    for flag in ("--method", "-X"):
        if flag in args and args.index(flag) + 1 < len(args):
            return args[args.index(flag) + 1].upper() not in _READ_METHODS
    return any(a in ("-f", "-F", "--field", "--raw-field", "--input") for a in args)


def _gh_text(*args: str, stdin: str | None = None) -> str:
    """Run `gh <args>` and return stdout (error → GhError). Network blips are retried with
    GH_RETRY_DELAYS_S (writing calls only if no connection was established)."""
    retry_re = _GH_NO_CONNECTION_RE if _gh_is_write(args) else _GH_TRANSIENT_RE
    for attempt in range(len(GH_RETRY_DELAYS_S) + 1):
        p = subprocess.run(["gh", *args], capture_output=True, text=True, input=stdin)
        if p.returncode == 0:
            return p.stdout
        if attempt == len(GH_RETRY_DELAYS_S) or not retry_re.search(p.stderr or ""):
            raise GhError(p.returncode, ["gh", *args], p.stdout, p.stderr)
        warn(f"gh {' '.join(args[:2])}: network error, attempt {attempt + 2} in {GH_RETRY_DELAYS_S[attempt]:.0f}s")
        time.sleep(GH_RETRY_DELAYS_S[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


def _gh_json(*args: str, stdin: str | None = None):
    """Like _gh_text, stdout parsed as JSON."""
    return json.loads(_gh_text(*args, stdin=stdin))


def fetch_paged(path: str) -> list[dict]:
    """All entries of a paginated REST list (`per_page=&page=`; `path` may already carry query parameters)."""
    items: list[dict] = []
    page = 1
    sep = "&" if "?" in path else "?"
    while True:
        batch = _gh_json("api", f"{path}{sep}per_page={PAGE_SIZE}&page={page}")
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            return items
        page += 1


REVIEWER_LOGIN_ENV = "FABRIKANT_REVIEWER_LOGIN"
BOT_PREFIX, BOT_SUFFIX = "app/", "[bot]"
# = fabrikant's runtime warning marker (the script runs without the fabrikant package): the shell step
# shows such lines as ⚠ in the run log. On stderr, so that the JSON on stdout stays parseable.
WARNING_MARKER = "::fabrikant-warning::"
_warned: set[str] = set()


def warn(msg: str) -> None:
    """Report a non-fatal problem — once per process (some checks run more than once)."""
    line = " ".join(msg.split())
    if line not in _warned:
        _warned.add(line)
        print(f"{WARNING_MARKER}{line}", file=sys.stderr)


def normalize_login(login: str) -> str:
    """Make bot logins comparable: `app/x` (gh JSON) and `x[bot]` (REST) → `x`."""
    return login.removeprefix(BOT_PREFIX).removesuffix(BOT_SUFFIX)


def reviewer_login() -> str:
    override = os.environ.get(REVIEWER_LOGIN_ENV, "").strip()
    return normalize_login(override or _gh_json("api", "user")["login"])


def _login(obj: dict) -> str:
    """Author login (normalized) from REST (`user`) or GraphQL/gh JSON (`author`)."""
    return normalize_login((obj.get("user") or obj.get("author") or {}).get("login", ""))


# ── Threads ──


def fetch_threads(repo: str, num: int) -> list[dict]:
    owner, name = repo.split("/", 1)
    data = _gh_json(
        "api",
        "graphql",
        "-f",
        f"query={THREADS_QUERY}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-F",
        f"num={num}",
        "-F",
        f"first={THREADS_LIMIT}",
    )
    return data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]


def open_threads(threads: list[dict]) -> list[dict]:
    """Open threads compactly: id, path, line, author + text of the first comment."""
    out = []
    for t in threads:
        if t.get("isResolved"):
            continue
        first = (t.get("comments", {}).get("nodes") or [{}])[0]
        out.append(
            {
                "id": t["id"],
                "path": t.get("path"),
                "line": t.get("line"),
                "comment_id": first.get("databaseId"),
                "author": _login(first),
                "body": first.get("body", ""),
            }
        )
    return out


def thread_for_comment(threads: list[dict], comment_id: int) -> dict | None:
    """Thread containing the inline comment (REST ID = GraphQL databaseId)."""
    for t in threads:
        if any(c.get("databaseId") == comment_id for c in t.get("comments", {}).get("nodes") or []):
            return t
    return None
