"""Decision requests and the push policy, end to end (ADR proposal 0078, stage 1; ADR proposal 0028 lanes).

Integration tests: the real engine and run store (SQL), real git repositories with a bare ``origin``, the real
``git`` step, ``git_push`` kind, decision service and API payloads, the CLI's waker. Only the code host is a stand-in
(:class:`test_apicommit.FakeGitHub` on the bare repository; it recreates commits as the push identity would).

1. a develop-style run touching a ``decide`` path → a ``git_push`` request → a human approves → ONE commit with the
   ``Fabrikant-Decision`` trailer on the bound branch → the local branch follows → the run resumes and completes;
2. a workflow change only in the history → squashed → pushed by the builder, no request;
3. a PR-conflict style merge of ``main`` that carries a workflow change → no request, the merge is kept; an own
   workflow change on top → a request whose patch is only the own change, applied as a merge of ``main``;
4. a crash after the push, before ``applied`` → recovery records ``applied`` and wakes the run once;
5. a push to another branch than the bound one, or to a protected branch → refused (``git`` step and API request);
6. a resumed run never binds its push branch from step outputs;
7. a ``lane: system`` loop runs beside a busy worker pool (``FABRIKANT_WORKERS=1``), and shutdown drains it.
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

import pytest
from helpers import approve_gate
from test_apicommit import FakeGitHub

from fabrikant import branchprotection, engine, gitops
from fabrikant.cli import _wake_sync
from fabrikant.decisions import api as decision_api
from fabrikant.decisions import git_push, service, store
from fabrikant.decisions.model import Actor, RequestInvalid
from fabrikant.decisions.owner import EffectOwner
from fabrikant.engine import run_loop
from fabrikant.hosting import GitHubProvider, PushCredential, RepoRef
from fabrikant.runmodel import DecisionStatus
from fabrikant.runs import get_run, list_runs

PROJECT = "dp"
LOOP = "s"
WORKFLOW = ".github/workflows/ci.yml"
OPERATOR = Actor.human("ann", "operator")
AGENT = Actor.agent("mcp:session")
S = DecisionStatus
RULES = """push_identity: workflow_pusher
protected_paths:
  - {paths: [.github/workflows], action: decide}
  - {paths: [secrets/], action: block}
"""


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    branchprotection.clear_cache()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _write(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


class Host:
    """The project's checkout, its bare origin, the fake code host and the push identities it minted."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(self.origin)], check=True)
        self.repo = tmp_path / "repo"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        for key, value in (
            ("user.email", "builder@example.com"),
            ("user.name", "builder"),
            ("commit.gpgsign", "false"),
        ):
            _git(self.repo, "config", key, value)
        _write(self.repo, "app.py", "answer = 0\n")
        _write(self.repo, WORKFLOW, "on: push\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "init")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        _git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        _git(self.repo, "fetch", "-q", "origin")
        self.fake = FakeGitHub(self.origin)
        self.minted: list[str] = []
        monkeypatch.setattr(gitops, "_gh_api", self.fake)
        monkeypatch.setattr(GitHubProvider, "parse_repo", lambda _self, ref: RepoRef("github.com", "o", "r"))

        def mint(_self, repo_ref, identity):
            self.minted.append(identity)
            return PushCredential(identity=identity, repo="o/r", token="ghs_minted_push_token")

        monkeypatch.setattr(GitHubProvider, "scoped_push_credential", mint)
        monkeypatch.setattr(GitHubProvider, "check_push_identity", lambda *a, **k: None)

    def remote(self, ref: str) -> str:
        return _git(self.origin, "rev-parse", ref)

    def on_main(self, path: str, text: str, message: str) -> str:
        """A human's commit on ``main`` (pushed), the checkout left where it was."""
        current = _git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        _git(self.repo, "checkout", "-q", "main")
        _write(self.repo, path, text)
        _git(self.repo, "commit", "-q", "-am", message)
        _git(self.repo, "push", "-q", "origin", "main")
        _git(self.repo, "checkout", "-q", current)
        _git(self.repo, "fetch", "-q", "origin")
        return _git(self.repo, "rev-parse", "main")


@pytest.fixture
def host(tmp_path, monkeypatch, runs_dir) -> Host:
    return Host(tmp_path, monkeypatch)


def _spec(projects_dir: Path, host: Host, steps: str, *, rules: str = RULES, extra: str = "") -> None:
    body = "\n".join("      " + ln for ln in steps.strip().splitlines())
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        f"name: {PROJECT}\nroot: {host.repo}\n{rules}{extra}loops:\n  {LOOP}:\n    steps:\n{body}\n"
    )


