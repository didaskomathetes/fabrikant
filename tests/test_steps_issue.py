"""Step: issue — native GitHub issue operations (ADR 0001 §5)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from helpers import http_error

from fabrikant import gitops, secrets
from fabrikant.engine import _dispatch_step
from fabrikant.observability import redact_run_record
from fabrikant.steps import issue

PROJECTS = Path(__file__).resolve().parent.parent / "projects"

# Default response for unconfigured calls: a valid issue object, so that the
# hosting provider (which parses every response into a dataclass) does not choke on {}.
_DEFAULT_ISSUE = {"number": 1, "title": "t", "body": "b", "state": "open", "html_url": "https://gh/o/r/issues/1"}


class _Api:
    """Fake for gitops._gh_api: logs calls, returns responses per (method, suffix)."""

    def __init__(self, responses=None, errors=None):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.responses = responses or {}
        self.errors = errors or {}

    def __call__(self, method, url, token, payload=None, accept=None):
        assert token == "tok-dev"
        self.calls.append((method, url, payload))
        for (m, suffix), code in self.errors.items():
            if m == method and url.endswith(suffix):
                raise http_error(code, url, "err", body=b"boom")
        return self.responses.get(method, _DEFAULT_ISSUE)


@pytest.fixture
def api(monkeypatch):
    fake = _Api()
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok-dev")
    monkeypatch.setattr(gitops, "_gh_api", fake)
    return fake


def test_create_emits_issue_number_and_url(api):
    api.responses["POST"] = {"number": 42, "html_url": "https://gh/o/r/issues/42"}
    ctx = {"t": "Smell"}
    step = {"action": "create", "repo": "o/r", "title": "x {t}", "body": "b", "labels": ["a", "{t}"]}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True and "#42" in res["summary"]
    assert ctx["issue_number"] == "42" and ctx["issue_url"] == "https://gh/o/r/issues/42"
    assert ctx["created_issues"] == "o/r#42"  # listed at the tier gate, with its repository
    assert api.calls == [
        ("POST", "https://api.github.com/repos/o/r/issues", {"title": "x Smell", "body": "b", "labels": ["a", "Smell"]})
    ]


def test_create_labels_as_comma_string_and_no_labels(api):
    api.responses["POST"] = {"number": 1}
    issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t", "labels": "a, b,"})
    assert api.calls[0][2]["labels"] == ["a", "b"]
    issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t"})
    assert "labels" not in api.calls[1][2]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, []),
        ("bug, bug", ["bug"]),
        (["x {t}", "  ", "x Smell"], ["x Smell"]),
        (("a", 7), ["a", "7"]),
        (42, ["42"]),
        (True, ["True"]),
    ],
)
def test_labels_normalizes_scalars_and_dedupes(raw, expected):
    """YAML scalars (`labels: 42`) do not crash; duplicates are removed as in the pr step."""
    assert issue._labels(raw, {"t": "Smell"}) == expected


def test_create_requires_title(api):
    res = issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "  "})
    assert res["ok"] is False and "title" in res["summary"]
    assert api.calls == []


def test_edit_title_body_state(api):
    res = issue._step_issue(
        {"n": "5"}, {"action": "edit", "repo": "o/r", "number": "{n}", "title": "T", "body": "B", "state": "Closed"}
    )
    assert res["ok"] is True
    assert api.calls == [
        ("PATCH", "https://api.github.com/repos/o/r/issues/5", {"title": "T", "body": "B", "state": "closed"})
    ]


def test_edit_number_falls_back_to_ctx(api):
    issue._step_issue({"issue_number": "9"}, {"action": "edit", "repo": "o/r", "title": "T"})
    assert api.calls[0][1].endswith("/issues/9")


def test_edit_append_keeps_existing_body(api):
    api.responses["GET"] = {"body": "old"}
    issue._step_issue({"issue_number": "3"}, {"action": "edit", "repo": "o/r", "body": "new", "append": True})
    assert api.calls[-1] == ("PATCH", "https://api.github.com/repos/o/r/issues/3", {"body": "old\n\nnew"})


def test_edit_append_to_empty_body(api):
    api.responses["GET"] = {"body": None}
    issue._step_issue({"issue_number": "3"}, {"action": "edit", "repo": "o/r", "body": "new", "append": True})
    assert api.calls[-1][2] == {"body": "new"}


def test_edit_append_marker_is_idempotent(api):
    api.responses["GET"] = {"body": "x <!-- M --> y"}
    step = {"action": "edit", "repo": "o/r", "body": "new", "append": True, "unless_contains": "<!-- M -->"}
    res = issue._step_issue({"issue_number": "3"}, step)
    assert res["ok"] is True and "unverändert" in res["summary"]
    assert [c[0] for c in api.calls] == ["GET"]


def test_edit_validation(api):
    assert issue._step_issue({}, {"action": "edit", "repo": "o/r", "number": "1"})["ok"] is False
    res = issue._step_issue({}, {"action": "edit", "repo": "o/r", "number": "1", "state": "weird"})
    assert res["ok"] is False and "state" in res["summary"]
    assert api.calls == []


def test_label_add_and_remove(api):
    res = issue._step_issue(
        {"issue_number": "7"},
        {"action": "label", "repo": "o/r", "labels": ["ready for development"], "remove_labels": ["needs approval"]},
    )
    assert res["ok"] is True
    base = "https://api.github.com/repos/o/r/issues/7/labels"
    assert api.calls == [
        ("POST", base, {"labels": ["ready for development"]}),
        ("DELETE", base + "/needs%20approval", None),
    ]


def test_label_remove_missing_is_idempotent(api):
    api.errors[("DELETE", "/gone")] = 404
    res = issue._step_issue({"issue_number": "7"}, {"action": "label", "repo": "o/r", "remove_labels": ["gone"]})
    assert res["ok"] is True


def test_label_remove_other_error_fails(api):
    api.errors[("DELETE", "/x")] = 500
    res = issue._step_issue({"issue_number": "7"}, {"action": "label", "repo": "o/r", "remove_labels": ["x"]})
    assert res["ok"] is False and "500" in res["summary"]


def test_label_requires_labels(api):
    res = issue._step_issue({"issue_number": "7"}, {"action": "label", "repo": "o/r"})
    assert res["ok"] is False


def test_close_with_comment(api):
    res = issue._step_issue(
        {"issue_number": "4", "why": "Duplicate"}, {"action": "close", "repo": "o/r", "comment": "{why}"}
    )
    assert res["ok"] is True
    assert api.calls == [
        ("POST", "https://api.github.com/repos/o/r/issues/4/comments", {"body": "Duplicate"}),
        ("PATCH", "https://api.github.com/repos/o/r/issues/4", {"state": "closed"}),
    ]


def test_close_without_comment(api):
    issue._step_issue({"issue_number": "4"}, {"action": "close", "repo": "o/r"})
    assert [c[0] for c in api.calls] == ["PATCH"]


def test_http_error_becomes_failed_result(api):
    api.errors[("PATCH", "/issues/4")] = 403
    res = issue._step_issue({"issue_number": "4"}, {"action": "close", "repo": "o/r"})
    assert res["ok"] is False and "403" in res["summary"] and "boom" in res["summary"]


@pytest.mark.parametrize("code", [401, 403])
def test_rejected_credentials_flow_through_adapter_and_step(monkeypatch, code):
    """ADR 0076 integration edge case, full chain: the GitHub adapter normalizes a
    rejected credential into HostingRefused, and the issue step still returns a
    classified ``environment`` failure with the host's diagnostic detail — it must
    not crash with the port error (regression of the lost #241 fix round)."""

    def _reject(method, url, token, payload=None, accept=None):
        raise http_error(code, url, "err", body=b"boom")

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok-dev")
    monkeypatch.setattr(gitops, "_gh_api", _reject)
    res = issue._step_issue({"issue_number": "4"}, {"action": "close", "repo": "o/r"})
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert f"HTTP {code}" in res["summary"] and "boom" in res["summary"]


def test_invalid_inputs(api):
    assert issue._step_issue({}, {"action": "delete", "repo": "o/r"})["ok"] is False
    assert issue._step_issue({}, {"action": "close", "repo": "o/r"})["ok"] is False  # number missing
    with pytest.raises(ValueError):
        issue._step_issue({}, {"action": "create", "title": "t"})


def test_only_if_and_skip_if_empty(api):
    step = {"action": "close", "repo": "o/r", "only_if": {"label": "close"}}
    res = issue._step_issue({"issue_number": "1", "label": "other"}, step)
    assert res["ok"] is True and "übersprungen" in res["summary"]
    issue._step_issue({"issue_number": "1", "label": "close"}, step)
    assert len(api.calls) == 1

    api.calls.clear()
    skip = {"action": "create", "repo": "o/r", "title": "t", "skip_if_empty": ["a", "b"]}
    assert "übersprungen" in issue._step_issue({"a": " ", "b": ""}, skip)["summary"]
    assert api.calls == []
    api.responses["POST"] = {"number": 2}
    issue._step_issue({"a": "", "b": "x"}, skip)
    assert len(api.calls) == 1
    assert "übersprungen" in issue._step_issue({}, {**skip, "skip_if_empty": "a"})["summary"]


def test_dispatch_and_token_never_in_result(monkeypatch):
    secret = "ghs_supersecret_token_123"
    seen = {}

    def fake_api(method, url, token, payload=None, accept=None):
        seen["token"] = token
        return {"number": 1, "html_url": "https://gh/1"}

    monkeypatch.setenv("GITHUB_TOKEN", secret)
    monkeypatch.setattr(gitops, "_gh_api", fake_api)
    res = _dispatch_step({}, {"type": "issue", "action": "create", "repo": "o/r", "title": "t"}, lambda m: None)
    assert seen["token"] == secret
    assert secret not in json.dumps(res)


def test_token_redacted_in_run_record(monkeypatch):
    """Even if an error text contained the token, the run record redacts it."""
    secret = "ghs_supersecret_token_123"
    monkeypatch.setattr(secrets, "_env_secrets", [secret])
    record = {"steps": [{"summary": f"issue: boom {secret}", "output": secret}], "vars": {"issue_url": secret}}
    dumped = json.dumps(redact_run_record(record))
    assert secret not in dumped and "[REDACTED]" in dumped


@pytest.mark.parametrize(
    ("project", "loop"),
    [("fabrikant", "refine"), ("fabrikant", "refactor-sweep")],
)
def test_migrated_flows_use_issue_steps_without_gh(project, loop):
    spec = yaml.safe_load((PROJECTS / f"{project}.fabrikant.yaml").read_text())
    loops = spec["loops"]
    steps = loops[loop]["steps"] if isinstance(loops, dict) else next(lp for lp in loops if lp["name"] == loop)["steps"]
    assert any(s["type"] == "issue" for s in steps)
    assert not [s for s in steps if s["type"] == "shell" and "gh " in s.get("cmd", "")]
    for s in steps:
        if s["type"] == "issue":
            assert s["action"] in issue.ACTIONS


def test_sweep_prompt_has_no_gh_calls():
    text = (PROJECTS.parent / "prompts" / "fabrikant-refactor-sweep.prompt.md").read_text()
    assert "gh issue" not in text


# ---------------------------------------------------------------- list / block (ADR 0031)
class _RoutedApi:
    """Fake for gitops._gh_api with responses per (method, URL substring); first match wins."""

    def __init__(self, routes: list[tuple[str, str, object]]):
        self.routes = routes
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method, url, token, payload=None, accept=None):
        self.calls.append((method, url, payload))
        for m, part, res in self.routes:
            if m == method and part in url:
                if isinstance(res, int):
                    raise http_error(res, url, "err", body=b"boom")
                return res(url) if callable(res) else res
        return _DEFAULT_ISSUE


