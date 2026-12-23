"""scripts/sonar-pr-report.py — diff parsing, line filter, rendering/marker, diff-cover,
comment upsert and CLI (Sonar HTTP, git, gh and diff-cover mocked)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sonar-pr-report.py"
KEY = "fabrikant:fabrikant"  # native PR analysis: main key, PR scoping via pullRequest=<n>
SHA = "c" * 40

DIFF = """diff --git a/fabrikant/src/a.py b/fabrikant/src/a.py
--- a/fabrikant/src/a.py
+++ b/fabrikant/src/a.py
@@ -3,0 +4,2 @@ def f():
+    x = 1
+    y = 2
@@ -10 +12 @@ def g():
-    old
+    new
diff --git a/fabrikant/src/gone.py b/fabrikant/src/gone.py
--- a/fabrikant/src/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-a
-b
diff --git a/fabrikant/src/b.py b/fabrikant/src/b.py
--- a/fabrikant/src/b.py
+++ b/fabrikant/src/b.py
@@ -5,2 +4,0 @@
-x
-y
"""


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("sonar_pr_report", SCRIPT)
    assert spec is not None
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(m)
    yield m
    sys.modules.pop(spec.name, None)


def _issue(path, line, severity="MAJOR", rule="python:S1", **extra):
    return {
        "component": f"{KEY}:{path}",
        "line": line,
        "severity": severity,
        "type": "CODE_SMELL",
        "rule": rule,
        "message": "msg",
        **extra,
    }


# ---------------------------------------------------------------- Diff
def test_parse_changed_lines(mod):
    assert mod.parse_changed_lines(DIFF) == {"fabrikant/src/a.py": {4, 5, 12}}


# ---------------------------------------------------------------- Filter + sorting
def test_issues_keep_all_pr_analysis_issues_and_mark_changed_lines(mod):
    """PR analysis issues are all kept (including function-level findings on a `def` line outside
    the diff hunks); issues on changed lines are marked; unlocatable/foreign items are dropped."""
    changed = {"fabrikant/src/a.py": {4, 5, 12}}
    raw = [
        _issue("src/a.py", 12, "MINOR"),
        _issue("src/a.py", 5, "CRITICAL", rule="python:S2"),
        _issue("src/a.py", 4, "CRITICAL", rule="python:S1"),
        _issue("src/a.py", 7, rule="python:S3776"),  # function-level finding outside the diff
        _issue("src/b.py", 4),  # file without new lines
        {"component": f"{KEY}:src/a.py", "severity": "MAJOR"},  # file-level issue without a line
        {"component": "other:src/a.py", "line": 4},  # foreign key
        _issue("src/a.py", 12, "WEIRD", message="a\nb"),
    ]
    issues = mod.issues_on_changed_lines(raw, KEY, "fabrikant/", changed)
    assert [(i.severity, i.line, i.rule, i.on_changed_line) for i in issues] == [
        ("CRITICAL", 4, "python:S1", True),
        ("CRITICAL", 5, "python:S2", True),
        ("MAJOR", 7, "python:S3776", False),
        ("MAJOR", 4, "python:S1", False),
        ("MINOR", 12, "python:S1", True),
        ("WEIRD", 12, "python:S1", True),
    ]
    assert issues[-1].message == "a b"


# ---------------------------------------------------------------- Lint
def test_lint_issues_filtered_to_changed_lines_and_sorted(mod, monkeypatch):
    """ruff format: only changed lines (ruff check/type checking come via Sonar or external_issues)."""
    root = Path(__file__).resolve().parent.parent
    ruff_format = [
        {"filename": "src/a.py", "location": {"row": 4}, "message": "Would reformat"},
        # ruff reports absolute paths → must be normalized to the CWD-relative form
        {"filename": str(root / "src" / "a.py"), "location": {"row": 12}, "message": "Again"},
        {"filename": "src/b.py", "location": {"row": 4}, "message": "Would reformat"},  # no new lines
    ]
    monkeypatch.setattr(mod, "_run", lambda cmd: json.dumps(ruff_format) if cmd[:2] == ["ruff", "format"] else "")
    issues = mod.lint_issues({"fabrikant/src/a.py": {4, 5, 12}}, "fabrikant/")
    assert [(i.severity, i.line, i.rule) for i in issues] == [("error", 4, "ruff-format"), ("error", 12, "ruff-format")]
    assert all(i.type == "LINT" and i.path == "fabrikant/src/a.py" for i in issues)


# ---------------------------------------------------------------- External linters (external-issues.json)
EXTERNAL_REPORT = {
    "rules": [
        {"id": "shellcheck:SC2086", "engineId": "shellcheck", "type": "BUG", "severity": "MAJOR"},
        {"id": "pyright:reportGeneralTypeIssues", "engineId": "pyright", "type": "BUG", "severity": "MAJOR"},
    ],
    "issues": [
        {
            "ruleId": "shellcheck:SC2086",
            "primaryLocation": {
                "message": "Double quote to prevent",
                "filePath": "scripts/lint.sh",
                "textRange": {"startLine": 4},
            },
        },
        {  # unchanged → drops out
            "ruleId": "shellcheck:SC2086",
            "primaryLocation": {"message": "x", "filePath": "scripts/lint.sh", "textRange": {"startLine": 7}},
        },
        {  # rule without metadata → fallback (empty severity, CODE_SMELL)
            "ruleId": "hadolint:DL3008",
            "primaryLocation": {"message": "Pin versions", "filePath": "Dockerfile", "textRange": {"startLine": 3}},
        },
        {  # known rule
            "ruleId": "pyright:reportGeneralTypeIssues",
            "primaryLocation": {"message": "Unknown type", "filePath": "src/a.py", "textRange": {"startLine": 4}},
        },
        {  # without line → dropped
            "ruleId": "shellcheck:SC9999",
            "primaryLocation": {"message": "no line", "filePath": "src/a.py"},
        },
    ],
}


def test_external_issues_filtered_and_sorted(mod, tmp_path):
    """external-issues.json → only changed lines; severity/type from the rule metadata, else fallback."""
    (tmp_path / "external-issues.json").write_text(json.dumps(EXTERNAL_REPORT))
    changed = {"fabrikant/scripts/lint.sh": {4, 5}, "fabrikant/Dockerfile": {3}, "fabrikant/src/a.py": {4}}
    issues = mod.external_issues(tmp_path, changed, "fabrikant/")
    # sorting: severity rank first (MAJOR before empty severity), then path
    assert [(i.path, i.line, i.rule, i.severity, i.type) for i in issues] == [
        ("fabrikant/scripts/lint.sh", 4, "shellcheck:SC2086", "MAJOR", "BUG"),
        ("fabrikant/src/a.py", 4, "pyright:reportGeneralTypeIssues", "MAJOR", "BUG"),
        ("fabrikant/Dockerfile", 3, "hadolint:DL3008", "", "CODE_SMELL"),
    ]
    assert issues[0].message == "Double quote to prevent"


def test_external_issues_missing_or_broken_report_is_empty(mod, tmp_path):
    assert mod.external_issues(tmp_path, {"fabrikant/a.py": {1}}, "fabrikant/") == []
    (tmp_path / "external-issues.json").write_text("not json")
    assert mod.external_issues(tmp_path, {"fabrikant/a.py": {1}}, "fabrikant/") == []


def test_lint_issues_tolerates_missing_or_broken_tools(mod, monkeypatch):
    monkeypatch.setattr(mod, "_run", lambda cmd: "")
    assert mod.lint_issues({"fabrikant/src/a.py": {4}}, "fabrikant/") == []


def test_run_returns_empty_when_tool_not_installed(mod):
    """_run keeps its contract ('' for a missing tool) against a real non-existent executable."""
    assert mod._run(["fabrikant-no-such-tool-42", "--version"]) == ""


# ---------------------------------------------------------------- Rendering
def test_render_is_deterministic_and_ends_with_marker(mod):
    finding = mod.Issue("fabrikant/src/a.py", 4, "MAJOR", "CODE_SMELL", "python:S1", "too complex")
    report = mod.QualityReport(
        pr=7,
        sha=SHA,
        measures={"coverage": "81.0", "new_violations": "0", "ignored": "x"},
        findings=mod.FindingsSummary(total=1, severities={"MAJOR": 1}, url="http://sonar/x", listed=[finding]),
        lint_issues=[mod.Issue("fabrikant/scripts/lint.sh", 5, "MAJOR", "BUG", "shellcheck:SC2086", "quote it")],
        analyzers=[mod.AnalyzerResult("ruff format", 0), mod.AnalyzerResult("shellcheck", 1)],
        gate=mod.GateStatus(status="OK"),
        diff_coverage=66.6,
        uncovered={"fabrikant/src/b.py": [9], "fabrikant/src/a.py": [5, 6]},
    )
    body = report.render()
    assert body == report.render()
    assert body.splitlines()[-1] == f"<!-- fabrikant-quality sha={SHA} -->"
    assert mod.MARKER_RE.search(body).group(1) == SHA
    assert "- Quality gate: **passed**" in body
    assert "Coverage of changed lines: **67 %**" in body
    assert body.index("fabrikant/src/a.py` lines 5, 6") < body.index("fabrikant/src/b.py` lines 9")
    assert "| New violations | 0 |" in body and "| Coverage | 81.0 |" in body
    assert "- Open issues in the PR analysis: **1** — [issues browser](http://sonar/x)" in body
    assert "[MAJOR/CODE_SMELL] `fabrikant/src/a.py:4` too complex (python:S1)" in body
    assert "- Analyzers on changed lines: ruff format **0**, shellcheck **1**" in body
    assert "[MAJOR/BUG] `fabrikant/scripts/lint.sh:5` quote it (shellcheck:SC2086)" in body


def test_render_without_data_and_with_overflow(mod):
    empty = mod.QualityReport(pr=1, sha=SHA).render()
    assert "**–**" in empty
    assert f"- {mod.NO_MEASURES}" in empty
    assert "### Metrics (PR analysis)" not in empty
    assert "- Quality gate: **not computed**" in empty
    assert "- Analyzers on changed lines: none ran on the changed files" in empty
    assert "SonarQube findings" not in empty  # findings not fetched → no section
    many = [mod.Issue("p", n, "INFO", "CODE_SMELL", "r", "m") for n in range(mod.MAX_LISTED_ISSUES + 3)]
    assert "… 3 more" in mod.QualityReport(pr=1, sha=SHA, lint_issues=many).render()


def test_render_findings_section_truncates_and_shows_areas(mod):
    """The actual findings: total + deep link + per-severity counts + areas with their findings (truncated)."""
    findings = mod.FindingsSummary(
        total=160,
        severities={"MAJOR": 78, "CRITICAL": 5},
        url="http://sonar/project/issues?id=fabrikant%3Afabrikant",
        areas=[
            mod.FindingArea(
                "fabrikant/src/web/app.js",
                findings=[
                    mod.Issue("fabrikant/src/web/app.js", 173 + n, "MAJOR", "BUG", "javascript:S9383", "await it")
                    for n in range(7)  # 7 findings → 5 shown, 2 overflow
                ],
                top_rule="javascript:S9383",
                top_rule_count=7,
            ),
            mod.FindingArea(
                "fabrikant/src/a.py",
                findings=[
                    mod.Issue("fabrikant/src/a.py", 4, "CRITICAL", "VULNERABILITY", "python:S2068", "use a password")
                ],
                top_rule="",
                top_rule_count=1,
            ),  # no rule → no rule part
        ],
        more_areas=47,
        listed=[mod.Issue("fabrikant/src/a.py", 4, "CRITICAL", "VULNERABILITY", "python:S2068", "use a password")],
        omitted=150,
    )
    body = mod.QualityReport(pr=7, sha=SHA, findings=findings).render()
    assert body == mod.QualityReport(pr=7, sha=SHA, findings=findings).render()  # deterministic
    assert "### SonarQube findings (PR #7)" in body
    assert (
        "- Open issues in the PR analysis: **160** — "
        "[issues browser](http://sonar/project/issues?id=fabrikant%3Afabrikant)" in body
    )
    assert "- By severity: BLOCKER 0 · CRITICAL 5 · MAJOR 78 · MINOR 0 · INFO 0" in body
    assert "- Areas with the most findings:" in body
    assert "  - `fabrikant/src/web/app.js`: 7 (javascript:S9383 ×7):" in body
    assert "    - [MAJOR/BUG] `fabrikant/src/web/app.js:173` await it (javascript:S9383)" in body
    assert "    - … 2 more in this area — open the SonarQube link above" in body
    assert "  - `fabrikant/src/a.py`: 1:" in body  # no rule → plain count
    assert "  - … 47 more areas — open the SonarQube link above" in body
    assert "- Most severe findings:" in body
    assert "  - [CRITICAL/VULNERABILITY] `fabrikant/src/a.py:4` use a password (python:S2068)" in body
    assert "  - … 150 more — open the SonarQube link above" in body


def test_render_findings_without_url_has_no_link_hints(mod):
    """SONAR_PUBLIC_URL="" → truncation hints don't refer to a link that isn't there."""
    findings = mod.FindingsSummary(
        total=160,
        url="",
        areas=[
            mod.FindingArea(
                "fabrikant/src/a.py",
                findings=[
                    mod.Issue("fabrikant/src/a.py", n, "MAJOR", "BUG", "r", "m")
                    for n in range(mod.MAX_LISTED_PER_AREA + 1)
                ],
                top_rule="r",
                top_rule_count=mod.MAX_LISTED_PER_AREA + 1,
            )
        ],
        more_areas=2,
        listed=[mod.Issue("fabrikant/src/a.py", 1, "MAJOR", "BUG", "r", "m")],
        omitted=5,
    )
    body = mod.QualityReport(pr=7, sha=SHA, findings=findings).render()
    assert "open the SonarQube link" not in body
    assert "](http" not in body
    assert "    - … 1 more in this area\n" in body
    assert "  - … 2 more areas\n" in body
    assert "  - … 5 more\n" in body


def test_render_findings_without_severities_omits_the_line(mod):
    """Defensive: empty severities (summarize_findings only produces that with total=0) → total + link still render, no severity line."""
    findings = mod.FindingsSummary(total=3, url="http://sonar/x")
    body = mod.QualityReport(pr=7, sha=SHA, findings=findings).render()
    assert "### SonarQube findings (PR #7)" in body
    assert "- Open issues in the PR analysis: **3**" in body
    assert "By severity" not in body
    assert "Areas with the most findings" not in body and "Most severe findings" not in body  # nothing to show


# ---------------------------------------------------------------- Sonar-API
def test_fetch_issues_paginates_and_measures(mod, monkeypatch):
    monkeypatch.setattr(mod, "ISSUE_PAGE_SIZE", 2)
    calls = []

    def _get(host, token, path, params):
        calls.append((path, params))
        if path == "/api/measures/component":
            return {
                "component": {
                    "measures": [
                        {"metric": "bugs", "value": "3"},
                        {"metric": "new_violations", "period": {"value": "0"}},  # PR-scoped: period value
                        # Both present: the period (PR) value wins over the component (project) value.
                        {"metric": "duplicated_lines_density", "value": "9.9", "period": {"value": "1.2"}},
                        {"metric": "coverage"},
                    ]
                }
            }
        return {"issues": [{"n": 1}, {"n": 2}] if params["p"] == 1 else [{"n": 3}]}

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "known_metrics", lambda host, token: None)
    assert len(mod.fetch_issues("h", "t", KEY, pull_request=7)) == 3
    assert mod.fetch_measures("h", "t", KEY, pull_request=7) == {
        "bugs": "3",
        "new_violations": "0",
        "duplicated_lines_density": "1.2",
        "coverage": "",
    }
    assert [c[0] for c in calls] == ["/api/issues/search", "/api/issues/search", "/api/measures/component"]
    assert all(c[1]["pullRequest"] == 7 for c in calls)  # PR scoping: native branch-plugin analysis


def test_fetch_always_scopes_to_the_pr(mod, monkeypatch):
    """Both fetchers require the PR number and always send it — a backlog query cannot creep back in."""
    seen = []

    def _get(host, token, path, params):
        seen.append(params)
        return {"issues": [], "component": {"measures": []}}

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "known_metrics", lambda host, token: None)
    mod.fetch_issues("h", "t", KEY, 7)
    mod.fetch_measures("h", "t", KEY, 7)
    assert len(seen) == 2 and all(params.get("pullRequest") == 7 for params in seen)


def test_fetch_measures_requests_cognitive_complexity(mod, monkeypatch):
    """The PR measures request asks for the new-code cognitive complexity alongside the other metrics."""
    seen = []

    def _get(host, token, path, params):
        seen.append(params)
        return {"issues": [], "component": {"measures": []}}

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "known_metrics", lambda host, token: None)
    mod.fetch_measures("h", "t", KEY, 7)
    assert seen == [
        {
            "component": KEY,
            "metricKeys": "new_violations,new_coverage,new_duplicated_lines_density,new_cognitive_complexity,coverage",
            "pullRequest": 7,
        }
    ]


def test_fetch_measures_skips_metrics_the_instance_does_not_define(mod, monkeypatch):
    """The measures API answers 404 for the whole request when one key is unknown: an instance without
    `new_cognitive_complexity` is asked only for the metrics it defines, and the rest still render."""
    seen = []

    def _get(host, token, path, params):
        seen.append((path, params))
        if path == "/api/metrics/search":
            return {"metrics": [{"key": k} for k in ("new_violations", "new_coverage", "coverage", "complexity")]}
        return {"component": {"measures": [{"metric": "new_violations", "period": {"value": "2"}}]}}

    monkeypatch.setattr(mod, "sonar_get", _get)
    assert mod.fetch_measures("h", "t", KEY, 7) == {"new_violations": "2"}
    assert seen[-1] == (
        "/api/measures/component",
        {"component": KEY, "metricKeys": "new_violations,new_coverage,coverage", "pullRequest": 7},
    )


def test_known_metrics_unreadable_requests_every_metric(mod, monkeypatch):
    """When the metric list cannot be read, every metric is requested as before."""

    def _get(host, token, path, params):
        if path == "/api/metrics/search":
            raise OSError("unreachable")
        return {"component": {"measures": []}, "params": params}

    calls = []
    monkeypatch.setattr(mod, "sonar_get", lambda h, t, path, params: calls.append(params) or _get(h, t, path, params))
    assert mod.known_metrics("h", "t") is None
    mod.fetch_measures("h", "t", KEY, 7)
    assert calls[-1]["metricKeys"] == ",".join(mod.METRICS)
    monkeypatch.setattr(mod, "sonar_get", lambda *a: {"metrics": "not a list"})
    assert mod.known_metrics("h", "t") is None


def test_known_metrics_empty_malformed_or_truncated_means_request_all(mod, monkeypatch):
    """An empty, malformed or truncated metric list is no evidence that a metric is undefined:
    `known_metrics` returns None, so every metric is requested (same rules as sonar-scan.sh)."""
    for answer in (
        {"metrics": []},
        {"metrics": ["new_violations", 3]},
        {"metrics": [{"name": "no key"}]},
        ["not", "a", "dict"],
        {"metrics": [{"key": "new_violations"}], "paging": {"pageIndex": 1, "pageSize": 1, "total": 2}},
    ):
        monkeypatch.setattr(mod, "sonar_get", lambda *a, answer=answer: answer)
        assert mod.known_metrics("h", "t") is None, answer
    complete = {"metrics": [{"key": "new_violations"}], "paging": {"total": 1}}
    monkeypatch.setattr(mod, "sonar_get", lambda *a: complete)
    assert mod.known_metrics("h", "t") == frozenset({"new_violations"})


def test_fetch_measures_requests_all_when_none_is_defined(mod, monkeypatch):
    """A metric list disjoint from the report's metrics must not produce an empty `metricKeys`."""
    seen = []

    def _get(host, token, path, params):
        seen.append(params)
        if path == "/api/metrics/search":
            return {"metrics": [{"key": "complexity"}], "paging": {"total": 1}}
        return {"component": {"measures": []}}

    monkeypatch.setattr(mod, "sonar_get", _get)
    mod.fetch_measures("h", "t", KEY, 7)
    assert seen[-1]["metricKeys"] == ",".join(mod.METRICS)