def _requests() -> list:
    return store.decision_store().list(store.Query(limit=50)).items


def _resume(req) -> None:
    run_loop(req.project, LOOP, trigger="approve", resume_id=req.run_id)


# ── 1. a decide path: request → human approval → one commit → resumed run ────


def test_a_develop_run_touching_a_decide_path_is_pushed_after_a_human_approves(host, projects_dir):
    _spec(
        projects_dir,
        host,
        f"""
- {{name: build, type: shell, cmd: 'echo "on: [push, pull_request]" > {WORKFLOW} && echo "answer = 42" > app.py'}}
- {{name: ship, type: git, branch: fab/7, commit: {{message: "feat: answer"}}, push: true}}
- {{name: after, type: shell, cmd: 'echo "status=$S"', env: {{S: '{{decision_status}}'}}}}
""",
    )

    rec = run_loop(PROJECT, LOOP)

    assert rec["status"] == "needs_approval" and rec["push_branch"] == "fab/7"
    request_id = rec["approval"]["decision_request"]
    req = service.get(request_id)
    assert req.kind == "git_push" and req.status is S.PENDING and req.subject["branch"] == "fab/7"
    assert _git(host.origin, "branch", "--list", "fab/7") == "" and host.minted == []
    run_tree = _git(host.repo, "rev-parse", "fab/7^{tree}")
    with pytest.raises(Exception, match="human|operator|respond"):  # agents never respond
        decision_api.respond_payload(request_id, {"response": "approve"}, AGENT, _wake_sync)

    answer = decision_api.respond_payload(request_id, {"response": "approve", "note": "ok"}, OPERATOR, _wake_sync)

    assert answer["request"]["status"] == "applied"
    pushed = host.remote("fab/7")
    assert _git(host.origin, "rev-list", "--count", f"main..{pushed}") == "1"
    assert _git(host.origin, "rev-parse", f"{pushed}^") == host.remote("main")
    assert _git(host.origin, "rev-parse", f"{pushed}^{{tree}}") == run_tree
    assert f"{git_push.DECISION_TRAILER}: {request_id}" in _git(host.origin, "log", "-1", "--format=%B", pushed)
    assert host.minted == ["workflow_pusher"]
    assert _git(host.repo, "rev-parse", "fab/7") == pushed  # the local branch follows the pushed commit
    final = get_run(rec["id"], PROJECT)
    assert final["status"] == "pass", final
    assert [s["status"] for s in final["steps"]] == ["pass", "pass", "pass"]
    assert final["vars"]["decision_status"] == "applied"


# ── 2. history only: squash, push as the builder ─────────────────────────────


def test_a_workflow_change_only_in_the_history_is_squashed_and_pushed_without_a_request(host, projects_dir):
    commit = "git -c user.email=a@b -c user.name=agent commit -q -am"
    _spec(
        projects_dir,
        host,
        f"""
- {{name: co, type: git, branch: fab/8}}
- name: agent
  type: shell
  cmd: 'echo tmp > {WORKFLOW} && {commit} "try ci" && echo "on: push" > {WORKFLOW} && {commit} "undo ci" && echo "answer = 8" > app.py'
- {{name: ship, type: git, commit: {{message: "feat: eight"}}, push: true}}
""",
    )

    rec = run_loop(PROJECT, LOOP)

    assert rec["status"] == "pass", rec
    assert _requests() == []
    pushed = host.remote("fab/8")
    assert _git(host.origin, "rev-list", "--count", f"main..{pushed}") == "1"
    assert _git(host.origin, "diff", "--name-only", f"main..{pushed}") == "app.py"
    assert host.minted == []  # the builder pushed, not the push identity
    message = _git(host.origin, "log", "-1", "--format=%B", pushed)
    assert "try ci" in message and "undo ci" in message and "feat: eight" in message


