"""Protected paths and the ``git_push`` decision request, end to end (ADR proposal 0078, stage 1).

A push that touches a ``decide`` path becomes a request whose subject is the patch; the run waits on it; a human
operator approves (the patch is applied on the remote base and pushed as ONE commit through the code host as the
push identity, fast-forward only) or rejects with a note, which reaches the run. ``block`` refuses. Agents never
respond. The code host is :class:`test_apicommit.FakeGitHub` on a bare repository.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from helpers import http_error
from test_apicommit import FakeGitHub

from fabrikant import apicommit, branchprotection, chat, config, ghapp, gitops, pushpolicy, specs
from fabrikant.decisions import api as decision_api
from fabrikant.decisions import git_push, owner, service, staleness, store
from fabrikant.decisions.model import Actor, RequestConflict, RequestForbidden, RequestInvalid, StaleCheckFailed
from fabrikant.decisions.owner import EffectOwner
from fabrikant.engine import run_loop
from fabrikant.failures import GitError
from fabrikant.hosting import GitHubProvider, HostingError, PushCredential, RepoRef
from fabrikant.relay.workspace import Workspace, branch_name
from fabrikant.runmodel import DecisionStatus
from fabrikant.runs import get_run
from fabrikant.steps import git as git_step

WORKFLOW = ".github/workflows/ci.yml"
REAL_SCOPED_PUSH_CREDENTIAL = GitHubProvider.scoped_push_credential
OPERATOR = Actor.human("ann", "operator")
S = DecisionStatus


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """(repo on main with a bare origin, the bare origin, the fake code host, minted credentials)."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "builder@example.com")
    _git(repo, "config", "user.name", "builder")
    _write(repo, "f.txt", "x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "c1")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(repo, "fetch", "-q", "origin")
    fake = FakeGitHub(origin)
    monkeypatch.setattr(gitops, "_gh_api", fake)
    monkeypatch.setattr(GitHubProvider, "parse_repo", lambda self, ref: RepoRef("github.com", "o", "r"))
    minted: list[str] = []

    def mint(self, repo_ref, identity):
        minted.append(identity)
        return PushCredential(identity=identity, repo="o/r", token="ghs_minted_push_token")

    monkeypatch.setattr(GitHubProvider, "scoped_push_credential", mint)
    monkeypatch.setattr(GitHubProvider, "check_push_identity", lambda *a, **k: None)
    return repo, origin, fake, minted


RULES = """push_identity: workflow_pusher
protected_paths:
  - {paths: [.github/workflows], action: decide}
  - {paths: [secrets/], action: block}
"""


def _spec(projects_dir: Path, repo: Path, name: str = "dp", work: str = "", rules: str = RULES) -> None:
    work = work or f"mkdir -p .github/workflows && echo on-push > {WORKFLOW} && echo hi > app.py"
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {repo}\n{rules}loops:\n  s:\n    steps:\n"
        f"      - {{name: work, type: shell, cmd: {work!r}}}\n"
        "      - {name: push, type: git, branch: feat, commit: {message: change}, push: true}\n"
        "      - name: after\n        type: shell\n        env: {NOTE: '{decision_note}'}\n"
        "        cmd: 'echo \"note=$NOTE\"'\n"
    )


def _resume(req) -> None:
    """Waker as the CLI uses it: resume the waiting run synchronously."""
    run_loop(req.project, "s", trigger="approve", resume_id=req.run_id)


# ── policy and validation ────────────────────────────────────────────────────


def _errors(spec: dict, remote: str | None = None) -> list[str]:
    return pushpolicy.validate(spec, remote=remote)


