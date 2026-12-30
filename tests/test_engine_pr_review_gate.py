"""Engine e2e: a ``pr_review`` fix round that pauses on the human gate (#593).

The run pauses when the builder's fix round changes nothing; the approval's note is handed to
the resumed fix, which pushes the fix without a second review of the approved head. The stale
approved-head binding is dropped, a fresh review approves the pushed head, and ``pr_merge``
merges it instead of failing as "approval stale".
"""

from __future__ import annotations

import json

from helpers import gate_context

from fabrikant import gitops, sessionlog
from fabrikant.costs import run_cost
from fabrikant.decisions import service
from fabrikant.decisions.model import Actor
from fabrikant.decisions.runlink import waiting_on
from fabrikant.engine import run_loop
from fabrikant.i18n import t
from fabrikant.runstore import parse_run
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


def _write_spec(projects_dir, tmp_path, name, max_rounds=2, fix_checks=None):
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
        f"        max_rounds: {max_rounds}",
    ]
    if fix_checks:
        lines.append(f"        fix_checks: {json.dumps(fix_checks)}")
    lines += [
        "      - name: merge",
        "        type: pr_merge",
        "        repo: o/r",
        "        method: squash",
        "        delete_branch: false",
    ]
    (projects_dir / f"{name}.fabrikant.yaml").write_text("\n".join(lines) + "\n")


def _patch_externals(monkeypatch, *, verdicts=None, clean_first_status=True):
    verdicts = list(verdicts or [CHANGES, APPROVED])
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
        if lg := ctx.get("log"):
            lg.event("prompt", step_name=step.get("name", "agent"), step_type="agent", text=prompt)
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
            "output": verdicts[min(state["review_n"] - 1, len(verdicts) - 1)],
            "usage": {"total_tokens": 1},
        }

    def _git(ctx, base, *args):
        calls["git"].append(args)
        if args == ("status", "--porcelain"):
            state["status_calls"] += 1
            return ("" if state["status_calls"] == 1 else "M f.txt") if clean_first_status else "M f.txt"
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
    # The own record stays the first review round (own output/summary/usage, status waiting);
    # the paused fix session is already visible under it.
    paused_step = paused["steps"][0]
    assert paused_step["status"] == "waiting"
    assert paused_step["output"] == CHANGES and "bug in a.py" in paused_step["summary"]
    assert paused_step["usage"] == {"total_tokens": 1}
    assert [e["name"] for e in paused_step["extra_records"]] == ["review · fix 1"]
    assert [e["kind"] for e in paused_step["extra_records"]] == ["fix"]
    assert [e["type"] for e in paused_step["extra_records"]] == ["agent"]
    assert paused_step["extra_records"][0]["status"] == "pass"
    assert paused_step["extra_records"][0]["usage"] == {"total_tokens": 1}
    assert t("steps.pr_review.fix_record_changed_files") in paused_step["extra_records"][0]["output"]
    assert t("steps.pr_review.fix_record_no_changes") in paused_step["extra_records"][0]["output"]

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
    # The stale gate binding was dropped: pr_merge pins the direct merge to the current verified head.
    assert calls["merge"] == [("tok-dev", {"merge_method": "squash", "sha": NEW_HEAD})]
    assert pr_review.PENDING_FIX_CTX not in resumed["vars"]
    assert pr_review.APPROVED_HEAD_CTX not in resumed["vars"]
    assert pr_review.APPROVED_HEAD_NUMBER_CTX not in resumed["vars"]
    assert resumed["vars"][pr_review.VERIFIED_HEAD_CTX] == NEW_HEAD
    # The resumed step keeps its pre-pause record and appended executions, never duplicating fix 1.
    resumed_step = resumed["steps"][0]
    assert resumed_step["status"] == "pass" and resumed_step["type"] == "pr_review"
    assert resumed_step["output"] == CHANGES and "bug in a.py" in resumed_step["summary"]
    assert resumed_step["usage"] == {"total_tokens": 1}
    assert [e["name"] for e in resumed_step["extra_records"]] == [
        "review · fix 1",
        "review · fix 2",
        "review · round 2",
    ]
    assert [e["kind"] for e in resumed_step["extra_records"]] == ["fix", "fix", "review_round"]
    assert [e["type"] for e in resumed_step["extra_records"]] == ["agent", "agent", "agent"]
    assert [e["status"] for e in resumed_step["extra_records"]] == ["pass", "pass", "pass"]
    assert [e["usage"] for e in resumed_step["extra_records"]] == [{"total_tokens": 1}] * 3
    # Typed run model and cost rollup count all four sessions once (base round 1 + fix 1 + fix 2 + round 2).
    typed = parse_run(resumed, "p")
    assert typed.steps[0].usage and typed.steps[0].usage.total_tokens == 4
    assert [e.name for e in typed.steps[0].extra_records] == [e["name"] for e in resumed_step["extra_records"]]
    assert run_cost(typed).totals.total_tokens == 4
    # The trace has one step block per execution: base review and each extra record, each with its own usage.
    events = sessionlog.session_log_dump(resumed["id"])["events"]
    done = [
        (e["step_name"], e["status"], json.loads(e["data"]).get("usage")) for e in events if e["kind"] == "step_done"
    ]
    assert done.count(("review", "pass", {"total_tokens": 1})) == 1
    fix1 = "review · fix 1"
    fix2 = "review · fix 2"
    round2 = "review · round 2"
    for name in (fix1, fix2, round2):
        assert done.count((name, "pass", {"total_tokens": 1})) == 1
    starts = [e["step_name"] for e in events if e["kind"] == "step_start"]
    assert starts.count(fix1) == 1 and starts.count(round2) == 1
    # Agent events are logged under the record names of their review/fix session.
    prompts = [e["step_name"] for e in events if e["kind"] == "prompt"]
    assert prompts == ["review", fix1, fix2, round2]