def test_fetch_measures_failure_returns_empty(mod, monkeypatch):
    """A failed measures call leaves no measures instead of aborting the report."""

    def _fail(*args):
        raise OSError("unreachable")

    monkeypatch.setattr(mod, "sonar_get", _fail)
    assert mod.fetch_measures("h", "t", KEY, 7) == {}
    monkeypatch.setattr(mod, "sonar_get", lambda *a: {"component": None})
    assert mod.fetch_measures("h", "t", KEY, 7) == {}


def test_render_cognitive_complexity_value_and_missing_placeholder(mod):
    """The complexity row shows the PR value, or an explicit placeholder when the instance omits it."""
    with_value = mod.QualityReport(
        pr=7, sha=SHA, measures={"new_violations": "0", "new_cognitive_complexity": "12"}
    ).render()
    assert "| New violations | 0 |" in with_value
    assert "| Cognitive complexity (new) | 12 |" in with_value

    missing = mod.QualityReport(pr=7, sha=SHA, measures={"new_violations": "0"}).render()
    assert "### Metrics (PR analysis)" in missing
    assert f"| Cognitive complexity (new) | {mod.COGNITIVE_COMPLEXITY_NOT_MEASURED} |" in missing
    assert missing.strip().endswith(f"<!-- fabrikant-quality sha={SHA} -->")


