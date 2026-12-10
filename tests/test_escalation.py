"""Eskalation an einen Menschen (ADR 0059): escalation-Step (Pause, Fortsetzen, schon erledigt),
`exclude_labels` am on_pr-/on_issue-Trigger, Spec-Validierung, ApprovalRequest.kind und der
Gleichstand der Konstanten zwischen Paket und Host-Skript `fabrikant/scripts/pr-status.py`."""

from __future__ import annotations

import io
import urllib.error

import pytest
from helpers import load_script

import fabrikant
from fabrikant import config, gitops
from fabrikant.approval import ApprovalRequest
from fabrikant.decisions.model import DecisionRequest
from fabrikant.failures import ConfigError
from fabrikant.hosting import Issue, get_provider
from fabrikant.specs import _validate_trigger
from fabrikant.steps import escalation

PR_URL = "https://github.com/o/r/pull/7"
LABEL = {"name": "needs human"}


def _ctx(**extra) -> dict:
    return {"project": "p", "loop": "escalation", "run_id": "r1", "pr_number": "7", **extra}


def _comment(body: str, n: int = 1) -> dict:
    return {"body": body, "html_url": f"{PR_URL}#issuecomment-{n}"}


def _fake_github(monkeypatch, item: dict, comments: list[dict], *, delete_status: int | None = None) -> list:
    """GitHub-REST des Steps faken; liefert die Aufrufliste (method, url)."""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")

    def api(method, url, token, payload=None, accept=None):
        calls.append((method, url))
        if method == "DELETE":
            if delete_status:
                raise urllib.error.HTTPError(url, delete_status, "x", {}, io.BytesIO())  # type: ignore[arg-type]
            return {}
        return comments if "/comments" in url else item

    monkeypatch.setattr(gitops, "_gh_api", api)
    return calls


# ── Escalation.from_comments ──


def test_latest_marker_wins_and_text_is_cleaned():
    comments = [
        _comment("alt\n<!-- fabrikant-escalate kind=stalled -->", 1),
        _comment("Fremder Kommentar", 2),
        _comment(
            "Braucht MAS-PR.\n\n<!-- fabrikant-reply re=7-1 -->\n<!-- fabrikant-escalate kind=blocked re=7-1 -->", 3
        ),
    ]
    esc = escalation.Escalation.from_comments(comments)
    assert esc == escalation.Escalation("blocked", "Braucht MAS-PR.", f"{PR_URL}#issuecomment-3")


def test_pre_rename_marker_is_read():
    comments = [_comment("Needs a human.\n<!-- fabrik-escalate kind=stalled -->", 1)]
    esc = escalation.Escalation.from_comments(comments)
    assert esc == escalation.Escalation("stalled", "Needs a human.", f"{PR_URL}#issuecomment-1")


def test_unknown_kind_and_missing_marker_fall_back_to_blocked(monkeypatch):
    assert escalation.Escalation.from_comments([_comment("<!-- fabrikant-escalate kind=panic -->")]).kind == "blocked"
    manual = escalation.Escalation.from_comments([_comment("nur Text")])
    assert manual.kind == "blocked" and "set by hand" in manual.why
    monkeypatch.setattr(escalation, "MAX_WHY_CHARS", 5)
    assert escalation.Escalation.from_comments([_comment("abcdefgh <!-- fabrikant-escalate kind=scope -->")]).why == (
        "abcde …"
    )


# ── Step ──


@pytest.mark.parametrize(("status", "word"), [(None, "removed"), (404, "was already removed")])
def test_step_resume_removes_label(monkeypatch, status, word):
    calls = _fake_github(monkeypatch, {}, [], delete_status=status)
    res = escalation._step_escalation(
        _ctx(**{escalation.RESUME_FLAG: "true"}), {"repo": "o/r", "label": "needs human"}, lambda _: None
    )
    assert res["ok"] and word in res["summary"]
    assert calls == [("DELETE", "https://api.github.com/repos/o/r/issues/7/labels/needs%20human")]