def test_validation_accepts_rules_and_rejects_bad_ones():
    ok = {"push_identity": "pusher", "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}]}
    assert _errors(ok) == []
    assert _errors({"protected_paths": [{"paths": ["deploy/**"], "action": "block"}]}) == []
    assert "list" in _errors({"protected_paths": "x"})[0]
    assert any("action" in e for e in _errors({"protected_paths": [{"paths": ["a"], "action": "ask"}]}))
    assert any("paths" in e for e in _errors({"protected_paths": [{"paths": [], "action": "block"}]}))
    assert any("unknown keys" in e for e in _errors({"protected_paths": [{"paths": ["a"], "action": "block", "x": 1}]}))
    assert any("push_identity" in e for e in _errors({"protected_paths": [{"paths": ["a"], "action": "decide"}]}))
    assert any("everyday" in e for e in _errors({**ok, "push_identity": "builder"}))
    assert any("must match" in e for e in _errors({**ok, "push_identity": "Bad-Name"}))


@pytest.mark.parametrize("pattern", ["/.github/workflows/", "./a", "a/../b", "a\\b", "."])
def test_validation_rejects_globs_that_never_match_a_repo_path(pattern):
    errors = _errors({"protected_paths": [{"paths": [pattern], "action": "block"}]})
    assert any("never matches" in e for e in errors)


def test_decide_rule_needs_a_code_host_with_the_capability():
    rules = {"push_identity": "pusher", "protected_paths": [{"paths": ["a/"], "action": "decide"}]}
    assert _errors({**rules, "hosting": "gitlab"}) and "SignedPush" in _errors({**rules, "hosting": "gitlab"})[0]
    assert _errors(rules, remote="https://gitlab.example.com/g/p.git")
    assert _errors({**rules, "hosting": "gitlab", "protected_paths": [{"paths": ["a/"], "action": "block"}]}) == []


def test_capability_missing_fails_at_spec_load(projects_dir, tmp_path):
    (projects_dir / "gl.fabrikant.yaml").write_text(
        f"name: gl\nroot: {tmp_path}\nhosting: gitlab\n{RULES}loops:\n  s:\n    steps:\n      - {{type: shell, cmd: 'true'}}\n"
    )
    with pytest.raises(ValueError, match="SignedPush"):
        specs.load_spec(projects_dir / "gl.fabrikant.yaml")


@pytest.mark.parametrize(
    ("path", "covered"),
    [(WORKFLOW, True), (".github/workflows", True), (".github/workflows-old/x.yml", False), ("app.py", False)],
)
def test_a_rule_covers_paths_below_a_directory_without_slash(path, covered):
    policy = pushpolicy.PushPolicy.from_spec({"protected_paths": [{"paths": [".github/workflows"], "action": "block"}]})
    assert bool(policy.matched([path], pushpolicy.PolicyAction.BLOCK)) is covered


def test_policy_reaches_subprocesses_and_back():
    spec = {"protected_paths": [{"paths": ["a/"], "action": "decide"}]}
    env = pushpolicy.subprocess_env(spec)
    handed = pushpolicy.PushContext.from_env(env)
    assert handed.policy == pushpolicy.PushPolicy.from_spec(spec) and handed.run_branch is None  # not in a run
    assert pushpolicy.subprocess_env({}) == {}
    assert pushpolicy.PushContext.from_env({pushpolicy.POLICY_ENV: "not json"}).policy.active is False
    earlier = {pushpolicy.POLICY_ENV: '[{"paths": ["a/"], "action": "decide"}]'}  # the rules alone, as before
    assert pushpolicy.PushContext.from_env(earlier).policy == pushpolicy.PushPolicy.from_spec(spec)


# ── the one push service: every push path is checked ─────────────────────────


@pytest.fixture
def blocked_policy(monkeypatch):
    policy = pushpolicy.PushPolicy.from_spec({"protected_paths": [{"paths": ["secrets/"], "action": "block"}]})
    monkeypatch.setattr(pushpolicy, "current_policy", lambda: policy)


def _commit_on(repo: Path, branch: str, path: str) -> None:
    _git(repo, "checkout", "-q", "-B", branch)
    _write(repo, path, "data\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"touch {path}")


def test_push_branch_refuses_a_block_path(host, blocked_policy):
    repo, origin, _fake, _minted = host
    _commit_on(repo, "feat", "secrets/key.txt")
    with pytest.raises(pushpolicy.PushBlocked, match="secrets/key.txt"):
        apicommit.push_branch(repo, "feat")
    assert _git(origin, "branch", "--list", "feat") == ""


def test_push_branch_api_path_refuses_too(host, blocked_policy):
    repo, origin, _fake, _minted = host
    _commit_on(repo, "feat", "secrets/key.txt")
    with gitops.project_github({gitops.SPEC_COMMIT_VIA_KEY: "api"}), pytest.raises(pushpolicy.PushBlocked):
        apicommit.push_branch(repo, "feat")
    assert _git(origin, "branch", "--list", "feat") == ""


def test_push_cli_refuses_a_block_path(host, monkeypatch, capsys):
    repo, origin, _fake, _minted = host
    _commit_on(repo, "feat", "secrets/key.txt")
    monkeypatch.chdir(repo)
    env = pushpolicy.subprocess_env({"protected_paths": [{"paths": ["secrets/"], "action": "block"}]})
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert apicommit.main([]) != 0
    assert "secrets/key.txt" in capsys.readouterr().err
    assert _git(origin, "branch", "--list", "feat") == ""


def test_relay_push_refuses_a_block_path(host, blocked_policy, monkeypatch):
    repo, _origin, _fake, _minted = host
    _commit_on(repo, branch_name(7), "secrets/key.txt")
    ws = Workspace(repo, 7)
    monkeypatch.setattr(ws, "_authed", lambda *a: pytest.fail("relay pushed past the policy"))
    with pytest.raises(pushpolicy.PushBlocked):
        ws.push("o/r", "tok")


def test_relay_push_refuses_a_decide_path(host, monkeypatch):
    repo, _origin, _fake, _minted = host
    policy = pushpolicy.PushPolicy.from_spec({"protected_paths": [{"paths": [".github/"], "action": "decide"}]})
    monkeypatch.setattr(pushpolicy, "current_policy", lambda: policy)
    _commit_on(repo, branch_name(7), WORKFLOW)
    ws = Workspace(repo, 7)
    monkeypatch.setattr(ws, "_authed", lambda *a: pytest.fail("relay pushed past the policy"))
    with pytest.raises(pushpolicy.PushNeedsDecision):
        ws.push("o/r", "tok")


def test_pr_review_fix_push_goes_through_the_policy(monkeypatch, tmp_path):
    """The pr_review fixer pushes with push_branch: a decide path makes a request, not a push."""
    from fabrikant.steps import pr_review

    plan = pushpolicy.PushPlan(tmp_path, "fix", "h" * 40, "b" * 40, False)
    needs = pushpolicy.PushNeedsDecision(plan, (WORKFLOW,), pushpolicy.PushPolicy())

    def stop(*_a, **_k):
        raise needs

    seen = {}
    monkeypatch.setattr(pr_review, "push_branch", stop)
    monkeypatch.setattr(
        pr_review, "request_push_decision", lambda ctx, n, wait: seen.update(needs=n, wait=wait) or {"ok": False}
    )
    monkeypatch.setattr(pr_review, "_step_agent_backend", lambda *a: {"ok": True})
    monkeypatch.setattr(pr_review, "_run_fix_checks", lambda *a: None)
    answers = {"status": " M x", "rev-parse": "fix"}
    monkeypatch.setattr(pr_review, "_git", lambda ctx, base, cmd, *a: answers.get(cmd, ""))
    monkeypatch.setattr(pr_review, "_fix_step", lambda ctx, step: {"backend": "x"})

    res = pr_review._fix_round([], "", {"workdir": str(tmp_path), "run_id": "r"}, {}, lambda m: None)

    assert res == {"ok": False} and seen == {"needs": needs, "wait": False}


def test_no_rules_pushes_as_before(host, monkeypatch):
    repo, origin, _fake, _minted = host
    monkeypatch.setattr(pushpolicy, "current_policy", lambda: pushpolicy.PushPolicy())
    _commit_on(repo, "feat", "secrets/key.txt")
    assert apicommit.push_branch(repo, "feat") == "push feat"
    assert _git(origin, "rev-parse", "feat") == _git(repo, "rev-parse", "feat")


# ── run: pause on a request, approve, push, resume ───────────────────────────


@pytest.mark.usefixtures("runs_dir")
def test_run_waits_then_approval_pushes_one_commit_as_push_identity(host, projects_dir):
    repo, origin, fake, minted = host
    _spec(projects_dir, repo)

    rec = run_loop("dp", "s")

    assert rec["status"] == "needs_approval" and rec["waiting_step"] == "push"
    request_id = rec["approval"]["decision_request"]
    req = service.get(request_id)
    assert req.kind == "git_push" and req.status is S.PENDING and req.run_id == rec["id"]
    assert req.source == f"run:{rec['id']}" and req.subject["new_branch"] is True
    assert req.subject["base_sha"] == _git(repo, "rev-parse", "main")
    assert f"+++ b/{WORKFLOW}" in req.subject["patch"] and "+++ b/app.py" in req.subject["patch"]
    assert "Co-authored-by: builder <builder@example.com>" in req.subject["message"]
    assert _git(origin, "branch", "--list", "feat") == "" and minted == []  # nothing pushed, no token yet
    run_head_tree = _git(repo, "rev-parse", "feat^{tree}")

    decided = service.respond(request_id, "approve", "ok, CI change expected", actor=OPERATOR, wake=_resume)

    assert decided.status is S.APPLIED, decided.result
    pushed = _git(origin, "rev-parse", "feat")
    assert pushed in (decided.result or "") and minted == ["workflow_pusher"]
    assert _git(origin, "rev-list", "--count", f"main..{pushed}") == "1"  # ONE commit, intermediate ones not published
    assert _git(origin, "rev-parse", f"{pushed}^") == req.subject["base_sha"]
    assert _git(origin, "rev-parse", f"{pushed}^{{tree}}") == run_head_tree  # display == effect
    assert _git(origin, "log", "-1", "--format=%an", pushed) == "bot[bot]"  # the host's identity, signed
    assert "Co-authored-by: builder" in _git(origin, "log", "-1", "--format=%B", pushed)
    assert all(not (isinstance(c, tuple) and c[0] == "PATCH") for c in fake.calls)  # created, never forced
    assert _git(repo, "rev-parse", "feat") == pushed  # the run's local branch follows the pushed commit

    final = get_run(rec["id"], "dp")
    assert final["status"] == "pass", final
    assert [s["status"] for s in final["steps"]] == ["pass", "pass", "pass"]
    assert final["vars"]["decision_status"] == "applied" and final["vars"]["decision_note"] == "ok, CI change expected"


@pytest.mark.usefixtures("runs_dir")
def test_resume_after_an_approved_push_reconciles_a_restored_workspace_and_pushes_again(host, projects_dir):
    """ADR 0075 stage 3 / #339: a resumed run from its stored workspace continues on the pushed commit, so a
    later commit can still be pushed (instead of failing the ancestor check on the old intermediate commit)."""
    repo, origin, _fake, _minted = host
    (projects_dir / "dp.fabrikant.yaml").write_text(
        f"name: dp\nroot: {repo}\nrepo: {{branch: main}}\n{RULES}loops:\n  s:\n    steps:\n"
        f"      - {{name: work, type: shell, cmd: 'mkdir -p .github/workflows && echo on-push > {WORKFLOW} && echo hi > app.py'}}\n"
        "      - {name: push, type: git, branch: feat, commit: {message: change}, push: true}\n"
        '      - {name: check, type: shell, cmd: \'test "$(git rev-parse HEAD)" = "$(git rev-parse origin/feat)"\'}\n'
        "      - {name: fix, type: shell, cmd: 'echo fix > fix.txt'}\n"
        "      - {name: ship, type: git, commit: {message: 'fix: follow-up'}, push: true}\n"
    )
    rec = run_loop("dp", "s")
    assert rec["status"] == "needs_approval" and rec["waiting_step"] == "push"
    request_id = rec["approval"]["decision_request"]
    decided = service.respond(request_id, "approve", actor=OPERATOR)
    assert decided.status is S.APPLIED and decided.context[git_push.PUSHED_SHA_CONTEXT] == _git(
        origin, "rev-parse", "feat"
    )
    pushed = _git(origin, "rev-parse", "feat")

    # A fresh process (ADR 0075 stage 3): the live worktree is gone; only the stored workspace bundle remains.
    worktree = config.WORKTREES_DIR / "dp" / rec["id"]
    assert worktree.is_dir()
    shutil.rmtree(worktree)
    _git(repo, "worktree", "prune")

    final = run_loop("dp", "s", resume_id=rec["id"])

    assert final["status"] == "pass", final
    assert [s["status"] for s in final["steps"]] == ["pass", "pass", "pass", "pass", "pass"]
    new_head = _git(origin, "rev-parse", "feat")
    assert new_head != pushed
    assert _git(repo, "merge-base", "--is-ancestor", pushed, new_head) == ""
    assert _git(origin, "show", "feat:fix.txt") == "fix"


@pytest.mark.usefixtures("runs_dir")
def test_resume_after_an_approved_push_moves_a_detached_paused_worktree(host, projects_dir):
    """#334/#339: pausing released the worktree's branch (HEAD detached at the old commit); the resume restores
    it at the pushed commit and the next push still builds on the remote head."""
    repo, origin, _fake, _minted = host
    (projects_dir / "dp.fabrikant.yaml").write_text(
        f"name: dp\nroot: {repo}\nrepo: {{branch: main}}\n{RULES}loops:\n  s:\n    steps:\n"
        f"      - {{name: work, type: shell, cmd: 'mkdir -p .github/workflows && echo on-push > {WORKFLOW} && echo hi > app.py'}}\n"
        "      - {name: push, type: git, branch: feat, commit: {message: change}, push: true}\n"
        '      - {name: check, type: shell, cmd: \'test "$(git rev-parse HEAD)" = "$(git rev-parse origin/feat)"\'}\n'
        "      - {name: fix, type: shell, cmd: 'echo fix > fix.txt'}\n"
        "      - {name: ship, type: git, commit: {message: 'fix: follow-up'}, push: true}\n"
    )
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    worktree = config.WORKTREES_DIR / "dp" / rec["id"]
    old_head = _git(worktree, "rev-parse", "HEAD")
    assert _git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # pause released the branch
    service.respond(request_id, "approve", actor=OPERATOR)
    pushed = _git(origin, "rev-parse", "feat")
    assert pushed != old_head

    final = run_loop("dp", "s", resume_id=rec["id"])

    assert final["status"] == "pass", final
    assert [s["status"] for s in final["steps"]] == ["pass", "pass", "pass", "pass", "pass"]
    new_head = _git(origin, "rev-parse", "feat")
    assert new_head != pushed
    assert _git(origin, "merge-base", "--is-ancestor", pushed, new_head) == ""
    assert _git(origin, "show", "feat:fix.txt") == "fix"


@pytest.mark.usefixtures("runs_dir")
def test_a_resumed_push_tree_mismatch_stops_the_run_naming_both_commits(host, projects_dir):
    repo, origin, _fake, _minted = host
    (projects_dir / "dp.fabrikant.yaml").write_text(
        f"name: dp\nroot: {repo}\nrepo: {{branch: main}}\n{RULES}loops:\n  s:\n    steps:\n"
        f"      - {{name: work, type: shell, cmd: 'mkdir -p .github/workflows && echo on-push > {WORKFLOW} && echo hi > app.py'}}\n"
        "      - {name: push, type: git, branch: feat, commit: {message: change}, push: true}\n"
        "      - {name: after, type: shell, cmd: 'true'}\n"
    )
    rec = run_loop("dp", "s")
    worktree = config.WORKTREES_DIR / "dp" / rec["id"]
    run_head = _git(worktree, "rev-parse", "HEAD")
    request_id = rec["approval"]["decision_request"]
    service.respond(request_id, "approve", actor=OPERATOR)
    pushed = _git(origin, "rev-parse", "feat")
    # Another commit with a different tree as the recorded pushed SHA: the restored workspace must not change.
    _git(repo, "checkout", "-q", "-B", "other", "main")
    _write(repo, "other.txt", "other\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "other")
    other = _git(repo, "rev-parse", "HEAD")
    store.decision_store().add_context(request_id, {git_push.PUSHED_SHA_CONTEXT: other})
    shutil.rmtree(worktree)
    _git(repo, "worktree", "prune")

    ended = run_loop("dp", "s", resume_id=rec["id"])

    assert ended["status"] == "error"
    assert other in ended["error"] and run_head in ended["error"]
    assert _git(origin, "rev-parse", "feat") == pushed  # nothing pushed


@pytest.mark.usefixtures("runs_dir")
def test_rejection_needs_a_note_and_the_note_reaches_the_run(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]

    with pytest.raises(RequestInvalid, match="note"):
        service.respond(request_id, "reject", "  ", actor=OPERATOR, wake=_resume)
    decided = service.respond(request_id, "reject", "keep the job timeout at 60 min", actor=OPERATOR, wake=_resume)

    assert decided.status is S.REJECTED and decided.note == "keep the job timeout at 60 min"
    assert decided.decided_by == "ann" and decided.decided_at
    final = get_run(rec["id"], "dp")
    push = next(s for s in final["steps"] if s["name"] == "push")
    assert push["status"] == "fail" and "keep the job timeout at 60 min" in push["summary"]
    assert final["vars"]["decision_note"] == "keep the job timeout at 60 min"
    assert final["vars"]["decision_response"] == "reject"
    assert minted == [] and _git(origin, "branch", "--list", "feat") == ""


@pytest.mark.usefixtures("runs_dir")
def test_agent_actors_cannot_respond(host, projects_dir):
    repo, _origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    for agent in (Actor.agent(f"run:{rec['id']}"), Actor.agent("mcp:session"), Actor.agent("chat:ann")):
        with pytest.raises(RequestForbidden):
            service.respond(request_id, "approve", actor=agent)
    with pytest.raises(RequestForbidden):
        service.respond(request_id, "approve", actor=Actor.human("vic", "viewer"))
    assert service.get(request_id).status is S.PENDING


@pytest.mark.usefixtures("runs_dir")
def test_a_resume_while_pending_keeps_the_run_waiting(host, projects_dir):
    repo, origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")

    again = run_loop("dp", "s", trigger="approve", resume_id=rec["id"])

    assert again["status"] == "needs_approval"
    assert again["approval"]["decision_request"] == rec["approval"]["decision_request"]
    assert _git(origin, "branch", "--list", "feat") == ""


@pytest.mark.usefixtures("runs_dir")
def test_moved_remote_makes_the_request_stale(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    # Someone creates the branch on the remote meanwhile.
    _git(repo, "push", "-q", "origin", "main:refs/heads/feat")

    decided = service.respond(request_id, "approve", actor=OPERATOR, wake=chat.wake_waiting_run)

    assert decided.status is S.STALE and "now exists" in (decided.result or "")
    assert decided.decided_by == staleness.STALE_ACTOR and decided.decided_at
    assert minted == []
    ended = get_run(rec["id"], "dp")
    assert ended["status"] == "rejected"  # ended, never resumed into the push: the next trigger redoes the work
    assert "went stale" in _run_log("dp", rec["id"])
    with pytest.raises(RequestConflict):
        service.respond(request_id, "approve", actor=OPERATOR)


def _run_log(project: str, run_id: str) -> str:
    return (config.RUNS_DIR / project / f"{run_id}.log").read_text(encoding="utf-8")


def _existing_branch_request(host, projects_dir) -> tuple[dict, str]:
    """A run that pushes to the existing remote branch ``feat`` waits on its git_push request (the live case of
    #378: an open PR's branch)."""
    repo, _origin, _fake, _minted = host
    _git(repo, "push", "-q", "origin", "main:refs/heads/feat")
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    assert service.get(request_id).subject["new_branch"] is False
    return rec, request_id


def _move_remote_branch(repo: Path) -> str:
    """pr-sync merged main into the PR branch: the remote branch moves past the request's base."""
    _git(repo, "checkout", "-q", "-b", "sync", "origin/feat")
    _write(repo, "synced.txt", "from main\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "merge main")
    _git(repo, "push", "-q", "origin", "sync:refs/heads/feat")
    return _git(repo, "rev-parse", "sync")


@pytest.mark.usefixtures("runs_dir")
def test_a_moved_branch_is_stored_stale_on_read_and_ends_the_run(host, projects_dir):
    repo, _origin, _fake, minted = host
    rec, request_id = _existing_branch_request(host, projects_dir)
    assert service.detail(request_id, wake=chat.wake_waiting_run)["status"] == "pending"
    moved = _move_remote_branch(repo)

    detail = service.detail(request_id, wake=chat.wake_waiting_run)

    assert detail["status"] == "stale" and moved[:12] in detail["stale_reason"]
    stored = service.get(request_id)
    assert stored.status is S.STALE and stored.result == detail["stale_reason"] and stored.decided_at
    ended = get_run(rec["id"], "dp")
    assert ended["status"] == "rejected" and "went stale" in _run_log("dp", rec["id"])
    listed = decision_api.list_payload({"status": "stale"})["items"]
    assert [(i["id"], i["stale_reason"]) for i in listed] == [(request_id, stored.result)]
    assert decision_api.list_payload({})["items"] == []  # no longer pending
    with pytest.raises(RequestConflict):
        service.respond(request_id, "approve", actor=OPERATOR)
    assert minted == []


@pytest.mark.usefixtures("runs_dir")
def test_the_reconcile_stores_a_moved_branch_stale_and_ends_the_run(host, projects_dir):
    repo, _origin, _fake, _minted = host
    rec, request_id = _existing_branch_request(host, projects_dir)
    assert staleness.reconcile_pending(wake=chat.wake_waiting_run) == []  # current: untouched
    _move_remote_branch(repo)

    assert staleness.reconcile_pending(wake=chat.wake_waiting_run) == [request_id]

    assert service.get(request_id).status is S.STALE
    assert get_run(rec["id"], "dp")["status"] == "rejected"
    assert staleness.reconcile_pending(wake=chat.wake_waiting_run) == []  # once


@pytest.mark.usefixtures("runs_dir")
def test_a_host_error_never_marks_stale(host, projects_dir, monkeypatch):
    rec, request_id = _existing_branch_request(host, projects_dir)
    calls: list[str] = []

    def unreachable(self, branch):
        calls.append(branch)
        raise GitError("git ls-remote failed: Could not resolve host: github.com", "")

    monkeypatch.setattr(git_push.Project, "remote_head", unreachable)

    assert staleness.reconcile_pending(wake=chat.wake_waiting_run) == []
    detail = service.detail(request_id, wake=chat.wake_waiting_run)
    assert detail["status"] == "pending" and "could not check" in detail["stale_reason"]
    with pytest.raises(StaleCheckFailed):
        service.respond(request_id, "approve", actor=OPERATOR, wake=chat.wake_waiting_run)
    assert service.get(request_id).status is S.PENDING
    assert get_run(rec["id"], "dp")["status"] == "needs_approval"


@pytest.mark.usefixtures("runs_dir")
def test_host_lookups_are_cached_per_reconcile_poll(host, projects_dir, monkeypatch):
    _rec, first = _existing_branch_request(host, projects_dir)
    second = service.create(
        "git_push",
        dict(service.get(first).subject),
        actor=Actor.agent("run:x"),
        project="dp",
        run_id=service.get(first).run_id,
        blocks=False,
    )
    asked: list[str] = []
    real = git_push.Project.remote_head

    def counting(self, branch):
        asked.append(branch)
        return real(self, branch)

    monkeypatch.setattr(git_push.Project, "remote_head", counting)

    assert staleness.reconcile_pending() == []
    assert asked == ["feat"]  # two requests on one branch: one lookup per poll
    assert {service.get(first).status, service.get(second.id).status} == {S.PENDING}


# ── the project's own token file, outside a run ─────────────────────────────


PROJECT_TOKEN = "project-token"


@pytest.fixture
def remote_tokens(tmp_path, monkeypatch, host, projects_dir) -> list[tuple[str, str]]:
    """Project ``dp`` whose token is only in its ``github_env_file``; records (git command, token) of every remote
    git command."""
    for name in gitops.GH_TOKEN_ENV.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(tmp_path / "no-global-tokens.env"))
    env_file = tmp_path / "project.env"
    env_file.write_text(f"{gitops.GH_TOKEN_ENV['dev']}={PROJECT_TOKEN}\n")
    _spec(projects_dir, host[0], rules=f"{gitops.SPEC_ENV_FILE_KEY}: {env_file}\n{RULES}")
    seen: list[tuple[str, str]] = []
    real = gitops._git_remote

    def recording(repo_root, *args, **kwargs):
        seen.append((args[0], gitops._gh_token_safe()))
        return real(repo_root, *args, **kwargs)

    monkeypatch.setattr(gitops, "_git_remote", recording)
    return seen


def _only_project_token(seen: list[tuple[str, str]]) -> bool:
    return bool(seen) and {token for _cmd, token in seen} == {PROJECT_TOKEN}


@pytest.mark.usefixtures("runs_dir")
def test_checks_and_approval_ask_the_remote_with_the_projects_token(remote_tokens):
    """The server checks and applies requests outside a run: the project's token file must count there too."""
    request_id = run_loop("dp", "s")["approval"]["decision_request"]
    assert gitops._gh_token_safe() == ""  # outside the run there is no token

    remote_tokens.clear()
    assert staleness.reconcile_pending() == []
    assert _only_project_token(remote_tokens)

    remote_tokens.clear()
    req = service.get(request_id)
    service.create(
        "git_push", dict(req.subject), actor=Actor.agent("run:x"), project="dp", run_id=req.run_id, blocks=False
    )
    assert _only_project_token(remote_tokens)

    remote_tokens.clear()
    done = service.respond(request_id, "approve", actor=OPERATOR, wake=lambda _req: None)
    assert done.status is S.APPLIED and _only_project_token(remote_tokens)
    assert gitops._gh_token_safe() == ""  # and it does not leak out of the request


@pytest.fixture
def host_api_tokens(remote_tokens, projects_dir, monkeypatch) -> Iterator[list[tuple[str, str]]]:
    """``remote_tokens`` for a project with a repository on the host; records (lookup, token) of every host question
    about protected branches."""
    spec = projects_dir / "dp.fabrikant.yaml"
    spec.write_text(spec.read_text() + "github: o/r\n")
    asked: list[tuple[str, str]] = []

    def default_branch(self, ref):
        asked.append(("default_branch", self._token()))
        return "release"

    def branch_rules(self, ref, branch):
        asked.append(("branch_rules", self._token()))
        return frozenset()

    monkeypatch.setattr(GitHubProvider, "default_branch", default_branch)
    monkeypatch.setattr(GitHubProvider, "branch_rules", branch_rules)
    branchprotection.clear_cache()
    yield asked
    branchprotection.clear_cache()


@pytest.mark.usefixtures("runs_dir")
def test_protected_branches_are_asked_with_the_projects_token(host_api_tokens, monkeypatch):
    req = service.get(run_loop("dp", "s")["approval"]["decision_request"])
    both = [("default_branch", PROJECT_TOKEN), ("branch_rules", PROJECT_TOKEN)]

    def create():
        return service.create(
            "git_push",
            dict(req.subject),
            actor=Actor.agent("run:x"),
            project="dp",
            run_id=req.run_id,
            blocks=False,
        )

    branchprotection.clear_cache()
    host_api_tokens.clear()
    create()
    assert host_api_tokens == both

    branchprotection.clear_cache()
    host_api_tokens.clear()
    assert service.respond(req.id, "approve", actor=OPERATOR, wake=lambda _req: None).status is S.APPLIED
    assert host_api_tokens == both

    branchprotection.clear_cache()
    monkeypatch.setattr(GitHubProvider, "default_branch", lambda self, ref: "feat" if self._token() else "")
    with pytest.raises(RequestInvalid, match="protected branch"):  # known only from the host
        create()


@pytest.mark.usefixtures("runs_dir")
def test_projects_on_one_repository_do_not_share_a_remote_answer(host, projects_dir, monkeypatch):
    for name in ("dp", "other"):
        _spec(projects_dir, host[0], name=name)
    reqs = [service.get(run_loop(name, "s")["approval"]["decision_request"]) for name in ("dp", "other")]
    asked: list[str] = []

    def remote_head(self, branch):
        asked.append(self.name)
        if self.name == "dp":
            raise GitError("bad token file", "")
        return None

    monkeypatch.setattr(git_push.Project, "remote_head", remote_head)
    with staleness.host_lookups():
        with pytest.raises(GitError, match="bad token file"):
            git_push.GitPush().stale_reason(reqs[0])
        assert git_push.GitPush().stale_reason(reqs[1]) == ""
    assert asked == ["dp", "other"]


@pytest.mark.usefixtures("runs_dir")
def test_approval_reads_the_current_policy_inside_a_reconcile_poll(host, projects_dir):
    _spec(projects_dir, host[0])
    request_id = run_loop("dp", "s")["approval"]["decision_request"]
    kind = git_push.GitPush()
    with staleness.host_lookups():
        assert kind.stale_reason(service.get(request_id)) == ""  # the poll has read the project
        _spec(projects_dir, host[0], rules=RULES.replace("secrets/", "app.py"))
        with pytest.raises(GitError, match="app.py"):
            kind.apply(_approve_only(request_id))


@pytest.mark.usefixtures("runs_dir")
def test_recovery_asks_the_remote_with_the_projects_token(remote_tokens):
    request_id = run_loop("dp", "s")["approval"]["decision_request"]
    git_push.GitPush().apply(_approve_only(request_id))  # pushed, then the process died
    remote_tokens.clear()

    service.recover(wake=lambda _req: None)

    assert service.get(request_id).status is S.APPLIED and _only_project_token(remote_tokens)


@pytest.mark.usefixtures("runs_dir")
def test_review_and_file_view_fetch_with_the_projects_token(remote_tokens, monkeypatch):
    req = service.get(run_loop("dp", "s")["approval"]["decision_request"])
    monkeypatch.setattr(git_push.Project, "has_object", lambda self, sha: False)  # the base must be fetched

    for view in (lambda: git_push.GitPush().review(req), lambda: git_push.GitPush().file_view(req, "app.py")):
        remote_tokens.clear()
        assert view()
        assert _only_project_token(remote_tokens)


@pytest.mark.usefixtures("runs_dir")
def test_tree_mismatch_with_the_run_commit_fails(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    req = service.get(rec["approval"]["decision_request"])
    # A request whose recorded run commit has another tree than base + patch.
    _write(repo, "other.txt", "o\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "other")
    forged = service.create(
        "git_push",
        req.subject,
        actor=Actor.agent("run:x"),
        project="dp",
        run_id=rec["id"],
        context={"head_sha": _git(repo, "rev-parse", "HEAD")},
    )

    decided = service.respond(forged.id, "approve", actor=OPERATOR)

    assert decided.status is S.FAILED and "differs" in (decided.result or "")
    assert minted == [] and _git(origin, "branch", "--list", "feat") == ""


@pytest.mark.usefixtures("runs_dir")
def test_review_shows_exactly_the_patch_protected_first(host, projects_dir):
    repo, _origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    detail = service.detail(rec["approval"]["decision_request"])
    files = detail["review"]["files"]
    assert [f["path"] for f in files] == [WORKFLOW, "app.py"]
    assert [f["protected"] for f in files] == [True, False]
    assert all(f["patch"] in detail["subject"]["patch"] for f in files)
    assert detail["stale_reason"] == ""


@pytest.mark.usefixtures("runs_dir")
def test_file_view_is_the_base_with_the_patch_applied(host, projects_dir):
    repo, _origin, _fake, _minted = host
    _write(repo, "app.py", "one\ntwo\nthree\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "app")
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(repo, "fetch", "-q", "origin")
    _spec(
        projects_dir,
        repo,
        work=f"mkdir -p .github/workflows && echo on > {WORKFLOW} && printf 'one\\nTWO\\nthree\\n' > app.py",
    )
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    # The worktree changes afterwards: the view comes from base + subject, never from it.
    _write(repo, "app.py", "agent rewrote it\n")

    view = service.file_view(request_id, "app.py")

    assert view == {"path": "app.py", "deleted": False, "content": "one\nTWO\nthree\n", "changed_lines": [2]}
    assert service.file_view(request_id, "f.txt")["content"] == "x\n"  # an untouched file of the base
    with pytest.raises(RequestInvalid):
        service.file_view(request_id, "missing.txt")


# ── refused subjects: complete or refused, never cut or masked ───────────────


def _subject(repo: Path, patch: str, **kw) -> dict:
    return {"branch": "feat", "base_sha": _git(repo, "rev-parse", "main"), "message": "m", "patch": patch, **kw}


def _patch(repo: Path, path: str, data: bytes | str) -> str:
    """git diff of a working change to ``path`` against main, then undone."""
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data.encode() if isinstance(data, str) else data)
    _git(repo, "add", "-N", path)
    out = subprocess.run(
        ["git", "-C", str(repo), "diff", "--no-color", "--no-ext-diff", "--full-index", "main", "--", path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    _git(repo, "rm", "-q", "--cached", "-f", path)
    target.unlink()
    return out


@pytest.fixture
def project(host, projects_dir, runs_dir):
    repo = host[0]
    _spec(projects_dir, repo)
    return repo


def _bound_run(branch: str) -> str:
    """A stored run of ``dp`` bound to push ``branch`` (a git_push request must name its run)."""
    from fabrikant.runstore import STORE

    run_id = f"20261206-{uuid.uuid4().hex[:6]}-s"
    record = {"id": run_id, "loop": "s", "status": "running", "started": "t", "steps": [], "push_branch": branch}
    STORE.create("dp", run_id, record)
    return run_id


def _create(subject: dict):
    run_id = _bound_run(str(subject.get("branch") or "feat"))
    return service.create("git_push", subject, actor=Actor.agent("mcp:s"), project="dp", run_id=run_id)


def test_a_valid_patch_is_stored_whole(project):
    patch = _patch(project, WORKFLOW, "hello\n")
    assert _create(_subject(project, patch)).subject["patch"] == patch


def test_binary_change_is_refused(project):
    with pytest.raises(RequestInvalid, match="binary"):
        _create(_subject(project, _patch(project, "logo.bin", b"\x00\x01\x02")))


def test_gitattributes_made_non_text_is_refused(project):
    _write(project, ".gitattributes", ".github/** -diff\n")
    try:
        with pytest.raises(RequestInvalid, match="binary"):
            _create(_subject(project, _patch(project, WORKFLOW, "on: push\n")))
    finally:
        (project / ".gitattributes").unlink()


def test_symlink_on_a_protected_path_is_refused(project):
    (project / ".github").mkdir()
    (project / ".github" / "workflows").symlink_to("/etc")
    _git(project, "add", ".github")
    patch = subprocess.run(
        ["git", "-C", str(project), "diff", "--cached", "--full-index", "main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    _git(project, "rm", "-q", "--cached", "-r", ".github")
    with pytest.raises(RequestInvalid, match="symlink"):
        _create(_subject(project, patch))


def test_secret_shaped_value_is_refused_not_masked(project):
    with pytest.raises(RequestInvalid, match="secret"):
        _create(_subject(project, _patch(project, "app.py", "token = 'ghp_" + "a" * 36 + "'\n")))
    references = _patch(project, WORKFLOW, "env:\n  T: ${{ secrets.TOKEN }}\n  U: https://x:${TOKEN}@host/\n")
    assert _create(_subject(project, references)).status is S.PENDING  # references are no secrets


def test_oversize_patch_is_refused_not_cut(project, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_GIT_PUSH_MAX_CHARS", 100)
    patch = _patch(project, "app.py", "x" * 200 + "\n")
    with pytest.raises(
        RequestInvalid, match=rf"{len(patch) + 1}.*more than the 100 allowed by FABRIKANT_GIT_PUSH_MAX_CHARS"
    ):
        _create(_subject(project, patch))


def test_larger_setting_raises_the_cap(project, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_GIT_PUSH_MAX_CHARS", 100)
    monkeypatch.setenv(config.GIT_PUSH_MAX_CHARS_ENV, "500")
    patch = _patch(project, WORKFLOW, "x" * 200 + "\n")
    assert _create(_subject(project, patch)).status is S.PENDING


def test_invalid_setting_is_reported_and_keeps_default_cap(project, monkeypatch, caplog):
    monkeypatch.setattr(config, "DEFAULT_GIT_PUSH_MAX_CHARS", 100)
    monkeypatch.setenv(config.GIT_PUSH_MAX_CHARS_ENV, "not-a-number")
    with caplog.at_level("WARNING"), pytest.raises(RequestInvalid, match="more than the 100"):
        _create(_subject(project, _patch(project, "app.py", "x" * 200 + "\n")))
    assert "FABRIKANT_GIT_PUSH_MAX_CHARS" in caplog.text


def test_too_long_message_is_refused_with_its_own_limit(project, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_GIT_PUSH_MAX_CHARS", 1_000_000)
    message = "m" * (git_push.MESSAGE_MAX_CHARS + 1)
    with pytest.raises(RequestInvalid, match=rf"message has {len(message)} characters, more than the 10000"):
        _create(_subject(project, _patch(project, "app.py", "ok\n"), message=message))


def test_patch_that_does_not_apply_is_refused(project):
    patch = _patch(project, "f.txt", "changed\n").replace("-x", "-not the base content")
    with pytest.raises(RequestInvalid, match="does not apply"):
        _create(_subject(project, patch))


@pytest.mark.parametrize(
    ("override", "match"),
    [({"branch": "../x"}, ""), ({"base_sha": "abc"}, "sha"), ({"extra": 1}, "unknown"), ({"message": ""}, "message")],
)
def test_malformed_subjects_are_refused(project, override, match):
    with pytest.raises(RequestInvalid, match=match or None):
        _create({**_subject(project, _patch(project, "app.py", "a\n")), **override})


def test_withdraw_by_source_or_operator_only(project):
    req = _create(_subject(project, _patch(project, WORKFLOW, "w\n")))
    with pytest.raises(RequestForbidden):
        service.withdraw(req.id, actor=Actor.agent("mcp:other"))
    assert service.withdraw(req.id, actor=Actor.agent("mcp:s")).status is S.WITHDRAWN
    assert store.decision_store().require(req.id).decided_by == "mcp:s"


@pytest.mark.usefixtures("runs_dir")
def test_cli_shows_the_diff_and_its_rejection_resumes_the_run(host, projects_dir, capsys):
    from fabrikant import cli

    repo, _origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]

    cli.main(["requests", "show", request_id])
    shown = capsys.readouterr().out
    assert f"=== {WORKFLOW} [protected]" in shown and "+on-push" in shown

    cli.main(["requests", "reject", request_id, "--note", "use the shared workflow"])

    # ADR 0099: the CLI records the rejection only; the server's requeue resumes the run into the rejection.
    assert get_run(rec["id"], "dp")["status"] == "needs_approval"
    assert rec["id"] in chat.requeue_approved_runs()
    deadline = time.time() + 20
    final = get_run(rec["id"], "dp")
    while final["status"] in ("needs_approval", "running", "queued") and time.time() < deadline:
        time.sleep(0.1)
        final = get_run(rec["id"], "dp")

    assert final["status"] == "fail" and final["vars"]["decision_note"] == "use the shared workflow"
    assert service.get(request_id).decided_by.startswith("cli:")


@pytest.mark.parametrize("key", ["approval_paths", "push_identity"])
def test_the_replaced_step_level_gate_is_refused(projects_dir, tmp_path, key):
    """A spec written for the stage-1 step gate must not load and push unguarded."""
    value = "[.github/]" if key == "approval_paths" else "pusher"
    path = projects_dir / "old.fabrikant.yaml"
    path.write_text(
        f"name: old\nroot: {tmp_path}\nloops:\n  s:\n    steps:\n"
        f"      - {{type: git, branch: b, push: true, {key}: {value}}}\n"
    )
    with pytest.raises(ValueError, match="protected_paths"):
        specs.load_spec(path)


# ── secrets: only what the push adds ──────────────────────────────────────────

FAKE_TOKEN = "ghp_" + "a" * 36


def _commit_main(repo: Path, path: str, text: str) -> None:
    _write(repo, path, text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"add {path}")
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(repo, "fetch", "-q", "origin")


def test_removing_a_hardcoded_token_is_allowed_adding_one_is_refused(project):
    _commit_main(project, WORKFLOW, f"env:\n  T: {FAKE_TOKEN}\n  U: keep\n")
    removal = _patch(project, WORKFLOW, "env:\n  T: ${{ secrets.T }}\n  U: keep\n")
    assert f"-  T: {FAKE_TOKEN}" in removal  # the removed line still shows the token
    assert _create(_subject(project, removal)).status is S.PENDING
    addition = _patch(project, "app.py", f"token = '{FAKE_TOKEN}'\n")
    with pytest.raises(RequestInvalid, match="secret"):
        _create(_subject(project, addition))
    with pytest.raises(RequestInvalid, match="secret"):
        _create(_subject(project, removal, message=f"rotate {FAKE_TOKEN}"))  # the message is checked too


# ── base: a published commit ─────────────────────────────────────────────────


def test_a_base_that_is_not_on_the_remote_is_refused(project):
    _git(project, "commit", "-q", "--allow-empty", "-m", "local only")
    local = _git(project, "rev-parse", "HEAD")  # same tree as main, so main's patch applies on it
    patch = _patch(project, WORKFLOW, "hello\n")
    with pytest.raises(RequestInvalid, match="not on the remote"):
        _create({**_subject(project, patch), "base_sha": local, "new_branch": True})
    published = _git(project, "rev-parse", "origin/main")
    assert _create({**_subject(project, patch), "base_sha": published, "new_branch": True}).status is S.PENDING
    _git(project, "push", "-q", "origin", "HEAD:refs/heads/other")
    assert _create({**_subject(project, patch), "base_sha": local, "new_branch": True}).status is S.PENDING


@pytest.mark.usefixtures("runs_dir")
def test_a_base_that_is_not_an_ancestor_of_the_run_commit_fails(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    req = service.get(rec["approval"]["decision_request"])
    _git(repo, "checkout", "-q", "--orphan", "unrelated")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "unrelated root")
    forged = service.create(
        "git_push",
        req.subject,
        actor=Actor.agent("run:x"),
        project="dp",
        run_id=rec["id"],
        context={"head_sha": _git(repo, "rev-parse", "HEAD")},
    )
    decided = service.respond(forged.id, "approve", actor=OPERATOR)
    assert decided.status is S.FAILED and "not an ancestor" in (decided.result or "")
    assert minted == [] and _git(origin, "branch", "--list", "feat") == ""


# ── blocks: on the request ───────────────────────────────────────────────────


def test_pr_review_fix_requests_do_not_block(monkeypatch, tmp_path):
    seen = {}

    def fake_request(needs, **kw):
        seen.update(kw)
        return service.DecisionRequest(
            id="dr_" + "1" * 24, kind="git_push", source="run:r", subject={}, requested_by="run:r", requested_at="t"
        )

    monkeypatch.setattr(git_push, "request_push", fake_request)
    plan = pushpolicy.PushPlan(tmp_path, "fix", "h" * 40, "b" * 40, False)
    needs = pushpolicy.PushNeedsDecision(plan, (WORKFLOW,), pushpolicy.PushPolicy())
    ctx = {"project": "dp", "run_id": "r"}

    held = git_step.request_push_decision(ctx, needs, wait=False)
    assert held["ok"] is False and seen["blocks"] is False
    waits = git_step.request_push_decision(ctx, needs, wait=True)
    assert waits["needs_approval"] is True and seen["blocks"] is True


@pytest.mark.usefixtures("runs_dir")
def test_a_non_blocking_request_does_not_wake_its_run(host, projects_dir):
    repo = host[0]
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    req = service.get(rec["approval"]["decision_request"])
    assert req.blocks is True  # the kind's default: the git step waits
    loose = service.create(
        "git_push", req.subject, actor=Actor.agent("run:x"), project="dp", run_id=rec["id"], blocks=False
    )
    woken: list[str] = []
    service.respond(loose.id, "reject", "not this one", actor=OPERATOR, wake=lambda r: woken.append(r.id))
    assert woken == []
    service.respond(req.id, "reject", "nor this", actor=OPERATOR, wake=lambda r: woken.append(r.id))
    assert woken == [req.id]


# ── crash between approval and outcome: startup reconciliation ───────────────


# The owner a crash leaves behind: this host and PID, an earlier process run (as after a container restart).
CRASHED = str(EffectOwner(socket.gethostname(), os.getpid(), "crashed-boot"))


def _approve_only(request_id: str, owner: str = CRASHED):
    """The request as a crash leaves it: approved, effect started, no outcome recorded."""
    ds = store.decision_store()
    ds.transition(
        request_id, S.APPROVED, expect=[S.PENDING], response="approve", decided_by="ann", decided_at=store.utc_now()
    )
    return ds.mark_effect_started(request_id, owner)


def _counting_resume(woken: list[str]):
    def wake(req) -> None:
        woken.append(req.id)
        _resume(req)

    return wake


@pytest.mark.usefixtures("runs_dir")
def test_crash_before_the_push_reapplies_once_and_wakes_the_run(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    _approve_only(request_id)
    woken: list[str] = []

    recovered = service.recover(wake=_counting_resume(woken))

    assert [r.id for r in recovered] == [request_id] and woken == [request_id]
    req = service.get(request_id)
    pushed = _git(origin, "rev-parse", "feat")
    assert req.status is S.APPLIED and pushed in (req.result or "")
    assert f"{git_push.DECISION_TRAILER}: {request_id}" in _git(origin, "log", "-1", "--format=%B", pushed)
    assert minted == ["workflow_pusher"]
    assert get_run(rec["id"], "dp")["status"] == "pass"
    assert service.recover(wake=_counting_resume(woken)) == [] and woken == [request_id]  # exactly once


@pytest.mark.usefixtures("runs_dir")
def test_crash_after_the_push_records_the_pushed_commit_without_pushing_again(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    req = _approve_only(request_id)
    git_push.GitPush().apply(req)  # the push reached the host, then the process died
    pushed = _git(origin, "rev-parse", "feat")
    woken: list[str] = []

    service.recover(wake=_counting_resume(woken))

    req = service.get(request_id)
    assert req.status is S.APPLIED and pushed in (req.result or "") and "restart" in (req.result or "")
    assert minted == ["workflow_pusher"]  # no second credential, no second push
    assert _git(origin, "rev-parse", "feat") == pushed
    assert _git(origin, "rev-list", "--count", f"main..{pushed}") == "1"
    assert woken == [request_id] and get_run(rec["id"], "dp")["status"] == "pass"


@pytest.mark.usefixtures("runs_dir")
def test_crash_then_moved_remote_fails_with_the_reason(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    _approve_only(request_id)
    _git(repo, "push", "-q", "origin", "main:refs/heads/feat")  # someone else created the branch meanwhile
    woken: list[str] = []

    service.recover(wake=_counting_resume(woken))

    req = service.get(request_id)
    assert req.status is S.FAILED and "restart" in (req.result or "") and "now exists" in (req.result or "")
    assert minted == [] and woken == [request_id]
    assert get_run(rec["id"], "dp")["status"] == "fail"


class FakeClock:
    """Injected clock and sleep of :func:`service.recover`: sleeping advances the clock."""

    def __init__(self):
        self.now = config.utcnow()
        self.slept: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


@pytest.mark.usefixtures("runs_dir")
def test_an_unreachable_host_is_retried_with_backoff_until_the_deadline(host, projects_dir, monkeypatch):
    repo, _origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    _approve_only(request_id)
    calls: list[str] = []

    def unreachable(self, req):
        calls.append(service.get(req.id).status)
        raise OSError("host unreachable")

    monkeypatch.setattr(git_push.GitPush, "find_applied", unreachable)
    clock = FakeClock()
    woken: list[str] = []

    service.recover(wake=lambda r: woken.append(r.id), clock=clock, sleep=clock.sleep)

    req = service.get(request_id)
    assert req.status is S.FAILED and "outcome unknown" in (req.result or "") and "unreachable" in (req.result or "")
    assert set(calls[:-1]) == {S.APPROVED} and len(calls) > 3  # approved while retried, not failed at once
    assert clock.slept[:3] == [5.0, 10.0, 20.0] and max(clock.slept) == service.RECOVER_RETRY_MAX_S
    assert sum(clock.slept) >= service.RECOVER_DEADLINE_S
    assert minted == [] and woken == [request_id]


@pytest.mark.usefixtures("runs_dir")
def test_an_outage_at_boot_ends_applied_once_the_host_is_back(host, projects_dir, monkeypatch):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    _approve_only(request_id)
    real = git_push.GitPush.find_applied
    outage = [OSError("host unreachable")] * 4

    def flaky(self, req):
        if outage:
            raise outage.pop()
        return real(self, req)

    monkeypatch.setattr(git_push.GitPush, "find_applied", flaky)
    clock = FakeClock()
    woken: list[str] = []

    service.recover(wake=_counting_resume(woken), clock=clock, sleep=clock.sleep)

    req = service.get(request_id)
    assert req.status is S.APPLIED and _git(origin, "rev-parse", "feat") in (req.result or "")
    assert clock.slept == [5.0, 10.0, 20.0, 40.0] and minted == ["workflow_pusher"]
    assert woken == [request_id] and get_run(rec["id"], "dp")["status"] == "pass"


@pytest.mark.usefixtures("runs_dir")
def test_a_found_effect_is_recorded_without_applying_again(host, projects_dir, monkeypatch):
    repo, origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    _approve_only(request_id)
    monkeypatch.setattr(git_push.GitPush, "find_applied", lambda self, req: "pushed abc (found after restart)")
    monkeypatch.setattr(git_push.GitPush, "apply", lambda self, req: pytest.fail("applied again"))
    monkeypatch.setattr(GitHubProvider, "push_commit", lambda *a, **k: pytest.fail("pushed again"))

    service.recover(wake=lambda r: None)

    req = service.get(request_id)
    assert req.status is S.APPLIED and req.result == "pushed abc (found after restart)"
    assert _git(origin, "branch", "--list", "feat") == ""


@pytest.mark.usefixtures("runs_dir")
def test_an_effect_another_live_process_runs_is_left_to_it(host, projects_dir, monkeypatch):
    repo, _origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    _approve_only(request_id, owner=str(EffectOwner("other-node", 4242, "boot")))  # another host: only the lease
    monkeypatch.setattr(git_push.GitPush, "find_applied", lambda self, req: pytest.fail("reconciled a live effect"))
    clock = FakeClock()

    def settle_meanwhile(seconds: float) -> None:  # the owner records its outcome while recovery waits
        clock.sleep(seconds)
        store.decision_store().transition(request_id, S.APPLIED, expect=[S.APPROVED], result="pushed by the owner")

    woken: list[str] = []
    assert service.recover(wake=lambda r: woken.append(r.id), clock=clock, sleep=settle_meanwhile) == []
    assert clock.slept and clock.slept[0] > owner.EFFECT_LEASE_S - 5  # waited for the lease, no backoff spin
    assert service.get(request_id).result == "pushed by the owner" and woken == [] and minted == []


def test_effect_lease_and_owner():
    started = store.utc_now()
    now = owner.parse_time(started)
    here = socket.gethostname()
    assert owner.effect_live(started, str(EffectOwner.current()), now)  # this process: running
    assert owner.effect_live(started, "other-node:1:b", now)  # another host: the lease
    assert owner.effect_live(started, None, now)  # unknown owner: the lease
    assert not owner.effect_live(started, f"{here}:{os.getpid()}:old-boot", now)  # this PID after a restart
    assert not owner.effect_live(started, "other-node:1:b", now + timedelta(seconds=owner.EFFECT_LEASE_S))
    assert not owner.effect_live(None, None, now)
    assert EffectOwner.parse("bad") is None and EffectOwner.parse(str(EffectOwner.current())) == EffectOwner.current()


# ── a wrong terminal `failed`: the effect happened although applying raised ──


@pytest.mark.usefixtures("runs_dir")
def test_a_push_whose_answer_was_lost_ends_applied(host, projects_dir, monkeypatch):
    repo, origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    real = GitHubProvider.push_commit

    def lost_answer(self, *a, **k):
        real(self, *a, **k)  # GitHub accepted the push ...
        raise OSError("connection reset by peer")  # ... and the answer never arrived

    monkeypatch.setattr(GitHubProvider, "push_commit", lost_answer)

    decided = service.respond(rec["approval"]["decision_request"], "approve", actor=OPERATOR, wake=_resume)

    pushed = _git(origin, "rev-parse", "feat")
    assert decided.status is S.APPLIED and pushed in (decided.result or ""), decided.result
    assert get_run(rec["id"], "dp")["status"] == "pass"


@pytest.mark.usefixtures("runs_dir")
@pytest.mark.parametrize("lease_s", [0.0, owner.EFFECT_LEASE_S])
def test_a_recovery_racing_a_live_approval_ends_applied_and_wakes_once(host, projects_dir, monkeypatch, lease_s):
    """A CLI approval during server start: with the lease, recovery leaves the effect to the CLI; without it
    (lease run out), both push, one fast-forward fails — and that one finds the other's commit."""
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    monkeypatch.setattr(owner, "EFFECT_LEASE_S", lease_s)
    real = GitHubProvider.push_commit
    in_flight, release = threading.Event(), threading.Event()

    def paused_once(self, *a, **k):
        if threading.current_thread().name == "cli":
            in_flight.set()
            assert release.wait(30)
        return real(self, *a, **k)

    monkeypatch.setattr(GitHubProvider, "push_commit", paused_once)
    woken: list[str] = []
    outcome = {}
    cli = threading.Thread(
        name="cli",
        target=lambda: outcome.update(
            req=service.respond(request_id, "approve", actor=OPERATOR, wake=lambda r: woken.append(r.id))
        ),
    )
    cli.start()
    assert in_flight.wait(30)
    clock = FakeClock()

    def sleep(seconds: float) -> None:
        release.set()
        cli.join(30)
        clock.sleep(seconds)

    service.recover(wake=lambda r: woken.append(r.id), clock=clock, sleep=sleep)
    release.set()
    cli.join(30)

    final = service.get(request_id)
    assert final.status is S.APPLIED and _git(origin, "rev-parse", "feat") in (final.result or "")
    assert outcome["req"].status is S.APPLIED
    assert woken == [request_id]  # exactly once, by whoever recorded the outcome
    assert _git(origin, "rev-list", "--count", "main..feat") == "1"
    assert minted == (["workflow_pusher"] * (2 if lease_s == 0 else 1))


# ── the push identity only where the policy asks: block paths, protected branches, renames ──


def _forge(subject: dict, **kw):
    """A stored request that never went through ``validate`` (an older version, or a store written directly)."""
    from fabrikant.decisions.model import DecisionRequest, new_request_id

    req = DecisionRequest(
        id=new_request_id(),
        kind="git_push",
        source="mcp:s",
        subject=subject,
        requested_by="mcp:s",
        requested_at=store.utc_now(),
        project="dp",
        **{"run_id": _bound_run(str(subject["branch"])), **kw},
    )
    return store.decision_store().insert(req)


def test_a_block_path_is_refused_at_creation(project):
    with pytest.raises(RequestInvalid, match="secrets/key.txt"):
        _create(_subject(project, _patch(project, "secrets/key.txt", "k\n"), new_branch=True))


@pytest.mark.parametrize("branch", ["main", "master"])
def test_a_protected_branch_is_refused_at_creation(project, branch):
    with pytest.raises(RequestInvalid, match="protected branch"):
        _create({**_subject(project, _patch(project, WORKFLOW, "on: push\n")), "branch": branch})


def test_a_block_path_is_refused_again_at_approval(host, project):
    _origin, minted = host[1], host[3]
    req = _forge(_subject(project, _patch(project, "secrets/key.txt", "k\n"), new_branch=True))
    decided = service.respond(req.id, "approve", actor=OPERATOR)
    assert decided.status is S.FAILED and "secrets/key.txt" in (decided.result or "")
    assert minted == [] and _git(host[1], "branch", "--list", "feat") == ""


def test_a_protected_branch_is_refused_again_at_approval(host, project):
    origin, minted = host[1], host[3]
    main = _git(origin, "rev-parse", "main")
    req = _forge({**_subject(project, _patch(project, WORKFLOW, "on: push\n")), "branch": "main", "new_branch": False})
    decided = service.respond(req.id, "approve", actor=OPERATOR)
    assert decided.status is S.FAILED and "protected branch" in (decided.result or "")
    assert minted == [] and _git(origin, "rev-parse", "main") == main


def _rename_patch(kind: str, old: str, new: str) -> str:
    return f"diff --git a/{old} b/{new}\nsimilarity index 100%\n{kind} from {old}\n{kind} to {new}\n"


@pytest.mark.parametrize(
    ("kind", "old", "new"),
    [("rename", "docs/x.yml", WORKFLOW), ("copy", "docs/x.yml", WORKFLOW), ("rename", WORKFLOW, "docs/x.yml")],
)
def test_rename_and_copy_patches_are_refused(project, kind, old, new):
    _commit_main(project, old, "on: push\n")
    with pytest.raises(RequestInvalid, match="rename or copy") as e:
        _create(_subject(project, _rename_patch(kind, old, new), new_branch=True))
    assert old in str(e.value) and new in str(e.value)


def test_policy_paths_come_from_the_applied_tree_not_the_patch_headers(project):
    """A header that names one file while ``git apply`` changes another is judged by what it changes."""
    _commit_main(project, "docs/x.yml", "a\n")
    hidden = (
        "diff --git a/docs/x.yml b/secrets/x.yml\ndeleted file mode 100644\n"
        "--- a/docs/x.yml\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"
    )
    proj = git_push.Project.load("dp")
    assert proj.touched(_subject(project, hidden)) == {"docs/x.yml"}
    rename = _rename_patch("rename", "docs/x.yml", "secrets/x.yml")
    assert proj.touched(_subject(project, rename)) == {"docs/x.yml", "secrets/x.yml"}


# ── L2: a host that does not answer is retried, not failed ───────────────────


def test_a_protected_branch_check_without_an_answer_is_transient(monkeypatch):
    import urllib.error

    from fabrikant import branchprotection
    from fabrikant.failures import classify_exception
    from fabrikant.hosting import HostingNotSupported
    from fabrikant.runmodel import FailureKind

    branchprotection.clear_cache()

    class Down:
        def has_credentials(self):
            return True

        def default_branch(self, repo):
            raise ConnectionError("connection reset")

    monkeypatch.setattr("fabrikant.hosting.get_provider", lambda *a, **k: Down())
    with pytest.raises(branchprotection.HostCheckFailed) as caught:
        branchprotection.default_branch({"github": "o/r"})
    assert isinstance(caught.value, GitError)  # callers that catch GitError still refuse the push
    assert classify_exception(caught.value).kind is FailureKind.TRANSIENT

    class Forbidden(Down):
        def default_branch(self, repo):
            raise urllib.error.HTTPError("u", 401, "bad credentials", None, None)  # type: ignore[arg-type]

    branchprotection.clear_cache()
    monkeypatch.setattr("fabrikant.hosting.get_provider", lambda *a, **k: Forbidden())
    with pytest.raises(branchprotection.HostCheckFailed) as caught:
        branchprotection.default_branch({"github": "o/r"})
    assert classify_exception(caught.value).kind is FailureKind.ENVIRONMENT  # a retry does not fix credentials

    class Gap(Down):
        def default_branch(self, repo):
            raise HostingNotSupported("no such operation")

    branchprotection.clear_cache()
    monkeypatch.setattr("fabrikant.hosting.get_provider", lambda *a, **k: Gap())
    assert branchprotection.default_branch({"github": "o/r"}) == ""


@pytest.mark.usefixtures("runs_dir")
def test_a_transient_host_error_at_approval_leaves_the_request_approved_for_recovery(host, projects_dir, monkeypatch):
    from fabrikant import branchprotection

    repo, origin, _fake, minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    outage = [1]

    def flaky(branch, spec=None):
        if outage:
            outage.pop()
            raise branchprotection.HostCheckFailed("protected branches: host down", ConnectionError("reset"))
        return False

    monkeypatch.setattr(branchprotection, "is_protected", flaky)
    woken: list[str] = []
    retries: list[str] = []

    decided = service.respond(
        request_id, "approve", actor=OPERATOR, wake=_counting_resume(woken), retry=lambda: retries.append("r")
    )

    assert decided.status is S.APPROVED and "retried" in (decided.result or "")
    assert decided.effect_started_at is None and decided.effect_owner is None  # recovery may take it over at once
    assert retries == ["r"] and woken == [] and minted == []
    assert get_run(rec["id"], "dp")["status"] == "needs_approval"

    recovered = service.recover(wake=_counting_resume(woken))

    assert [r.id for r in recovered] == [request_id] and woken == [request_id]
    req = service.get(request_id)
    assert req.status is S.APPLIED and _git(origin, "rev-parse", "feat") in (req.result or "")
    assert get_run(rec["id"], "dp")["status"] == "pass"


@pytest.mark.usefixtures("runs_dir")
def test_a_transient_error_during_recovery_is_retried_not_failed(host, projects_dir, monkeypatch):
    from fabrikant import branchprotection

    repo, origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    _approve_only(request_id)
    outage = [1, 1]

    def flaky(branch, spec=None):
        if outage:
            outage.pop()
            raise branchprotection.HostCheckFailed("protected branches: host down", ConnectionError("reset"))
        return False

    monkeypatch.setattr(branchprotection, "is_protected", flaky)
    clock = FakeClock()

    service.recover(wake=lambda r: None, clock=clock, sleep=clock.sleep)

    req = service.get(request_id)
    assert req.status is S.APPLIED, req.result
    assert clock.slept[:2] == [5.0, 10.0]


@pytest.mark.usefixtures("runs_dir")
def test_a_permanent_error_at_approval_still_fails(host, projects_dir, monkeypatch):
    repo, _origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    monkeypatch.setattr(
        GitHubProvider, "scoped_push_credential", lambda *a: (_ for _ in ()).throw(ValueError("no app"))
    )
    retries: list[str] = []

    decided = service.respond(request_id, "approve", actor=OPERATOR, wake=_resume, retry=lambda: retries.append("r"))

    assert decided.status is S.FAILED and "no app" in (decided.result or "") and retries == []


@pytest.mark.usefixtures("runs_dir")
def test_a_run_without_installation_access_fails_before_the_push_request(host, projects_dir, monkeypatch):
    repo, _origin, _fake, _minted = host
    _spec(projects_dir, repo)
    reason = (
        "push identity 'workflow_pusher' for repository o/r (needs contents: write, workflows: write): "
        "GitHub App workflow_pusher: There is at least one repository that does not exist or is not "
        "accessible to the parent installation"
    )
    monkeypatch.setattr(
        GitHubProvider, "check_push_identity", lambda *a, **k: (_ for _ in ()).throw(HostingError(reason))
    )

    rec = run_loop("dp", "s")

    assert rec["status"] == "fail" and rec["failure_kind"] == "environment"
    push = next(s for s in rec["steps"] if s["name"] == "push")
    assert push["status"] == "fail" and push["failure_kind"] == "environment"
    assert "workflow_pusher" in push["summary"] and "o/r" in push["summary"]
    assert "not accessible to the parent installation" in push["summary"]
    assert store.decision_store().list(store.Query(limit=50)).items == []


@pytest.mark.usefixtures("runs_dir")
@pytest.mark.parametrize(
    ("rules", "work", "workflows"),
    [
        (
            "push_identity: workflow_pusher\nprotected_paths:\n"
            "  - {paths: [.github/workflows/ci.yml], action: decide}\n"
            "  - {paths: [docs/], action: decide}\n",
            "mkdir -p docs && echo hi > docs/readme.md",
            False,
        ),
        (
            "push_identity: workflow_pusher\nprotected_paths:\n"
            "  - {paths: [.github/workflows/release.yml], action: decide}\n",
            "mkdir -p .github/workflows && echo on > .github/workflows/release.yml",
            True,
        ),
    ],
)
def test_request_push_checks_the_identity_for_the_actual_workflow_paths(
    host, projects_dir, monkeypatch, rules, work, workflows
):
    repo, _origin, _fake, _minted = host
    _spec(projects_dir, repo, work=work, rules=rules)
    calls = []

    def check(_self, _repo, _identity, *, workflows=False):
        calls.append(workflows)

    monkeypatch.setattr(GitHubProvider, "check_push_identity", check)

    rec = run_loop("dp", "s")

    assert rec["status"] == "needs_approval"
    assert calls[-1] == workflows


@pytest.mark.usefixtures("runs_dir")
def test_a_mint_failure_at_approval_records_githubs_message(host, projects_dir, monkeypatch, tmp_path):
    repo, _origin, _fake, _minted = host
    _spec(projects_dir, repo)
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    key = tmp_path / "key.pem"
    key.write_text("dummy")
    monkeypatch.setenv("WORKFLOW_PUSHER_APP_ID", "1")
    monkeypatch.setenv("WORKFLOW_PUSHER_APP_KEY_FILE", str(key))
    monkeypatch.setenv("WORKFLOW_PUSHER_INSTALLATION_ID", "7")
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")
    message = "There is at least one repository that does not exist or is not accessible to the parent installation"

    def refused(*a, **k):
        raise http_error(422, body=json.dumps({"message": message}).encode())

    monkeypatch.setattr(gitops, "_gh_api", refused)
    monkeypatch.setattr(GitHubProvider, "scoped_push_credential", REAL_SCOPED_PUSH_CREDENTIAL)

    decided = service.respond(request_id, "approve", actor=OPERATOR, wake=_resume)

    assert decided.status is S.FAILED
    assert message in (decided.result or "") and "422" not in (decided.result or "")
