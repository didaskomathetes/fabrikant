#!/usr/bin/env python3
"""Deterministic quality report of a PR from SonarQube + diff-cover (advisory).

Called by `scripts/sonar-scan.sh --pr <n>` after the native PR analysis (community branch
plugin) succeeded: the scan uploads under the main project key tagged with
`sonar.pullrequest.*`, so the plugin scopes the analysis to the PR's changes and
`api/issues/search?pullRequest=<n>` returns the issues on the PR's lines only:

    sonar-pr-report.py --pr 12 --project-key fabrikant:fabrikant \
        [--base main] [--coverage coverage.xml] [--lint-dir DIR] [--repo owner/name] [--post]

- Sonar issues (`api/issues/search` + `pullRequest`) on the changed lines, stably sorted.
- The project's open findings beyond the PR (`api/issues/search` without `pullRequest`):
  total, per severity, the most severe findings, and the most affected areas — each area
  lists its findings at `file:line` (truncated at `MAX_LISTED_PER_AREA`) — so the builder
  knows the severity and location of every shown finding — plus a deep link into SonarQube.
- Lint & external linters on the changed lines: `ruff format` (live) plus
  `<lint-dir>/external-issues.json` (pyright, shellcheck, hadolint, actionlint). Sonar
  discards the external findings for files it does not index (scripts/, Dockerfiles,
  workflows) — the report keeps them, because the builder needs them.
- PR metrics (`api/measures/component` + `pullRequest`).
- Coverage of the changed lines via `diff-cover` (JSON report).

Output: Markdown to stdout, last line `<!-- fabrikant-quality sha=<head> -->`.
`--post` creates the report as exactly one PR comment or updates the
existing one with the marker (gh CLI, auth as in `scripts/pr-status.py`).
Env: `SONAR_HOST_URL` (Default http://127.0.0.1:9000), `SONAR_TOKEN`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

MARKER_PREFIX = "<!-- fabrikant-quality"
MARKER_RE = re.compile(r"<!-- fabrikant-quality sha=([0-9a-f]{7,40}) -->")
DEFAULT_HOST = "http://127.0.0.1:9000"
DEFAULT_BASE = "main"
DEFAULT_LINT_DIR = Path(".fabrikant/sonar/lint")
# PR-scoped metrics (new_* = the PR's new code) + overall coverage.
METRICS = ("new_violations", "new_coverage", "new_duplicated_lines_density", "coverage")
METRIC_LABELS = {
    "new_violations": "New violations",
    "new_coverage": "Coverage of new code",
    "new_duplicated_lines_density": "Duplicated lines density (new)",
    "coverage": "Coverage",
}
SEVERITY_ORDER = ("BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO")
ISSUE_PAGE_SIZE = 500
MAX_ISSUE_PAGES = 20  # upper bound: 10k issues are enough for a PR report
COMMENT_PAGE_SIZE = 100
MAX_COMMENT_PAGES = 10  # upper bound: 1000 comments are enough for a PR
HTTP_TIMEOUT_S = 30
MAX_LISTED_ISSUES = 50
MAX_LISTED_FINDINGS = 10  # truncate the project-wide list (areas + the deep link cover the rest)
MAX_LISTED_AREAS = 10  # most-affected files shown in the areas summary
MAX_LISTED_PER_AREA = 5  # findings listed inside one area (the rest stays under the deep link)

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


# ---------------------------------------------------------------- Diff
def parse_changed_lines(diff: str) -> dict[str, set[int]]:
    """`git diff -U0` → {repo-relative path: changed/new lines in the new state}."""
    changed: dict[str, set[int]] = {}
    current: str | None = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            current = target[2:] if target.startswith("b/") else None  # /dev/null = deleted
            continue
        m = _HUNK_RE.match(line)
        if m and current is not None:
            start, count = int(m.group(1)), int(m.group(2) or 1)
            if count:  # a pure deletion hunk (+c,0) has no new lines
                changed.setdefault(current, set()).update(range(start, start + count))
    return changed


# ---------------------------------------------------------------- Modell
@dataclass(frozen=True)
class Issue:
    """Sonar issue on a changed line (path relative to the repo root)."""

    path: str
    line: int
    severity: str
    type: str
    rule: str
    message: str

    def sort_key(self) -> tuple:
        rank = SEVERITY_ORDER.index(self.severity) if self.severity in SEVERITY_ORDER else len(SEVERITY_ORDER)
        return (rank, self.path, self.line, self.rule)


@dataclass(frozen=True)
class FindingArea:
    """One file (an area of the code): its open findings and the most common rule.

    `findings` is severity-sorted — the report shows the first `MAX_LISTED_PER_AREA` of
    them, so the builder sees severity + location instead of a bare count."""

    path: str
    findings: list[Issue]
    top_rule: str  # "" when none of the findings carries a rule
    top_rule_count: int

    @property
    def count(self) -> int:
        return len(self.findings)


@dataclass
class FindingsSummary:
    """The project's open findings — the numbers the SonarQube issues page shows.

    `total`/`severities` come from the API (authoritative, also for the truncated lists);
    `areas` groups the findings by file — each area lists its findings at `file:line`
    (duplications stay visible via `top_rule`) — `listed` the most severe findings overall;
    both capped, `more_areas`/`omitted` the rest (all of them under `url`)."""

    total: int
    severities: dict[str, int] = field(default_factory=dict)  # severity → count (empty: facets unavailable)
    url: str = ""  # deep link into the SonarQube findings browser
    areas: list[FindingArea] = field(default_factory=list)  # most affected first (capped)
    more_areas: int = 0  # areas beyond `areas`
    listed: list[Issue] = field(default_factory=list)  # most severe first (capped)
    omitted: int = 0  # findings beyond `listed`


@dataclass
class QualityReport:
    """Everything that goes into the PR comment; `render()` is deterministic."""

    pr: int
    sha: str
    project_key: str = ""
    measures: dict[str, str] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    lint_issues: list[Issue] = field(default_factory=list)  # ruff format + external linter findings
    findings: FindingsSummary | None = None  # project-wide open findings (None: not fetched)
    diff_coverage: float | None = None  # percent of the changed, measurable lines
    uncovered: dict[str, list[int]] = field(default_factory=dict)

    def render(self) -> str:
        lines = [f"## Quality report PR #{self.pr} (`{self.sha[:7]}`, SonarQube + diff-cover, advisory)", ""]
        cov = "–" if self.diff_coverage is None else f"{self.diff_coverage:.0f} %"
        lines.append(f"- Coverage of changed lines: **{cov}**")
        for path, nums in sorted(self.uncovered.items()):
            lines.append(f"  - uncovered: `{path}` lines {', '.join(map(str, nums))}")
        lines += ["", "### Metrics (PR analysis)", "", "| Metric | Value |", "| --- | --- |"]
        rows = [(METRIC_LABELS.get(m, m), self.measures[m]) for m in METRICS if m in self.measures]
        lines += [f"| {label} | {value} |" for label, value in rows] or ["| – | – |"]
        if self.findings is not None:
            found = self.findings
            scope = f"project `{self.project_key}`, " if self.project_key else ""
            lines += ["", f"### SonarQube findings ({scope}all open)", ""]
            lines.append(f"- Open issues: **{found.total}** — [view the findings in SonarQube]({found.url})")
            severity_line = " · ".join(f"{sev} {found.severities.get(sev, 0)}" for sev in SEVERITY_ORDER)
            if any(found.severities.get(sev, 0) for sev in SEVERITY_ORDER):
                lines.append(f"- By severity: {severity_line}")
            if found.areas:
                lines.append("- Areas with the most findings:")
                for area in found.areas:
                    rule = f" ({area.top_rule} ×{area.top_rule_count})" if area.top_rule else ""
                    lines.append(f"  - `{area.path}`: {area.count}{rule}:")
                    for issue in area.findings[:MAX_LISTED_PER_AREA]:
                        lines.append(
                            f"    - [{issue.severity}/{issue.type}] `{issue.path}:{issue.line}` {issue.message} ({issue.rule})"
                        )
                    extra = area.count - min(area.count, MAX_LISTED_PER_AREA)
                    if extra:
                        lines.append(f"    - … {extra} more in this area — open the SonarQube link above")
                if found.more_areas:
                    lines.append(f"  - … {found.more_areas} more areas — open the SonarQube link above")
            if found.listed:
                lines.append("- Most severe findings:")
                for issue in found.listed:
                    lines.append(
                        f"  - [{issue.severity}/{issue.type}] `{issue.path}:{issue.line}` {issue.message} ({issue.rule})"
                    )
                if found.omitted:
                    lines.append(f"  - … {found.omitted} more — open the SonarQube link above")
        for title, found in (
            ("Sonar issues (PR analysis)", self.issues),
            ("Lint & external analyzers (ruff format, pyright, shellcheck, hadolint, actionlint)", self.lint_issues),
        ):
            lines.append(f"- {title} on changed lines: **{len(found)}**")
            for issue in found[:MAX_LISTED_ISSUES]:
                lines.append(
                    f"  - [{issue.severity}/{issue.type}] `{issue.path}:{issue.line}` {issue.message} ({issue.rule})"
                )
            if len(found) > MAX_LISTED_ISSUES:
                lines.append(f"  - … {len(found) - MAX_LISTED_ISSUES} more")
        lines += ["", f"{MARKER_PREFIX} sha={self.sha} -->"]
        return "\n".join(lines)


# ---------------------------------------------------------------- Sonar
def sonar_get(host: str, token: str, path: str, params: dict) -> dict:
    """GET against the Sonar web API (basic auth `<token>:`)."""
    url = f"{host.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
    auth = base64.b64encode(f"{token}:".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        return json.loads(resp.read())


def fetch_issues(host: str, token: str, key: str, pull_request: int | None = None) -> list[dict]:
    """All open issues of the project key (paginated, at most `MAX_ISSUE_PAGES` pages).

    `pull_request` scopes the query to the PR's changed lines (community branch plugin)."""
    params = {"componentKeys": key, "resolved": "false", "ps": ISSUE_PAGE_SIZE}
    if pull_request is not None:
        params["pullRequest"] = pull_request
    issues: list[dict] = []
    page = 1
    while page <= MAX_ISSUE_PAGES:
        data = sonar_get(host, token, "/api/issues/search", {**params, "p": page})
        batch = data.get("issues") or []
        issues.extend(batch)
        if len(batch) < ISSUE_PAGE_SIZE:
            return issues
        page += 1
    return issues