def test_step_resume_propagates_other_http_errors(monkeypatch):
    _fake_github(monkeypatch, {}, [], delete_status=500)
    with pytest.raises(urllib.error.HTTPError):
        escalation._step_escalation(_ctx(**{escalation.RESUME_FLAG: "true"}), {"repo": "o/r"}, lambda _: None)


def test_step_resume_grants_fresh_round_budget(monkeypatch):
    """ADR 0059: Freigabe gewährt ein frisches Runden-Budget (nicht erschöpft gelassen)."""
    _fake_github(monkeypatch, {}, [])
    ctx = _ctx(**{escalation.RESUME_FLAG: "true"})
    escalation._step_escalation(ctx, {"repo": "o/r"}, lambda _: None)
    assert ctx[escalation.GRANT_ROUNDS_CTX] == escalation.DEFAULT_GRANT_ROUNDS
    assert ctx[escalation.GRANT_ROUNDS_CTX] > 0  # frisches Budget, nicht erschöpft


def test_step_resume_grant_rounds_overridable(monkeypatch):
    _fake_github(monkeypatch, {}, [])
    ctx = _ctx(**{escalation.RESUME_FLAG: "true"})
    escalation._step_escalation(ctx, {"repo": "o/r", "grant_rounds": 5}, lambda _: None)
    assert ctx[escalation.GRANT_ROUNDS_CTX] == 5


def test_step_on_issue_asks_a_request_about_the_issue(monkeypatch, projects_dir, tmp_path):
    """An escalated issue (not a PR): the request's item is the issue, the run approval links it (#62)."""
    from fabrikant.decisions import service

    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {tmp_path}\ngithub: o/r\nloops:\n  escalation:\n    worktree: false\n    steps:\n"
        "      - {name: wait, type: escalation, repo: o/r}\n"
    )
    item = {"labels": [LABEL], "html_url": "https://github.com/o/r/issues/9", "title": "Bug Y"}
    _fake_github(monkeypatch, item, [_comment("Stillstand.\n<!-- fabrikant-escalate kind=stalled -->")])
    monkeypatch.setattr(escalation, "_post", lambda *args, **kwargs: None)
    ctx = {"project": "p", "loop": "escalation", "run_id": "r1", "issue_number": "9"}
    res = escalation._step_escalation(ctx, {"repo": "o/r"}, lambda _: None)
    assert res["needs_approval"] and escalation.RESUME_FLAG not in ctx
    approval = ApprovalRequest.from_dict(res["approval"])
    assert approval.issue.endswith("/issues/9") and not approval.pr
    req = service.get(res["approval"]["decision_request"])
    assert req.subject["item"]["type"] == "issue" and req.subject["item"]["number"] == 9
    assert (req.subject["kind"], req.subject["why"]) == ("stalled", "Stillstand.")


def test_step_without_label_is_done(monkeypatch):
    """No label on the item: nothing to ask, no request is made (#62)."""
    from fabrikant.decisions import store

    calls = _fake_github(monkeypatch, {"labels": []}, [])
    res = escalation._step_escalation(_ctx(), {"repo": "o/r"}, lambda _: None)
    assert res["done"] and not res.get("needs_approval")
    assert [method for method, _url in calls] == ["GET"]  # the item only: no comments, no label change
    assert store.decision_store().list(store.Query(limit=5)).items == []


@pytest.mark.parametrize(("ctx", "step"), [({}, {"repo": "o/r"}), (_ctx(), {})])
def test_step_config_errors(monkeypatch, ctx, step):
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    with pytest.raises(ConfigError):
        escalation._step_escalation(ctx, step, lambda _: None)