def test_render_no_measures_states_it_explicitly(mod):
    """None of the expected metrics (or only unknown/coverage ones when unmeasured) → explicit line."""
    for measures, coverage_measured in (
        ({}, True),
        ({"ignored": "1"}, True),
        ({"coverage": "0.0", "new_coverage": "0.0"}, False),
    ):
        body = mod.QualityReport(pr=7, sha=SHA, measures=measures, coverage_measured=coverage_measured).render()
        assert f"- {mod.NO_MEASURES}" in body
        assert "### Metrics (PR analysis)" not in body
        assert "| – | – |" not in body
    normal = mod.QualityReport(pr=7, sha=SHA, measures={"new_violations": "0"}).render()
    assert "### Metrics (PR analysis)" in normal
    assert "| New violations | 0 |" in normal
    assert mod.NO_MEASURES not in normal


def test_fetch_issues_stops_at_page_cap(mod, monkeypatch):
    monkeypatch.setattr(mod, "ISSUE_PAGE_SIZE", 2)
    monkeypatch.setattr(mod, "MAX_ISSUE_PAGES", 2)

    def _get(host, token, path, params):
        assert params["p"] <= 2
        return {"issues": [{"n": 1}, {"n": 2}]}  # always a full page → the cap kicks in

    monkeypatch.setattr(mod, "sonar_get", _get)
    assert len(mod.fetch_issues("h", "t", KEY, 7)) == 4