def fetch_measures(host: str, token: str, key: str, pull_request: int | None = None) -> dict[str, str]:
    """Measures of the project — or of the PR with `pull_request` (new_* metrics of its changes).

    PR-scoped `new_*` measures arrive nested under `period`; flatten them to plain values."""
    params: dict[str, str | int] = {"component": key, "metricKeys": ",".join(METRICS)}
    if pull_request is not None:
        params["pullRequest"] = pull_request
    data = sonar_get(host, token, "/api/measures/component", params)
    measures: dict[str, str] = {}
    for measure in (data.get("component") or {}).get("measures") or []:
        value = measure.get("value")
        if value is None and isinstance(measure.get("period"), dict):
            value = measure["period"].get("value")
        measures[str(measure.get("metric", ""))] = str(value if value is not None else "")
    return measures


def fetch_findings_summary(host: str, token: str, key: str) -> tuple[int, dict[str, int]]:
    """(total open issues, count per severity) of the project key — the SonarQube issues page numbers.

    Project-wide (no `pullRequest`); one `api/issues/search` with the `severities` facet and
    `ps=1` — only the counts are read, the items come from `fetch_issues`/`all_findings`."""
    params = {"componentKeys": key, "resolved": "false", "facets": "severities", "ps": 1}
    data = sonar_get(host, token, "/api/issues/search", params)
    total = int(data.get("paging", {}).get("total", 0))
    severities: dict[str, int] = {}
    for facet in data.get("facets") or []:
        if facet.get("property") == "severities":
            severities = {str(v.get("val", "")): int(v.get("count", 0)) for v in facet.get("values") or []}
    return total, severities


