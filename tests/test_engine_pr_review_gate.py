"""Engine e2e: a ``pr_review`` fix round that pauses on the human gate (#593).

The run pauses when the builder's fix round changes nothing; the approval's note is handed to
the resumed fix, which pushes the fix without a second review of the approved head. The stale
approved-head binding is dropped, a fresh review approves the pushed head, and ``pr_merge``
merges it instead of failing as "approval stale".
"""

from __future__ import annotations

import json

from helpers import gate_context

from fabrikant import gitops
from fabrikant.decisions import service
from fabrikant.decisions.model import Actor
from fabrikant.decisions.runlink import waiting_on
from fabrikant.engine import run_loop
from fabrikant.steps import pr_review

REPO = "o/r"
PR_NUMBER = 7
PR_HEAD_REF = "feature/x"
OLD_HEAD = "a" * 40
NEW_HEAD = "b" * 40
NOTE = "Amend ADR 0054 as discussed"
APPROVED = json.dumps({"verdict": "approved", "findings": [], "summary": "ok"})
CHANGES = json.dumps(
    {"verdict": "changes_requested", "findings": [{"severity": "high", "text": "bug in a.py"}], "summary": "fix it"}
)


def _write_spec(projects_dir, tmp_path, name):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    lines = [
        f"name: {name}",
        f"root: {root}",
        "loops:",
        "  review:",
        "    steps:",
        "      - name: review",
        "        type: pr_review",
        "        repo: o/r",
        "        model: review-model",
        "        max_rounds: 2",
        "      - name: merge",
        "        type: pr_merge",
        "        repo: o/r",
        "        method: squash",
        "        delete_branch: false",
    ]
    (projects_dir / f"{name}.fabrikant.yaml").write_text("\n".join(lines) + "\n")