@pytest.fixture
def routed(monkeypatch):
    def _install(routes, blocked_by=(), deps=None):
        """`blocked_by`: blockers of every issue; `deps`: {(number, kind): [numbers]} (priority)."""
        fake = _RoutedApi(routes)
        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok-dev")
        monkeypatch.setattr(gitops, "_gh_api", fake)

        def _deps(repo, n, tok, kind="blocked_by"):
            nums = (deps or {}).get((int(n), kind), blocked_by if kind == "blocked_by" else ())
            return [{"number": b} for b in nums]

        monkeypatch.setattr(gitops, "_gh_dependencies", _deps)
        return fake

    return _install


def _gh_issue(num, **extra):
    return {"number": num, "id": 1000 + num, "title": f"T{num}", "state": "open", **extra}


def test_list_emits_lines_without_prs_and_self(routed):
    items = [
        _gh_issue(1, labels=[{"name": "p1"}, {"name": "fabrikant"}], body="Line 1\n\n  Line 2"),
        _gh_issue(2, pull_request={}),
        _gh_issue(7),  # own issue
        _gh_issue(3, body=None),
    ]
    api = routed([("GET", "/issues?", items)])
    ctx = {"issue_number": "7"}
    res = issue._step_issue(ctx, {"action": "list", "repo": "o/r", "labels": ["fabrikant"], "emit": "open_issues"})
    assert res["ok"] is True and "2 Issues (open) → open_issues" in res["summary"]
    assert ctx["open_issues"] == "#1 [p1, fabrikant] T1 — Line 1 Line 2\n#3 T3"
    url = api.calls[0][1]
    assert "state=open" in url and "labels=fabrikant" in url and "sort=updated" in url and "page=1" in url


def test_list_truncates_body_and_respects_limit(routed):
    items = [_gh_issue(n, body="x" * 500) for n in range(1, 6)]
    routed([("GET", "/issues?", items)])
    ctx: dict = {}
    issue._step_issue(ctx, {"action": "list", "repo": "o/r", "state": "closed", "limit": 2})
    lines = ctx["issues"].splitlines()  # default variable
    assert len(lines) == 2
    assert lines[0] == "#1 T1 — " + "x" * issue.LIST_BODY_CHARS


def test_list_paginates_until_short_page(routed):
    per = issue._PER_PAGE

    def page(url):
        p = int(url.split("&page=")[1].split("&")[0])
        start = (p - 1) * per
        return [_gh_issue(n) for n in range(start + 1, start + 1 + (per if p == 1 else 3))]

    api = routed([("GET", "/issues?", page)])
    ctx: dict = {}
    issue._step_issue(ctx, {"action": "list", "repo": "o/r", "limit": 500})
    assert len(ctx["issues"].splitlines()) == per + 3
    assert len(api.calls) == 2


def test_list_invalid_state(routed):
    api = routed([])
    res = issue._step_issue({}, {"action": "list", "repo": "o/r", "state": "all"})
    assert res["ok"] is False and "state" in res["summary"]
    assert api.calls == []


def test_refs_parsing_ignores_noise_self_and_duplicates():
    assert issue._refs("#12, 14 #12; Phase-2 (#15) #7", own="7") == [12, 14]
    assert issue._refs("", own="7") == []


def test_block_cap_keeps_prerequisite(routed):
    refs = ", ".join(f"#{n}" for n in range(10, 10 + issue.MAX_BLOCKERS + 1))
    api = routed([("GET", "/issues/", lambda url: _gh_issue(int(url.rsplit("/", 1)[1])))])
    step = {"action": "block", "repo": "o/r", "blocked_by": refs, "prerequisite": "#50"}
    res = issue._step_issue({"issue_number": "7"}, step)
    posted = [c[2]["issue_id"] for c in api.calls if c[0] == "POST"]
    assert len(posted) == issue.MAX_BLOCKERS + 1 and 1050 in posted
    assert f"#{10 + issue.MAX_BLOCKERS} (über Limit" in res["summary"]


