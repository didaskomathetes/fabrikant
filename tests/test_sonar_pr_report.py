"""scripts/sonar-pr-report.py — Diff-Parsing, Zeilenfilter, Rendering/Marker, diff-cover,
Kommentar-Upsert und CLI (Sonar-HTTP, git, gh und diff-cover gemockt)."""

from __future__ import annotations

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


# ---------------------------------------------------------------- Filter + Sortierung
def test_issues_filtered_to_changed_lines_and_sorted(mod):
    changed = {"fabrikant/src/a.py": {4, 5, 12}}
    raw = [
        _issue("src/a.py", 12, "MINOR"),
        _issue("src/a.py", 5, "CRITICAL", rule="python:S2"),
        _issue("src/a.py", 4, "CRITICAL", rule="python:S1"),
        _issue("src/a.py", 7),  # unchanged
        _issue("src/b.py", 4),  # Datei ohne neue Zeilen
        {"component": f"{KEY}:src/a.py", "severity": "MAJOR"},  # Datei-Issue ohne Zeile
        {"component": "other:src/a.py", "line": 4},  # fremder Key
        _issue("src/a.py", 12, "WEIRD", message="a\nb"),
    ]
    issues = mod.issues_on_changed_lines(raw, KEY, "fabrikant/", changed)
    assert [(i.severity, i.line, i.rule) for i in issues] == [
        ("CRITICAL", 4, "python:S1"),
        ("CRITICAL", 5, "python:S2"),
        ("MINOR", 12, "python:S1"),
        ("WEIRD", 12, "python:S1"),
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
        {"filename": "src/b.py", "location": {"row": 4}, "message": "Would reformat"},  # keine neuen Zeilen
    ]
    monkeypatch.setattr(mod, "_run", lambda cmd: json.dumps(ruff_format) if cmd[:2] == ["ruff", "format"] else "")
    issues = mod.lint_issues({"fabrikant/src/a.py": {4, 5, 12}}, "fabrikant/")
    assert [(i.severity, i.line, i.rule) for i in issues] == [("error", 4, "ruff-format"), ("error", 12, "ruff-format")]
    assert all(i.type == "LINT" and i.path == "fabrikant/src/a.py" for i in issues)


# ---------------------------------------------------------------- Externe Linter (external-issues.json)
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
        {  # Regel ohne Metadaten → Fallback (leere Severity, CODE_SMELL)
            "ruleId": "hadolint:DL3008",
            "primaryLocation": {"message": "Pin versions", "filePath": "Dockerfile", "textRange": {"startLine": 3}},
        },
        {  # Regel bekannt
            "ruleId": "pyright:reportGeneralTypeIssues",
            "primaryLocation": {"message": "Unknown type", "filePath": "src/a.py", "textRange": {"startLine": 4}},
        },
        {  # ohne Zeile → raus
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
    # Sortierung: Severity-Rank zuerst (MAJOR vor leerer Severity), dann Pfad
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
    report = mod.QualityReport(
        pr=7,
        sha=SHA,
        measures={"coverage": "81.0", "new_violations": "0", "ignored": "x"},
        issues=[mod.Issue("fabrikant/src/a.py", 4, "MAJOR", "CODE_SMELL", "python:S1", "too complex")],
        lint_issues=[mod.Issue("fabrikant/scripts/lint.sh", 5, "MAJOR", "BUG", "shellcheck:SC2086", "quote it")],
        diff_coverage=66.6,
        uncovered={"fabrikant/src/b.py": [9], "fabrikant/src/a.py": [5, 6]},
    )
    body = report.render()
    assert body == report.render()
    assert body.splitlines()[-1] == f"<!-- fabrikant-quality sha={SHA} -->"
    assert mod.MARKER_RE.search(body).group(1) == SHA
    assert "Coverage of changed lines: **67 %**" in body
    assert body.index("fabrikant/src/a.py` lines 5, 6") < body.index("fabrikant/src/b.py` lines 9")
    assert "| New violations | 0 |" in body and "| Coverage | 81.0 |" in body
    assert "- Sonar issues (PR analysis) on changed lines: **1**" in body
    assert "[MAJOR/CODE_SMELL] `fabrikant/src/a.py:4` too complex (python:S1)" in body
    assert (
        "- Lint & external analyzers (ruff format, pyright, shellcheck, hadolint, actionlint) on changed lines: **1**"
        in body
    )
    assert "[MAJOR/BUG] `fabrikant/scripts/lint.sh:5` quote it (shellcheck:SC2086)" in body


def test_render_without_data_and_with_overflow(mod):
    empty = mod.QualityReport(pr=1, sha=SHA).render()
    assert "**–**" in empty and "| – | – |" in empty and "**0**" in empty
    many = [mod.Issue("p", n, "INFO", "CODE_SMELL", "r", "m") for n in range(mod.MAX_LISTED_ISSUES + 3)]
    assert "… 3 more" in mod.QualityReport(pr=1, sha=SHA, issues=many).render()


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
                        {"metric": "coverage"},
                    ]
                }
            }
        return {"issues": [{"n": 1}, {"n": 2}] if params["p"] == 1 else [{"n": 3}]}

    monkeypatch.setattr(mod, "sonar_get", _get)
    assert len(mod.fetch_issues("h", "t", KEY, pull_request=7)) == 3
    assert mod.fetch_measures("h", "t", KEY, pull_request=7) == {"bugs": "3", "new_violations": "0", "coverage": ""}
    assert [c[0] for c in calls] == ["/api/issues/search", "/api/issues/search", "/api/measures/component"]
    assert all(c[1]["pullRequest"] == 7 for c in calls)  # PR-Scoping: native Plugin-Analyse