def test_pr_review_exhausted_rounds_fail_after_recording_every_round(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Intermediate changes_requested don't fail early; after max_rounds the step fails with all rounds recorded."""
    calls = _patch_externals(monkeypatch, verdicts=[CHANGES], clean_first_status=False)
    _write_spec(projects_dir, tmp_path, "review_exhausted", max_rounds=1)
    rec = run_loop("review_exhausted", "review", trigger="on_pr:#7", initial_vars=_initial_vars())
    assert rec["status"] == "fail"
    step = rec["steps"][0]
    assert step["name"] == "review" and step["status"] == "fail"
    assert "changes_requested" in step["summary"]
    assert step["output"] == CHANGES and step["usage"] == {"total_tokens": 1}
    assert [e["name"] for e in step["extra_records"]] == [
        "review · fix 1",
        "review · round 2",
    ]
    assert [e["kind"] for e in step["extra_records"]] == ["fix", "review_round"]
    assert [e["status"] for e in step["extra_records"]] == ["pass", "pass"]
    fix_rec, round_rec = step["extra_records"]
    assert t("steps.pr_review.fix_outcome_committed_pushed", pushed="") in fix_rec["output"]
    assert fix_rec["usage"] == {"total_tokens": 1}
    assert "changes_requested" in round_rec["summary"] and "bug in a.py" in round_rec["summary"]
    assert round_rec["usage"] == {"total_tokens": 1}
    assert len(calls["pushes"]) == 1 and calls["reviews"][-1][1]["event"] == "REQUEST_CHANGES"
    assert len(calls["reviews"]) == 2
    assert parse_run(rec, "p").steps[0].usage.total_tokens == 3


def test_pr_review_publishes_running_extras_while_it_runs(runs_dir, projects_dir, tmp_path, monkeypatch):
    """The overview and step bar see the active review/fix/check round as running in the stored record."""
    from fabrikant.runstore import STORE

    _patch_externals(monkeypatch, verdicts=[CHANGES, APPROVED], clean_first_status=False)
    _write_spec(projects_dir, tmp_path, "review_live", max_rounds=1, fix_checks=["true"])
    agent = pr_review._step_agent_backend
    shell = pr_review._step_shell
    snapshots = []

    def extras_of(ctx):
        stored = STORE.get_record(ctx["run_id"], ctx["project"])
        step = stored["steps"][0]
        assert step["status"] == "running"
        names = [(e["name"], e["status"]) for e in step.get("extra_records", [])]
        assert len(names) == len(set(names)), names
        return names

    def spy_agent(ctx, step, emit, backend, prompt):
        snapshots.append(("agent", step.get("name"), extras_of(ctx)))
        return agent(ctx, step, emit, backend, prompt)

    def spy_shell(ctx, step, emit):
        snapshots.append(("shell", step.get("cmd"), extras_of(ctx)))
        return shell(ctx, step, emit)

    monkeypatch.setattr(pr_review, "_step_agent_backend", spy_agent)
    monkeypatch.setattr(pr_review, "_step_shell", spy_shell)
    rec = run_loop("review_live", "review", trigger="on_pr:#7", initial_vars=_initial_vars())
    assert rec["status"] == "pass"
    assert snapshots == [
        ("agent", "review", []),
        ("agent", "review · fix 1", [("review · fix 1", "running")]),
        ("shell", "true", [("review · fix 1", "running"), ("review · check 1", "running")]),
        (
            "agent",
            "review · round 2",
            [("review · fix 1", "pass"), ("review · check 1", "pass"), ("review · round 2", "running")],
        ),
    ]
    step = rec["steps"][0]
    assert [(e["name"], e["status"]) for e in step["extra_records"]] == [
        ("review · fix 1", "pass"),
        ("review · check 1", "pass"),
        ("review · round 2", "pass"),
    ]
    # The run log shows each end once, the fix round's with its final outcome instead of the agent's summary.
    (log,) = (runs_dir / "review_live").glob("*.log")
    ends = [line for line in log.read_text(encoding="utf-8").splitlines() if "✔ review · fix 1 (" in line]
    assert len(ends) == 1
    assert ends[0].endswith(step["extra_records"][0]["summary"]) and step["extra_records"][0]["summary"]