def test_block_links_open_issues_and_skips_invalid(routed):
    api = routed(
        [
            ("GET", "/issues/12", _gh_issue(12)),
            ("GET", "/issues/13", _gh_issue(13, state="closed")),
            ("GET", "/issues/14", _gh_issue(14, pull_request={})),
            ("GET", "/issues/99", 404),
        ]
    )
    ctx = {"issue_number": "7", "blocked_by": "#12, #13, #14, #99, #7"}
    res = issue._step_issue(ctx, {"action": "block", "repo": "o/r", "blocked_by": "{blocked_by}"})
    assert res["ok"] is True
    posts = [c for c in api.calls if c[0] == "POST"]
    assert posts == [("POST", "https://api.github.com/repos/o/r/issues/7/dependencies/blocked_by", {"issue_id": 1012})]
    assert ctx["blockers"] == "#12"
    assert "#13 (closed)" in res["summary"] and "#14 (PR)" in res["summary"]
    assert "#99 (nicht gefunden)" in res["summary"]


def test_block_is_idempotent_for_existing_blockers(routed):
    api = routed([], blocked_by=[12])
    ctx = {"issue_number": "7"}
    res = issue._step_issue(ctx, {"action": "block", "repo": "o/r", "blocked_by": "#12"})
    assert res["ok"] is True and ctx["blockers"] == "#12"
    assert api.calls == []


def test_block_caps_number_of_blockers(routed):
    refs = ", ".join(f"#{n}" for n in range(10, 10 + issue.MAX_BLOCKERS + 2))
    api = routed([("GET", "/issues/", lambda url: _gh_issue(int(url.rsplit("/", 1)[1])))])
    res = issue._step_issue({"issue_number": "7"}, {"action": "block", "repo": "o/r", "blocked_by": refs})
    assert len([c for c in api.calls if c[0] == "POST"]) == issue.MAX_BLOCKERS
    assert "über Limit" in res["summary"]


def test_block_without_refs_is_noop(routed):
    api = routed([])
    res = issue._step_issue({"issue_number": "7"}, {"action": "block", "repo": "o/r", "blocked_by": "none"})
    assert res["ok"] is True and "keine Blocker" in res["summary"]
    assert api.calls == []


def test_block_api_error_fails_closed(routed):
    """e.g. 422 (cycle) → step fails, the refine run does not label."""
    routed([("GET", "/issues/12", _gh_issue(12)), ("POST", "/dependencies/blocked_by", 422)])
    res = issue._step_issue({"issue_number": "7"}, {"action": "block", "repo": "o/r", "blocked_by": "#12"})
    assert res["ok"] is False and "HTTP 422" in res["summary"]


def test_block_lookup_error_other_than_404_fails(routed):
    routed([("GET", "/issues/12", 500)])
    res = issue._step_issue({"issue_number": "7"}, {"action": "block", "repo": "o/r", "blocked_by": "#12"})
    assert res["ok"] is False and "HTTP 500" in res["summary"]


def test_block_requires_number(routed):
    res = issue._step_issue({}, {"action": "block", "repo": "o/r", "blocked_by": "#12"})
    assert res["ok"] is False and "number" in res["summary"]


def test_close_state_reason(routed):
    api = routed([])
    res = issue._step_issue(
        {"issue_number": "4", "k": "Not_Planned"}, {"action": "close", "repo": "o/r", "state_reason": "{k}"}
    )
    assert res["ok"] is True and "(not_planned)" in res["summary"]
    assert api.calls == [
        ("PATCH", "https://api.github.com/repos/o/r/issues/4", {"state": "closed", "state_reason": "not_planned"})
    ]


def test_close_empty_state_reason_uses_github_default(routed):
    api = routed([])
    issue._step_issue({"issue_number": "4", "k": ""}, {"action": "close", "repo": "o/r", "state_reason": "{k}"})
    assert api.calls[-1][2] == {"state": "closed"}


def test_close_invalid_state_reason(routed):
    api = routed([])
    res = issue._step_issue({"issue_number": "4"}, {"action": "close", "repo": "o/r", "state_reason": "wontfix"})
    assert res["ok"] is False and "state_reason" in res["summary"]
    assert api.calls == []


def test_close_duplicate_moves_dependents_to_original(routed):
    """#4 is a duplicate of #12: #20 (blocked by #4) becomes blocked by #12, #21 already had #12."""
    api = routed(
        [("GET", "/issues/12", _gh_issue(12)), ("GET", "/issues/4", _gh_issue(4))],
        deps={(4, "blocking"): [20, 21], (21, "blocked_by"): [12, 4]},
    )
    ctx = {"issue_number": "4", "dup": "#12", "k": "duplicate"}
    step = {"action": "close", "repo": "o/r", "comment": "Duplicate", "state_reason": "{k}", "duplicate_of": "{dup}"}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True and "umgehängt auf #12: #20, #21" in res["summary"]
    writes = [(m, u.removeprefix("https://api.github.com/repos/o/r/issues/"), p) for m, u, p in api.calls if m != "GET"]
    assert writes == [
        ("POST", "20/dependencies/blocked_by", {"issue_id": 1012}),
        ("DELETE", "20/dependencies/blocked_by/1004", None),
        ("DELETE", "21/dependencies/blocked_by/1004", None),  # #12 already existed → only unlink
        ("POST", "4/comments", {"body": "Duplicate"}),
        ("PATCH", "4", {"state": "closed", "state_reason": "duplicate", "duplicate_issue_id": 1012}),
    ]


def test_close_duplicate_unlinks_original_blocked_by_duplicate(routed):
    """If the original hung on the duplicate itself, only the relation is dissolved (no self-block)."""
    api = routed(
        [("GET", "/issues/12", _gh_issue(12)), ("GET", "/issues/4", _gh_issue(4))], deps={(4, "blocking"): [12]}
    )
    res = issue._step_issue({"issue_number": "4"}, {"action": "close", "repo": "o/r", "duplicate_of": "12"})
    assert res["ok"] is True and "umgehängt" not in res["summary"]
    assert [(m, u.rsplit("issues/", 1)[1]) for m, u, _ in api.calls if m in ("POST", "DELETE")] == [
        ("DELETE", "12/dependencies/blocked_by/1004")
    ]


def test_close_duplicate_of_pr_fails_before_closing(routed):
    api = routed([("GET", "/issues/12", _gh_issue(12, pull_request={}))])
    res = issue._step_issue({"issue_number": "4"}, {"action": "close", "repo": "o/r", "duplicate_of": "#12"})
    assert res["ok"] is False and "PR" in res["summary"]
    assert [c[0] for c in api.calls] == ["GET"]


def test_close_duplicate_transfer_error_keeps_issue_open(routed):
    """Re-linking fails → no close (otherwise dependents would hang on the duplicate)."""
    api = routed(
        [("GET", "/issues/12", _gh_issue(12)), ("GET", "/issues/4", _gh_issue(4)), ("POST", "/dependencies/", 422)],
        deps={(4, "blocking"): [20]},
    )
    res = issue._step_issue({"issue_number": "4"}, {"action": "close", "repo": "o/r", "duplicate_of": "#12"})
    assert res["ok"] is False and "HTTP 422" in res["summary"]
    assert "PATCH" not in [c[0] for c in api.calls]


def test_create_emit_keeps_issue_number(routed):
    api = routed([("POST", "/issues", {"number": 50, "html_url": "u"})])
    ctx = {"issue_number": "7"}
    issue._step_issue(ctx, {"action": "create", "repo": "o/r", "title": "t", "emit": "prerequisite_number"})
    assert ctx == {"issue_number": "7", "prerequisite_number": "50", "created_issues": "o/r#50"}
    assert [c[0] for c in api.calls] == ["POST"]


def test_create_inherit_labels_is_a_whitelist(routed):
    """Only listed labels carry over — status labels like 'ready for development' never."""
    src = _gh_issue(7, labels=[{"name": "p1"}, {"name": "ready for development"}, {"name": "fabrikant"}])
    api = routed([("GET", "/issues/7", src), ("POST", "/issues", {"number": 50})])
    step = {"action": "create", "repo": "o/r", "title": "t", "labels": ["fabrikant"], "inherit_labels": ["p0", "p1"]}
    issue._step_issue({"issue_number": "7"}, step)
    assert api.calls[-1][2]["labels"] == ["fabrikant", "p1"]