def _issue_of(item: dict, key: str, prefix: str) -> Issue | None:
    """One `api/issues/search` item → Issue; None when it has no locatable position.

    `component` is `<key>:<path relative to the scan directory>`; `prefix` turns it into
    the repo-relative path of the diff (e.g. `fabrikant/`)."""
    component, line = str(item.get("component", "")), item.get("line")
    if not component.startswith(f"{key}:") or not isinstance(line, int):
        return None
    return Issue(
        path=prefix + component[len(key) + 1 :],
        line=line,
        severity=str(item.get("severity", "")),
        type=str(item.get("type", "")),
        rule=str(item.get("rule", "")),
        message=str(item.get("message", "")).replace("\n", " "),
    )


def issues_on_changed_lines(raw: list[dict], key: str, prefix: str, changed: dict[str, set[int]]) -> list[Issue]:
    """Sonar issues → only those on changed lines, stably sorted."""
    found = [issue for issue in (_issue_of(item, key, prefix) for item in raw) if issue is not None]
    return sorted((issue for issue in found if issue.line in changed.get(issue.path, set())), key=Issue.sort_key)


def all_findings(raw: list[dict], key: str, prefix: str) -> list[Issue]:
    """Sonar issues → every locatable finding of the project (no line filter), stably sorted."""
    return sorted(
        (issue for issue in (_issue_of(item, key, prefix) for item in raw) if issue is not None), key=Issue.sort_key
    )


