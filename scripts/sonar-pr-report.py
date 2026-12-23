#!/usr/bin/env python3
"""Deterministic quality report of a PR from SonarQube + diff-cover (advisory).

Called by `scripts/sonar-scan.sh --pr <n>` after the native PR analysis (community branch
plugin) succeeded: the scan uploads under the main project key tagged with
`sonar.pullrequest.*`, so the plugin scopes the analysis to the PR's changes and
`api/issues/search?pullRequest=<n>` returns the issues on the PR's lines only:

    sonar-pr-report.py --pr 12 --project-key fabrikant:fabrikant \
        [--base main] [--coverage coverage.xml] [--lint-dir DIR] [--repo owner/name] [--post] \
        [--no-coverage] [--no-lint]

- Quality gate of the PR analysis (`api/qualitygates/project_status` + `pullRequest`): passed,
  failed with its failed conditions, or not computed. Without measured coverage (`--no-coverage`),
  coverage conditions (`new_coverage`, `coverage`) are omitted so the gate line does not
  contradict the report's own "coverage not measured" note; if only coverage conditions failed,
  the gate line is labelled as not measuring coverage.
- SonarQube analysis membership per changed file: `[tool.sonar] sources` and `tests` of
  pyproject.toml decide which changed files SonarQube analysed; files outside them are listed as
  "not analysed by SonarQube" (a PR with no analysed file gets one line instead of the
  metrics table and findings).
- The PR's open findings (`api/issues/search` + `pullRequest`): every open issue of the
  PR analysis, including issues on lines outside the diff (e.g. function-level rules that
  report on the `def` line); issues on changed lines are marked. Total, per severity, the
  most severe findings, and the most affected areas — each area lists its findings at
  `file:line` (truncated at `MAX_LISTED_PER_AREA`) — plus a deep link into SonarQube.
- Analyzers on the changed lines: `ruff format` (live) plus
  `<lint-dir>/external-issues.json` (pyright, shellcheck, hadolint, actionlint). Only
  analyzers that ran and apply to the changed files are named, each with its finding count.
  Sonar imports the report and indexes those paths too (they are in `[tool.sonar] sources`),
  so the findings reach SonarQube as well; the report also lists them at `file:line` for the builder.
- PR metrics (`api/measures/component` + `pullRequest`) without coverage rows when coverage
  was not measured; if the analysis returns none of the expected metrics (or the call fails),
  the report says so explicitly instead of omitting the table.
- Coverage of the changed lines via `diff-cover` (JSON report), only when measured.

Output: Markdown to stdout, last line `<!-- fabrikant-quality sha=<head> -->`.
`--post` creates the report as exactly one PR comment or updates the existing one: the
token's own marker comment, never a foreign one quoting the marker (lookup shared with
`scripts/sonar-pr-fetch.py`: `scripts/quality_comment.py`; gh CLI, auth as in `scripts/pr-status.py`).
`--no-coverage`/`--no-lint` tell the report that the scan ran no tests / no analyzer stage
(set by `scripts/sonar-scan.sh` from its own state — never inferred here from files or log
text): without measured coverage there are no coverage rows, only one note that the PR scan
does not measure coverage; without an analyzer stage the analyzer line says "not run".
Env: `SONAR_HOST_URL` (Default http://127.0.0.1:9000) — the API host the scanner and the
API calls use; `SONAR_PUBLIC_URL` — base of every link in the posted report (a cluster's
`SONAR_HOST_URL` is a service DNS name no PR reader can open); unset = links from
`SONAR_HOST_URL` (as before), set to the empty string = no links at all; `SONAR_TOKEN`.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling module, also when loaded by path (tests)
import quality_comment  # noqa: E402 — needs the path above
from quality_comment import MARKER_PREFIX, MARKER_RE  # noqa: E402, F401 — MARKER_RE: part of this script's API

DEFAULT_HOST = "http://127.0.0.1:9000"
DEFAULT_BASE = "main"
DEFAULT_LINT_DIR = Path(".fabrikant/sonar/lint")
# PR-scoped metrics (new_* = the PR's new code) + overall coverage.
COGNITIVE_COMPLEXITY_METRIC = "new_cognitive_complexity"
METRICS = (
    "new_violations",
    "new_coverage",
    "new_duplicated_lines_density",
    COGNITIVE_COMPLEXITY_METRIC,
    "coverage",
)
METRIC_LABELS = {
    "new_violations": "New violations",
    "new_coverage": "Coverage of new code",
    "new_duplicated_lines_density": "Duplicated lines density (new)",
    COGNITIVE_COMPLEXITY_METRIC: "Cognitive complexity (new)",
    "coverage": "Coverage",
}
SEVERITY_ORDER = ("BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO")
ISSUE_PAGE_SIZE = 500
METRIC_SEARCH_PAGE_SIZE = 500  # the API's maximum; a longer (truncated) list means: request all metrics
MAX_ISSUE_PAGES = 20  # upper bound: 10k issues are enough for a PR report
HTTP_TIMEOUT_S = 30
MAX_LISTED_ISSUES = 50
MAX_LISTED_FINDINGS = 10  # truncate the listed findings (areas + the deep link cover the rest)
MAX_LISTED_AREAS = 10  # most-affected files shown in the areas summary
MAX_LISTED_PER_AREA = 5  # findings listed inside one area (the rest stays under the deep link)
# Shown instead of coverage rows when the PR scan measured no coverage (--no-coverage or no report).
COVERAGE_NOT_MEASURED = "not measured — the PR scan does not measure coverage"
GATE_COVERAGE_NOT_MEASURED = "coverage not measured by this scan"
# Shown instead of the metrics table when the PR analysis returned none of the expected metrics.
NO_MEASURES = "PR analysis computed no measures — the scan could not scope findings to the diff"
# Shown in the complexity row when the metrics table renders but the instance does not provide the measure.
COGNITIVE_COMPLEXITY_NOT_MEASURED = "not measured"
LINT_NOT_RUN = "not run"
# Metrics that are coverage readings: only meaningful when coverage was actually measured.
COVERAGE_METRICS = frozenset({"new_coverage", "coverage"})
# Analyzer reports in the lint dir (existence = the analyzer ran in this scan).
ANALYZER_REPORT_FILES = {
    "pyright": "pyright.json",
    "shellcheck": "shellcheck.json",
    "hadolint": "hadolint.json",
    "actionlint": "actionlint.json",
}
ANALYZER_ORDER = ("ruff format", "pyright", "shellcheck", "hadolint", "actionlint")
GATE_LABELS = {"OK": "passed", "ERROR": "failed", "WARN": "warning"}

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


def project_relative(path: str, prefix: str) -> str:
    """Repo-relative diff path → path relative to the Sonar project base."""
    return path[len(prefix) :] if prefix and path.startswith(prefix) else path


def _sonar_path_entries(raw: object) -> tuple[str, ...]:
    """Comma-separated Sonar path property → cleaned path patterns (empty when unset)."""
    return tuple(entry.strip().strip("/") for entry in str(raw).split(",") if entry.strip())


def load_sonar_sources(pyproject: Path | None = None) -> tuple[str, ...]:
    """`[tool.sonar] sources` and `tests` of pyproject.toml (comma-separated); missing config = all files."""
    path = pyproject or Path.cwd() / "pyproject.toml"
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return ("",)
    sonar = data.get("tool", {}).get("sonar", {})
    if not isinstance(sonar, dict):
        return ("",)
    sources = _sonar_path_entries(sonar.get("sources", ""))
    if not sources:
        return ("",)
    return sources + _sonar_path_entries(sonar.get("tests", ""))


def in_sonar_sources(path: str, sources: tuple[str, ...]) -> bool:
    """Whether a project-relative path lies in one of the configured SonarQube sources."""
    for source in sources:
        if not source:
            return bool(path)
        if any(char in source for char in "*?["):
            # fnmatch's `*` also crosses `/`; PurePosixPath.match handles `**` patterns too.
            if fnmatch.fnmatchcase(path, source) or Path(path).match(source):
                return True
        elif path == source or path.startswith(source + "/"):
            return True
    return False


# ---------------------------------------------------------------- Model
@dataclass(frozen=True)
class Issue:
    """Sonar issue of the PR analysis (path relative to the repo root).

    `on_changed_line` marks issues on a changed line of the PR diff; issues outside the
    diff (function-level rules reporting on a `def` line) are still part of the PR analysis
    and stay in the report."""

    path: str
    line: int
    severity: str
    type: str
    rule: str
    message: str
    on_changed_line: bool = False

    def sort_key(self) -> tuple:
        rank = SEVERITY_ORDER.index(self.severity) if self.severity in SEVERITY_ORDER else len(SEVERITY_ORDER)
        return (rank, self.path, self.line, self.rule)

    def list_item(self, indent: str) -> str:
        """The issue as a Markdown list item: severity/type, path:line, message, rule."""
        return f"{indent}- [{self.severity}/{self.type}] `{self.path}:{self.line}` {self.message} ({self.rule})"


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
    """The PR's open findings on its diff — never the project's whole backlog.

    `total`/`severities` are computed from the fetched PR-scoped issues (see
    `summarize_findings`); `areas` groups them by file — each area lists its findings at
    `file:line` (duplications stay visible via `top_rule`) — `listed` the most severe
    findings overall; both capped, `more_areas`/`omitted` the rest (all of them under `url`)."""

    total: int
    severities: dict[str, int] = field(default_factory=dict)  # severity → count (empty: facets unavailable)
    url: str = ""  # deep link into the SonarQube findings browser
    areas: list[FindingArea] = field(default_factory=list)  # most affected first (capped)
    more_areas: int = 0  # areas beyond `areas`
    listed: list[Issue] = field(default_factory=list)  # most severe first (capped)
    omitted: int = 0  # findings beyond `listed`
    on_changed_lines: int = 0  # findings whose line is a changed line of the PR diff


@dataclass(frozen=True)
class ChangedFile:
    """A changed file of the PR and whether SonarQube analysed it (in [tool.sonar] sources/tests)."""

    path: str
    analysed: bool


@dataclass(frozen=True)
class AnalyzerResult:
    """One analyzer that ran on this PR's changed files, with its finding count."""

    name: str
    findings: int