def test_create_inherit_labels_without_source_issue(routed):
    api = routed([("POST", "/issues", {"number": 50})])
    issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t", "inherit_labels": ["p1"]})
    assert [c[0] for c in api.calls] == ["POST"] and "labels" not in api.calls[0][2]


def test_failure_kind_static_vs_substituted(api):
    """Only the static spec `action` is a configuration error; values from context → unknown."""
    assert issue._step_issue({}, {"action": "frobnicate", "repo": "o/r"})["failure_kind"] == "environment"
    assert issue._step_issue({}, {"action": "edit", "repo": "o/r", "number": "{n}"})["failure_kind"] == "unknown"
    assert (
        issue._step_issue({"t": " "}, {"action": "create", "repo": "o/r", "title": "{t}"})["failure_kind"] == "unknown"
    )


# ---------------------------------------------------------------- pull/merge requests (`number: "{pr_number}"`)


def test_pull_request_on_github_uses_the_issue_calls(api):
    """GitHub numbers pull requests like issues: labelling and closing PR #7 are the issue calls."""
    step = {"repo": "o/r", "number": "{pr_number}"}
    issue._step_issue({"pr_number": "7"}, step | {"action": "label", "labels": ["x"]})
    issue._step_issue({"pr_number": "7"}, step | {"action": "close", "comment": "bye"})

    assert [(m, url.removeprefix("https://api.github.com/repos/o/r")) for m, url, _ in api.calls] == [
        ("POST", "/issues/7/labels"),
        ("POST", "/issues/7/comments"),
        ("PATCH", "/issues/7"),
    ]


def _gitlab(monkeypatch, responses=None):
    from fabrikant.hosting.gitlab import GitLabProvider

    calls: list[tuple[str, str, dict | None]] = []

    def fake_request(self, method, path, payload=None, **kw):
        calls.append((method, path.removeprefix("/projects/o%2Fr"), payload))
        return (responses or {}).get((method, path.removeprefix("/projects/o%2Fr")), {"iid": 7, "labels": ["old"]})

    monkeypatch.setattr(GitLabProvider, "_request", fake_request)
    monkeypatch.setattr(issue, "get_provider", lambda repo: GitLabProvider())
    return calls


def test_pull_request_on_gitlab_addresses_the_merge_request(monkeypatch):
    calls = _gitlab(monkeypatch)
    step = {"repo": "o/r", "number": "{pr_number}"}
    ctx = {"pr_number": "7", "issue_number": "7"}

    assert issue._step_issue(ctx, step | {"action": "label", "labels": ["x"], "remove_labels": ["old"]})["ok"]
    assert issue._step_issue(ctx, step | {"action": "close", "comment": "bye"})["ok"]
    assert issue._step_issue(ctx, step | {"action": "edit", "body": "more", "append": True})["ok"]

    assert all("/merge_requests/7" in path for _, path, _ in calls), calls
    assert ("POST", "/merge_requests/7/notes", {"body": "bye"}) in calls
    assert ("PUT", "/merge_requests/7", {"state_event": "close"}) in calls
    assert ("PUT", "/merge_requests/7", {"remove_labels": "old"}) in calls


def test_issue_number_on_gitlab_stays_the_issue(monkeypatch):
    calls = _gitlab(monkeypatch)

    issue._step_issue({"pr_number": "7", "issue_number": "7"}, {"repo": "o/r", "action": "label", "labels": ["x"]})

    assert calls == [("PUT", "/issues/7", {"add_labels": "x"})]


# ---------------------------------------------------------------- create_from_file (#734)


