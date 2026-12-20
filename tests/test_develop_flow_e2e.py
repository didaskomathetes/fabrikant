"""End-to-end: develop flow through the engine (pr → pr_review → human_gate → resume → pr_merge).

Runs the core of the develop loop as ONE scenario through ``engine.run_loop`` —
with the real step implementations (``pr``, ``pr_review``, ``human_gate``,
``pr_merge``) and only the external boundaries mocked (GitHub API, agent backend,
git, LLM). This verifies that the steps work together through the engine,
not just in isolation:

  - a PR is created with the ``fabrikant-develop`` label (``pr`` step; ``review-pr`` filters on ``fabrikant``)
  - ``pr_review``: review = reviewer model, fix = builder model (dual identity, ADR 0010)
  - ``human_gate`` pauses when the diff contains an ADR path (fail-closed, ADR 0010); without
    a heuristic hit the (mocked) LLM opinion decides
  - resume after approval → ``pr_merge`` runs

The ``changes``/``lint``/``test``/``ship`` steps (agent + git) are deliberately
omitted here: they are covered in ``test_steps_agent``/``test_steps_git``
and would only increase the worktree/git setup complexity without
saying anything about the review/gate/merge path. ``last_agent_*`` (what the
builder agent step writes to the ctx) is set via ``initial_vars``.
"""

from __future__ import annotations

import json

from helpers import approve_gate, gate_context

from fabrikant import gitops, scheduler
from fabrikant.engine import run_loop
from fabrikant.steps import human_gate, pr_review

REPO = "o/r"
PR_NUMBER = 7
BUILDER_BACKEND = "opencode"
BUILDER_MODEL = "provider/model-a"
REVIEWER_BACKEND = "claude_code"
REVIEWER_MODEL = "claude-sonnet-5-5"
FIXED_SHA = "sha-fixed"
DEVELOP_LABEL = "fabrikant-develop"  # pr_label in the develop template (label split)

APPROVED = json.dumps({"verdict": "approved", "findings": [], "summary": "ok"})
CHANGES = json.dumps(
    {"verdict": "changes_requested", "findings": [{"severity": "high", "text": "bug in a.py"}], "summary": "fix it"}
)

# PR files for the human_gate: ADR path → critical (heuristic, no LLM call).
ADR_FILES = [{"filename": "docs/adr/0010-dual-identity.md", "additions": 5, "deletions": 2, "patch": "+ADR change"}]


def _write_spec(projects_dir, tmp_path, name, steps_yaml):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + ln for ln in steps_yaml.strip().splitlines())
    lines = [f"name: {name}", f"root: {root}", "loops:", "  develop:", "    steps:", body]
    (projects_dir / f"{name}.fabrikant.yaml").write_text("\n".join(lines) + "\n")


def _develop_steps():
    """Core of the develop loop: pr → pr_review → human_gate → pr_merge."""
    return (
        "- name: pr\n  type: pr\n  repo: o/r\n  base: main\n  head: fabrikant/auto/42\n"
        f'  labels: [{DEVELOP_LABEL}]\n  title: "fabrikant: test (auto)"\n'
        "- name: review\n  type: pr_review\n  repo: o/r\n  backend: claude_code\n"
        f"  model: {REVIEWER_MODEL}\n  max_rounds: 2\n"
        "- name: gate\n  type: human_gate\n  repo: o/r\n  adr_paths: [docs/adr]\n"
        "- name: merge\n  type: pr_merge\n  repo: o/r\n  method: squash\n"
    )