@dataclass(frozen=True)
class GateCondition:
    """A failed condition of the PR analysis quality gate."""

    metric_key: str
    actual_value: str = ""
    comparator: str = ""
    threshold: str = ""

    def line(self) -> str:
        """Markdown list item for this condition."""
        text = f"`{self.metric_key}`: {self.actual_value or '–'}"
        limit = f"{self.comparator} {self.threshold}".strip()
        return text + (f" (threshold: {limit})" if limit else "")


@dataclass(frozen=True)
class GateStatus:
    """Quality gate of the PR analysis; `status` is None/unset when not computed."""

    status: str | None = None
    conditions: tuple[GateCondition, ...] = ()


@dataclass
class QualityReport:
    """Everything that goes into the PR comment; `render()` is deterministic."""

    pr: int
    sha: str
    measures: dict[str, str] = field(default_factory=dict)
    lint_issues: list[Issue] = field(default_factory=list)  # ruff format + external linter findings
    findings: FindingsSummary | None = None  # the PR's open findings on the diff (None: not fetched)
    diff_coverage: float | None = None  # percent of the changed, measurable lines
    uncovered: dict[str, list[int]] = field(default_factory=dict)
    coverage_measured: bool = True  # False: no coverage report → one note, no coverage rows
    lint_run: bool = True  # False: the analyzer stage was off → the analyzer line says "not run"
    javascript_coverage: bool = False  # True when the scan supplied JavaScript coverage too
    changed_files: list[ChangedFile] = field(default_factory=list)
    analyzers: list[AnalyzerResult] = field(default_factory=list)
    gate: GateStatus = field(default_factory=GateStatus)

    def _render_gate(self) -> list[str]:
        if self.gate.status not in GATE_LABELS:
            return ["- Quality gate: **not computed**"]
        # A scan without measured coverage must not report coverage conditions the gate
        # evaluated on empty readings (Sonar's "Coverage on New Code" can turn 0.0).
        conditions = tuple(
            condition
            for condition in self.gate.conditions
            if self.coverage_measured or condition.metric_key not in COVERAGE_METRICS
        )
        line = f"- Quality gate: **{GATE_LABELS[self.gate.status]}**"
        if self.gate.status == "ERROR" and conditions:
            line += " — failed conditions:"
            return [line, *(f"  - {condition.line()}" for condition in conditions)]
        if self.gate.status == "ERROR" and not self.coverage_measured and self.gate.conditions:
            return [f"{line} ({GATE_COVERAGE_NOT_MEASURED})"]
        return [line]

    def _render_changed_files(self) -> list[str]:
        if not self.changed_files:
            return []
        unanalysed = [f.path for f in self.changed_files if not f.analysed]
        if len(unanalysed) == len(self.changed_files):
            listed = ", ".join(f"`{path}`" for path in unanalysed)
            return [f"- SonarQube analysed none of the changed files — not analysed by SonarQube: {listed}"]
        lines = ["", "### Changed files", ""]
        for changed in self.changed_files:
            status = "analysed by SonarQube" if changed.analysed else "not analysed by SonarQube"
            lines.append(f"- `{changed.path}`: {status}")
        return lines

    def _render_metrics(self) -> list[str]:
        rows = []
        measured = 0
        for metric in METRICS:
            if metric in COVERAGE_METRICS and not self.coverage_measured:
                continue
            if metric not in self.measures:
                if metric == COGNITIVE_COMPLEXITY_METRIC:
                    rows.append((METRIC_LABELS[metric], COGNITIVE_COMPLEXITY_NOT_MEASURED))
                continue
            measured += 1
            rows.append((METRIC_LABELS.get(metric, metric), self.measures[metric]))
        if not measured:
            return ["", f"- {NO_MEASURES}"]
        lines = ["", "### Metrics (PR analysis)", "", "| Metric | Value |", "| --- | --- |"]
        lines += [f"| {label} | {value} |" for label, value in rows]
        return lines

    def _render_analyzers(self) -> list[str]:
        if not self.lint_run:
            return [f"- Analyzers on changed lines: **{LINT_NOT_RUN}**"]
        if self.analyzers:
            summary = ", ".join(f"{a.name} **{a.findings}**" for a in self.analyzers)
            lines = [f"- Analyzers on changed lines: {summary}"]
        else:
            lines = ["- Analyzers on changed lines: none ran on the changed files"]
        for issue in self.lint_issues[:MAX_LISTED_ISSUES]:
            lines.append(issue.list_item("  "))
        if len(self.lint_issues) > MAX_LISTED_ISSUES:
            lines.append(f"  - … {len(self.lint_issues) - MAX_LISTED_ISSUES} more")
        return lines

    def _render_coverage(self) -> list[str]:
        if not self.coverage_measured:
            return [f"- Coverage: {COVERAGE_NOT_MEASURED}"]
        cov = "–" if self.diff_coverage is None else f"{self.diff_coverage:.0f} %"
        lines = [f"- Coverage of changed lines: **{cov}**"]
        lines.append(
            "- Coverage covers Python and UI JavaScript."
            if self.javascript_coverage
            else "- Coverage figures cover Python only (no browser JavaScript coverage report in this scan)."
        )
        for path, nums in sorted(self.uncovered.items()):
            lines.append(f"  - uncovered: `{path}` lines {', '.join(map(str, nums))}")
        return lines

    def _render_finding_areas(self, found: FindingsSummary) -> list[str]:
        if not found.areas:
            return []
        lines = ["- Areas with the most findings:"]
        # No link when SONAR_PUBLIC_URL="" → don't refer to one in the truncation hints.
        link_hint = " — open the SonarQube link above" if found.url else ""
        for area in found.areas:
            rule = f" ({area.top_rule} ×{area.top_rule_count})" if area.top_rule else ""
            lines.append(f"  - `{area.path}`: {area.count}{rule}:")
            for issue in area.findings[:MAX_LISTED_PER_AREA]:
                lines.append(issue.list_item("    "))
            extra = area.count - min(area.count, MAX_LISTED_PER_AREA)
            if extra:
                lines.append(f"    - … {extra} more in this area{link_hint}")
        if found.more_areas:
            lines.append(f"  - … {found.more_areas} more areas{link_hint}")
        return lines

    def _render_findings(self) -> list[str]:
        found = self.findings
        if found is None:
            return []
        # An empty url (SONAR_PUBLIC_URL="") means the report carries no links at all.
        link = f" — [issues browser]({found.url})" if found.url else ""
        changed = f" ({found.on_changed_lines} on changed lines)" if found.on_changed_lines else ""
        lines = ["", f"### SonarQube findings (PR #{self.pr})", ""]
        lines.append(f"- Open issues in the PR analysis: **{found.total}**{changed}{link}")
        if any(found.severities.get(sev, 0) for sev in SEVERITY_ORDER):
            severity_line = " · ".join(f"{sev} {found.severities.get(sev, 0)}" for sev in SEVERITY_ORDER)
            lines.append(f"- By severity: {severity_line}")
        lines += self._render_finding_areas(found)
        if found.listed:
            lines.append("- Most severe findings:")
            for issue in found.listed:
                lines.append(issue.list_item("  "))
            if found.omitted:
                lines.append(f"  - … {found.omitted} more{' — open the SonarQube link above' if found.url else ''}")
        return lines

    def render(self) -> str:
        lines = [f"## Quality report PR #{self.pr} (`{self.sha[:7]}`, SonarQube + diff-cover, advisory)", ""]
        lines += self._render_gate()
        lines += self._render_coverage()
        lines += self._render_changed_files()
        no_analysed = bool(self.changed_files) and all(not f.analysed for f in self.changed_files)
        if not no_analysed:
            lines += self._render_metrics()
            lines += self._render_findings()
        lines += self._render_analyzers()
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