def finding_areas(findings: list[Issue]) -> list[FindingArea]:
    """Group findings by file (area of the code), most affected first (ties: path).

    The same rule repeated in one area is noise as a flat list — each area carries its
    findings (severity-sorted) and its most common rule (ties: non-empty rule first, then
    rule name), so the duplications stay visible."""
    by_path: dict[str, list[Issue]] = {}
    for issue in findings:
        by_path.setdefault(issue.path, []).append(issue)
    areas = []
    for path, issues in by_path.items():
        rule_counts: dict[str, int] = {}
        for issue in issues:
            rule_counts[issue.rule] = rule_counts.get(issue.rule, 0) + 1
        top_rule, top_count = min(rule_counts.items(), key=lambda kv: (-kv[1], kv[0] == "", kv[0]))
        areas.append(
            FindingArea(
                path=path,
                findings=sorted(issues, key=Issue.sort_key),
                top_rule=top_rule,
                top_rule_count=top_count,
            )
        )
    return sorted(areas, key=lambda area: (-area.count, area.path))


# ---------------------------------------------------------------- Lint
def _run(cmd: list[str]) -> str:
    """Subprocess (advisory): stdout whether exit 0 or not, '' if the tool is missing."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except OSError:
        return ""  # missing/unexecutable tool → advisory section stays empty
    return proc.stdout


def _json_values(text: str) -> list[dict]:
    """JSON array OR JSON lines (mypy) → list of objects; [] on empty/invalid output."""
    text = text.strip()
    if not text:
        return []
    candidates: list = []
    try:
        data = json.loads(text)
        candidates = data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        try:
            candidates = [json.loads(line) for line in text.splitlines() if line.strip()]
        except json.JSONDecodeError:
            return []
    return [d for d in candidates if isinstance(d, dict)]


def lint_issues(changed: dict[str, set[int]], prefix: str) -> list[Issue]:
    """ruff format findings — only on changed lines, stably sorted.

    `ruff check` and the type checkers reach the report through Sonar (ruff import) resp.
    `external_issues()`; ruff format has no Sonar import. We normalize the tool's paths
    relative to the calling directory (FABRIKANT_DIR; ruff reports absolute paths);
    `prefix` turns that into the repo-relative path of the diff (e.g. `fabrikant/`).
    A broken tool (missing, invalid output) simply yields no findings — advisory."""
    cwd = Path.cwd().resolve()

    def rel(path: str) -> str:
        try:
            return Path(path).resolve().relative_to(cwd).as_posix()
        except (ValueError, OSError):
            return ""  # outside the calling directory → cannot be mapped

    def row(diag: dict) -> int:
        loc = diag.get("location")
        value = loc.get("row") if isinstance(loc, dict) else diag.get("line", 0)
        if value is None:
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    result = []
    for diag in _json_values(_run(["ruff", "format", "--check", "--output-format", "json"])):
        path = rel(str(diag.get("filename", "")))
        if not path:
            continue
        repo_path = prefix + path
        line = row(diag)
        if line in changed.get(repo_path, set()):
            result.append(
                Issue(
                    path=repo_path,
                    line=line,
                    severity="error",
                    type="LINT",
                    rule="ruff-format",
                    message=str(diag.get("message", "")).replace("\n", " "),
                )
            )
    return sorted(result, key=Issue.sort_key)


def external_issues(lint_dir: Path, changed: dict[str, set[int]], prefix: str) -> list[Issue]:
    """`external-issues.json` (pyright, shellcheck, hadolint, actionlint) → findings on changed lines.

    Sonar imports the report but discards the findings for files it does not index
    (scripts/, Dockerfiles, workflows); for the builder they stay here, with file:line.
    Severity/type come from the report's rule metadata; an unknown rule falls back to
    empty severity / CODE_SMELL. Missing or broken report → [] (advisory)."""
    try:
        data = json.loads((lint_dir / "external-issues.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    rules = {str(rule.get("id", "")): rule for rule in data.get("rules") or [] if isinstance(rule, dict)}
    result = []
    for item in data.get("issues") or []:
        if not isinstance(item, dict):
            continue
        location = item.get("primaryLocation") or {}
        file_path, text_range = location.get("filePath"), location.get("textRange") or {}
        line = text_range.get("startLine")
        if not isinstance(file_path, str) or not isinstance(line, int):
            continue
        repo_path = prefix + file_path
        if line not in changed.get(repo_path, set()):
            continue
        rule = rules.get(str(item.get("ruleId", "")), {})
        result.append(
            Issue(
                path=repo_path,
                line=line,
                severity=str(rule.get("severity", "")),
                type=str(rule.get("type", "CODE_SMELL")),
                rule=str(item.get("ruleId", "")),
                message=str(location.get("message", "")).replace("\n", " "),
            )
        )
    return sorted(result, key=Issue.sort_key)


# ---------------------------------------------------------------- diff-cover
def diff_coverage(coverage_xml: Path, compare_ref: str) -> tuple[float | None, dict[str, list[int]]]:
    """(percent, {path: uncovered lines}) of the changed lines; (None, {}) without measurable lines.

    `compare_ref` is the merge-base commit: diff-cover diffs the workdir against the
    ref (two-dot) — with the merge base this coincides with `origin/<base>...HEAD`."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "diff-cover.json"
        subprocess.run(
            ["diff-cover", str(coverage_xml), f"--compare-branch={compare_ref}", "--format", f"json:{out}"],
            check=True,
            capture_output=True,
            text=True,
        )
        data = json.loads(out.read_text(encoding="utf-8"))
    uncovered = {
        p: sorted(s["violation_lines"]) for p, s in (data.get("src_stats") or {}).items() if s.get("violation_lines")
    }
    if not data.get("total_num_lines"):
        return None, uncovered
    return float(data.get("total_percent_covered", 0)), uncovered