def test_summarize_findings_counts_severities_and_caps_lists(mod):
    """The summary is computed from the PR-scoped issues: counts, areas, capped lists."""
    issues = [
        mod.Issue("fabrikant/src/a.py", 1, "CRITICAL", "BUG", "r1", "m1"),
        mod.Issue("fabrikant/src/a.py", 2, "MAJOR", "CODE_SMELL", "r1", "m2"),
        mod.Issue("fabrikant/src/b.py", 3, "MAJOR", "CODE_SMELL", "r2", "m3"),
    ]
    summary = mod.summarize_findings(issues, "http://sonar/x")
    assert summary.total == 3
    assert summary.severities == {"CRITICAL": 1, "MAJOR": 2}
    assert [area.path for area in summary.areas] == ["fabrikant/src/a.py", "fabrikant/src/b.py"]
    assert summary.listed == issues and summary.omitted == 0 and summary.more_areas == 0
    # caps: more areas/findings than the lists → the overflow counters grow
    many = [
        mod.Issue(f"fabrikant/src/f{i}.py", i, "MINOR", "CODE_SMELL", "r", "m") for i in range(mod.MAX_LISTED_AREAS + 2)
    ]
    capped = mod.summarize_findings(many, "u")
    assert len(capped.areas) == mod.MAX_LISTED_AREAS and capped.more_areas == 2
    assert len(capped.listed) == mod.MAX_LISTED_FINDINGS
    assert capped.omitted == len(many) - mod.MAX_LISTED_FINDINGS


def test_build_report_scopes_findings_to_the_pr(mod, monkeypatch):
    """Regression: the report's findings are the PR's diff findings — never the project's backlog.

    Every issues/search call carries pullRequest=<pr>; a finding outside the diff cannot appear."""
    calls = []

    def _get(host, token, path, params):
        calls.append((path, params))
        if path == "/api/measures/component":
            return {"component": {"measures": []}}
        return {"issues": [_issue("src/a.py", 4, "CRITICAL"), _issue("src/other.py", 99, "MAJOR")]}

    def _git(*args):
        if args[0] == "diff":
            return DIFF
        if args[0] == "merge-base":
            return "base-sha"
        if "--show-prefix" in args:
            return "fabrikant/"
        return "HEAD-SHA"

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "_git", _git)
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: [])
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    args = argparse.Namespace(
        pr=7,
        base="main",
        project_key=KEY,
        coverage=Path("no-such-coverage.xml"),
        lint_dir=Path("no-such-lint"),
        no_lint=False,
        no_coverage=False,
        javascript_coverage=False,
    )
    report = mod.build_report(args, "http://sonar", "t")
    issue_params = [params for path, params in calls if path == "/api/issues/search"]
    assert issue_params and all(params.get("pullRequest") == 7 for params in issue_params)
    assert report.sha == "HEAD-SHA"
    assert report.findings.total == 2  # both PR-analysis issues, also the one outside the diff hunks
    assert report.findings.on_changed_lines == 1
    assert report.findings.severities == {"CRITICAL": 1, "MAJOR": 1}
    assert report.findings.listed[0].path == "fabrikant/src/a.py"
    assert report.findings.listed[1].path == "fabrikant/src/other.py"


def _pr_report_namespace(**overrides) -> argparse.Namespace:
    """Namespace for build_report tests: no coverage/lint files, flags overridable."""
    values = {
        "pr": 7,
        "base": "main",
        "project_key": KEY,
        "coverage": Path("no-such-coverage.xml"),
        "lint_dir": Path("no-such-lint"),
        "no_lint": False,
        "no_coverage": False,
        "javascript_coverage": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _mock_git_and_sonar(mod, monkeypatch, measures=None):
    """_git + sonar_get stand-ins: DIFF, one PR issue on a changed line, empty (or given) measures."""

    def _git(*args):
        if args[0] == "diff":
            return DIFF
        if args[0] == "merge-base":
            return "base-sha"
        if "--show-prefix" in args:
            return "fabrikant/"
        return "HEAD-SHA"

    def _get(host, token, path, params):
        if path == "/api/measures/component":
            return {"component": {"measures": measures or []}}
        return {"issues": [_issue("src/a.py", 4, "CRITICAL")]}

    monkeypatch.setattr(mod, "_git", _git)
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    monkeypatch.setattr(mod, "sonar_get", _get)


def test_build_report_links_use_public_url_but_api_stays_on_host(mod, monkeypatch):
    """SONAR_PUBLIC_URL is the base of every link in the report; the API calls keep SONAR_HOST_URL."""
    hosts = []

    def _get(host, token, path, params):
        hosts.append(host)
        if path == "/api/measures/component":
            return {"component": {"measures": []}}
        return {"issues": [_issue("src/a.py", 4, "CRITICAL")]}

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    monkeypatch.setattr(
        mod,
        "_git",
        lambda *a: (
            DIFF
            if a[0] == "diff"
            else ("base-sha" if a[0] == "merge-base" else ("fabrikant/" if "--show-prefix" in a else "HEAD-SHA"))
        ),
    )
    report = mod.build_report(_pr_report_namespace(), "http://sonar.internal", "t", link_base="https://sonar.example/")
    assert report.findings.url == "https://sonar.example/project/issues?id=fabrikant%3Afabrikant"
    assert hosts and all(h == "http://sonar.internal" for h in hosts)  # API: unchanged host
    body = report.render()
    assert "[issues browser](https://sonar.example/project/issues?id=fabrikant%3Afabrikant)" in body
    assert "sonar.internal" not in body  # the API host appears nowhere in the posted report


def test_build_report_empty_public_url_has_no_links(mod, monkeypatch):
    """SONAR_PUBLIC_URL="" → the report carries no links at all."""
    _mock_git_and_sonar(mod, monkeypatch)
    report = mod.build_report(_pr_report_namespace(), "http://sonar.internal", "t", link_base="")
    assert report.findings.url == ""
    body = report.render()
    assert "- Open issues in the PR analysis: **1** (1 on changed lines)" in body
    assert "](http" not in body and "sonar.internal" not in body


def test_build_report_without_public_url_links_from_host(mod, monkeypatch):
    """Unset SONAR_PUBLIC_URL (link_base=None) → today's behaviour: links from the API host."""
    _mock_git_and_sonar(mod, monkeypatch)
    report = mod.build_report(_pr_report_namespace(), "http://sonar.internal", "t")
    assert report.findings.url == "http://sonar.internal/project/issues?id=fabrikant%3Afabrikant"


def test_build_report_no_coverage_says_not_measured(mod, monkeypatch, tmp_path):
    """--no-coverage (scan ran no tests): coverage rows say 'not measured', diff-cover is not run."""
    _mock_git_and_sonar(
        mod,
        monkeypatch,
        measures=[
            {"metric": "new_coverage", "value": "0.0"},
            {"metric": "coverage", "value": "0.0"},
            {"metric": "new_violations", "value": "2"},
        ],
    )
    monkeypatch.setattr(
        mod,
        "fetch_gate",
        lambda *a, **k: mod.GateStatus(
            status="ERROR", conditions=(mod.GateCondition("new_coverage", "0.0", "LT", "80"),)
        ),
    )
    called = []
    monkeypatch.setattr(mod, "diff_coverage", lambda *a: called.append(a) or (50.0, {}))
    cov = tmp_path / "coverage.xml"
    cov.write_text("<coverage/>")
    report = mod.build_report(_pr_report_namespace(no_coverage=True, coverage=cov), "http://sonar", "t")
    assert report.coverage_measured is False and called == []  # not even run with an existing file
    body = report.render()
    assert f"- Coverage: {mod.COVERAGE_NOT_MEASURED}" in body
    assert "Coverage of changed lines" not in body
    assert "| Coverage of new code |" not in body and "| Coverage |" not in body
    assert "| New violations | 2 |" in body  # non-coverage metrics stay
    assert "- Quality gate: **failed** (coverage not measured by this scan)" in body
    assert "new_coverage" not in body


def test_build_report_javascript_coverage_sets_scope_line(mod, monkeypatch, tmp_path):
    """--javascript-coverage: the report scope line names JavaScript, otherwise Python only."""
    _mock_git_and_sonar(mod, monkeypatch)
    monkeypatch.setattr(mod, "diff_coverage", lambda path, ref: (55.0, {}))
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: [])
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    cov = tmp_path / "coverage.xml"
    cov.write_text("<coverage/>")
    js_report = mod.build_report(_pr_report_namespace(coverage=cov, javascript_coverage=True), "http://sonar", "t")
    assert js_report.javascript_coverage is True
    assert "- Coverage covers Python and UI JavaScript." in js_report.render()
    py_report = mod.build_report(_pr_report_namespace(coverage=cov, javascript_coverage=False), "http://sonar", "t")
    assert py_report.javascript_coverage is False
    body = py_report.render()
    assert "- Coverage figures cover Python only (no browser JavaScript coverage report in this scan)." in body
    assert "Coverage covers Python and UI JavaScript." not in body