def fetch_issues(host: str, token: str, key: str, pull_request: int) -> list[dict]:
    """All open issues of the project key **scoped to the PR** (paginated, at most `MAX_ISSUE_PAGES` pages).

    `pull_request` is required: this report never queries the project's whole backlog (that is the
    sonar-main loop's job); the community branch plugin scopes the query to the PR's changed lines."""
    params = {"componentKeys": key, "resolved": "false", "ps": ISSUE_PAGE_SIZE, "pullRequest": pull_request}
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


def known_metrics(host: str, token: str) -> frozenset[str] | None:
    """Metric keys the instance defines, or None when the list is unreadable, empty or truncated.

    The measures API rejects the whole request (404) when one requested key is unknown, and not every
    SonarQube edition or version defines every `new_*` metric (e.g. `new_cognitive_complexity`)."""
    try:
        data = sonar_get(host, token, "/api/metrics/search", {"ps": METRIC_SEARCH_PAGE_SIZE})
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("metrics"), list):
        return None
    metrics: list[object] = data["metrics"]
    paging = data.get("paging")
    total = paging.get("total") if isinstance(paging, dict) else None
    if isinstance(total, int) and total > len(metrics):
        return None  # truncated list: a defined metric could be missing from it
    keys = frozenset(str(m.get("key")) for m in metrics if isinstance(m, dict) and m.get("key"))
    # Same rules as the metric filter in scripts/sonar-scan.sh: empty or unreadable -> request all.
    return keys or None