# ── 3. PR-conflict: main merged into the PR branch ───────────────────────────


def _pr_branch(host: Host) -> None:
    """``fab/pr`` on origin with one commit; then a human changes the workflow on ``main``."""
    _git(host.repo, "checkout", "-q", "-b", "fab/pr")
    _write(host.repo, "feature.py", "x = 1\n")
    _git(host.repo, "add", ".")
    _git(host.repo, "commit", "-q", "-m", "feature")
    _git(host.repo, "push", "-q", "origin", "fab/pr")
    _git(host.repo, "checkout", "-q", "main")
    host.on_main(WORKFLOW, "on: [push, pull_request]\n", "ci: run on pull requests")
    _git(host.repo, "branch", "-D", "fab/pr")  # the run continues the branch from origin


MERGE_MAIN = "git -c user.email=a@b -c user.name=agent merge -q --no-edit origin/main"


def test_merging_main_with_a_workflow_change_into_a_pr_branch_needs_no_request_and_keeps_the_merge(host, projects_dir):
    _pr_branch(host)
    _spec(
        projects_dir,
        host,
        f"""
- {{name: co, type: git, branch: fab/pr, fetch: true}}
- {{name: resolve, type: shell, cmd: '{MERGE_MAIN} && echo "x = 2" > feature.py'}}
- {{name: ship, type: git, commit: {{message: "fix: conflict"}}, push: true}}
""",
    )

    rec = run_loop(PROJECT, LOOP)

    assert rec["status"] == "pass", rec
    assert _requests() == [] and host.minted == []
    pushed = host.remote("fab/pr")
    assert _git(host.origin, "merge-base", "--is-ancestor", host.remote("main"), pushed) == ""  # main is merged in
    assert _git(host.origin, "diff", "--name-only", f"main...{pushed}").split() == ["feature.py"]