class _FileApi:
    """Stateful fake GitHub API for create_from_file (issues, sub-issues, dependencies)."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.issues: dict[int, dict] = {}
        self.by_id: dict[int, int] = {}
        self.sub_issues: dict[int, set[int]] = {}
        self.sub_calls: list[tuple[int, int]] = []
        self.deps: dict[int, list[int]] = {}
        self.dep_calls: list[tuple[int, int]] = []
        self.next_number = 101
        self.reject_duplicate_sub = False
        self.fail_create_before: int | None = None
        self.fail_sub_for: set[int] = set()
        self.create_without_id = False
        self.store_without_id = False

    def add_issue(self, number: int, **extra) -> dict:
        raw = {
            "number": number,
            "id": 1000 + number,
            "title": f"T{number}",
            "body": "",
            "state": "open",
            "html_url": f"https://gh/o/r/issues/{number}",
            "labels": [],
            **extra,
        }
        self.issues[number] = raw
        self.by_id[int(raw["id"])] = number
        return raw

    def __call__(self, method, url, token, payload=None, accept=None):
        assert token == "tok-dev"
        self.calls.append((method, url, payload))
        data = payload or {}
        path = url.split("/repos/o/r", 1)[1]
        if method == "GET" and path.startswith("/issues?"):
            return list(self.issues.values())
        if method == "GET" and "/dependencies/blocked_by" in path:
            number = int(path.split("/issues/")[1].split("/")[0])
            return [self.issues[b] for b in self.deps.get(number, []) if b in self.issues]
        if method == "POST" and path.endswith("/dependencies/blocked_by"):
            number = int(path.split("/issues/")[1].split("/")[0])
            blocker = self.by_id[int(data["issue_id"])]
            self.dep_calls.append((number, blocker))
            self.deps.setdefault(number, []).append(blocker)
            return {}
        if method == "POST" and path.endswith("/sub_issues"):
            parent = int(path.split("/issues/")[1].split("/")[0])
            child = self.by_id[int(data["sub_issue_id"])]
            self.sub_calls.append((parent, child))
            if self.fail_sub_for and child in self.fail_sub_for:
                self.fail_sub_for.remove(child)
                raise http_error(500, url, "err", body=b"boom")
            linked = self.sub_issues.setdefault(parent, set())
            if child in linked and self.reject_duplicate_sub:
                raise http_error(422, url, "err", body=b"already")
            linked.add(child)
            return {}
        match = re.fullmatch(r"/issues/(\d+)", path)
        if match:
            number = int(match.group(1))
            if number not in self.issues:
                raise http_error(404, url, "not found", body=b"missing")
            raw = self.issues[number]
            if method == "GET":
                return raw
            if method == "PATCH":
                for key in ("title", "body", "state"):
                    if key in data:
                        raw[key] = data[key]
                if "milestone" in data:
                    raw["milestone"] = {"number": data["milestone"]} if data["milestone"] is not None else None
                return raw
        if method == "POST" and path == "/issues":
            if self.fail_create_before is not None:
                self.fail_create_before -= 1
                if self.fail_create_before < 0:
                    raise http_error(500, url, "err", body=b"boom")
            number = self.next_number
            self.next_number += 1
            milestone = data.get("milestone")
            raw = self.add_issue(
                number,
                title=data["title"],
                body=data["body"],
                labels=[{"name": lbl} for lbl in data.get("labels", [])],
                milestone={"number": milestone} if milestone is not None else None,
            )
            if self.store_without_id:
                raw["id"] = None
            if self.create_without_id:
                return {**raw, "id": None}
            return raw
        raise AssertionError(f"unexpected call {method} {url} {payload}")


@pytest.fixture
def file_api(monkeypatch):
    fake = _FileApi()
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok-dev")
    monkeypatch.setattr(gitops, "_gh_api", fake)
    return fake


def _write(tmp_path: Path, entries: object, name: str = "issues.json") -> None:
    (tmp_path / name).write_text(json.dumps(entries), encoding="utf-8")


def test_create_from_file_creates_sub_issues_milestone_and_blocks(file_api, tmp_path):
    file_api.add_issue(10, milestone={"number": 7})
    _write(
        tmp_path,
        [
            {"title": "first", "body": "b1", "labels": ["a", "a"]},
            {"title": "second", "body": None, "depends_on": [0]},
            {"title": "third", "depends_on": [0]},
        ],
    )
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})

    assert res["ok"] is True
    assert sorted(file_api.issues) == [10, 101, 102, 103]
    assert [file_api.issues[n]["milestone"] for n in (101, 102, 103)] == [{"number": 7}] * 3
    assert file_api.sub_issues[10] == {101, 102, 103}
    assert file_api.deps == {102: [101], 103: [101]}
    assert file_api.dep_calls == [(102, 101), (103, 101)]
    assert [lbl["name"] for lbl in file_api.issues[101]["labels"]] == ["a"]
    for n, idx in ((101, 0), (102, 1), (103, 2)):
        assert f"fabrikant-issue-file parent=10 entry={idx}" in file_api.issues[n]["body"]
    assert ctx["issue_number"] == "10"
    assert ctx["created_issues"] == "o/r#101\no/r#102\no/r#103"
    post_create = [c[2] for c in file_api.calls if c[0] == "POST" and c[1].endswith("/issues")]
    assert post_create[0]["body"].startswith("b1\n\n<!--")
    assert "labels" not in post_create[1] and "milestone" not in post_create


def test_create_from_file_uses_explicit_number_as_parent(file_api, tmp_path):
    file_api.add_issue(10)
    file_api.add_issue(20)
    _write(tmp_path, [{"title": "x"}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "number": "20", "file": "issues.json"})
    assert res["ok"] is True
    assert file_api.sub_issues[20] == {101} and ctx["issue_number"] == "10"


@pytest.mark.parametrize(
    "entries",
    [
        [{"title": "ok", "extra": 1}],
        [{"title": "a"}, {"title": "b", "depends_on": [2]}],
        [{"title": "a", "depends_on": [0]}],
        [{"title": "a"}, {"title": "b", "depends_on": [0, 0]}],
        [{"title": "#not allowed"}],
        [{"title": "   "}],
        [{"body": "no title"}],
        [{"title": 3}],
        [{"title": "a", "body": 3}],
        [{"title": "a", "labels": "x"}],
        [{"title": "a", "labels": [""]}],
        [{"title": "a", "depends_on": "x"}],
        [{"title": "a", "depends_on": [True]}],
        [{"title": "a", "depends_on": ["12"]}],
        [{"title": "a", "depends_on": ["#0"]}],
        [{"title": "a", "depends_on": [-1]}],
        ["not an object"],
    ],
)
def test_create_from_file_invalid_entries_fail_without_creating(file_api, tmp_path, entries):
    file_api.add_issue(10)
    _write(tmp_path, entries)
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert file_api.issues.keys() == {10}


@pytest.mark.parametrize(
    "content",
    [
        b"{bad json",
        b'{"a": 1}',
        b"\xff\xfe",
    ],
)
def test_create_from_file_invalid_file_content_fails(file_api, tmp_path, content):
    file_api.add_issue(10)
    (tmp_path / "issues.json").write_bytes(content)
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert file_api.issues.keys() == {10}


@pytest.mark.parametrize(
    ("field", "limit", "value"),
    [
        ("FILE_MAX_BYTES", 20, [{"title": "x" * 100}]),
        ("FILE_MAX_ENTRIES", 1, [{"title": "a"}, {"title": "b"}]),
        ("FILE_TITLE_MAX_CHARS", 3, [{"title": "abcd"}]),
        ("FILE_BODY_MAX_CHARS", 3, [{"title": "a", "body": "abcd"}]),
    ],
)
def test_create_from_file_limits(monkeypatch, file_api, tmp_path, field, limit, value):
    monkeypatch.setattr(issue, field, limit)
    file_api.add_issue(10)
    _write(tmp_path, value)
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert file_api.issues.keys() == {10}


def test_create_from_file_path_and_read_errors(monkeypatch, file_api, tmp_path):
    file_api.add_issue(10)
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    base = {"action": "create_from_file", "repo": "o/r"}
    for file_value in ("", "/etc/passwd", "../outside.json", "missing.json"):
        res = issue._step_issue(ctx, base | {"file": file_value})
        assert res["ok"] is False and res["failure_kind"] == "outcome"
    (tmp_path / "dir").mkdir()
    res = issue._step_issue(ctx, base | {"file": "dir"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    # size check after read catches a file that grew between stat and read
    target = tmp_path / "big.json"
    target.write_text('[{"title": "a"}]')
    real_read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"x" * 100 if self == target else real_read(self))
    monkeypatch.setattr(issue, "FILE_MAX_BYTES", 50)
    res = issue._step_issue(ctx, base | {"file": "big.json"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"


def test_create_from_file_existing_dependency_links(file_api, tmp_path):
    file_api.add_issue(10, milestone={"number": 7})
    file_api.add_issue(50, state="open")
    _write(tmp_path, [{"title": "x", "depends_on": ["#50"]}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is True
    assert file_api.deps == {101: [50]}


@pytest.mark.parametrize(
    "extra",
    [
        {"state": "closed"},
        {"pull_request": {}},
    ],
)
def test_create_from_file_invalid_existing_dependency(file_api, tmp_path, extra):
    file_api.add_issue(10)
    file_api.add_issue(50, **extra)
    _write(tmp_path, [{"title": "x", "depends_on": ["#50"]}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert file_api.issues.keys() == {10, 50}


def test_create_from_file_missing_existing_dependency_and_other_error(file_api, tmp_path):
    file_api.add_issue(10)
    _write(tmp_path, [{"title": "x", "depends_on": ["#404"]}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    step = {"action": "create_from_file", "repo": "o/r", "file": "issues.json"}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is False and res["failure_kind"] == "outcome" and file_api.issues.keys() == {10}

    # a 500 while validating does not create anything either
    file_api.issues[404] = {"number": 404, "id": 1404, "state": "open"}
    orig = file_api.__call__

    def failing(method, url, token, payload=None, accept=None):
        if url.endswith("/issues/404"):
            raise http_error(500, url, "err", body=b"boom")
        return orig(method, url, token, payload, accept)

    gitops._gh_api = failing
    res = issue._step_issue(ctx, step)
    assert res["ok"] is False and file_api.issues.keys() == {10, 404}


def test_create_from_file_retry_creates_missing_and_completes_links(file_api, tmp_path):
    file_api.add_issue(10, milestone={"number": 7})
    # issue for entry 0 from an earlier partial run, without milestone/sub-issue/dependency link
    file_api.add_issue(
        101,
        body="first\n\n<!-- fabrikant-issue-file parent=10 entry=0 -->",
        milestone=None,
    )
    file_api.next_number = 102
    _write(
        tmp_path,
        [
            {"title": "first"},
            {"title": "second", "depends_on": [0]},
        ],
    )
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is True
    assert file_api.issues.keys() == {10, 101, 102}
    assert file_api.issues[101]["milestone"] == {"number": 7}
    assert file_api.sub_issues[10] == {101, 102}
    assert file_api.deps == {102: [101]}
    assert ctx["created_issues"] == "o/r#101\no/r#102"


def test_create_from_file_retry_already_linked_is_idempotent(file_api, tmp_path):
    file_api.add_issue(10, milestone={"number": 7})
    file_api.add_issue(
        101,
        body="x\n<!-- fabrikant-issue-file parent=10 entry=0 -->",
        milestone={"number": 7},
    )
    file_api.next_number = 102
    file_api.add_issue(50)
    file_api.sub_issues[10] = {101}
    file_api.deps[101] = [50]
    file_api.reject_duplicate_sub = True
    _write(tmp_path, [{"title": "x", "depends_on": ["#50"]}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is True
    assert file_api.issues.keys() == {10, 50, 101}
    assert file_api.dep_calls == []
    assert file_api.sub_calls == [(10, 101)]


def test_create_from_file_partial_and_sub_issue_failure_then_retry(file_api, tmp_path):
    file_api.add_issue(10)
    _write(tmp_path, [{"title": "a"}, {"title": "b", "depends_on": [0]}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    step = {"action": "create_from_file", "repo": "o/r", "file": "issues.json"}
    file_api.fail_sub_for.add(102)
    res = issue._step_issue(ctx, step)
    assert res["ok"] is False and "500" in res["summary"]
    # retry: 102 exists already via marker lookup; sub-issue and dependency links are completed
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True
    assert file_api.issues.keys() == {10, 101, 102}
    assert file_api.sub_issues[10] == {101, 102}
    assert file_api.deps == {102: [101]}


def test_create_from_file_issue_id_fallback_and_missing(file_api, tmp_path):
    file_api.add_issue(10)
    _write(tmp_path, [{"title": "a"}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    step = {"action": "create_from_file", "repo": "o/r", "file": "issues.json"}
    file_api.create_without_id = True
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True  # get_issue fallback supplies the id

    # a missing host id fails cleanly before linking
    file_api.issues.clear()
    file_api.add_issue(10)
    file_api.create_without_id = False
    file_api.store_without_id = True
    file_api.next_number = 201
    res = issue._step_issue(ctx, step)
    assert res["ok"] is False and res["failure_kind"] == "outcome"


def test_find_existing_skips_prs_other_parents_and_paginates():
    from fabrikant.hosting.base import Issue

    def item(body: str, *, pr: bool = False) -> Issue:
        return Issue(number=1, title="", body=body, state="open", labels=[], url="", is_pr=pr)

    pages = [
        [
            item("<!-- fabrikant-issue-file parent=10 entry=0 -->", pr=True),
            item("<!-- fabrikant-issue-file parent=11 entry=0 -->"),
            *[item("no marker") for _ in range(98)],
        ],
        [item("<!-- fabrikant-issue-file parent=10 entry=1 -->")],
    ]

    class StubProvider:
        def __init__(self):
            self.calls: list[int] = []

        def list_issues(self, repo, **kw):
            self.calls.append(kw["page"])
            return pages[kw["page"] - 1]

    provider = StubProvider()
    found = issue._find_existing("o/r", 10, provider)  # type: ignore[arg-type]
    assert list(found) == [1]
    assert provider.calls == [1, 2]


def test_create_from_file_intent_names_file():
    from fabrikant.steps.registry import _issue_intent

    step = {"type": "issue", "action": "create_from_file", "repo": "o/r", "number": "10", "file": "slices.json"}
    out = _issue_intent(step)
    assert "slices.json" in out and "#10" in out


def test_create_from_file_intent_previews_entries(monkeypatch, api, tmp_path):
    """The gate text lists validated titles and dependencies, read locally only."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    from fabrikant.steps.registry import _issue_intent

    _write(
        tmp_path,
        [
            {"title": "first"},
            {"title": "second {issue_number}", "depends_on": [0, "#50"]},
        ],
        name="slices.json",
    )
    step = {"type": "issue", "action": "create_from_file", "repo": "o/r", "number": "10", "file": "slices.json"}
    out = _issue_intent(step, {"issue_number": "42", "workdir": str(tmp_path)})
    assert "slices.json" in out and "#10" in out
    assert "first" in out
    assert "second {issue_number}" in out  # untrusted title is not run-var substituted
    assert "entry 0" in out and "#50" in out
    assert api.calls == []