# ---------------------------------------------------------------- GitHub
def _gh(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, input=stdin).stdout


def find_marker_comment(comments: list[dict]) -> int | None:
    """ID of the (first) comment with the quality marker, otherwise None."""
    for c in comments:
        if MARKER_PREFIX in str(c.get("body", "")):
            return int(c["id"])
    return None


def list_comments(repo: str, pr: int) -> list[dict]:
    """All PR comments (paginated, max. `MAX_COMMENT_PAGES` pages)."""
    comments: list[dict] = []
    page = 1
    while page <= MAX_COMMENT_PAGES:
        batch = json.loads(_gh("api", f"repos/{repo}/issues/{pr}/comments?per_page={COMMENT_PAGE_SIZE}&page={page}"))
        comments.extend(batch)
        if len(batch) < COMMENT_PAGE_SIZE:
            return comments
        page += 1
    return comments


def upsert_comment(repo: str, pr: int, body: str) -> str:
    """Exactly one quality comment per PR: update the existing one, otherwise create. → 'updated'|'created'."""
    payload = json.dumps({"body": body})
    existing = find_marker_comment(list_comments(repo, pr))
    if existing is not None:
        _gh("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{existing}", "--input", "-", stdin=payload)
        return "updated"
    _gh("api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "--input", "-", stdin=payload)
    return "created"


# ---------------------------------------------------------------- CLI
def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def build_report(args: argparse.Namespace, host: str, token: str) -> QualityReport:
    compare_ref = f"origin/{args.base}"
    changed = parse_changed_lines(_git("diff", "-U0", f"{compare_ref}...HEAD"))
    # diff-cover diffs the workdir against the ref (two-dot); the merge base makes
    # the range identical to `origin/<base>...HEAD` (see diff_coverage).
    merge_base = _git("merge-base", compare_ref, "HEAD").strip()
    prefix = _git("rev-parse", "--show-prefix").strip()
    report = QualityReport(pr=args.pr, sha=_git("rev-parse", "HEAD").strip(), project_key=args.project_key)
    report.measures = fetch_measures(host, token, args.project_key, pull_request=args.pr)
    report.issues = issues_on_changed_lines(
        fetch_issues(host, token, args.project_key, pull_request=args.pr), args.project_key, prefix, changed
    )
    total, severities = fetch_findings_summary(host, token, args.project_key)
    found = all_findings(fetch_issues(host, token, args.project_key), args.project_key, prefix)
    areas = finding_areas(found)
    report.findings = FindingsSummary(
        total=total,
        severities=severities,
        url=f"{host.rstrip('/')}/project/issues?id={urllib.parse.quote(args.project_key, safe='')}",
        areas=areas[:MAX_LISTED_AREAS],
        more_areas=max(0, len(areas) - MAX_LISTED_AREAS),
        listed=found[:MAX_LISTED_FINDINGS],
        omitted=max(0, len(found) - MAX_LISTED_FINDINGS),
    )
    report.lint_issues = sorted(
        lint_issues(changed, prefix) + external_issues(args.lint_dir, changed, prefix), key=Issue.sort_key
    )
    if args.coverage.is_file():
        report.diff_coverage, report.uncovered = diff_coverage(args.coverage, merge_base)
    return report


def main(argv: list[str] | None = None) -> int:
    doc_lines = (__doc__ or "").splitlines()
    ap = argparse.ArgumentParser(description=doc_lines[0] if doc_lines else "")
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--project-key", required=True)
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--coverage", type=Path, default=Path("coverage.xml"))
    ap.add_argument(
        "--lint-dir",
        type=Path,
        default=DEFAULT_LINT_DIR,
        help="lint.sh --reports output dir (reads external-issues.json for files Sonar does not index)",
    )
    ap.add_argument("--repo", default="", help="owner/name (default: gh repo view)")
    ap.add_argument("--post", action="store_true", help="create/update the report as a PR comment")
    args = ap.parse_args(argv)
    report = build_report(args, os.environ.get("SONAR_HOST_URL", DEFAULT_HOST), os.environ.get("SONAR_TOKEN", ""))
    body = report.render()
    print(body)
    if args.post:
        repo = args.repo or _gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()
        print(f"[sonar-pr-report] PR comment {upsert_comment(repo, args.pr, body)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
