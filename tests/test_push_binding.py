"""One push branch per run, the subject decides, protected branches (ADR proposal 0078, decisions 3, 4 and 8).

- A run pushes to exactly one branch, bound by the engine at run start and stored on the run (immutable); the git
  step, the pr_review fixer, ``python -m fabrikant.push`` and ``git_push`` requests may push only to it.
- The net patch decides: a push whose history touches a protected path its net patch does not is squashed into one
  commit and pushed by the builder; a ``git_push`` request must touch a ``decide`` path.
- Protected branches: configured ``protected_branches`` ∪ the repository's default branch ∪ ``main``/``master``
  ∪ branches the host's rulesets restrict ∪ classically protected branches when readable.
"""

from __future__ import annotations

import json
import subprocess
import urllib.error
from pathlib import Path

import pytest
from test_apicommit import FakeGitHub
from test_git_push_requests import RULES, WORKFLOW, _git, _patch, _resume, _spec, _write

from fabrikant import apicommit, branchprotection, config, gitops, pushpolicy, pushtarget, specs
from fabrikant.decisions import service
from fabrikant.decisions.model import Actor, RequestInvalid
from fabrikant.engine import run_loop
from fabrikant.failures import GitError
from fabrikant.hosting import (
    GitHubProvider,
    HostingNotSupported,
    HostingRefused,
    Issue,
    PullRequest,
    PushCredential,
    RepoRef,
    spec_context,
)
from fabrikant.runmodel import DecisionStatus
from fabrikant.runs import get_run
from fabrikant.runstore import STORE, PreconditionError
from fabrikant.specschema import SCHEMA_PATH

OPERATOR = Actor.human("ann", "operator")
S = DecisionStatus


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    branchprotection.clear_cache()