def test_create_from_file_intent_shows_invalid_file(monkeypatch, api, tmp_path):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    from fabrikant.steps.registry import _issue_intent

    step = {"type": "issue", "action": "create_from_file", "repo": "o/r", "number": "10", "file": "issues.json"}
    ctx: dict[str, object] = {"issue_number": "10", "workdir": str(tmp_path)}
    out = _issue_intent(step, ctx)
    assert "invalid" in out and "issues.json" in out and "Entries" not in out

    _write(tmp_path, [{"title": "ok"}, {"title": "#bad"}])
    out = _issue_intent(step, ctx)
    assert "invalid" in out and "Entries" not in out and "ok" not in out
    assert api.calls == []


def test_create_from_file_intent_caps_long_preview(monkeypatch, api, tmp_path):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    from fabrikant.steps.registry import _issue_intent

    entries = [{"title": f"entry-{i} " + "x" * 240} for i in range(8)]
    _write(tmp_path, entries)
    step = {"type": "issue", "action": "create_from_file", "repo": "o/r", "number": "10", "file": "issues.json"}
    out = _issue_intent(step, {"issue_number": "10", "workdir": str(tmp_path)})
    assert "issues.json" in out and "entry-0" in out
    assert len(out) < 1_800  # leaves room under the step_run `what` limit of 2,000
    assert "entry-7" not in out
    assert api.calls == []


def test_create_from_file_intent_sanitizes_untrusted_titles(monkeypatch, api, tmp_path):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    from fabrikant.secrets import secret_shapes
    from fabrikant.steps.registry import _issue_intent

    _write(
        tmp_path,
        [
            {"title": "rotate leaked sk-1234567890abcdef key"},
            {"title": "x\nissue: https://evil\x1b[31m"},
        ],
    )
    step = {"type": "issue", "action": "create_from_file", "repo": "o/r", "number": "10", "file": "issues.json"}
    out = _issue_intent(step, {"issue_number": "10", "workdir": str(tmp_path)})
    assert "sk-1234567890abcdef" not in out and "[REDACTED]" in out
    assert "x issue: https://evil" in out and "\x1b" not in out and "\nissue:" not in out
    assert secret_shapes(out) == []
    assert api.calls == []


def test_create_from_file_approval_context_previews_without_host_state(monkeypatch, api, tmp_path):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    from fabrikant.engine import _approval_context

    _write(tmp_path, [{"title": "first"}, {"title": "second", "depends_on": [0]}])
    step = {
        "type": "issue",
        "action": "create_from_file",
        "repo": "o/r",
        "number": "10",
        "file": "issues.json",
        "approval": True,
    }
    req = _approval_context(
        {"github": "o/r"},
        "on_issue:#10",
        reason="gate",
        step=step,
        run_ctx={"issue_number": "10", "workdir": str(tmp_path)},
    )
    assert "first" in req.what and "second" in req.what and "entry 0" in req.what
    assert api.calls == []


def test_create_from_file_dependency_without_id_fails_after_create(file_api, tmp_path):
    file_api.add_issue(10)
    file_api.add_issue(50)
    file_api.issues[50]["id"] = None
    _write(tmp_path, [{"title": "x", "depends_on": ["#50"]}])
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/r", "file": "issues.json"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert 101 in file_api.issues


# ---------------------------------------------------------------- create_from_file on GitLab


class _GitLabFileApi:
    """Stateful fake GitLab API for create_from_file (issues, related links, milestones)."""

    def __init__(self, *, links_supported: bool = True):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.issues: dict[int, dict] = {}
        self.links: list[tuple[int, int]] = []
        self.links_supported = links_supported
        self.next_iid = 101
        self.next_id = 1001
        self.fail_create_before: int | None = None

    def add_issue(self, iid: int, **extra) -> dict:
        raw = {
            "iid": iid,
            "id": 1000 + iid,
            "project_id": 42,
            "title": f"T{iid}",
            "description": "",
            "state": "opened",
            "labels": [],
            "web_url": f"https://gl/o/n/-/issues/{iid}",
            "milestone": None,
            **extra,
        }
        self.issues[iid] = raw
        return raw

    def __call__(self, method, path, payload=None, *, raw=False):
        self.calls.append((method, path, payload))
        data = payload or {}
        path_only, _, query = path.partition("?")
        if method == "GET" and path_only == "/projects/o%2Fn/issues":
            return list(self.issues.values())
        if method == "GET" and path_only.startswith("/projects/o%2Fn/issues/"):
            iid = int(path_only.rsplit("/", 1)[1])
            if iid not in self.issues:
                raise http_error(404, path, "missing", body=b"missing")
            return self.issues[iid]
        if method == "POST" and path_only == "/projects/o%2Fn/issues":
            if self.fail_create_before is not None:
                self.fail_create_before -= 1
                if self.fail_create_before < 0:
                    self.fail_create_before = None
                    raise http_error(500, path, "boom", body=b"boom")
            iid = self.next_iid
            self.next_iid += 1
            mid = data.get("milestone_id")
            raw = self.add_issue(
                iid,
                id=self.next_id,
                title=data["title"],
                description=data.get("description", ""),
                labels=data.get("labels", "").split(",") if data.get("labels") else [],
                milestone={"id": mid} if mid is not None else None,
            )
            self.next_id += 1
            return raw
        if method == "PUT" and path_only.startswith("/projects/o%2Fn/issues/"):
            iid = int(path_only.rsplit("/", 1)[1])
            raw = self.issues[iid]
            if "description" in data:
                raw["description"] = data["description"]
            if "milestone_id" in data:
                mid = data["milestone_id"]
                raw["milestone"] = {"id": mid} if mid else None
            return raw
        if method == "POST" and path_only.endswith("/links"):
            if not self.links_supported:
                raise http_error(405, path, "unsupported", body=b"no links")
            parent = int(path_only.split("/issues/")[1].split("/")[0])
            child = int(data["target_issue_iid"])
            if (parent, child) in self.links:
                raise http_error(409, path, "already linked", body=b"exists")
            self.links.append((parent, child))
            return {}
        raise AssertionError(f"unexpected GitLab call {method} {path} {payload}")