def fetch_measures(host: str, token: str, key: str, pull_request: int) -> dict[str, str]:
    """Measures of the PR (`pull_request` required) — its changes' `new_*` metrics.

    PR-scoped `new_*` measures arrive nested under `period`; flatten them to plain values.
    Only metrics the instance defines are requested (`known_metrics`; all of them when the list is
    unreadable), so an unknown one is reported as not measured instead of failing the call.
    Returns `{}` when the measures call fails, so the report can state that nothing was measured."""
    known = known_metrics(host, token)
    requested = [m for m in METRICS if known is None or m in known] or list(METRICS)  # none defined: request all
    params: dict[str, str | int] = {"component": key, "metricKeys": ",".join(requested), "pullRequest": pull_request}
    try:
        data = sonar_get(host, token, "/api/measures/component", params)
    except (OSError, ValueError):
        return {}
    component = data.get("component") if isinstance(data, dict) else None
    if not isinstance(component, dict):
        return {}
    measures: dict[str, str] = {}
    for measure in component.get("measures") or []:
        # PR-scoped report: the period value is the PR's one — prefer it when both are present
        # (the component value can carry the project-wide number).
        period = measure.get("period")
        value = period.get("value") if isinstance(period, dict) else None
        if value is None:
            value = measure.get("value")
        measures[str(measure.get("metric", ""))] = str(value if value is not None else "")
    return measures