@pytest.fixture
def host(tmp_path, monkeypatch):
    """(repo on main with a bare origin, the bare origin, the fake code host, minted push identities)."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "builder@example.com")
    _git(repo, "config", "user.name", "builder")
    _write(repo, "f.txt", "x\n")
    _write(repo, ".github/workflows/ci.yml", "on: push\n")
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


def _bound_run(project: str, branch: str, run_id: str = "20261206-000000-s") -> str:
    STORE.create(
        project,
        run_id,
        {
            "id": run_id,
            "loop": "s",
            "status": "running",
            "started": "2026-12-06T00:00:00",
            "steps": [],
            "push_branch": branch,
        },
    )
    return run_id


# ── the loop's push branch template ──────────────────────────────────────────


def _loop(*steps: dict, triggers: list | None = None) -> dict:
    return {"steps": list(steps), **({"triggers": triggers} if triggers else {})}


def test_the_git_step_and_the_fixer_push_the_branch_of_the_last_git_branch_step():
    loop = _loop(
        {"name": "prepare", "type": "git", "branch": "fab/{issue_number}"},
        {"name": "ship", "type": "git", "commit": {"message": "m"}, "push": True},
        {"name": "review", "type": "pr_review", "max_rounds": 2},
    )
    assert pushtarget.pushing_steps(loop) == [("ship", "fab/{issue_number}"), ("review", "fab/{issue_number}")]
    assert pushtarget.loop_template(loop) == "fab/{issue_number}"
    assert pushtarget.validate_loop("develop", loop) == []


def test_a_fixer_without_a_git_branch_pushes_the_pr_head_and_review_only_does_not_push():
    assert pushtarget.loop_template(_loop({"name": "r", "type": "pr_review"})) == pushtarget.PR_HEAD_TEMPLATE
    review_only = _loop({"name": "r", "type": "pr_review", "max_rounds": 0})
    assert pushtarget.pushing_steps(review_only) == [] and pushtarget.loop_template(review_only) is None
    on_pr = _loop({"name": "a", "type": "agent"}, triggers=[{"type": "on_pr"}])
    assert pushtarget.loop_template(on_pr) == pushtarget.PR_HEAD_TEMPLATE
    assert pushtarget.loop_template(_loop({"name": "g", "type": "git", "push": True})) == pushtarget.WORKDIR_TEMPLATE


def test_a_loop_pushing_to_two_branches_is_refused():
    loop = _loop(
        {"name": "a", "type": "git", "branch": "one", "push": True},
        {"name": "b", "type": "git", "branch": "two", "push": True},
    )
    errors = pushtarget.validate_loop("l", loop)
    assert errors and "a → one" in errors[0] and "b → two" in errors[0]


def test_spec_load_refuses_a_loop_pushing_to_two_branches(projects_dir, tmp_path):
    (projects_dir / "x.fabrikant.yaml").write_text(
        f"name: x\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n"
        "      - {name: a, type: git, branch: one, push: true}\n"
        "      - {name: b, type: git, branch: two, push: true}\n"
    )
    with pytest.raises(ValueError, match="one branch"):
        specs.load_spec(projects_dir / "x.fabrikant.yaml")


@pytest.mark.parametrize("name", sorted(p.name for p in config.TEMPLATES_DIR.glob("*.loop.yaml")))
def test_no_shipped_loop_template_pushes_to_two_branches(name):
    import yaml

    loop = yaml.safe_load((config.TEMPLATES_DIR / name).read_text())["loop"]
    assert pushtarget.validate_loop(name, loop) == []


def test_resolve_needs_every_variable_and_a_valid_name():
    assert pushtarget.resolve("fab/{n}", {"n": "7"}) == "fab/7"
    assert pushtarget.resolve("fab/{n}", {}) == ""
    assert pushtarget.resolve("{b}", {"b": "-x"}) == ""
    assert pushtarget.resolve(None, {}) == ""


# ── binding: stored on the run, immutable, checked by every push ─────────────


@pytest.mark.usefixtures("runs_dir")
def test_the_engine_binds_the_push_branch_at_run_start(host, projects_dir):
    repo, origin, _fake, _minted = host
    _spec(projects_dir, repo, work="echo hi > app.py")
    rec = run_loop("dp", "s")
    assert rec["status"] == "pass", rec
    assert rec["push_branch"] == "feat"
    assert get_run(rec["id"], "dp")["push_branch"] == "feat"
    assert STORE.get(rec["id"], "dp").push_branch == "feat"


@pytest.mark.usefixtures("runs_dir")
def test_the_stored_push_branch_cannot_change(host, projects_dir):
    run_id = _bound_run("dp", "feat")
    with pytest.raises(PreconditionError, match="push branch"):
        STORE.update_fields("dp", run_id, {"push_branch": "main"})
    record = STORE.get_record(run_id, "dp")
    assert record is not None
    with pytest.raises(PreconditionError, match="push branch"):
        STORE.write("dp", run_id, {**record, "push_branch": "other"})
    STORE.update_fields("dp", run_id, {"push_branch": "feat", "note": "same is fine"})


def _other_branch(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "other")
    _write(repo, "a.txt", "a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "a")


@pytest.mark.usefixtures("runs_dir")
def test_push_branch_refuses_another_branch_inside_a_run(host, monkeypatch):
    repo, origin, _fake, _minted = host
    monkeypatch.setattr(pushpolicy, "current_policy", lambda: pushpolicy.PushPolicy())
    _other_branch(repo)
    bound = pushtarget.RunTarget("dp", _bound_run("dp", "feat"), "feat", {"push_branch": "feat"})
    with (
        spec_context({"name": "dp"}),
        pushtarget.run_context(bound),
        pytest.raises(pushpolicy.PushRefused, match="feat"),
    ):
        apicommit.push_branch(repo, "other")
    unbound = pushtarget.RunTarget("dp", _bound_run("dp", "", run_id="20261206-000001-s"), None, {})
    with spec_context({"name": "dp"}), pushtarget.run_context(unbound), pytest.raises(GitError, match="no push branch"):
        apicommit.push_branch(repo, "other")
    assert _git(origin, "branch", "--list", "other") == ""
    assert apicommit.push_branch(repo, "other") == "push other"  # outside a run: a human at a terminal


@pytest.mark.usefixtures("runs_dir")
def test_push_cli_refuses_another_branch_than_the_run_hands_down(host, monkeypatch, capsys):
    repo, origin, _fake, _minted = host
    _other_branch(repo)
    monkeypatch.chdir(repo)
    target = pushtarget.RunTarget("dp", _bound_run("dp", "feat"), "feat", {"push_branch": "feat"})
    with spec_context({"name": "dp", "protected_branches": ["rel/*"]}), pushtarget.run_context(target):
        env = pushpolicy.subprocess_env()
    handed = pushpolicy.PushContext.from_env(env)
    assert handed.run_branch == "feat" and handed.spec == {"protected_branches": ["rel/*"]}
    assert pushpolicy.subprocess_env({}) == {}  # outside a run, without rules: nothing to hand down
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert apicommit.main([]) != 0
    assert "feat" in capsys.readouterr().err
    assert _git(origin, "branch", "--list", "other") == ""


@pytest.mark.usefixtures("runs_dir")
def test_a_bound_run_cannot_rebind_and_pr_head_binds_only_when_unbound():
    run_id = _bound_run("dp", "")
    record: dict = {}
    target = pushtarget.RunTarget("dp", run_id, pushtarget.PR_HEAD_TEMPLATE, record)
    target.bind_pr_head("feature/x")
    assert target.branch == "feature/x" and pushtarget.run_branch("dp", run_id) == "feature/x"
    target.bind_pr_head("feature/y")
    assert target.branch == "feature/x"
    with pytest.raises(GitError):
        target.bind("feature/y")
    other = pushtarget.RunTarget("dp", run_id, "fab/{n}", {})
    other.bind_pr_head("feature/x")
    assert other.branch == ""


@pytest.mark.usefixtures("runs_dir")
def test_start_keeps_the_stored_binding():
    loop = _loop({"name": "g", "type": "git", "branch": "x/{n}"})
    kept = _bound_run("dp", "kept")
    assert pushtarget.start("dp", kept, {"push_branch": "kept"}, loop, {"n": "1"}).branch == "kept"
    fresh = _bound_run("dp", "", run_id="20261206-000001-s")
    assert pushtarget.start("dp", fresh, {}, loop, {"n": "1"}).branch == "x/1"
    assert pushtarget.run_branch("dp", fresh) == "x/1"


# ── git_push requests: a run, its branch, a decide path ──────────────────────


@pytest.fixture
def project(host, projects_dir, runs_dir):
    repo = host[0]
    _spec(projects_dir, repo)
    return repo


def _subject(repo: Path, patch: str, **kw) -> dict:
    return {"branch": "feat", "base_sha": _git(repo, "rev-parse", "main"), "message": "m", "patch": patch, **kw}


def _create(subject: dict, run_id: str | None):
    return service.create("git_push", subject, actor=Actor.agent("mcp:s"), project="dp", run_id=run_id)


def test_a_request_without_a_run_is_refused(project):
    with pytest.raises(RequestInvalid, match="run"):
        _create(_subject(project, _patch(project, WORKFLOW, "on: pull_request\n"), new_branch=True), None)


def test_a_request_for_another_branch_than_the_runs_is_refused(project):
    run_id = _bound_run("dp", "other")
    with pytest.raises(RequestInvalid, match="other"):
        _create(_subject(project, _patch(project, WORKFLOW, "on: pull_request\n"), new_branch=True), run_id)
    unbound = _bound_run("dp", "", run_id="20261206-000001-s")
    with pytest.raises(RequestInvalid, match="no push branch"):
        _create(_subject(project, _patch(project, WORKFLOW, "on: pull_request\n"), new_branch=True), unbound)


def test_a_request_for_the_runs_branch_is_accepted(project):
    run_id = _bound_run("dp", "feat")
    req = _create(_subject(project, _patch(project, WORKFLOW, "on: pull_request\n"), new_branch=True), run_id)
    assert req.status is S.PENDING and req.run_id == run_id


def test_a_request_touching_no_decide_path_is_refused(project):
    run_id = _bound_run("dp", "feat")
    with pytest.raises(RequestInvalid, match="decide"):
        _create(_subject(project, _patch(project, "app.py", "hello\n"), new_branch=True), run_id)


def test_a_request_whose_policy_dropped_the_decide_rule_fails_at_approval(project, projects_dir):
    run_id = _bound_run("dp", "feat")
    req = _create(_subject(project, _patch(project, WORKFLOW, "on: pull_request\n"), new_branch=True), run_id)
    _spec(
        projects_dir,
        project,
        rules="push_identity: workflow_pusher\nprotected_paths:\n  - {paths: [docs/], action: decide}\n",
    )
    decided = service.respond(req.id, "approve", actor=OPERATOR)
    assert decided.status is S.FAILED and "decide" in (decided.result or "")


def test_the_api_passes_the_run(project):
    from fabrikant.decisions import api

    run_id = _bound_run("dp", "feat")
    subject = _subject(project, _patch(project, WORKFLOW, "on: pull_request\n"), new_branch=True)
    body = {"kind": "git_push", "subject": subject, "project": "dp", "run_id": run_id}
    created = api.create_payload(body, Actor.agent("mcp:s"))
    assert service.get(created["id"]).run_id == run_id


# ── the subject decides, not the history ─────────────────────────────────────


def _two_commits_reverting(repo: Path, path: str) -> None:
    """On ``feat``: change ``path`` and revert it, plus a real change to app.py."""
    _git(repo, "checkout", "-q", "-B", "feat")
    original = (repo / path).read_text() if (repo / path).exists() else None
    _write(repo, path, "changed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"touch {path}")
    if original is None:
        (repo / path).unlink()
    else:
        _write(repo, path, original)
    _write(repo, "app.py", "hi\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "revert and app")


@pytest.mark.parametrize("path", [WORKFLOW, "secrets/key.txt"])
def test_history_only_protected_paths_are_squashed_and_pushed_by_the_builder(host, monkeypatch, path):
    repo, origin, _fake, minted = host
    policy = pushpolicy.PushPolicy.from_spec(
        {
            "push_identity": "p",
            "protected_paths": [
                {"paths": [".github/workflows"], "action": "decide"},
                {"paths": ["secrets/"], "action": "block"},
            ],
        }
    )
    monkeypatch.setattr(pushpolicy, "current_policy", lambda: policy)
    _two_commits_reverting(repo, path)
    head_tree = _git(repo, "rev-parse", "feat^{tree}")

    apicommit.push_branch(repo, "feat")

    pushed = _git(origin, "rev-parse", "feat")
    assert _git(origin, "rev-list", "--count", f"main..{pushed}") == "1"
    assert _git(origin, "rev-parse", f"{pushed}^") == _git(repo, "rev-parse", "main")
    assert _git(origin, "rev-parse", f"{pushed}^{{tree}}") == head_tree
    assert _git(origin, "log", "-1", "--format=%B", pushed).split("\n\n")[:2] == [f"touch {path}", "revert and app"]
    assert _git(repo, "rev-parse", "feat") == pushed and minted == []
    assert _git(origin, "log", "--format=%H", f"main..{pushed}", "--", path) == ""  # never reaches the remote


def test_a_net_block_path_is_still_refused(host, monkeypatch):
    repo, origin, _fake, _minted = host
    policy = pushpolicy.PushPolicy.from_spec({"protected_paths": [{"paths": ["secrets/"], "action": "block"}]})
    monkeypatch.setattr(pushpolicy, "current_policy", lambda: policy)
    _git(repo, "checkout", "-q", "-B", "feat")
    _write(repo, "secrets/key.txt", "k\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "key")
    with pytest.raises(pushpolicy.PushBlocked):
        apicommit.push_branch(repo, "feat")
    assert _git(origin, "branch", "--list", "feat") == ""


@pytest.mark.usefixtures("runs_dir")
def test_a_run_whose_history_reverts_a_workflow_change_pushes_without_a_request(host, projects_dir):
    repo, origin, _fake, minted = host
    work = (
        "git checkout -q -B feat && echo x > .github/workflows/ci.yml && git commit -qam wf"
        " && git checkout HEAD~1 -- .github/workflows/ci.yml && echo hi > app.py"
    )
    _spec(projects_dir, repo, work=work, rules=RULES)
    rec = run_loop("dp", "s")
    assert rec["status"] == "pass", rec
    pushed = _git(origin, "rev-parse", "feat")
    assert _git(origin, "rev-list", "--count", f"main..{pushed}") == "1" and minted == []


@pytest.mark.usefixtures("runs_dir")
def test_a_run_request_still_pushes_after_approval(host, projects_dir):
    repo, origin, _fake, minted = host
    _spec(projects_dir, repo, work=f"echo changed > {WORKFLOW} && echo hi > app.py")
    rec = run_loop("dp", "s")
    request_id = rec["approval"]["decision_request"]
    assert service.get(request_id).run_id == rec["id"]
    decided = service.respond(request_id, "approve", actor=OPERATOR, wake=_resume)
    assert decided.status is S.APPLIED, decided.result
    assert minted == ["workflow_pusher"]


# ── protected branches: configured ∪ default branch ∪ built-ins ∪ rulesets ───


class _Host:
    def __init__(self, default="trunk", rules: frozenset | dict = frozenset(), fail=None, creds=True):
        self.default, self.rules, self.fail, self.creds, self.calls = default, rules, fail, creds, []

    def has_credentials(self):
        return self.creds

    def default_branch(self, ref):
        self.calls.append(("default", ref))
        if self.fail:
            raise self.fail
        return self.default

    def branch_rules(self, ref, branch):
        self.calls.append(("rules", branch))
        if self.fail:
            raise self.fail
        return self.rules.get(branch, frozenset()) if isinstance(self.rules, dict) else self.rules


@pytest.fixture
def fake_host(monkeypatch):
    holder = {"host": _Host()}
    import fabrikant.hosting as hosting

    monkeypatch.setattr(hosting, "get_provider", lambda repo, spec=None, role="dev": holder["host"])
    return holder


def test_builtin_and_configured_branches_are_protected():
    spec = {"protected_branches": ["release/*", "develop"]}
    for branch in ("main", "master", "HEAD", "develop", "release/1.0"):
        assert branchprotection.is_protected(branch, spec), branch
    assert not branchprotection.is_protected("feat", spec)


def test_the_default_branch_comes_from_the_host_and_is_cached(fake_host):
    spec = {"github": "o/r"}
    assert branchprotection.is_protected("trunk", spec)
    assert not branchprotection.is_protected("feat", spec)
    assert branchprotection.is_protected("trunk", spec)
    assert fake_host["host"].calls.count(("default", "o/r")) == 1


def test_a_ruleset_restricted_branch_is_protected(fake_host):
    fake_host["host"] = _Host(rules={"stable": frozenset({"pull_request"}), "feat": frozenset({"non_fast_forward"})})
    spec = {"github": "o/r"}
    assert branchprotection.is_protected("stable", spec)
    assert not branchprotection.is_protected("feat", spec)


def test_a_host_failure_fails_closed_a_gap_or_no_credentials_adds_nothing(fake_host):
    spec = {"github": "o/r"}
    fake_host["host"] = _Host(fail=RuntimeError("503"))
    with pytest.raises(GitError, match="503"):
        branchprotection.is_protected("feat", spec)
    branchprotection.clear_cache()
    fake_host["host"] = _Host(fail=HostingNotSupported("gitlab: default_branch"))
    assert not branchprotection.is_protected("feat", spec)
    branchprotection.clear_cache()
    fake_host["host"] = _Host(creds=False)
    assert not branchprotection.is_protected("trunk", spec)


def test_github_adapter_reads_default_branch_and_rules(monkeypatch):
    calls = []

    def api(method, url, token, payload=None, accept=None):
        calls.append(url)
        if url.endswith("/rules/branches/release%2F1"):
            return [{"type": "pull_request"}, {"type": "deletion"}]
        return {"default_branch": "trunk"}

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role: "t")
    gh = GitHubProvider()
    assert gh.default_branch("o/r") == "trunk"
    assert gh.branch_rules("o/r", "release/1") == frozenset({"pull_request", "deletion"})
    assert "https://api.github.com/repos/o/r/rules/branches/release%2F1" in calls
    assert calls[-1].endswith("/repos/o/r/branches/release%2F1/protection")


def test_classic_branch_protection_is_included_when_readable(fake_host):
    fake_host["host"] = _Host(rules={"stable": frozenset({"branch_protection"})})
    spec = {"github": "o/r"}
    assert branchprotection.is_protected("stable", spec)
    assert not branchprotection.is_protected("feat", spec)


def test_github_adapter_reads_classic_branch_protection_when_permitted(monkeypatch):
    calls = []

    def api(method, url, token, payload=None, accept=None):
        calls.append(url)
        if url.endswith("/rules/branches/release%2F1"):
            return [{"type": "pull_request"}]
        if url.endswith("/branches/release%2F1/protection"):
            return {"required_status_checks": {"contexts": ["ci"]}, "enforce_admins": {"enabled": True}}
        raise AssertionError(url)

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role: "t")
    gh = GitHubProvider()
    assert gh.branch_rules("o/r", "release/1") == frozenset({"pull_request", "branch_protection"})
    assert calls[-1].endswith("/repos/o/r/branches/release%2F1/protection")


@pytest.mark.parametrize("code", [403, 404])
def test_github_adapter_skips_classic_protection_silently_without_permission_or_protection(monkeypatch, code):
    import http.client

    def api(method, url, token, payload=None, accept=None):
        if url.endswith("/rules/branches/main"):
            return [{"type": "pull_request"}]
        if url.endswith("/branches/main/protection"):
            raise urllib.error.HTTPError(url, code, "denied", http.client.HTTPMessage(), None)
        raise AssertionError(url)

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role: "t")
    assert GitHubProvider().branch_rules("o/r", "main") == frozenset({"pull_request"})


def test_github_adapter_reads_classic_protection_with_a_project_token_file(monkeypatch, tmp_path):
    env_file = tmp_path / "project.env"
    env_file.write_text("GITHUB_TOKEN=ghs_project\n")
    calls = []

    def api(method, url, token, payload=None, accept=None):
        calls.append((url, token))
        if url.endswith("/rules/branches/main"):
            return [{"type": "pull_request"}]
        if url.endswith("/branches/main/protection"):
            return {"required_pull_request_reviews": {"required_approving_review_count": 1}}
        raise AssertionError(url)

    monkeypatch.setattr(gitops, "_gh_api", api)
    with gitops.project_github({"github_env_file": str(env_file)}):
        rules = GitHubProvider().branch_rules("o/r", "main")
    assert rules == frozenset({"pull_request", "branch_protection"})
    assert ("https://api.github.com/repos/o/r/branches/main/protection", "ghs_project") in calls


@pytest.mark.parametrize(
    "payload",
    [
        {"allow_force_pushes": {"enabled": False}},
        {"allow_deletions": {"enabled": False}, "enforce_admins": {"enabled": True}},
        {"required_conversation_resolution": {"enabled": True}},
        {"block_creations": {"enabled": True}},
    ],
)
def test_github_adapter_ignores_classic_protection_that_does_not_block_pushes(monkeypatch, payload):
    def api(method, url, token, payload_in=None, accept=None):
        if url.endswith("/rules/branches/main"):
            return []
        if url.endswith("/branches/main/protection"):
            return payload
        raise AssertionError(url)

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role: "t")
    assert GitHubProvider().branch_rules("o/r", "main") == frozenset()


def test_github_adapter_ignores_unrelated_protection_payload(monkeypatch):
    def api(method, url, token, payload=None, accept=None):
        if url.endswith("/rules/branches/main"):
            return [{"type": "pull_request"}]
        if url.endswith("/branches/main/protection"):
            return {"default_branch": "trunk"}
        raise AssertionError(url)

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role: "t")
    assert GitHubProvider().branch_rules("o/r", "main") == frozenset({"pull_request"})


@pytest.mark.parametrize("payload", [{}, "not-a-dict"])
def test_github_adapter_accepts_empty_classic_protection_payload(monkeypatch, payload):
    def api(method, url, token, payload_in=None, accept=None):
        if url.endswith("/rules/branches/main"):
            return []
        if url.endswith("/branches/main/protection"):
            return payload
        raise AssertionError(url)

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role: "t")
    expected = frozenset({"branch_protection"}) if isinstance(payload, dict) else frozenset()
    assert GitHubProvider().branch_rules("o/r", "main") == expected


@pytest.mark.parametrize("code", [401, 500])
def test_github_adapter_protection_read_errors_still_fail_closed(monkeypatch, code):
    import http.client

    def api(method, url, token, payload=None, accept=None):
        if url.endswith("/rules/branches/main"):
            return []
        if url.endswith("/branches/main/protection"):
            raise urllib.error.HTTPError(url, code, "error", http.client.HTTPMessage(), None)
        raise AssertionError(url)

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role: "t")
    with pytest.raises((HostingRefused, urllib.error.HTTPError)):
        GitHubProvider().branch_rules("o/r", "main")


def test_the_git_step_uses_the_project_protected_branches(host):
    from fabrikant.steps import git as git_step

    repo = host[0]
    ctx = {"workdir": str(repo), "project": "p", "run_id": "r"}
    with spec_context({"protected_branches": ["dev"]}):
        res = git_step._step_git(ctx, {"branch": "dev", "push": True})
    assert res["ok"] is False and "dev" in res["summary"]


def test_a_request_to_a_configured_protected_branch_is_refused(project, projects_dir):
    _spec(projects_dir, project, rules=RULES + "protected_branches: [feat]\n")
    run_id = _bound_run("dp", "feat")
    with pytest.raises(RequestInvalid, match="protected branch"):
        _create(_subject(project, _patch(project, WORKFLOW, "on: pull_request\n"), new_branch=True), run_id)


def test_protected_branches_must_be_non_empty_names(projects_dir, tmp_path):
    (projects_dir / "x.fabrikant.yaml").write_text(
        f"name: x\nroot: {tmp_path}\nprotected_branches: ['']\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: 'true'}}\n"
    )
    with pytest.raises(ValueError, match="protected_branches"):
        specs.load_spec(projects_dir / "x.fabrikant.yaml")


def test_config_default_stays_the_builtin_set():
    assert config.PROTECTED_DEFAULT == ["main", "master"]


# ── review findings: resume never binds (M2), detached pushes (L6), untriggered template variables ──────────


@pytest.mark.usefixtures("runs_dir")
def test_a_resumed_run_never_binds_from_its_variables():
    """M2: on resume the ctx is rebuilt from the record, which holds step/LLM/agent outputs — never the branch."""
    loop = _loop({"name": "g", "type": "git", "branch": "fab/{ticket}", "push": True})
    run_id = _bound_run("dp", "")
    target = pushtarget.start("dp", run_id, {}, loop, {"ticket": "chosen-by-an-agent"}, resuming=True)
    assert target.branch == "" and pushtarget.run_branch("dp", run_id) == ""
    target.bind_pr_head("feature/x")  # not the loop's target: still unbound
    assert target.branch == ""


@pytest.mark.usefixtures("runs_dir")
def test_a_resumed_pr_loop_still_binds_the_hosts_pr_head():
    loop = _loop({"name": "review", "type": "pr_review", "max_rounds": 1})
    run_id = _bound_run("dp", "")
    target = pushtarget.start("dp", run_id, {}, loop, {"pr_head_ref": "from-a-step"}, resuming=True)
    assert target.branch == ""
    target.bind_pr_head("feature/x")  # the code host's answer
    assert pushtarget.run_branch("dp", run_id) == "feature/x"


DETACH = {"name": "checkout", "type": "git", "branch": "{pr_head_ref}", "fetch": True, "detach": True}


@pytest.mark.parametrize(
    "later",
    [
        {"name": "review", "type": "pr_review"},  # fix rounds by default
        {"name": "review", "type": "pr_review", "max_rounds": 3},
        {"name": "ship", "type": "git", "commit": {"message": "m"}, "push": True},
    ],
)
def test_a_push_after_a_detached_checkout_fails_validation(later):
    errors = pushtarget.validate_loop("l", _loop(DETACH, later))
    assert any("detach" in e and later["name"] in e for e in errors), errors


@pytest.mark.parametrize(
    "steps",
    [
        [DETACH, {"name": "review", "type": "pr_review", "max_rounds": 0}],
        [DETACH, {"name": "co", "type": "git", "branch": "{pr_head_ref}"}, {"name": "review", "type": "pr_review"}],
        [DETACH, {"name": "scan", "type": "shell", "cmd": "true"}],
    ],
    ids=["review-only", "checkout-again", "no-push"],
)
def test_a_detached_checkout_without_a_later_push_validates(steps):
    assert pushtarget.validate_loop("l", _loop(*steps)) == []


def test_spec_load_refuses_a_fix_round_after_a_detached_checkout(projects_dir, tmp_path):
    (projects_dir / "dl.fabrikant.yaml").write_text(
        f"name: dl\nroot: {tmp_path}\nloops:\n  r:\n    steps:\n"
        "      - {name: co, type: git, branch: '{pr_head_ref}', fetch: true, detach: true}\n"
        "      - {name: review, type: pr_review}\n"
    )
    with pytest.raises(ValueError, match="detached HEAD has no branch to push"):
        specs.load_spec(projects_dir / "dl.fabrikant.yaml")


def _pushing(branch: str, *triggers: dict) -> dict:
    return _loop({"name": "g", "type": "git", "branch": branch, "push": True}, triggers=list(triggers) or None)


def test_a_template_with_variables_no_trigger_provides_warns():
    warnings = pushtarget.template_warnings("l", _pushing("fab/{ticket}", {"type": "cron", "cron": "0 * * * *"}), {})
    assert len(warnings) == 1 and "ticket" in warnings[0] and "cron" in warnings[0]
    issue = _pushing("fab/{pr_number}", {"type": "on_issue"})
    assert "pr_number" in pushtarget.template_warnings("l", issue, {})[0]


@pytest.mark.parametrize(
    ("loop", "spec"),
    [
        (_pushing("fab/{issue_number}", {"type": "on_issue"}), {}),
        (_pushing("{pr_head_ref}", {"type": "on_pr"}), {}),
        (_pushing("fab/{ticket}", {"type": "on_webhook"}), {}),  # caller-chosen variables
        (_pushing("fab/{ticket}"), {}),  # manual only: --var
        (_pushing("fab/{team}-{run_id}", {"type": "cron", "cron": "0 * * * *"}), {"env": {"team": "x"}}),
        (_loop({"name": "g", "type": "git", "branch": "fab/{ticket}"}, triggers=[{"type": "cron"}]), {}),  # no push
    ],
    ids=["issue", "pr", "webhook", "manual", "env-and-engine", "not-pushing"],
)
def test_templates_whose_variables_are_provided_do_not_warn(loop, spec):
    assert pushtarget.template_warnings("l", loop, spec) == []


def test_trigger_variables_match_what_the_triggers_pass():
    from fabrikant.issue_context import issue_vars
    from fabrikant.scheduler import pr_vars
    from fabrikant.slack import ALERT_VARS

    pr = PullRequest(
        number=1, title="", body="", state="open", labels=[], url="", head_ref="h", head_sha="s", base_ref="main"
    )
    issue = Issue(number=1, title="", body="", state="open", labels=[], url="")
    assert pushtarget.TRIGGER_VARS["on_pr"] == set(pr_vars(pr))
    assert pushtarget.TRIGGER_VARS["on_issue"] == set(issue_vars(issue))
    assert pushtarget.TRIGGER_VARS["on_slack"] == set(ALERT_VARS)
    schema = json.loads(SCHEMA_PATH.read_text())
    trigger_types = set(schema["$defs"]["trigger"]["properties"]["type"]["enum"])
    assert set(pushtarget.TRIGGER_VARS) == trigger_types


def test_load_warnings_name_an_untriggered_push_template(tmp_path):
    spec = {"name": "p", "loops": {"l": _pushing("fab/{ticket}", {"type": "cron", "cron": "0 * * * *"})}}
    assert any("ticket" in w for w in specs.identity_warnings(spec))


def test_produces_changes_is_true_for_pushing_and_agent_loops_only():
    assert pushtarget.produces_changes(_loop({"name": "ship", "type": "git", "push": True}))
    assert pushtarget.produces_changes(_loop({"name": "r", "type": "pr_review", "max_rounds": 2}))
    assert not pushtarget.produces_changes(_loop({"name": "r", "type": "pr_review", "max_rounds": 0}))
    # An agent step needs a push target: a git branch or an on_pr head.
    assert not pushtarget.produces_changes(_loop({"name": "reply", "type": "agent"}))
    assert not pushtarget.produces_changes(_loop({"name": "scan", "type": "shell", "cmd": "true"}))
    assert pushtarget.produces_changes(
        _loop({"name": "prep", "type": "git", "branch": "fab/{issue_number}"}, {"name": "reply", "type": "agent"})
    )
    assert pushtarget.produces_changes(_loop({"name": "a", "type": "agent"}, triggers=[{"type": "on_pr"}]))