def test_an_own_workflow_change_after_merging_main_requests_only_the_own_change(host, projects_dir):
    _pr_branch(host)
    main = host.remote("main")
    _spec(
        projects_dir,
        host,
        f"""
- {{name: co, type: git, branch: fab/pr, fetch: true}}
- {{name: resolve, type: shell, cmd: '{MERGE_MAIN} && printf "jobs: {{}}\\n" >> {WORKFLOW}'}}
- {{name: ship, type: git, commit: {{message: "ci: add jobs"}}, push: true}}
""",
    )

    rec = run_loop(PROJECT, LOOP)

    assert rec["status"] == "needs_approval", rec
    req = service.get(rec["approval"]["decision_request"])
    assert req.subject["merged"] == [main] and req.subject["base_sha"] == host.remote("fab/pr")
    changed = [ln for ln in req.subject["patch"].splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
    assert changed == ["+jobs: {}"]  # main's own workflow change is not in the reviewed patch
    run_tree = _git(host.repo, "rev-parse", "fab/pr^{tree}")

    decided = service.respond(req.id, "approve", actor=OPERATOR, wake=_resume)

    assert decided.status is S.APPLIED, decided.result
    pushed = host.remote("fab/pr")
    assert _git(host.origin, "rev-list", "--parents", "-n", "1", pushed).split()[1:] == [req.subject["base_sha"], main]
    assert _git(host.origin, "rev-parse", f"{pushed}^{{tree}}") == run_tree
    assert get_run(rec["id"], PROJECT)["status"] == "pass"


# ── 4. a crash between the push and `applied` ────────────────────────────────


def test_a_crash_after_the_push_is_recorded_applied_by_recovery_and_wakes_the_run_once(host, projects_dir):
    _spec(
        projects_dir,
        host,
        f"""
- {{name: build, type: shell, cmd: 'echo "on: workflow_dispatch" > {WORKFLOW}'}}
- {{name: ship, type: git, branch: fab/9, commit: {{message: "ci: manual"}}, push: true}}
""",
    )
    rec = run_loop(PROJECT, LOOP)
    request_id = rec["approval"]["decision_request"]
    ds = store.decision_store()
    ds.transition(
        request_id, S.APPROVED, expect=[S.PENDING], response="approve", decided_by="ann", decided_at=store.utc_now()
    )
    crashed = EffectOwner(socket.gethostname(), os.getpid(), "crashed-boot")  # this host, an earlier process run
    req = ds.mark_effect_started(request_id, str(crashed))
    git_push.GitPush().apply(req)  # the push reached the host, then the process died
    pushed = host.remote("fab/9")
    woken: list[str] = []

    def wake(r) -> None:
        woken.append(r.id)
        _resume(r)

    service.recover(wake=wake)
    service.recover(wake=wake)

    req = service.get(request_id)
    assert req.status is S.APPLIED and pushed in (req.result or "")
    assert host.minted == ["workflow_pusher"]  # pushed once
    assert host.remote("fab/9") == pushed
    assert woken == [request_id]
    assert get_run(rec["id"], PROJECT)["status"] == "pass"


# ── 5. another branch, a protected branch ────────────────────────────────────


def test_a_git_step_cannot_push_another_branch_than_the_bound_one(host, projects_dir):
    _spec(
        projects_dir,
        host,
        """
- {name: co, type: git, branch: fab/10}
- {name: agent, type: shell, cmd: 'git checkout -q -b elsewhere && echo y > app.py'}
- {name: ship, type: git, commit: {message: "feat: y"}, push: true}
""",
    )

    rec = run_loop(PROJECT, LOOP)

    assert rec["status"] == "fail", rec
    assert rec["push_branch"] == "fab/10"
    assert "fab/10" in rec["steps"][-1]["summary"] and "elsewhere" in rec["steps"][-1]["summary"]
    assert _git(host.origin, "branch", "--list", "elsewhere") == ""


def test_a_git_step_cannot_push_a_protected_branch(host, projects_dir):
    _spec(
        projects_dir,
        host,
        """
- {name: co, type: git, branch: release/1}
- {name: agent, type: shell, cmd: 'echo z > app.py'}
- {name: ship, type: git, commit: {message: "feat: z"}, push: true}
""",
        extra="protected_branches: [release/*]\n",
    )

    rec = run_loop(PROJECT, LOOP)

    assert rec["status"] == "fail", rec
    assert "protected" in rec["steps"][-1]["summary"]
    assert _git(host.origin, "branch", "--list", "release/1") == ""


def test_an_api_request_for_another_or_a_protected_branch_is_refused(host, projects_dir):
    _spec(
        projects_dir,
        host,
        f"""
- {{name: build, type: shell, cmd: 'echo "on: pull_request" > {WORKFLOW}'}}
- {{name: ship, type: git, branch: fab/11, commit: {{message: "ci"}}, push: true}}
""",
        extra="protected_branches: [release/*]\n",
    )
    rec = run_loop(PROJECT, LOOP)
    subject = dict(service.get(rec["approval"]["decision_request"]).subject)

    for branch, reason in (("fab/other", "fab/11"), ("release/1", "fab/11"), ("main", "fab/11")):
        body = {"kind": "git_push", "project": PROJECT, "run_id": rec["id"], "subject": {**subject, "branch": branch}}
        with pytest.raises(RequestInvalid, match=reason):
            decision_api.create_payload(body, AGENT)
    assert len(_requests()) == 1


# ── 6. resume never binds from step outputs ──────────────────────────────────


def test_a_resumed_run_does_not_bind_its_push_branch_from_a_step_output(host, projects_dir):
    """The template's variable is a step output (``state_value``), not a start variable: the run starts unbound and
    must stay unbound after the approval resume — otherwise whatever produced the output picks the push branch."""
    _spec(
        projects_dir,
        host,
        """
- {name: pick, type: state, action: set, key: target, value: agent-chosen}
- {name: work, type: shell, approval: true, cmd: 'echo w > app.py'}
- {name: ship, type: git, branch: 'fab/{state_value}', commit: {message: "feat: w"}, push: true}
""",
    )

    rec = run_loop(PROJECT, LOOP)
    assert rec["status"] == "needs_approval" and not rec.get("push_branch")
    assert rec["vars"]["state_value"] == "agent-chosen"

    approve_gate(PROJECT, rec["id"])
    resumed = run_loop(PROJECT, LOOP, trigger="approve", resume_id=rec["id"])

    assert not resumed.get("push_branch") and not get_run(rec["id"], PROJECT).get("push_branch")
    assert resumed["status"] == "fail" and "no push branch" in resumed["steps"][-1]["summary"]
    assert _git(host.origin, "branch", "--list", "fab/agent-chosen") == ""


# ── 7. the system lane beside a busy pool, drained at shutdown ───────────────


def _wait_for(cond, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.02)


@pytest.mark.usefixtures("runs_dir")
def test_a_system_lane_loop_runs_beside_a_busy_pool_and_shutdown_drains_it(projects_dir, tmp_path, monkeypatch):
    """With FABRIKANT_WORKERS=1 and the only worker busy, a ``lane: system`` trigger run still starts; at server end
    the launcher drops queued work and waits for the running system-lane run, which ends with its real result."""
    monkeypatch.setenv("FABRIKANT_WORKERS", "1")
    monkeypatch.setenv("FABRIKANT_SYSTEM_WORKERS", "1")
    monkeypatch.setattr(engine, "_launcher", None)
    monkeypatch.setattr(engine, "_run_pool", None)
    flags = {name: tmp_path / name for name in ("release", "busy", "lane", "lane-done", "queued")}
    (projects_dir / "lanes.fabrikant.yaml").write_text(
        f"name: lanes\nroot: {tmp_path}\nloops:\n"
        "  busy:\n    worktree: false\n    steps:\n"
        f"      - {{type: shell, cmd: 'touch {flags['busy']}; while [ ! -e {flags['release']} ]; do sleep 0.05; done'}}\n"
        "  waiting:\n    worktree: false\n    steps:\n"
        f"      - {{type: shell, cmd: 'touch {flags['queued']}'}}\n"
        "  refresh:\n    worktree: false\n    lane: system\n    steps:\n"
        f"      - {{type: shell, cmd: 'touch {flags['lane']}; sleep 0.5; touch {flags['lane-done']}'}}\n"
    )
    try:
        engine._safe_run("lanes", "busy", "cron")
        _wait_for(flags["busy"].exists)
        engine._safe_run("lanes", "waiting", "cron")  # queued behind the busy worker
        status = engine.pool_status()
        assert (status["busy"], status["queue"]) == (1, 1)

        engine._safe_run("lanes", "refresh", "cron")
        _wait_for(flags["lane"].exists)  # started beside the full pool
        assert engine.pool_status()["system_busy"] == 1

        engine.shutdown_launcher(timeout=10)  # drains: returns once the running system-lane run ended

        assert flags["lane-done"].exists()
        runs = {r["loop"]: r for r in list_runs("lanes")}
        assert runs["refresh"]["status"] == "pass"
    finally:
        flags["release"].touch()
    _wait_for(lambda: any(r["loop"] == "busy" and r["status"] == "pass" for r in list_runs("lanes")))
    assert not flags["queued"].exists()  # queued pool work is dropped at shutdown, its trigger fires again later