def fetch_gate(host: str, token: str, key: str, pull_request: int) -> GateStatus:
    """Quality gate of the PR analysis (`pullRequest` required); not computed when unavailable."""
    try:
        data = sonar_get(
            host, token, "/api/qualitygates/project_status", {"projectKey": key, "pullRequest": pull_request}
        )
    except (OSError, ValueError):
        return GateStatus()
    project = data.get("projectStatus") if isinstance(data, dict) else None
    if not isinstance(project, dict):
        return GateStatus()
    status = str(project.get("status", ""))
    if status not in GATE_LABELS:
        return GateStatus()
    conditions = tuple(
        GateCondition(
            metric_key=str(item.get("metricKey", "")),
            actual_value=str(item.get("actualValue", "")),
            comparator=str(item.get("comparator", "")),
            threshold=str(item.get("errorThreshold", "")),
        )
        for item in project.get("conditions") or []
        if isinstance(item, dict) and item.get("status") == "ERROR"
    )
    return GateStatus(status=status, conditions=conditions)


def summarize_findings(issues: list[Issue], url: str) -> FindingsSummary:
    """FindingsSummary of the PR's diff findings (`issues` severity-sorted, PR-scoped).

    `total`/`severities` are computed from the fetched issues — the report deliberately
    covers only the PR's diff, never the project's whole backlog (that is the sonar-main
    loop's job: it turns the backlog into refactoring issues)."""
    severities: dict[str, int] = {}
    for issue in issues:
        severities[issue.severity] = severities.get(issue.severity, 0) + 1
    areas = finding_areas(issues)
    return FindingsSummary(
        total=len(issues),
        severities=severities,
        url=url,
        areas=areas[:MAX_LISTED_AREAS],
        more_areas=max(0, len(areas) - MAX_LISTED_AREAS),
        listed=issues[:MAX_LISTED_FINDINGS],
        omitted=max(0, len(issues) - MAX_LISTED_FINDINGS),
        on_changed_lines=sum(1 for issue in issues if issue.on_changed_line),
    )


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
    """Sonar PR-analysis issues → every locatable issue, stably sorted.

    Issues on a changed line are marked with `on_changed_line`; none are dropped because
    Sonar's PR analysis already scopes the response to the PR's new code (a function-level
    rule may report on a `def` line outside the diff hunks)."""
    found = []
    for item in raw:
        issue = _issue_of(item, key, prefix)
        if issue is not None:
            found.append(replace(issue, on_changed_line=issue.line in changed.get(issue.path, set())))
    return sorted(found, key=Issue.sort_key)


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
class IssueList(list[Issue]):
    """Findings of one tool, plus whether the tool actually ran (produced output)."""

    def __init__(self, issues=(), *, ran: bool = True):
        super().__init__(issues)
        self.ran = ran