def _patch_externals(monkeypatch, verdicts, files):
    """Fake the GitHub API + agent backend + git in ALL develop steps.

    ``verdicts``: review verdicts per round (the fix round uses the builder).
    ``files``: PR files for the human_gate (ADR path → critical).
    """
    calls: dict[str, list] = {
        "labels": [],  # (number, labels)
        "reviews": [],  # (token, payload)
        "merge": [],  # (token, payload)
        "agent": [],  # (kind, backend, model)
        "git": [],
        "llm": [],  # human_gate LLM opinion (only without a heuristic hit)
    }
    review_n = 0

    def _api(method, url, token, payload=None, accept=None):
        if url.endswith("/graphql"):
            return {"data": {"repository": {"pullRequest": {}}}}
        if method == "GET" and "/pulls?head=" in url:
            return []  # no existing PR → create
        if method == "GET" and "/compare/" in url:
            return {"ahead_by": 1}
        if method == "POST" and url.endswith("/pulls"):
            return {"number": PR_NUMBER, "html_url": f"https://github.com/{REPO}/pull/{PR_NUMBER}"}
        if method == "POST" and url.endswith(f"/issues/{PR_NUMBER}/labels"):
            calls["labels"].append((PR_NUMBER, payload.get("labels")))
            return {}
        if method == "POST" and url.endswith(f"/pulls/{PR_NUMBER}/reviews"):
            calls["reviews"].append((token, payload))
            return {}
        if method == "GET" and url.endswith(f"/pulls/{PR_NUMBER}/files"):
            return files
        if method == "GET" and url.endswith(f"/pulls/{PR_NUMBER}"):
            return {"head": {"sha": FIXED_SHA}}
        if method == "PUT" and url.endswith(f"/pulls/{PR_NUMBER}/merge"):
            calls["merge"].append((token, payload))
            return {"merged": True, "html_url": f"https://github.com/{REPO}/pull/{PR_NUMBER}"}
        return {}

    def _token(role="dev"):
        return f"tok-{role}"

    def _diff(repo, n, tok):
        return "diff --git a/docs/adr/0010-dual-identity.md b/docs/adr/0010-dual-identity.md"

    def _agent(ctx, step, emit, backend, prompt):
        nonlocal review_n
        if "You are the developer" in prompt:  # fix round → builder
            calls["agent"].append(("fix", backend, step.get("model")))
            return {"ok": True, "output": "fixed", "usage": {"total_tokens": 1}}
        review_n += 1  # review round → reviewer
        calls["agent"].append(("review", backend, step.get("model")))
        v = verdicts[min(review_n - 1, len(verdicts) - 1)]
        return {"ok": True, "output": v, "usage": {"total_tokens": 1}}

    def _git(ctx, base, *args):
        calls["git"].append(args)
        if args == ("status", "--porcelain"):
            return "M docs/adr/0010-dual-identity.md"
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return "fabrikant/auto/42"
        if args == ("rev-parse", "HEAD"):
            return FIXED_SHA
        return ""

    def _llm(ctx, step, emit):
        calls["llm"].append(step.get("provider"))
        ctx.update(gate_critical=False, gate_reason="not critical")
        return {"ok": True, "summary": "gate_critical=False", "usage": {"total_tokens": 1}}

    # The steps run through the hosting provider, which calls the `gitops` helpers —
    # patch at the `gitops` seam (a single place for all steps).
    monkeypatch.setattr(gitops, "_gh_api", _api)
    monkeypatch.setattr(gitops, "_gh_token", _token)
    monkeypatch.setattr(gitops, "_gh_token_safe", _token)
    monkeypatch.setattr(gitops, "_gh_diff", _diff)
    monkeypatch.setattr(pr_review, "_step_agent_backend", _agent)
    monkeypatch.setattr(pr_review, "_HEAD_SYNC_INTERVAL_S", 0)
    monkeypatch.setattr(pr_review, "_git", _git)
    # Push runs through apicommit.push_branch (git or API per project) — recorded here as a git call.
    monkeypatch.setattr(
        pr_review, "push_branch", lambda base, branch: calls["git"].append(("push", "origin", branch)) or ""
    )
    monkeypatch.setattr(human_gate, "_step_llm", _llm)
    return calls


def _builder_vars():
    """What the builder agent step writes to the ctx (here via initial_vars)."""
    return {"last_agent_backend": BUILDER_BACKEND, "last_agent_model": BUILDER_MODEL}


