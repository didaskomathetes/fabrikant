"""Manual runs fill the issue variables from the hosting provider; a prompt that still
references issue variables the run has no value for fails the step (fail-fast)."""

import pytest

from fabrikant import issue_context
from fabrikant.hosting import Issue
from fabrikant.steps.agent import _step_agent

SPEC = {"github": "o/r"}
LOOP = {"triggers": [{"type": "on_issue", "repo": "o/other"}]}


class _Provider:
    def __init__(self):
        self.asked = []

    def get_issue(self, repo, number):
        self.asked.append((repo, number))
        return Issue(number, "Title", "Body text", "open", ["bug"], "")


@pytest.fixture
def provider(monkeypatch):
    p = _Provider()
    monkeypatch.setattr(issue_context, "get_provider", lambda repo, spec=None, role="dev": p)
    return p


def _fill(ctx, trigger="manual", loop=LOOP):
    log = []
    issue_context.fill_manual_issue_vars(ctx, SPEC, loop, trigger, log.append)
    return log


def test_manual_run_with_only_issue_number_gets_title_and_body(provider):
    ctx = {"issue_number": "7"}
    assert _fill(ctx) == []
    assert ctx["issue_title"] == "Title"
    assert ctx["issue_body"] == "Body text"
    assert ctx["issue_commit_type"] == "fix"
    assert provider.asked == [("o/other", 7)]  # the on_issue trigger's repo wins


def test_explicit_vars_win_and_repo_falls_back_to_spec(provider):
    ctx = {"issue_number": "7", "issue_title": "mine"}
    _fill(ctx, loop={})
    assert ctx["issue_title"] == "mine"
    assert ctx["issue_body"] == "Body text"
    assert provider.asked == [("o/r", 7)]


@pytest.mark.parametrize(
    ("trigger", "ctx"), [("on_issue:#7", {"issue_number": "7"}), ("cli", {}), ("cli", {"issue_number": "x"})]
)
def test_nothing_fetched_for_trigger_runs_or_without_a_number(provider, trigger, ctx):
    _fill(ctx, trigger)
    assert provider.asked == []


def test_failed_lookup_warns_and_continues(monkeypatch):
    def boom(repo, spec=None, role="dev"):
        raise RuntimeError("no token")

    monkeypatch.setattr(issue_context, "get_provider", boom)
    ctx = {"issue_number": "7"}
    log = _fill(ctx)
    assert "no token" in log[0]
    assert "issue_body" not in ctx


def test_no_repo_warns(provider):
    log = []
    issue_context.fill_manual_issue_vars({"issue_number": "7"}, {}, {}, "cli", log.append)
    assert log and provider.asked == []


def test_unresolved_issue_placeholder_in_prompt_fails_the_step(tmp_path):
    """A literal {issue_body} in the prompt would make the agent guess the task — fail instead."""
    (tmp_path / "p.md").write_text('Body: {issue_body} json {"a": {x}} ${HOME}')
    ctx = {"spec_path": str(tmp_path / "spec.yaml"), "project": "p", "run_id": "r", "issue_number": "7"}
    res = _step_agent(ctx, {"prompt_file": "p.md"}, lambda _m: None)
    assert res["ok"] is False
    assert res["failure_kind"] == "environment"  # config/trigger mismatch — needs a human
    assert "issue_body" in res["summary"]
    assert "{x}" not in res["summary"] and "HOME" not in res["summary"]  # other braces stay quiet


def test_resolved_issue_placeholder_lets_the_step_proceed(tmp_path):
    (tmp_path / "p.md").write_text("Body: {issue_body}")
    ctx = {
        "spec_path": str(tmp_path / "spec.yaml"),
        "project": "p",
        "run_id": "r",
        "issue_number": "7",
        "issue_body": "filled",
    }
    res = _step_agent(ctx, {"prompt_file": "p.md"}, lambda _m: None)
    assert res["ok"] is True  # no backend configured → skipped, but not failed


def test_build_ctx_fills_manual_issue_vars(provider, tmp_path, monkeypatch):
    import types

    from fabrikant import config, engine

    monkeypatch.setattr(config, "SCRATCH_DIR", tmp_path)
    rn = types.SimpleNamespace(
        spec={"root": "/r", "github": "o/r", "loops": {"l": {}}},
        worktree=False,
        project="p",
        run_id="r1",
        record={},
        trigger="manual",
        log=None,
        emit=lambda m: None,
    )
    ctx = engine._build_ctx(rn, "l", "", False, {"issue_number": "7"})  # type: ignore[arg-type]
    assert ctx["issue_body"] == "Body text"