@pytest.mark.parametrize("missing", ["no_lint", "no_coverage", "javascript_coverage"])
def test_build_report_requires_every_flag_attribute(mod, monkeypatch, missing):
    """A caller that forgets a flag fails loudly instead of silently reading as measured/off."""
    _mock_git_and_sonar(mod, monkeypatch)
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: [])
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    args = _pr_report_namespace()
    delattr(args, missing)
    with pytest.raises(AttributeError, match=missing):
        mod.build_report(args, "http://sonar", "t")


def test_build_report_no_lint_says_not_run(mod, monkeypatch):
    """--no-lint (analyzer stage off): the analyzer line says 'not run', the lint tools are not run."""
    _mock_git_and_sonar(mod, monkeypatch)
    called = []
    monkeypatch.setattr(mod, "lint_issues", lambda *a: called.append("lint") or [])
    monkeypatch.setattr(mod, "external_issues", lambda *a: called.append("external") or [])
    report = mod.build_report(_pr_report_namespace(no_lint=True), "http://sonar", "t")
    assert report.lint_run is False and report.lint_issues == [] and called == []
    body = report.render()
    assert "- Analyzers on changed lines: **not run**" in body
    assert "on changed lines: **0**" not in body


def test_build_report_default_unchanged(mod, monkeypatch, tmp_path):
    """Without the flags: coverage measured + lint run, links from the host (today's behaviour)."""
    _mock_git_and_sonar(mod, monkeypatch, measures=[{"metric": "coverage", "value": "81.0"}])
    monkeypatch.setattr(mod, "diff_coverage", lambda path, ref: (55.0, {"fabrikant/src/a.py": [9]}))
    monkeypatch.setattr(
        mod,
        "lint_issues",
        lambda changed, prefix: [mod.Issue("fabrikant/src/a.py", 4, "error", "LINT", "ruff-format", "reformat")],
    )
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    cov = tmp_path / "coverage.xml"
    cov.write_text("<coverage/>")
    report = mod.build_report(_pr_report_namespace(coverage=cov), "http://sonar.internal", "t")
    assert report.coverage_measured is True and report.lint_run is True
    assert report.diff_coverage == 55.0 and len(report.lint_issues) == 1
    body = report.render()
    assert "- Coverage of changed lines: **55 %**" in body
    assert "| Coverage | 81.0 |" in body
    assert "- Analyzers on changed lines: ruff format **1**" in body
    assert mod.COVERAGE_NOT_MEASURED not in body and "**not run**" not in body
    assert f"| Cognitive complexity (new) | {mod.COGNITIVE_COMPLEXITY_NOT_MEASURED} |" in body


def test_finding_areas_group_by_file_with_top_rule(mod):
    """Duplications stay visible: one area per file, most affected first, with the most common rule."""
    findings = [
        mod.Issue("fabrikant/app.js", 1, "MAJOR", "BUG", "js:S9383", "m"),
        mod.Issue("fabrikant/app.js", 2, "MAJOR", "BUG", "js:S9383", "m"),
        mod.Issue("fabrikant/app.js", 3, "MAJOR", "BUG", "js:S2871", "m"),
        mod.Issue("fabrikant/a.py", 4, "CRITICAL", "CODE_SMELL", "py:S8786", "m"),
        mod.Issue("fabrikant/a.py", 5, "MINOR", "CODE_SMELL", "", "m"),  # empty rule counts too
        mod.Issue("fabrikant/z.py", 1, "MINOR", "CODE_SMELL", "py:S1", "m"),
    ]
    areas = mod.finding_areas(findings)
    assert [(a.path, a.count, a.top_rule, a.top_rule_count) for a in areas] == [
        ("fabrikant/app.js", 3, "js:S9383", 2),  # most affected first
        ("fabrikant/a.py", 2, "py:S8786", 1),  # tie 1:1 → the non-empty rule wins
        ("fabrikant/z.py", 1, "py:S1", 1),
    ]
    # the area keeps its findings (severity-sorted: CRITICAL before MINOR)
    assert [i.severity for i in areas[1].findings] == ["CRITICAL", "MINOR"]
    assert mod.finding_areas([]) == []


def test_sonar_get_uses_basic_auth(mod, monkeypatch):
    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true}'

    def _open(req, timeout):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        return _Resp()

    monkeypatch.setattr(mod.urllib.request, "urlopen", _open)
    assert mod.sonar_get("http://h/", "tok", "/api/x", {"a": "1 2"}) == {"ok": True}
    assert seen["url"] == "http://h/api/x?a=1+2"
    assert seen["auth"] == "Basic dG9rOg=="  # base64("tok:")


# ---------------------------------------------------------------- diff-cover
def _fake_diff_cover(monkeypatch, mod, data):
    def _run(cmd, **kw):
        assert cmd[0] == "diff-cover" and "--compare-branch=origin/main" in cmd
        Path(cmd[-1].split(":", 1)[1]).write_text(json.dumps(data))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", _run)


def test_diff_coverage(mod, monkeypatch, tmp_path):
    data = {
        "total_num_lines": 10,
        "total_percent_covered": 80,
        "src_stats": {"fabrikant/src/a.py": {"violation_lines": [7, 3]}, "fabrikant/src/b.py": {"violation_lines": []}},
    }
    _fake_diff_cover(monkeypatch, mod, data)
    assert mod.diff_coverage(tmp_path / "c.xml", "origin/main") == (80.0, {"fabrikant/src/a.py": [3, 7]})


def test_diff_coverage_without_measurable_lines(mod, monkeypatch, tmp_path):
    _fake_diff_cover(monkeypatch, mod, {"total_num_lines": 0, "src_stats": {}})
    assert mod.diff_coverage(tmp_path / "c.xml", "origin/main") == (None, {})


# ---------------------------------------------------------------- Comment upsert
@pytest.fixture
def fake_gh(mod, monkeypatch):
    """gh stand-in; the token's account is `ME` (`gh api user`)."""
    state = {"comments": [], "calls": []}
    monkeypatch.delenv("FABRIKANT_REVIEWER_LOGIN", raising=False)

    def _gh(*args, stdin=None):
        state["calls"].append((args, stdin))
        if args[:2] == ("api", "user"):
            return ME + "\n"
        if args[0] == "api" and len(args) == 2:  # GET list
            page = int(args[1].rsplit("page=", 1)[1])
            size = mod.quality_comment.COMMENT_PAGE_SIZE
            return json.dumps(state["comments"][(page - 1) * size : page * size])
        if args[:2] == ("repo", "view"):
            return "o/r\n"
        return "{}"

    monkeypatch.setattr(mod, "_gh", _gh)
    return state


ME = "fabrikant-reviewer"


def _by(login: str, cid: int, body: str, user_type: str = "Bot") -> dict:
    return {"id": cid, "body": body, "user": {"login": login, "type": user_type}}


def test_upsert_creates_when_no_marker_comment(mod, fake_gh):
    fake_gh["comments"] = [_by("human", 1, "human", "User")]
    assert mod.upsert_comment("o/r", 7, "report") == "created"
    args, stdin = fake_gh["calls"][-1]
    assert args[:4] == ("api", "-X", "POST", "repos/o/r/issues/7/comments")
    assert json.loads(stdin) == {"body": "report"}