def _gitlab_file_api(monkeypatch, **kw):
    from fabrikant.hosting.gitlab import GitLabProvider

    fake = _GitLabFileApi(**kw)
    monkeypatch.setattr(
        GitLabProvider,
        "_request",
        lambda self, method, path, payload=None, *, raw=False: fake(method, path, payload, raw=raw),
    )
    monkeypatch.setattr(issue, "get_provider", lambda repo: GitLabProvider())
    return fake


def test_create_from_file_gitlab_links_related_milestone_and_blocks(monkeypatch, tmp_path):
    fake = _gitlab_file_api(monkeypatch)
    fake.add_issue(10, milestone={"id": 7})
    fake.add_issue(50, state="opened")
    _write(
        tmp_path,
        [
            {"title": "first", "body": "b1"},
            {"title": "second", "depends_on": [0, "#50"]},
        ],
    )
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/n", "file": "issues.json"})
    assert res["ok"] is True
    assert sorted(fake.issues) == [10, 50, 101, 102]
    assert fake.issues[101]["milestone"] == {"id": 7}
    assert fake.issues[102]["milestone"] == {"id": 7}
    assert fake.links == [(10, 101), (10, 102)]
    assert fake.issues[102]["description"].count("Blocked by #101") == 1
    assert fake.issues[102]["description"].count("Blocked by #50") == 1
    assert "Part of #10" not in fake.issues[101]["description"]
    assert ctx["created_issues"] == "o/n#101\no/n#102"


def test_create_from_file_gitlab_body_fallback_without_links(monkeypatch, tmp_path):
    fake = _gitlab_file_api(monkeypatch, links_supported=False)
    fake.add_issue(10, milestone={"id": 7})
    fake.add_issue(50, state="opened")
    _write(
        tmp_path,
        [
            {"title": "first", "body": "b1"},
            {"title": "second", "depends_on": [0, "#50"]},
        ],
    )
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    res = issue._step_issue(ctx, {"action": "create_from_file", "repo": "o/n", "file": "issues.json"})
    assert res["ok"] is True
    assert sorted(fake.issues) == [10, 50, 101, 102]
    assert "Part of #10" in fake.issues[101]["description"]
    assert "Part of #10" in fake.issues[102]["description"]
    assert "Blocked by #101" in fake.issues[102]["description"]
    assert "Blocked by #50" in fake.issues[102]["description"]
    assert all("fabrikant-issue-file" in fake.issues[n]["description"] for n in (101, 102))
    assert fake.links == []


def test_create_from_file_gitlab_retry_completes_links_and_body_without_duplicates(monkeypatch, tmp_path):
    fake = _gitlab_file_api(monkeypatch, links_supported=False)
    fake.add_issue(10, milestone={"id": 7})
    fake.add_issue(
        101,
        description="first\n\n<!-- fabrikant-issue-file parent=10 entry=0 -->",
        milestone=None,
    )
    fake.add_issue(50, state="opened")
    fake.next_iid = 102
    _write(
        tmp_path,
        [
            {"title": "first"},
            {"title": "second", "depends_on": [0, "#50"]},
        ],
    )
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    step = {"action": "create_from_file", "repo": "o/n", "file": "issues.json"}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True
    assert sorted(fake.issues) == [10, 50, 101, 102]
    assert fake.issues[101]["milestone"] == {"id": 7}
    assert "Part of #10" in fake.issues[101]["description"]
    assert "Part of #10" in fake.issues[102]["description"]
    assert "Blocked by #101" in fake.issues[102]["description"]
    assert "Blocked by #50" in fake.issues[102]["description"]
    # retry is idempotent: no duplicate links or body lines
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True
    assert sorted(fake.issues) == [10, 50, 101, 102]
    for n in (101, 102):
        assert fake.issues[n]["description"].count("Part of #10") == 1
    assert fake.issues[102]["description"].count("Blocked by #101") == 1
    assert fake.issues[102]["description"].count("Blocked by #50") == 1


def test_create_from_file_gitlab_partial_failure_then_retry_supported(monkeypatch, tmp_path):
    fake = _gitlab_file_api(monkeypatch)
    fake.add_issue(10, milestone={"id": 7})
    _write(tmp_path, [{"title": "a"}, {"title": "b", "depends_on": [0]}])
    fake.fail_create_before = 1
    ctx = {"issue_number": "10", "workdir": str(tmp_path)}
    step = {"action": "create_from_file", "repo": "o/n", "file": "issues.json"}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is False and "500" in res["summary"]
    assert sorted(fake.issues) == [10, 101]
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True
    assert sorted(fake.issues) == [10, 101, 102]
    assert fake.links == [(10, 101), (10, 102)]
    assert "Blocked by #101" in fake.issues[102]["description"]


# ---------------------------------------------------------------- create dedup_key (#82)
def _dedup_marker_for(key: str) -> str:
    return issue._dedup_marker(key)


def test_create_without_dedup_key_does_not_lookup_or_login(routed):
    api = routed([("POST", "/issues", {"number": 50, "html_url": "u"})])
    for key in (None, "", "   "):
        step = {"action": "create", "repo": "o/r", "title": "t"}
        if key is not None:
            step["dedup_key"] = key
        ctx: dict = {}
        res = issue._step_issue(ctx, step)
        assert res["ok"] is True
    assert [c[0] for c in api.calls] == ["POST", "POST", "POST"]


def test_create_with_dedup_key_marks_new_issue_with_encoded_key(routed):
    api = routed([("GET", "/user", {"login": "alice"}), ("GET", "/issues?", []), ("POST", "/issues", {"number": 50})])
    ctx = {"k": "a b --> <!-- c"}
    step = {"action": "create", "repo": "o/r", "title": "t", "body": "b", "dedup_key": "{k}"}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True and ctx["issue_number"] == "50"
    body = [c[2]["body"] for c in api.calls if c[0] == "POST"][0]
    marker = _dedup_marker_for("a b --> <!-- c")
    assert body == f"b\n\n{marker}"
    assert "-->" not in marker[:-3] and "a b" not in body
    assert _dedup_marker_for("a b --> <!-- c") != _dedup_marker_for("a b --> <!-- c ")
    assert marker not in _dedup_marker_for("a b")


def test_create_with_dedup_key_comments_existing_issue_without_changes(routed):
    key = "finding<42>"
    marker = _dedup_marker_for(key)
    old = _gh_issue(
        9,
        body=f"old\n\n{marker}",
        html_url="https://gh/o/r/issues/9",
        user={"login": "alice"},
        labels=[{"name": "keep"}],
    )
    api = routed(
        [
            ("GET", "/user", {"login": "Alice"}),
            ("GET", "/issues?", [old]),
            ("POST", "/comments", {"id": 1}),
            ("POST", "/issues", {"number": 99}),
        ]
    )
    ctx = {"key": key}
    step = {"action": "create", "repo": "o/r", "title": "new title", "body": "new body", "dedup_key": "{key}"}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True and "9" in res["summary"]
    assert ctx["issue_number"] == "9" and ctx["issue_url"] == "https://gh/o/r/issues/9"
    assert "created_issues" not in ctx
    comments = [c for c in api.calls if c[0] == "POST" and "/comments" in c[1]]
    assert comments == [
        ("POST", "https://api.github.com/repos/o/r/issues/9/comments", {"body": "new title\n\nnew body"})
    ]
    assert not [c for c in api.calls if c[0] == "POST" and c[1].endswith("/issues")]
    assert "PATCH" not in [c[0] for c in api.calls]
    list_call = next(c for c in api.calls if c[0] == "GET" and "/issues?" in c[1])
    assert "state=open" in list_call[1] and "sort=updated" in list_call[1] and "direction=desc" in list_call[1]