def _run(cmd: list[str]) -> str:
    """Subprocess (advisory): stdout whether exit 0 or not, '' if the tool is missing."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except OSError:
        return ""  # missing/unexecutable tool → advisory section stays empty
    return proc.stdout


def _json_values(text: str) -> list[dict]:
    """JSON array OR JSON lines → list of objects; [] on empty/invalid output."""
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
    output = _run(["ruff", "format", "--check", "--output-format", "json"])
    for diag in _json_values(output):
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
    return IssueList(sorted(result, key=Issue.sort_key), ran=bool(output.strip()))


def external_issues(lint_dir: Path, changed: dict[str, set[int]], prefix: str) -> list[Issue]:
    """`external-issues.json` (pyright, shellcheck, hadolint, actionlint) → findings on changed lines.

    Sonar imports the report and indexes scripts/, Dockerfiles and workflows too
    ([tool.sonar] sources); the report also lists the findings at file:line for the builder.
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


def _external_ran_engines(lint_dir: Path) -> set[str]:
    """External analyzers that ran in this scan: report file exists or its rules are in the report."""
    ran = {engine for engine, name in ANALYZER_REPORT_FILES.items() if (lint_dir / name).is_file()}
    try:
        data = json.loads((lint_dir / "external-issues.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ran
    if isinstance(data, dict):
        for rule in data.get("rules") or []:
            if isinstance(rule, dict) and isinstance(rule.get("engineId"), str):
                ran.add(rule["engineId"])
    return ran


def _analyzer_applies(name: str, path: str) -> bool:
    """Whether an analyzer covers a project-relative changed file."""
    if name in ("ruff format", "pyright"):
        return path.endswith((".py", ".pyi"))
    if name == "shellcheck":
        return path.endswith(".sh")
    if name == "hadolint":
        return "Dockerfile" in path.rsplit("/", 1)[-1]
    if name == "actionlint":
        return path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))
    return False