def test_upsert_updates_own_marker_comment_across_pages(mod, fake_gh, monkeypatch):
    monkeypatch.setattr(mod.quality_comment, "COMMENT_PAGE_SIZE", 2)
    fake_gh["comments"] = [
        _by("human", 1, "a", "User"),
        _by("human", 2, "b", "User"),
        _by(f"{ME}[bot]", 9, f"old\n<!-- fabrikant-quality sha={SHA} -->"),
    ]
    assert mod.upsert_comment("o/r", 7, "new") == "updated"
    assert fake_gh["calls"][-1][0][:4] == ("api", "-X", "PATCH", "repos/o/r/issues/comments/9")


def test_upsert_never_overwrites_a_foreign_marker_comment(mod, fake_gh):
    """A user quoting the marker: their comment stays, ours is created (and found by sonar-pr-fetch)."""
    fake_gh["comments"] = [_by("mallory", 3, f"quote\n<!-- fabrikant-quality sha={SHA} -->", "User")]
    assert mod.upsert_comment("o/r", 7, "new") == "created"
    assert not any(c[0][:3] == ("api", "-X", "PATCH") for c in fake_gh["calls"])


# ---------------------------------------------------------------- CLI
def test_main_builds_report_and_posts(mod, monkeypatch, tmp_path, capsys, fake_gh):
    git = {
        ("diff", "-U0", "origin/main...HEAD"): DIFF,
        ("merge-base", "origin/main", "HEAD"): "m" * 40 + "\n",
        ("rev-parse", "--show-prefix"): "fabrikant/\n",
        ("rev-parse", "HEAD"): SHA + "\n",
    }
    monkeypatch.setattr(mod, "_git", lambda *a: git[a])
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    monkeypatch.setattr(mod, "fetch_gate", lambda h, t, k, pull_request=None: mod.GateStatus(status="OK"))
    monkeypatch.setattr(mod, "fetch_measures", lambda h, t, k, pull_request=None: {"new_violations": "0"})
    monkeypatch.setattr(mod, "fetch_issues", lambda h, t, k, pull_request=None: [_issue("src/a.py", 4)])
    monkeypatch.setenv("SONAR_HOST_URL", "http://sonar.test")
    monkeypatch.setattr(
        mod,
        "lint_issues",
        lambda changed, prefix: [mod.Issue("fabrikant/src/a.py", 5, "error", "LINT", "ruff-format", "reformat")],
    )
    monkeypatch.setattr(
        mod,
        "external_issues",
        lambda lint_dir, changed, prefix: [
            mod.Issue("fabrikant/scripts/lint.sh", 4, "MAJOR", "BUG", "shellcheck:SC2086", "quote")
        ],
    )
    cov = tmp_path / "coverage.xml"
    cov.write_text("<coverage/>")
    monkeypatch.setattr(mod, "diff_coverage", lambda path, ref: (100.0, {}))
    args = ["--pr", "7", "--project-key", KEY, "--coverage", str(cov), "--lint-dir", str(tmp_path / "lint"), "--post"]
    assert mod.main(args) == 0
    out, err = capsys.readouterr()
    assert "Coverage of changed lines: **100 %**" in out
    assert "- Quality gate: **passed**" in out
    assert "`fabrikant/src/a.py:4`" in out
    assert "| New violations | 0 |" in out
    assert "- Analyzers on changed lines: ruff format **1**" in out
    assert "`fabrikant/scripts/lint.sh:4`" in out
    assert "### SonarQube findings" in out
    assert (
        "- Open issues in the PR analysis: **1** (1 on changed lines) — "
        "[issues browser](http://sonar.test/project/issues?id=fabrikant%3Afabrikant)" in out
    )
    assert "- Areas with the most findings:" in out
    assert "  - `fabrikant/src/a.py`: 1 (python:S1 ×1):" in out
    assert "    - [MAJOR/CODE_SMELL] `fabrikant/src/a.py:4` msg (python:S1)" in out
    assert "- Most severe findings:" in out
    assert out.strip().endswith(f"sha={SHA} -->")
    assert "PR comment created" in err
    assert any(c[0][:2] == ("repo", "view") for c in fake_gh["calls"])


def test_main_without_coverage_file(mod, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(mod, "_git", lambda *a: SHA if a == ("rev-parse", "HEAD") else "")
    monkeypatch.setattr(mod, "fetch_gate", lambda h, t, k, pull_request=None: mod.GateStatus())
    monkeypatch.setattr(mod, "fetch_measures", lambda h, t, k, pull_request=None: {})
    monkeypatch.setattr(mod, "fetch_issues", lambda h, t, k, pull_request=None: [])
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: [])
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    args = ["--pr", "7", "--project-key", KEY, "--coverage", str(tmp_path / "nope.xml"), "--lint-dir", str(tmp_path)]
    assert mod.main(args) == 0
    out = capsys.readouterr().out
    assert f"- Coverage: {mod.COVERAGE_NOT_MEASURED}" in out
    assert "Coverage of changed lines" not in out


def _mock_report_inputs(mod, monkeypatch):
    """main() stand-ins: git state + empty fetches + no lint findings."""
    monkeypatch.setattr(mod, "_git", lambda *a: SHA if a == ("rev-parse", "HEAD") else "")
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    monkeypatch.setattr(mod, "fetch_gate", lambda h, t, k, pull_request=None: mod.GateStatus())
    monkeypatch.setattr(mod, "fetch_measures", lambda h, t, k, pull_request=None: {})
    monkeypatch.setattr(mod, "fetch_issues", lambda h, t, k, pull_request=None: [])
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: [])
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])


def test_main_public_url_and_flags(mod, monkeypatch, capsys):
    """SONAR_PUBLIC_URL drives the report's links; --no-coverage/--no-lint mark the missing results."""
    _mock_report_inputs(mod, monkeypatch)
    monkeypatch.setenv("SONAR_HOST_URL", "http://sonar.internal")
    monkeypatch.setenv("SONAR_PUBLIC_URL", "https://sonar.example")
    args = ["--pr", "7", "--project-key", KEY, "--no-coverage", "--no-lint"]
    assert mod.main(args) == 0
    out = capsys.readouterr().out
    assert (
        "- Open issues in the PR analysis: **0** — "
        "[issues browser](https://sonar.example/project/issues?id=fabrikant%3Afabrikant)" in out
    )
    assert f"- Coverage: {mod.COVERAGE_NOT_MEASURED}" in out
    assert "- Analyzers on changed lines: **not run**" in out
    assert "sonar.internal" not in out


def test_main_empty_public_url_has_no_links(mod, monkeypatch, tmp_path, capsys):
    """SONAR_PUBLIC_URL="" → the posted report carries no links at all."""
    _mock_report_inputs(mod, monkeypatch)
    monkeypatch.setenv("SONAR_PUBLIC_URL", "")
    args = ["--pr", "7", "--project-key", KEY, "--coverage", str(tmp_path / "nope.xml")]
    assert mod.main(args) == 0
    out = capsys.readouterr().out
    assert "- Open issues in the PR analysis: **0**" in out
    assert "](http" not in out