def test_fetch_without_pull_request_has_no_pr_param(mod, monkeypatch):
    seen = []

    def _get(host, token, path, params):
        seen.append(params)
        return {"issues": [], "component": {"measures": []}}

    monkeypatch.setattr(mod, "sonar_get", _get)
    mod.fetch_issues("h", "t", KEY)
    mod.fetch_measures("h", "t", KEY)
    assert len(seen) == 2 and all("pullRequest" not in params for params in seen)


def test_fetch_issues_stops_at_page_cap(mod, monkeypatch):
    monkeypatch.setattr(mod, "ISSUE_PAGE_SIZE", 2)
    monkeypatch.setattr(mod, "MAX_ISSUE_PAGES", 2)

    def _get(host, token, path, params):
        assert params["p"] <= 2
        return {"issues": [{"n": 1}, {"n": 2}]}  # immer volle Seite → Cap greift

    monkeypatch.setattr(mod, "sonar_get", _get)
    assert len(mod.fetch_issues("h", "t", KEY)) == 4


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


# ---------------------------------------------------------------- Kommentar-Upsert
@pytest.fixture
def fake_gh(mod, monkeypatch):
    state = {"comments": [], "calls": []}

    def _gh(*args, stdin=None):
        state["calls"].append((args, stdin))
        if args[0] == "api" and len(args) == 2:  # GET-Liste
            page = int(args[1].rsplit("page=", 1)[1])
            size = mod.COMMENT_PAGE_SIZE
            return json.dumps(state["comments"][(page - 1) * size : page * size])
        if args[:2] == ("repo", "view"):
            return "o/r\n"
        return "{}"

    monkeypatch.setattr(mod, "_gh", _gh)
    return state


def test_upsert_creates_when_no_marker_comment(mod, fake_gh):
    fake_gh["comments"] = [{"id": 1, "body": "human"}]
    assert mod.upsert_comment("o/r", 7, "report") == "created"
    args, stdin = fake_gh["calls"][-1]
    assert args[:4] == ("api", "-X", "POST", "repos/o/r/issues/7/comments")
    assert json.loads(stdin) == {"body": "report"}


def test_upsert_updates_existing_marker_comment_across_pages(mod, fake_gh, monkeypatch):
    monkeypatch.setattr(mod, "COMMENT_PAGE_SIZE", 2)
    fake_gh["comments"] = [
        {"id": 1, "body": "a"},
        {"id": 2, "body": "b"},
        {"id": 9, "body": f"old\n<!-- fabrikant-quality sha={SHA} -->"},
    ]
    assert mod.upsert_comment("o/r", 7, "new") == "updated"
    assert fake_gh["calls"][-1][0][:4] == ("api", "-X", "PATCH", "repos/o/r/issues/comments/9")


# ---------------------------------------------------------------- CLI
def test_main_builds_report_and_posts(mod, monkeypatch, tmp_path, capsys, fake_gh):
    git = {
        ("diff", "-U0", "origin/main...HEAD"): DIFF,
        ("merge-base", "origin/main", "HEAD"): "m" * 40 + "\n",
        ("rev-parse", "--show-prefix"): "fabrikant/\n",
        ("rev-parse", "HEAD"): SHA + "\n",
    }
    monkeypatch.setattr(mod, "_git", lambda *a: git[a])
    monkeypatch.setattr(mod, "fetch_measures", lambda h, t, k, pull_request=None: {"new_violations": "0"})
    monkeypatch.setattr(mod, "fetch_issues", lambda h, t, k, pull_request=None: [_issue("src/a.py", 4)])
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
    assert "`fabrikant/src/a.py:4`" in out
    assert "| New violations | 0 |" in out
    assert (
        "- Lint & external analyzers (ruff format, pyright, shellcheck, hadolint, actionlint) on changed lines: **2**"
        in out
    )
    assert "`fabrikant/scripts/lint.sh:4`" in out
    assert out.strip().endswith(f"sha={SHA} -->")
    assert "PR comment created" in err
    assert any(c[0][:2] == ("repo", "view") for c in fake_gh["calls"])


def test_main_without_coverage_file(mod, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(mod, "_git", lambda *a: SHA if a == ("rev-parse", "HEAD") else "")
    monkeypatch.setattr(mod, "fetch_measures", lambda h, t, k, pull_request=None: {})
    monkeypatch.setattr(mod, "fetch_issues", lambda h, t, k, pull_request=None: [])
    monkeypatch.setattr(mod, "lint_issues", lambda changed, prefix: [])
    monkeypatch.setattr(mod, "external_issues", lambda lint_dir, changed, prefix: [])
    args = ["--pr", "7", "--project-key", KEY, "--coverage", str(tmp_path / "nope.xml"), "--lint-dir", str(tmp_path)]
    assert mod.main(args) == 0
    assert "**–**" in capsys.readouterr().out