def test_develop_flow_pr_review_gate_merge(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Complete develop core: PR (label) → review (dual identity) → gate pause → resume → merge."""
    calls = _patch_externals(monkeypatch, [APPROVED], ADR_FILES)
    _write_spec(projects_dir, tmp_path, "dev_e2e", _develop_steps())

    rec = run_loop("dev_e2e", "develop", trigger="on_issue:#42", initial_vars=_builder_vars())

    # 1) PR created with the `fabrikant-develop` label
    assert calls["labels"] == [(PR_NUMBER, [DEVELOP_LABEL])]
    pr_step = next(s for s in rec["steps"] if s["name"] == "pr")
    assert pr_step["status"] == "pass"

    # 2) pr_review: review = reviewer model (not the builder)
    review_calls = [c for c in calls["agent"] if c[0] == "review"]
    assert review_calls, "missing review call"
    for _kind, backend, model in review_calls:
        assert backend == REVIEWER_BACKEND
        assert model == REVIEWER_MODEL
    # The reviewer identity (app) posts the GitHub review
    assert calls["reviews"][0][0] == "tok-reviewer"
    assert calls["reviews"][0][1]["event"] == "APPROVE"

    # 3) human_gate: ADR path → critical → pause (merge does NOT run)
    assert rec["status"] == "needs_approval"
    assert rec["waiting_step"] == "gate"
    assert gate_context(rec)["reason"] == "criticality"
    assert "ADR" in gate_context(rec)["what"]
    assert [s["name"] for s in rec["steps"]] == ["pr", "review", "gate"]
    assert calls["merge"] == []  # merge not executed before approval
    assert calls["llm"] == []  # the heuristic (ADR path) decides, no LLM call

    # 4) resume after approval → gate skipped (flag), merge runs
    approve_gate("dev_e2e", rec["id"])
    rec2 = run_loop("dev_e2e", "develop", resume_id=rec["id"])
    assert rec2["status"] == "pass"
    merge = next(s for s in rec2["steps"] if s["name"] == "merge")
    assert merge["status"] == "pass"
    assert calls["merge"] == [("tok-dev", {"merge_method": "squash", "sha": FIXED_SHA})]


def test_develop_flow_fix_round_uses_builder(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Dual identity (ADR 0010): changes_requested → the fix round uses the BUILDER,
    the re-review the REVIEWER. The builder must not review itself."""
    calls = _patch_externals(monkeypatch, [CHANGES, APPROVED], ADR_FILES)
    _write_spec(projects_dir, tmp_path, "dev_e2e_fix", _develop_steps())

    rec = run_loop("dev_e2e_fix", "develop", trigger="on_issue:#42", initial_vars=_builder_vars())

    # Review round 1: changes_requested → REQUEST_CHANGES
    assert calls["reviews"][0][1]["event"] == "REQUEST_CHANGES"
    # Fix round: builder backend + builder model (not the reviewer)
    fix_calls = [c for c in calls["agent"] if c[0] == "fix"]
    assert fix_calls == [("fix", BUILDER_BACKEND, BUILDER_MODEL)]
    # The fix committed + pushed
    assert ("add", ":/") in calls["git"]
    assert ("push", "origin", "fabrikant/auto/42") in calls["git"]
    # Re-review: reviewer model, APPROVE
    assert calls["reviews"][1][1]["event"] == "APPROVE"
    review_calls = [c for c in calls["agent"] if c[0] == "review"]
    assert all(m == REVIEWER_MODEL for _, _, m in review_calls)
    # Then a gate pause (ADR in the diff)
    assert rec["status"] == "needs_approval"
    assert rec["waiting_step"] == "gate"


def test_develop_flow_non_critical_automerger(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Without an ADR path no heuristic applies → the LLM opinion (mocked: not critical)
    decides → the loop runs autonomously through to the merge (no pause)."""
    plain_files = [{"filename": "src/foo.py", "additions": 3, "deletions": 1, "patch": "+x"}]
    calls = _patch_externals(monkeypatch, [APPROVED], plain_files)
    _write_spec(projects_dir, tmp_path, "dev_e2e_auto", _develop_steps())

    rec = run_loop("dev_e2e_auto", "develop", trigger="on_issue:#42", initial_vars=_builder_vars())

    assert rec["status"] == "pass"
    assert "approval" not in rec
    assert [s["name"] for s in rec["steps"]] == ["pr", "review", "gate", "merge"]
    assert calls["merge"] == [("tok-dev", {"merge_method": "squash"})]
    assert len(calls["llm"]) == 1  # exactly one LLM opinion in the human_gate


# ---------------------------------------------------------------- Double review (on_pr trigger)
class _FakeSched(scheduler.Scheduler):
    """Real scheduler, thread never started: tests call _check_pr directly."""


def _pr(num, labels, sha="abc123"):
    return {
        "number": num,
        "title": "fabrikant: test (auto)",
        "state": "open",
        "updated_at": "2026-01-01T00:00:00Z",
        "labels": [{"name": x} for x in labels],
        "head": {"sha": sha, "ref": "fabrikant/auto/42", "repo": {"full_name": "o/r"}},
        "base": {"repo": {"full_name": "o/r"}},
        "html_url": f"https://github.com/o/r/pull/{num}",
    }


def test_on_pr_fires_on_develop_labeled_pr(monkeypatch):
    """Label split against double reviews: the review-pr loop (on_pr, label `fabrikant`)
    fires on PRs with the `fabrikant` label (manual/refactor PRs, previously also develop PRs).
    Develop PRs carry `fabrikant-develop` → it does NOT fire on them (no double review,
    no human-gate bypass via pr-reply)."""
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    trig = {"repo": "o/r", "poll": 0, "labels": ["fabrikant"], "reconcile": "head"}

    # PR with the `fabrikant` label → review-pr fires (before the split: also develop PRs → double review)
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(7, ["fabrikant"])])
    _FakeSched()._check_pr("p", "review-pr", {"github": "o/r"}, trig)
    assert fired == ["on_pr:#7@abc123"]

    # Label split: develop PR with `fabrikant-develop` → review-pr (label `fabrikant`) does NOT fire
    fired2 = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired2.append(t))
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(7, ["fabrikant-develop"])])
    _FakeSched()._check_pr("p", "review-pr", {"github": "o/r"}, trig)
    assert fired2 == []