# ---------------------------------------------------------------- Source scope, gate, analyzers (#755)
def test_load_sonar_sources_and_matching(mod, tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[tool.sonar]\nsources = "src, lib/**"\ntests = "tests, integration"\n')
    assert mod.load_sonar_sources(pyproject) == ("src", "lib/**", "tests", "integration")
    pyproject.write_text('[tool.sonar]\nsources = "src"\n')
    assert mod.load_sonar_sources(pyproject) == ("src",)
    pyproject.write_text('[tool.sonar]\ntests = "tests"\n')
    assert mod.load_sonar_sources(pyproject) == ("",)  # no sources = all files
    pyproject.write_text('[tool.sonar]\nprojectKey = "x"\n')
    assert mod.load_sonar_sources(pyproject) == ("",)  # no sources = match everything
    pyproject.write_text("[tool]\nsonar = 1\n")
    assert mod.load_sonar_sources(pyproject) == ("",)  # malformed section ≠ crash
    pyproject.write_text("[tool.sonar\n")
    assert mod.load_sonar_sources(pyproject) == ("",)
    assert mod.load_sonar_sources(tmp_path / "missing.toml") == ("",)
    assert mod.load_sonar_sources(Path(__file__)).count("") == 1  # no [tool.sonar] section
    assert mod.in_sonar_sources("src/a.py", ("src", "lib/**"))
    assert mod.in_sonar_sources("lib/sub/b.py", ("src", "lib/**"))
    assert mod.in_sonar_sources("tests/test_a.py", ("src", "tests"))
    assert not mod.in_sonar_sources("scripts/a.py", ("src",))
    assert not mod.in_sonar_sources("srcx/a.py", ("src",))
    assert mod.in_sonar_sources("src/a.py", ("**/*.py",))
    assert mod.in_sonar_sources("a.py", ("*.py",))
    assert not mod.in_sonar_sources("a.txt", ("*.py",))
    assert mod.in_sonar_sources("anything", ("",))
    assert not mod.in_sonar_sources("", ("",))
    assert mod.project_relative("fabrikant/src/a.py", "fabrikant/") == "src/a.py"
    assert mod.project_relative("src/a.py", "") == "src/a.py"


def test_fetch_gate_states(mod, monkeypatch):
    calls = []

    def _get(host, token, path, params):
        calls.append((path, params))
        return response

    monkeypatch.setattr(mod, "sonar_get", _get)
    response = {"projectStatus": {"status": "OK"}}
    gate = mod.fetch_gate("h", "t", KEY, 7)
    assert gate == mod.GateStatus(status="OK")
    assert calls[-1] == ("/api/qualitygates/project_status", {"projectKey": KEY, "pullRequest": 7})
    response = {
        "projectStatus": {
            "status": "ERROR",
            "conditions": [
                {
                    "status": "ERROR",
                    "metricKey": "new_coverage",
                    "actualValue": "50.0",
                    "comparator": "LT",
                    "errorThreshold": "80",
                },
                {"status": "OK", "metricKey": "new_violations", "actualValue": "0"},
            ],
        }
    }
    gate = mod.fetch_gate("h", "t", KEY, 7)
    assert gate.status == "ERROR"
    assert gate.conditions == (mod.GateCondition("new_coverage", "50.0", "LT", "80"),)
    for invalid in ({}, {"projectStatus": {"status": "NONE"}}, {"projectStatus": "x"}, []):
        response = invalid
        assert mod.fetch_gate("h", "t", KEY, 7) == mod.GateStatus()

    def _boom(*args):
        raise OSError("down")

    monkeypatch.setattr(mod, "sonar_get", _boom)
    assert mod.fetch_gate("h", "t", KEY, 7) == mod.GateStatus()


def test_render_gate_failed_with_conditions_and_warning(mod):
    failed = mod.QualityReport(
        pr=7,
        sha=SHA,
        gate=mod.GateStatus(
            status="ERROR",
            conditions=(
                mod.GateCondition("new_coverage", "50.0", "LT", "80"),
                mod.GateCondition("new_violations", "1"),
            ),
        ),
    ).render()
    assert "- Quality gate: **failed** — failed conditions:" in failed
    assert "  - `new_coverage`: 50.0 (threshold: LT 80)" in failed
    assert "  - `new_violations`: 1" in failed
    assert mod.GateCondition("x").line() == "`x`: –"
    warning = mod.QualityReport(pr=7, sha=SHA, gate=mod.GateStatus(status="WARN")).render()
    assert "- Quality gate: **warning**" in warning
    assert "- Quality gate: **not computed**" in mod.QualityReport(pr=7, sha=SHA).render()


def test_render_gate_without_coverage_omits_coverage_conditions(mod):
    """--no-coverage must not report coverage gate conditions it explicitly did not measure."""
    both = mod.QualityReport(
        pr=7,
        sha=SHA,
        coverage_measured=False,
        gate=mod.GateStatus(
            status="ERROR",
            conditions=(
                mod.GateCondition("new_coverage", "0.0", "LT", "80"),
                mod.GateCondition("coverage", "0.0", "LT", "80"),
                mod.GateCondition("new_violations", "1"),
            ),
        ),
    ).render()
    assert "- Quality gate: **failed** — failed conditions:" in both
    assert "  - `new_violations`: 1" in both
    assert "`new_coverage`" not in both and "`coverage`" not in both
    assert "| Coverage |" not in both and "| Coverage of new code |" not in both
    only_coverage = mod.QualityReport(
        pr=7,
        sha=SHA,
        coverage_measured=False,
        gate=mod.GateStatus(status="ERROR", conditions=(mod.GateCondition("new_coverage", "0.0", "LT", "80"),)),
    ).render()
    assert "- Quality gate: **failed** (coverage not measured by this scan)" in only_coverage
    assert "new_coverage" not in only_coverage and "failed conditions" not in only_coverage


def _custom_git(mod, monkeypatch, diff):
    def _git(*args):
        if args[0] == "diff":
            return diff
        if args[0] == "merge-base":
            return "base-sha"
        if "--show-prefix" in args:
            return "fabrikant/"
        return "HEAD-SHA"

    monkeypatch.setattr(mod, "_git", _git)


def test_build_report_no_analysed_files_with_fake_sonar(mod, monkeypatch, tmp_path):
    diff = """diff --git a/fabrikant/.github/workflows/fabrikant-ci.yml b/fabrikant/.github/workflows/fabrikant-ci.yml
--- a/fabrikant/.github/workflows/fabrikant-ci.yml
+++ b/fabrikant/.github/workflows/fabrikant-ci.yml
@@ -1,0 +2,1 @@
+x
diff --git a/fabrikant/scripts/lint.sh b/fabrikant/scripts/lint.sh
--- a/fabrikant/scripts/lint.sh
+++ b/fabrikant/scripts/lint.sh
@@ -1,0 +2,1 @@
+y
"""
    _custom_git(mod, monkeypatch, diff)
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    calls = []

    def _get(host, token, path, params):
        calls.append((path, params))
        if path == "/api/qualitygates/project_status":
            return {"projectStatus": {"status": "OK"}}
        if path == "/api/measures/component":
            return {"component": {"measures": [{"metric": "new_violations", "value": "0"}]}}
        return {"issues": [_issue("scripts/lint.sh", 2)]}

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: mod.IssueList([], ran=False))
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    report = mod.build_report(_pr_report_namespace(coverage=tmp_path / "missing.xml"), "http://sonar", "t")
    assert [f.analysed for f in report.changed_files] == [False, False]
    assert report.findings is None and report.measures == {}
    assert all(path == "/api/qualitygates/project_status" for path, _ in calls)  # no issues/metrics fetched
    body = report.render()
    assert "SonarQube analysed none of the changed files" in body
    assert (
        "not analysed by SonarQube: `fabrikant/.github/workflows/fabrikant-ci.yml`, `fabrikant/scripts/lint.sh`" in body
    )
    assert "| New violations |" not in body and "| Coverage |" not in body
    assert "Open issues" not in body
    assert "**0**" not in body
    assert "- Quality gate: **passed**" in body