def test_create_with_dedup_key_emits_custom_variable_on_match(routed):
    marker = _dedup_marker_for("k")
    old = _gh_issue(9, body=marker, user={"login": "alice"})
    routed(
        [
            ("GET", "/user", {"login": "alice"}),
            ("GET", "/issues?", [old]),
            ("POST", "/comments", {"id": 1}),
        ]
    )
    ctx = {"issue_number": "7", "emit": "found"}
    step = {"action": "create", "repo": "o/r", "title": "t", "emit": "found", "dedup_key": "k"}
    res = issue._step_issue(ctx, step)
    assert res["ok"] is True
    assert ctx == {"issue_number": "7", "emit": "found", "found": "9"}
    assert "issue_url" not in ctx


def test_create_dedup_ignores_other_author_pr_closed_and_different_key(routed):
    marker = _dedup_marker_for("k")
    other_author = _gh_issue(1, body=marker, user={"login": "bob"})
    pull_request = _gh_issue(2, body=marker, user={"login": "alice"}, pull_request={})
    closed = _gh_issue(3, body=marker, user={"login": "alice"}, state="closed")
    other_key = _gh_issue(4, body=_dedup_marker_for("other"), user={"login": "alice"})
    api = routed(
        [
            ("GET", "/user", {"login": "alice"}),
            ("GET", "/issues?", [other_author, pull_request, closed, other_key]),
            ("POST", "/issues", {"number": 50}),
        ]
    )
    ctx: dict = {}
    res = issue._step_issue(ctx, {"action": "create", "repo": "o/r", "title": "t", "dedup_key": "k"})
    assert res["ok"] is True and ctx["issue_number"] == "50"
    assert len([c for c in api.calls if c[0] == "POST" and c[1].endswith("/issues")]) == 1
    assert not [c for c in api.calls if "/comments" in c[1]]


def test_create_dedup_comments_most_recently_updated_match(routed):
    marker = _dedup_marker_for("k")
    newer = _gh_issue(12, body=marker, user={"login": "alice"})
    older = _gh_issue(11, body=marker, user={"login": "alice"})
    api = routed(
        [
            ("GET", "/user", {"login": "alice"}),
            ("GET", "/issues?", [newer, older]),
            ("POST", "/comments", {"id": 1}),
        ]
    )
    ctx: dict = {}
    issue._step_issue(ctx, {"action": "create", "repo": "o/r", "title": "t", "dedup_key": "k"})
    assert ctx["issue_number"] == "12"
    assert [c for c in api.calls if "/comments" in c[1]][0][1].endswith("/issues/12/comments")


@pytest.mark.parametrize("dedup_key", [None, "k"])
def test_create_removes_quoted_dedup_markers_from_body(routed, dedup_key):
    foreign = _dedup_marker_for("other")
    nested = f"<!-- fabrikant-dedup:{foreign}x -->"
    api = routed([("GET", "/user", {"login": "alice"}), ("GET", "/issues?", []), ("POST", "/issues", {"number": 50})])
    step = {"action": "create", "repo": "o/r", "title": "t", "body": f"quoted {foreign} {nested} end"}
    res = issue._step_issue({}, step | ({"dedup_key": dedup_key} if dedup_key else {}))
    assert res["ok"] is True
    body = next(c[2]["body"] for c in api.calls if c[0] == "POST")
    assert foreign not in body and body.startswith("quoted ")
    assert body.count("fabrikant-dedup:") == body.count(_dedup_marker_for("k")) == (1 if dedup_key else 0)


def test_create_dedup_key_with_unresolved_placeholder_fails_without_a_request(routed):
    api = routed([])
    res = issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t", "dedup_key": "{finding_id}"})
    assert res["ok"] is False and "finding_id" in res["summary"]
    assert api.calls == []


def test_create_dedup_unknown_login_fails_without_creating(routed):
    api = routed([("GET", "/user", {"login": ""}), ("POST", "/issues", {"number": 50})])
    res = issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t", "dedup_key": "k"})
    assert res["ok"] is False and "dedup_key" in res["summary"]
    assert res["failure_kind"] == "environment"
    assert not [c for c in api.calls if c[0] == "POST"]


def test_create_dedup_login_not_supported_fails(monkeypatch):
    from fabrikant.hosting.base import HostingNotSupported

    class _Provider:
        def authenticated_login(self):
            raise HostingNotSupported("x: authenticated_login")

    result = issue._create({}, {"title": "t", "dedup_key": "k"}, "o/r", "", _Provider())  # type: ignore[arg-type]
    assert result["ok"] is False


def test_create_dedup_lookup_failure_fails_without_creating(routed):
    api = routed([("GET", "/user", {"login": "alice"}), ("GET", "/issues?", 500), ("POST", "/issues", {"number": 50})])
    res = issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t", "dedup_key": "k"})
    assert res["ok"] is False and "HTTP 500" in res["summary"]
    assert not [c for c in api.calls if c[0] == "POST"]


def test_create_dedup_comment_failure_fails_without_creating(routed):
    marker = _dedup_marker_for("k")
    old = _gh_issue(9, body=marker, user={"login": "alice"})
    api = routed(
        [
            ("GET", "/user", {"login": "alice"}),
            ("GET", "/issues?", [old]),
            ("POST", "/comments", 500),
            ("POST", "/issues", {"number": 50}),
        ]
    )
    res = issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t", "dedup_key": "k"})
    assert res["ok"] is False and "HTTP 500" in res["summary"]
    assert not [c for c in api.calls if c[0] == "POST" and c[1].endswith("/issues")]


def test_create_dedup_truncated_lookup_creates_with_warning(routed, caplog, monkeypatch):
    monkeypatch.setattr(issue, "_DEDUP_LOOKUP_MAX_PAGES", 1)
    monkeypatch.setattr(issue, "_PER_PAGE", 2)
    items = [_gh_issue(n, user={"login": "alice"}) for n in (1, 2)]
    api = routed(
        [
            ("GET", "/user", {"login": "alice"}),
            ("GET", "/issues?", items),
            ("POST", "/issues", {"number": 50}),
        ]
    )
    with caplog.at_level("WARNING", logger="fabrikant.issue"):
        res = issue._step_issue({}, {"action": "create", "repo": "o/r", "title": "t", "dedup_key": "k"})
    assert res["ok"] is True
    assert len([c for c in api.calls if c[0] == "POST"]) == 1
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "1" in warnings[0] and "(2" in warnings[0]


def test_create_dedup_is_host_agnostic():
    """The step only uses provider port calls, so GitLab/provider fakes behave the same."""
    from fabrikant.hosting.base import Comment
    from fabrikant.hosting.base import Issue as HostIssue

    key = "gitlab key --> <!--"
    marker = _dedup_marker_for(key)
    seen = {"issue": HostIssue(number=5, title="old", body=marker, state="open", labels=["x"], url="u5", author="bob")}

    class _Provider:
        def __init__(self):
            self.calls = []

        def authenticated_login(self):
            self.calls.append(("login",))
            return "bob"

        def list_issues(self, repo, **kwargs):
            self.calls.append(("list", repo, kwargs))
            return [seen["issue"]]

        def create_comment(self, repo, number, body):
            self.calls.append(("comment", repo, number, body))
            return Comment(id=1, author="bob", body=body, created_at="", url="")

        def create_issue(self, *args, **kwargs):
            self.calls.append(("create", args, kwargs))

    p = _Provider()
    ctx: dict = {}
    res = issue._create(ctx, {"title": "T", "body": "B", "dedup_key": key}, "group/proj", "", p)  # type: ignore[arg-type]
    assert res["ok"] is True and ctx == {"issue_number": "5", "issue_url": "u5"}
    assert ("comment", "group/proj", 5, "T\n\nB") in p.calls
    assert not [c for c in p.calls if c[0] == "create"]