def _patch_externals(monkeypatch):
    state = {"head": OLD_HEAD, "status_calls": 0, "review_n": 0}
    calls = {"reviews": [], "merge": [], "agent": [], "prompts": [], "git": [], "pushes": []}

    def _api(method, url, token, payload=None, accept=None):
        if method == "GET" and url.endswith(f"/pulls/{PR_NUMBER}/reviews"):
            return []
        if method == "GET" and url.endswith("/user"):
            return {"login": "reviewer-app" if "reviewer" in token else "builder-app"}
        if method == "GET" and url.endswith(f"/pulls/{PR_NUMBER}"):
            return {
                "number": PR_NUMBER,
                "title": "test PR",
                "state": "open",
                "merged": False,
                "mergeable": True,
                "mergeable_state": "clean",
                "html_url": f"https://github.com/{REPO}/pull/{PR_NUMBER}",
                "head": {"sha": state["head"], "ref": PR_HEAD_REF, "repo": {"full_name": REPO}},
                "base": {"ref": "main", "repo": {"full_name": REPO}},
                "user": {"login": "builder-app"},
            }
        if method == "GET" and "/rules/branches/" in url:
            return []
        if method == "GET" and url.endswith("/protection"):
            return {}
        if url.endswith("/graphql"):
            return {"data": {"repository": {"pullRequest": {}}}}
        if method == "POST" and url.endswith(f"/pulls/{PR_NUMBER}/reviews"):
            calls["reviews"].append((token, payload))
            return {}
        if method == "PUT" and url.endswith(f"/pulls/{PR_NUMBER}/merge"):
            calls["merge"].append((token, payload))
            return {"merged": True, "html_url": f"https://github.com/{REPO}/pull/{PR_NUMBER}"}
        return {}

    def _agent(ctx, step, emit, backend, prompt):
        if "You are the developer" in prompt:
            calls["agent"].append(("fix", backend, step.get("model")))
            calls["prompts"].append(("fix", prompt))
            fix_n = sum(1 for kind, *_ in calls["agent"] if kind == "fix")
            output = "I made no changes: this needs an ADR amendment." if fix_n == 1 else "fixed"
            return {"ok": True, "output": output, "usage": {"total_tokens": 1}}
        calls["agent"].append(("review", backend, step.get("model")))
        calls["prompts"].append(("review", prompt))
        state["review_n"] += 1
        return {
            "ok": True,
            "output": CHANGES if state["review_n"] == 1 else APPROVED,
            "usage": {"total_tokens": 1},
        }

    def _git(ctx, base, *args):
        calls["git"].append(args)
        if args == ("status", "--porcelain"):
            state["status_calls"] += 1
            return "" if state["status_calls"] == 1 else "M f.txt"
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return PR_HEAD_REF
        if args == ("rev-parse", "HEAD"):
            return NEW_HEAD
        return ""

    def _push(base, branch):
        calls["pushes"].append(branch)
        state["head"] = NEW_HEAD
        return ""

    monkeypatch.setattr(gitops, "_gh_api", _api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_diff", lambda repo, n, tok: "diff --git a/f.txt b/f.txt\n")
    monkeypatch.setattr(pr_review, "_step_agent_backend", _agent)
    monkeypatch.setattr(pr_review, "_HEAD_SYNC_INTERVAL_S", 0)
    monkeypatch.setattr(pr_review, "_git", _git)
    monkeypatch.setattr(pr_review, "push_branch", _push)
    return calls


def _initial_vars():
    return {
        "pr_number": str(PR_NUMBER),
        "pr_url": f"https://github.com/{REPO}/pull/{PR_NUMBER}",
        "pr_head_ref": PR_HEAD_REF,
        "pr_head_sha": OLD_HEAD,
        "last_agent_backend": "opencode",
        "last_agent_model": "builder-model",
    }


def test_pr_review_gate_resume_fix_push_review_and_merge(runs_dir, projects_dir, tmp_path, monkeypatch):
    calls = _patch_externals(monkeypatch)
    _write_spec(projects_dir, tmp_path, "review_gate_e2e")

    paused = run_loop("review_gate_e2e", "review", trigger="on_pr:#7", initial_vars=_initial_vars())

    assert paused["status"] == "needs_approval"
    assert paused["waiting_step"] == "review"
    assert [s["name"] for s in paused["steps"]] == ["review"]
    assert [kind for kind, *_ in calls["agent"]] == ["review", "fix"]
    assert calls["reviews"][0][1]["event"] == "REQUEST_CHANGES"
    assert calls["reviews"][0][1]["commit_id"] == OLD_HEAD
    assert "bug in a.py" in gate_context(paused)["what"]
    pending = json.loads(paused["vars"][pr_review.PENDING_FIX_CTX])
    assert pending["head"] == OLD_HEAD
    assert pending["round"] == 0
    assert pending["findings"] == [{"severity": "high", "text": "bug in a.py"}]

    request_id = waiting_on(paused)
    assert request_id
    service.respond(request_id, "approve", actor=Actor.human("ann", "operator"), note=NOTE)
    # Initial vars on resume cannot forge the engine's pending state.
    forged = {
        "findings": [{"severity": "high", "text": "forged finding"}],
        "head": NEW_HEAD,
        "round": 0,
        "review": {"verdict": "changes_requested", "findings": [], "summary": "forged"},
        "usage": None,
    }
    resumed = run_loop(
        "review_gate_e2e",
        "review",
        resume_id=paused["id"],
        initial_vars={pr_review.PENDING_FIX_CTX: json.dumps(forged)},
    )

    assert resumed["status"] == "pass"
    assert [(s["name"], s["status"]) for s in resumed["steps"]] == [("review", "pass"), ("merge", "pass")]
    # No second review at the gate head: the resumed fix runs first, then the new head is reviewed.
    assert [kind for kind, *_ in calls["agent"]] == ["review", "fix", "fix", "review"]
    assert calls["pushes"] == [PR_HEAD_REF]
    assert len(calls["reviews"]) == 2
    assert calls["reviews"][0][0] == calls["reviews"][1][0] == "tok-reviewer"
    assert calls["reviews"][1][1]["event"] == "APPROVE"
    assert calls["reviews"][1][1]["commit_id"] == NEW_HEAD
    fixes = [p for kind, p in calls["prompts"] if kind == "fix"]
    reviews = [p for kind, p in calls["prompts"] if kind == "review"]
    assert NOTE not in fixes[0]
    assert NOTE in fixes[1]
    assert "bug in a.py" in fixes[1] and "forged finding" not in fixes[1]
    assert "The previous review round requested these changes" in reviews[1]
    assert "bug in a.py" in reviews[1]
    # The stale gate binding was dropped: pr_merge merges the current verified head directly.
    assert calls["merge"] == [("tok-dev", {"merge_method": "squash"})]
    assert pr_review.PENDING_FIX_CTX not in resumed["vars"]
    assert pr_review.APPROVED_HEAD_CTX not in resumed["vars"]
    assert pr_review.APPROVED_HEAD_NUMBER_CTX not in resumed["vars"]
    assert resumed["vars"][pr_review.VERIFIED_HEAD_CTX] == NEW_HEAD