def test_build_report_mixed_analysed_and_unanalysed_files(mod, monkeypatch, tmp_path):
    diff = """diff --git a/fabrikant/src/a.py b/fabrikant/src/a.py
--- a/fabrikant/src/a.py
+++ b/fabrikant/src/a.py
@@ -3,0 +4,2 @@
+x
+y
diff --git a/fabrikant/scripts/x.sh b/fabrikant/scripts/x.sh
--- a/fabrikant/scripts/x.sh
+++ b/fabrikant/scripts/x.sh
@@ -1,0 +2,1 @@
+z
"""
    _custom_git(mod, monkeypatch, diff)
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    issue_params = []

    def _get(host, token, path, params):
        if path == "/api/qualitygates/project_status":
            return {"projectStatus": {"status": "ERROR", "conditions": []}}
        if path == "/api/measures/component":
            return {"component": {"measures": [{"metric": "new_violations", "value": "0"}]}}
        issue_params.append(params)
        return {
            "issues": [
                _issue("src/a.py", 4, "CRITICAL"),
                _issue("src/a.py", 5, "MAJOR"),
                _issue("src/a.py", 9, "MAJOR"),  # not a changed line
                _issue("scripts/x.sh", 2, "MAJOR"),  # file not analysed
            ]
        }

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "known_metrics", lambda host, token: None)
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: [])
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    report = mod.build_report(_pr_report_namespace(coverage=tmp_path / "missing.xml"), "http://sonar", "t")
    assert [(f.path, f.analysed) for f in report.changed_files] == [
        ("fabrikant/scripts/x.sh", False),
        ("fabrikant/src/a.py", True),
    ]
    assert issue_params and issue_params[0]["pullRequest"] == 7
    assert report.findings.total == 4
    assert report.findings.severities == {"CRITICAL": 1, "MAJOR": 3}
    assert report.findings.on_changed_lines == 2
    body = report.render()
    assert "- `fabrikant/scripts/x.sh`: not analysed by SonarQube" in body
    assert "- `fabrikant/src/a.py`: analysed by SonarQube" in body
    assert "- Open issues in the PR analysis: **4** (2 on changed lines)" in body
    assert "`fabrikant/scripts/x.sh:2`" in body  # all PR-analysis issues stay in the report
    assert "- Quality gate: **failed**" in body
    assert f"- Coverage: {mod.COVERAGE_NOT_MEASURED}" in body
    assert "Coverage of new code" not in body and "| Coverage |" not in body


def test_build_report_includes_sonar_test_sources(mod, monkeypatch):
    diff = """diff --git a/fabrikant/tests/test_a.py b/fabrikant/tests/test_a.py
--- a/fabrikant/tests/test_a.py
+++ b/fabrikant/tests/test_a.py
@@ -1,0 +2,1 @@
+x
"""
    _custom_git(mod, monkeypatch, diff)
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src", "tests"))
    issue_params = []

    def _get(host, token, path, params):
        if path == "/api/qualitygates/project_status":
            return {"projectStatus": {"status": "OK"}}
        if path == "/api/measures/component":
            return {"component": {"measures": []}}
        issue_params.append(params)
        return {"issues": [_issue("tests/test_a.py", 2, "CRITICAL")]}

    monkeypatch.setattr(mod, "sonar_get", _get)
    monkeypatch.setattr(mod, "known_metrics", lambda host, token: None)
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: mod.IssueList([], ran=False))
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    report = mod.build_report(_pr_report_namespace(no_coverage=True), "http://sonar", "t")
    assert [(f.path, f.analysed) for f in report.changed_files] == [("fabrikant/tests/test_a.py", True)]
    assert issue_params and issue_params[0]["pullRequest"] == 7
    assert report.findings.total == 1
    body = report.render()
    assert "- `fabrikant/tests/test_a.py`: analysed by SonarQube" in body
    assert "- Open issues in the PR analysis: **1** (1 on changed lines)" in body
    assert "`fabrikant/tests/test_a.py:2`" in body
    assert "SonarQube analysed none of the changed files" not in body


def test_build_report_lists_only_analyzers_that_ran(mod, monkeypatch, tmp_path):
    diff = """diff --git a/fabrikant/scripts/x.sh b/fabrikant/scripts/x.sh
--- a/fabrikant/scripts/x.sh
+++ b/fabrikant/scripts/x.sh
@@ -1,0 +2,1 @@
+x
diff --git a/fabrikant/.github/workflows/ci.yml b/fabrikant/.github/workflows/ci.yml
--- a/fabrikant/.github/workflows/ci.yml
+++ b/fabrikant/.github/workflows/ci.yml
@@ -1,0 +2,1 @@
+y
"""
    _custom_git(mod, monkeypatch, diff)
    monkeypatch.setattr(mod, "load_sonar_sources", lambda: ("src",))
    lint_dir = tmp_path / "lint"
    lint_dir.mkdir()
    (lint_dir / "shellcheck.json").write_text("{}")
    (lint_dir / "actionlint.json").write_text("[]")
    (lint_dir / "external-issues.json").write_text(
        json.dumps(
            {
                "rules": [
                    {"id": "shellcheck:SC2086", "engineId": "shellcheck", "type": "BUG", "severity": "MAJOR"},
                    {"id": "actionlint:expr", "engineId": "actionlint", "type": "BUG", "severity": "MAJOR"},
                ],
                "issues": [
                    {
                        "ruleId": "shellcheck:SC2086",
                        "primaryLocation": {
                            "message": "quote",
                            "filePath": "scripts/x.sh",
                            "textRange": {"startLine": 2},
                        },
                    },
                    {
                        "ruleId": "actionlint:expr",
                        "primaryLocation": {
                            "message": "bad expr",
                            "filePath": ".github/workflows/ci.yml",
                            "textRange": {"startLine": 2},
                        },
                    },
                ],
            }
        )
    )
    monkeypatch.setattr(mod, "sonar_get", lambda *a: {})
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: mod.IssueList([], ran=False))
    report = mod.build_report(_pr_report_namespace(lint_dir=lint_dir, no_coverage=True), "http://sonar", "t")
    assert report.analyzers == [mod.AnalyzerResult("shellcheck", 1), mod.AnalyzerResult("actionlint", 1)]
    assert len(report.lint_issues) == 2
    body = report.render()
    assert "- Analyzers on changed lines: shellcheck **1**, actionlint **1**" in body
    for absent in ("ruff format", "pyright", "hadolint"):
        assert absent not in body


def test_external_ran_engines_and_ruff_ran(mod, tmp_path, monkeypatch):
    (tmp_path / "pyright.json").write_text("{}")
    (tmp_path / "external-issues.json").write_text(
        json.dumps({"rules": [{"id": "actionlint:x", "engineId": "actionlint"}], "issues": []})
    )
    assert mod._external_ran_engines(tmp_path) == {"pyright", "actionlint"}
    (tmp_path / "external-issues.json").write_text("not json")
    assert mod._external_ran_engines(tmp_path) == {"pyright"}
    (tmp_path / "external-issues.json").write_text("[]")
    assert mod._external_ran_engines(tmp_path) == {"pyright"}
    assert mod._external_ran_engines(tmp_path / "missing") == set()

    assert mod._analyzer_applies("ruff format", "src/a.py")
    assert mod._analyzer_applies("pyright", "src/a.pyi")
    assert mod._analyzer_applies("shellcheck", "scripts/a.sh")
    assert mod._analyzer_applies("hadolint", "deploy/Dockerfile.dev")
    assert mod._analyzer_applies("actionlint", ".github/workflows/ci.yaml")
    assert not mod._analyzer_applies("actionlint", "docs/ci.yml")
    assert not mod._analyzer_applies("unknown", "src/a.py")

    monkeypatch.setattr(mod, "_run", lambda cmd: "[]")
    assert mod.lint_issues({"fabrikant/src/a.py": {4}}, "fabrikant/").ran is True
    monkeypatch.setattr(mod, "_run", lambda cmd: "")
    assert mod.lint_issues({"fabrikant/src/a.py": {4}}, "fabrikant/").ran is False


def test_render_unmeasured_coverage_has_only_note(mod):
    body = mod.QualityReport(
        pr=7,
        sha=SHA,
        coverage_measured=False,
        diff_coverage=10.0,
        uncovered={"fabrikant/src/a.py": [4]},
        measures={"new_coverage": "0.0", "coverage": "0.0", "new_violations": "3"},
    ).render()
    assert f"- Coverage: {mod.COVERAGE_NOT_MEASURED}" in body
    assert "Coverage of changed lines" not in body
    assert "uncovered:" not in body
    assert "| Coverage of new code |" not in body and "| Coverage |" not in body
    assert "| New violations | 3 |" in body