def test_comments_are_paginated(monkeypatch):
    monkeypatch.setattr(escalation, "COMMENTS_PER_PAGE", 2)
    pages = {1: [{"id": 1}, {"id": 2}], 2: [{"id": 3}]}
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    monkeypatch.setattr(
        gitops, "_gh_api", lambda m, url, t, payload=None, accept=None: pages[int(url.rsplit("=", 1)[1])]
    )
    assert [c["id"] for c in escalation._comments(get_provider("o/r"), "o/r", 7)] == [1, 2, 3]


# ── ApprovalRequest.kind ──


def test_approval_kind_round_trip_and_lines():
    req = ApprovalRequest.from_dict({"reason": "escalation", "kind": "scope", "why": "zu groß"})
    assert req.to_dict() == {"reason": "escalation", "kind": "scope", "why": "zu groß"}
    assert req.lines()[:2] == ["art: scope", "warum: zu groß"]
    assert "kind" not in ApprovalRequest(reason="step").to_dict()


# ── exclude_labels ──


def test_on_pr_exclude_labels(monkeypatch):
    same_repo = {"repo": {"full_name": "o/r"}}
    prs = [
        {"number": 1, "updated_at": "t", "labels": [{"name": "fabrikant"}]},
        {"number": 2, "updated_at": "t", "labels": [{"name": "fabrikant"}, LABEL]},
    ]
    prs = [{**pr, "head": same_repo, "base": same_repo} for pr in prs]
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: list(prs))
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set())
    trig = {"repo": "o/r", "poll": 0, "labels": ["fabrikant"], "exclude_labels": ["needs human"], "reconcile": True}
    fabrikant.Scheduler()._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_pr:#1"]


def test_unprocessed_issues_skip_excluded_without_using_quota(monkeypatch):
    issues = [Issue(1, "t", "", "open", [LABEL["name"]], ""), Issue(2, "t", "", "open", [], "")]
    monkeypatch.setattr(
        fabrikant.scheduler, "_iter_open_issues_oldest_first", lambda repo, provider, labels: iter(issues)
    )
    todo = fabrikant.scheduler._unprocessed_issues("o/r", get_provider("o/r"), [], set(), 1, exclude=["needs human"])
    assert [it.number for it in todo] == [2]


@pytest.mark.parametrize(
    ("trig", "ok"),
    [
        ({"type": "on_pr", "repo": "o/r", "exclude_labels": ["needs human"]}, True),
        ({"type": "on_issue", "repo": "o/r", "exclude_labels": ["needs human"]}, True),
        ({"type": "on_pr", "repo": "o/r", "exclude_labels": "needs human"}, False),
        ({"type": "on_pr", "repo": "o/r", "exclude_labels": [""]}, False),
        ({"type": "cron", "cron": "* * * * *", "exclude_labels": ["x"]}, False),
    ],
)
def test_validate_exclude_labels(trig, ok):
    errs = _validate_trigger("l", 0, trig, {})
    assert (not errs) is ok, errs


# ── Gleichstand Paket ↔ fabrikant/scripts/pr-status.py ──


def test_constants_match_pr_status_script():
    script = load_script("pr-status.py", "pr_status_escalation", config.SCRIPTS_DIR)
    assert script.HUMAN_LABEL == config.HUMAN_LABEL
    assert script.ESCALATION_KINDS == config.ESCALATION_KINDS
    assert script.ESCALATE_MARKER_RE.pattern == escalation.ESCALATE_MARKER_RE.pattern
    req = DecisionRequest(
        id="dr_" + "a" * 24,
        kind="human_input",
        source="run:r1",
        subject={"question": "q?", "why": "@a <!-- x -->", "kind": "blocked"},
        requested_by="run:r1",
        requested_at="2026-12-07T10:00:00.000000Z",
        response="an answer",
    )
    assert all(script.HUMAN_INPUT_NOTICE_RE.search(escalation.notice(req, e)) for e in escalation.NOTICE_EVENTS)
    assert set(script.BUILDER_ESCALATION_KINDS) <= set(config.ESCALATION_KINDS)
    assert "escalation" in config.STEP_TYPES