def analyzer_results(
    changed_paths: list[str],
    prefix: str,
    lint_issues_list: list[Issue],
    ruff_ran: bool,
    external_ran: set[str],
) -> list[AnalyzerResult]:
    """Only analyzers that ran and apply to changed files, each with its finding count."""
    project_paths = [project_relative(path, prefix) for path in changed_paths]
    results = []
    for name in ANALYZER_ORDER:
        applies = any(_analyzer_applies(name, path) for path in project_paths)
        ran = ruff_ran if name == "ruff format" else name in external_ran
        if not (applies and ran):
            continue
        if name == "ruff format":
            count = sum(1 for issue in lint_issues_list if issue.rule == "ruff-format")
        else:
            count = sum(1 for issue in lint_issues_list if issue.rule.startswith(f"{name}:"))
        results.append(AnalyzerResult(name=name, findings=count))
    return results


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


def _gh_get(path: str) -> str:
    return _gh("api", path)


def _own_login() -> str:
    """The token's account, "" if it may not query `/user` (GitHub App token)."""
    try:
        return _gh("api", "user", "--jq", ".login").strip()
    except subprocess.CalledProcessError:
        return ""


def upsert_comment(repo: str, pr: int, body: str) -> str:
    """Exactly one quality comment per PR: update our existing one, otherwise create. → 'updated'|'created'."""
    payload = json.dumps({"body": body})
    author = quality_comment.resolve_author(None, _own_login)
    existing = quality_comment.find_marker_comment(quality_comment.list_comments(_gh_get, repo, pr), author)
    if existing is not None:
        _gh("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{existing['id']}", "--input", "-", stdin=payload)
        return "updated"
    _gh("api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "--input", "-", stdin=payload)
    return "created"


# ---------------------------------------------------------------- CLI
def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def build_report(args: argparse.Namespace, host: str, token: str, link_base: str | None = None) -> QualityReport:
    """QualityReport of the PR. `link_base` is the base of every link in the report
    (`SONAR_PUBLIC_URL`; None = `host`, an empty string = no links at all). The API calls
    always use `host`. `--no-coverage`/`--no-lint` (set by sonar-scan.sh from its own state)
    mark coverage/analyzer results as not measured / not run instead of 0."""
    compare_ref = f"origin/{args.base}"
    changed = parse_changed_lines(_git("diff", "-U0", f"{compare_ref}...HEAD"))
    # diff-cover diffs the workdir against the ref (two-dot); the merge base makes
    # the range identical to `origin/<base>...HEAD` (see diff_coverage).
    merge_base = _git("merge-base", compare_ref, "HEAD").strip()
    prefix = _git("rev-parse", "--show-prefix").strip()
    report = QualityReport(pr=args.pr, sha=_git("rev-parse", "HEAD").strip())
    sources = load_sonar_sources()
    report.changed_files = [
        ChangedFile(path=path, analysed=in_sonar_sources(project_relative(path, prefix), sources))
        for path in sorted(changed)
    ]
    analysed_changed = {
        path: lines for path, lines in changed.items() if in_sonar_sources(project_relative(path, prefix), sources)
    }
    report.gate = fetch_gate(host, token, args.project_key, pull_request=args.pr)
    if analysed_changed or not changed:
        report.measures = fetch_measures(host, token, args.project_key, pull_request=args.pr)
        pr_issues = issues_on_changed_lines(
            fetch_issues(host, token, args.project_key, pull_request=args.pr),
            args.project_key,
            prefix,
            analysed_changed,
        )
        base = host if link_base is None else link_base
        report.findings = summarize_findings(
            pr_issues,
            f"{base.rstrip('/')}/project/issues?id={urllib.parse.quote(args.project_key, safe='')}" if base else "",
        )
    report.lint_run = not args.no_lint
    if report.lint_run:
        ruff_result = lint_issues(changed, prefix)
        external_result = external_issues(args.lint_dir, changed, prefix)
        report.lint_issues = sorted(list(ruff_result) + list(external_result), key=Issue.sort_key)
        report.analyzers = analyzer_results(
            list(changed),
            prefix,
            report.lint_issues,
            ruff_ran=getattr(ruff_result, "ran", bool(ruff_result)),
            external_ran=_external_ran_engines(args.lint_dir),
        )
    report.coverage_measured = not args.no_coverage and args.coverage.is_file()
    report.javascript_coverage = bool(args.javascript_coverage)
    if report.coverage_measured:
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
    ap.add_argument(
        "--no-coverage",
        action="store_true",
        help="no coverage measured — one note instead of coverage rows",
    )
    ap.add_argument(
        "--no-lint",
        action="store_true",
        help="the analyzer stage did not run — the analyzer line says 'not run'",
    )
    ap.add_argument(
        "--javascript-coverage",
        action="store_true",
        help="a JavaScript coverage report was supplied too (otherwise the report says Python only)",
    )
    args = ap.parse_args(argv)
    # SONAR_PUBLIC_URL: base of the report's links (unset → the API host, empty → no links at all).
    public_url = os.environ.get("SONAR_PUBLIC_URL")
    report = build_report(
        args,
        os.environ.get("SONAR_HOST_URL", DEFAULT_HOST),
        os.environ.get("SONAR_TOKEN", ""),
        link_base=public_url,
    )
    body = report.render()
    print(body)
    if args.post:
        repo = args.repo or _gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()
        print(f"[sonar-pr-report] PR comment {upsert_comment(repo, args.pr, body)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
