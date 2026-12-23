"""gitops: _gh_token_safe, _git_fetch/_git_push, ensure_worktree, _gh_api, _http_post."""

from __future__ import annotations

import base64
import subprocess
import urllib.error
from collections.abc import Callable
from pathlib import Path

import pytest
from helpers import http_error, put_run

from fabrikant import gitops


# ---------------------------------------------------------------- _gh_token_safe
def test_gh_token_safe_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "env-tok")
    assert gitops._gh_token_safe() == "env-tok"


def test_gh_token_safe_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    envf = tmp_path / ".env"
    envf.write_text('GITHUB_TOKEN="file-tok"\n')
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(envf))
    assert gitops._gh_token_safe() == "file-tok"


def test_gh_token_safe_none(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/nonexistent/.env")
    assert gitops._gh_token_safe() == ""


def test_gh_token_raises_when_missing(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/nonexistent/.env")
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        gitops._gh_token()


# ---------------------------------------------------------------- _git_fetch
def _make_repo(tmp_path):
    """Local git repo with a bare origin and one commit."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True)
    return repo


def test_git_fetch_ok(tmp_path):
    repo = _make_repo(tmp_path)
    gitops._git_fetch(repo)  # must not raise


def test_git_push_ok(tmp_path):
    repo = _make_repo(tmp_path)
    gitops._git_push(repo, "main")  # up to date: a no-op that must not raise


# The network operations with the GitHub token fallback: (call, expected git arguments after `-C <repo>`).
NET_OPS: dict[str, tuple[Callable[[Path], None], list[str]]] = {
    "fetch": (lambda repo: gitops._git_fetch(repo), ["fetch", "origin"]),
    "fetch-ref": (lambda repo: gitops._git_fetch(repo, "feat"), ["fetch", "origin", gitops.tracking_refspec("feat")]),
    "push": (lambda repo: gitops._git_push(repo, "feat"), ["push", "origin", "feat"]),
    "push-force": (
        lambda repo: gitops._git_push(repo, "feat", force=True),
        ["push", "--force-with-lease", "origin", "feat"],
    ),
}


@pytest.mark.parametrize("op", NET_OPS)
def test_net_op_failure_no_token(tmp_path, monkeypatch, op):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/nonexistent/.env")
    # origin points nowhere: the command fails, and without a token there is no retry
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", "/nonexistent/origin.git"], check=True)
    call, args = NET_OPS[op]
    with pytest.raises(RuntimeError, match=f"git {args[0]}"):
        call(repo)


def _failing_attempts(
    tmp_path, monkeypatch, remote_url: str, op: str, *, push_url: str | None = None, token_in_file: bool = False
) -> list[tuple[list[str], dict]]:
    """(argv, env) of every attempt of `op` against `remote_url` (and `push_url` as origin's pushurl) when each
    attempt fails (no network). The token "tok" is in the process env, or with `token_in_file` only in the env
    file (as on the k8s server after #313)."""
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", remote_url], check=True)
    if push_url:
        subprocess.run(["git", "-C", str(repo), "remote", "set-url", "--push", "origin", push_url], check=True)
    if token_in_file:
        env_file = tmp_path / ".env"
        env_file.write_text('GITHUB_TOKEN="tok"\n')
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.setenv("FABRIKANT_ENV_FILE", str(env_file))
    else:
        monkeypatch.setenv("GITHUB_TOKEN", "tok")
        monkeypatch.delenv("FABRIKANT_ENV_FILE", raising=False)
    attempts: list[tuple[list[str], dict]] = []

    def failing_git(cmd, **kwargs):
        attempts.append((cmd, kwargs["env"]))
        return subprocess.CompletedProcess(cmd, 1, "", "authentication failed")

    monkeypatch.setattr(gitops.netretry, "run_git", failing_git)
    call, args = NET_OPS[op]
    with pytest.raises(RuntimeError, match=f"git {args[0]}"):
        call(repo)
    return attempts


def _header(env: dict) -> str:
    """Value of the github.com extraHeader `env` configures ("" without one)."""
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    keys = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)}
    return keys.get("http.https://github.com/.extraHeader", "")


@pytest.mark.parametrize("op", NET_OPS)
@pytest.mark.parametrize(
    "remote_url",
    ["https://github.com/o/r.git", "https://GitHub.com/o/r.git", "https://user@github.com/o/r.git"],
)
def test_net_op_retries_github_against_origin_with_token_header(tmp_path, monkeypatch, remote_url, op):
    """The retry is the same command against `origin` (tracking refs and --force-with-lease keep working), the
    token travels as a header and never in argv."""
    (plain_cmd, plain_env), (retry_cmd, retry_env) = _failing_attempts(tmp_path, monkeypatch, remote_url, op)
    assert plain_cmd == retry_cmd
    assert plain_cmd[3:] == NET_OPS[op][1]
    assert not any("tok" in arg for arg in retry_cmd)
    assert _header(plain_env) == ""
    assert _header(retry_env) == TOKEN_HEADER
    assert retry_env["GIT_CONFIG_KEY_" + str(int(retry_env["GIT_CONFIG_COUNT"]) - 1)] == "core.fsmonitor"  # hardened


@pytest.mark.parametrize("op", NET_OPS)
@pytest.mark.parametrize(
    "remote_url",
    [
        "https://codeberg.org/o/r.git",
        "https://github.com.example.org/o/r.git",
        "https://github.com@example.org/o/r.git",
        "https://example.org/github.com/r.git",
        "http://github.com/o/r.git",
        "git@github.com:o/r.git",
    ],
)
def test_net_op_does_not_retry_other_remotes(tmp_path, monkeypatch, remote_url, op):
    assert len(_failing_attempts(tmp_path, monkeypatch, remote_url, op)) == 1


GITHUB_URL = "https://github.com/o/r.git"
OTHER_URL = "https://codeberg.org/o/r.git"
TOKEN_HEADER = "Authorization: Basic " + base64.b64encode(b"x-access-token:tok").decode()


@pytest.mark.parametrize("op", NET_OPS)
def test_net_op_reads_the_token_from_the_env_file(tmp_path, monkeypatch, op):
    """The k8s server case (#315): the rotating token is only in the env file, not in os.environ."""
    _, (_, retry_env) = _failing_attempts(tmp_path, monkeypatch, GITHUB_URL, op, token_in_file=True)
    assert _header(retry_env) == TOKEN_HEADER


@pytest.mark.parametrize(
    ("op", "fetch_url", "push_url", "retried"),
    [
        ("push", GITHUB_URL, OTHER_URL, False),  # the push goes to codeberg: no GitHub token for it
        ("push", OTHER_URL, GITHUB_URL, True),  # the push goes to GitHub although origin fetches elsewhere
        ("fetch", OTHER_URL, GITHUB_URL, False),  # a fetch goes by the fetch URL
        ("fetch", GITHUB_URL, OTHER_URL, True),
    ],
)
def test_net_op_decides_by_the_url_the_command_uses(tmp_path, monkeypatch, op, fetch_url, push_url, retried):
    attempts = _failing_attempts(tmp_path, monkeypatch, fetch_url, op, push_url=push_url)
    assert len(attempts) == (2 if retried else 1)


def test_net_op_token_retry_success(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", "https://github.com/o/r.git"], check=True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("FABRIKANT_ENV_FILE", raising=False)
    codes = iter([1, 0])
    monkeypatch.setattr(
        gitops.netretry, "run_git", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, next(codes), "", "")
    )
    gitops._git_push(repo, "feat")  # the retry succeeds: no exception


def test_net_op_token_retry_error_is_redacted(tmp_path, monkeypatch):
    monkeypatch.setattr(gitops, "_redact", lambda s: s.replace("secret", "[REDACTED]"))
    attempts = iter([(1, "plain failed"), (1, "token secret rejected")])

    def git(cmd, **_kw):
        code, err = next(attempts)
        return subprocess.CompletedProcess(cmd, code, "", err)

    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", "https://github.com/o/r.git"], check=True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("FABRIKANT_ENV_FILE", raising=False)
    monkeypatch.setattr(gitops.netretry, "run_git", git)
    with pytest.raises(RuntimeError, match=r"git push \(token\).*\[REDACTED\]"):
        gitops._git_push(repo, "feat")


def test_force_push_against_origin_checks_the_lease(tmp_path):
    """Real git: a forced push against `origin` overwrites what the tracking ref knows and refuses what it
    does not (the property the token retry keeps by not pushing to a URL)."""
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--amend", "-m", "c1'"], check=True)
    gitops._git_push(repo, "main", force=True)  # lease matches origin/main
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(other)], check=True)
    identity = ["-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(["git", "-C", str(other), *identity, "commit", "-q", "--allow-empty", "-m", "theirs"], check=True)
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--amend", "-m", "c1''"], check=True)
    with pytest.raises(RuntimeError, match="git push"):
        gitops._git_push(repo, "main", force=True)  # origin/main is stale: the lease refuses


# ---------------------------------------------------------------- ensure_worktree
def test_ensure_worktree_no_repo(tmp_path, monkeypatch):
    from fabrikant import config

    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    spec = {"name": "p", "root": str(tmp_path)}
    assert gitops.ensure_worktree(spec, "r1") == tmp_path


def test_ensure_worktree_creates(tmp_path, monkeypatch):
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    spec = {"name": "p", "root": str(repo), "repo": {"branch": "main"}}
    base = gitops.ensure_worktree(spec, "r1")
    assert base.is_dir()
    assert (base / "f.txt").is_file()


def test_ensure_worktree_fetches_target_branch(tmp_path, monkeypatch):
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    fetched = []
    original_fetch = gitops._git_fetch

    def record_fetch(repo_root, ref=None):
        fetched.append((repo_root, ref))
        original_fetch(repo_root, ref)

    monkeypatch.setattr(gitops, "_git_fetch", record_fetch)
    gitops.ensure_worktree(_spec(repo), "r1")

    assert fetched == [(repo, "main")]


def test_ensure_worktree_subpath_missing(tmp_path, monkeypatch):
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    spec = {"name": "p", "root": str(repo), "repo": {"branch": "main", "subpath": "does/not/exist"}}
    with pytest.raises(RuntimeError, match="Subpfad"):
        gitops.ensure_worktree(spec, "r1")


def _spec(repo, name="p"):
    return {"name": name, "root": str(repo), "repo": {"branch": "main"}}


def test_ensure_worktree_separate_per_run(tmp_path, monkeypatch):
    """Every run gets its own worktree (ADR 0028)."""
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    a = gitops.ensure_worktree(_spec(repo), "r1")
    b = gitops.ensure_worktree(_spec(repo), "r2")
    assert a != b
    assert a == tmp_path / "wt" / "p" / "r1"
    (a / "only-a.txt").write_text("x")
    assert not (b / "only-a.txt").exists()


def _git_out(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("subpath", [None, "sub"])
def test_ensure_worktree_excludes_harness_dirs_at_root(tmp_path, monkeypatch, subpath):
    """New run worktrees locally ignore harness dirs at the repo root (also from a sub-path base)."""
    from fabrikant import agent_state, config

    repo = _make_repo(tmp_path)
    if subpath:
        (repo / subpath).mkdir()
        (repo / subpath / "nested.txt").write_text("x")
        _git_out(repo, "add", ".")
        _git_out(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "nested")
        _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    spec = _spec(repo)
    if subpath:
        spec["repo"]["subpath"] = subpath
    base = gitops.ensure_worktree(spec, "r1")
    wt = base.parent if subpath else base
    workdir = base if subpath else base
    agent_state.seed("p", base)  # existing state/ protection still applies

    for name in (".fabrikant-session/review/in.json", ".fabrikant-harness/plan.json"):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("x")
        _git_out(workdir, "check-ignore", str(wt / name))
    (base / "state" / "local.json").parent.mkdir(parents=True, exist_ok=True)
    (base / "state" / "local.json").write_text("x")
    _git_out(base, "check-ignore", str(base / "state" / "local.json"))

    _git_out(wt, "clean", "-fd", "-q")
    assert (wt / ".fabrikant-session" / "review" / "in.json").is_file()
    assert (wt / ".fabrikant-harness" / "plan.json").is_file()
    assert (base / "state" / "local.json").is_file()
    assert _git_out(wt, "status", "--porcelain") == ""

    # Anchored at the root only: same-named directories elsewhere remain visible.
    nested = wt / "nested" / ".fabrikant-session"
    nested.mkdir(parents=True)
    (nested / "file").write_text("x")
    untracked = _git_out(wt, "ls-files", "--others", "--exclude-standard")
    assert "nested/.fabrikant-session/file" in untracked
    exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines()
    assert exclude.count("/.fabrikant-session/") == 1
    assert exclude.count("/.fabrikant-harness/") == 1


def test_ensure_worktree_resume_adds_harness_excludes_to_existing_worktree(tmp_path, monkeypatch):
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    base = gitops.ensure_worktree(_spec(repo), "r1")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text("", encoding="utf-8")  # simulate a worktree prepared before this fix
    (base / "kept.txt").write_text("state")

    assert gitops.ensure_worktree(_spec(repo), "r1") == base

    lines = exclude.read_text(encoding="utf-8").splitlines()
    assert lines == ["/.fabrikant-session/", "/.fabrikant-harness/"]
    assert (base / "kept.txt").is_file()
    for name in (".fabrikant-session/x", ".fabrikant-harness/y"):
        (base / name).parent.mkdir(parents=True, exist_ok=True)
        (base / name).write_text("x")
    _git_out(base, "clean", "-fd", "-q")
    assert (base / ".fabrikant-session" / "x").is_file()
    assert (base / ".fabrikant-harness" / "y").is_file()


def test_exclude_harness_dirs_outside_git_is_noop(tmp_path):
    gitops.exclude_harness_dirs_locally(tmp_path)
    assert not (tmp_path / ".git").exists()


def test_ensure_worktree_resume_keeps_existing_state(tmp_path, monkeypatch):
    """Resume: an existing run worktree stays untouched (no fetch/reset)."""
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    base = gitops.ensure_worktree(_spec(repo), "r1")
    subprocess.run(["git", "-C", str(base), "checkout", "-qB", "feature/work"], check=True)
    (base / "untracked.txt").write_text("state")
    again = gitops.ensure_worktree(_spec(repo), "r1")
    assert again == base
    head = subprocess.run(
        ["git", "-C", str(base), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert head == "feature/work"
    assert (base / "untracked.txt").is_file()


def test_remove_worktree_and_cleanup_run_worktree(tmp_path, monkeypatch, projects_dir):
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {repo}\nrepo: {{branch: main}}\nloops:\n  l:\n    steps:\n      - {{type: report, text: x}}\n"
    )
    base = gitops.ensure_worktree(_spec(repo), "r1")
    assert gitops.cleanup_run_worktree("p", "r1") is True
    assert not base.exists()
    assert gitops.cleanup_run_worktree("p", "r1") is True  # idempotent
    assert gitops.cleanup_run_worktree("unknown", "r1") is True  # unknown project: no-op
    listed = subprocess.run(["git", "-C", str(repo), "worktree", "list"], capture_output=True, text=True).stdout
    assert "r1" not in listed


def test_remove_worktree_fallback_rmtree_reports_git_failure(tmp_path):
    """No valid worktree: directory gone, but the git error stays visible."""
    repo = _make_repo(tmp_path)
    stray = tmp_path / "stray"
    stray.mkdir()
    (stray / "f").write_text("x")
    with pytest.raises(subprocess.CalledProcessError):
        gitops.remove_worktree(repo, stray)
    assert not stray.exists()
    assert gitops.remove_worktree(repo, stray) is True  # missing path: no-op


def test_remove_worktree_reports_prune_failure(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    stray = tmp_path / "stray"
    stray.mkdir()
    real_run = gitops.subprocess.run

    def fail_prune(args, **kwargs):
        if args[-2:] == ["worktree", "prune"]:
            return subprocess.CompletedProcess(args, 1, "", "prune failed")
        return real_run(args, **kwargs)

    monkeypatch.setattr(gitops.subprocess, "run", fail_prune)
    with pytest.raises(subprocess.CalledProcessError, match="prune"):
        gitops.remove_worktree(repo, stray)


def test_remove_worktree_reports_remaining_dir(tmp_path, monkeypatch):
    """Directory cannot be removed → the git error stays visible."""
    repo = _make_repo(tmp_path)
    stray = tmp_path / "stray"
    stray.mkdir()
    monkeypatch.setattr(gitops.shutil, "rmtree", lambda *a, **k: None)
    with pytest.raises(subprocess.CalledProcessError):
        gitops.remove_worktree(repo, stray)
    assert stray.exists()


def test_cleanup_orphaned_worktrees(tmp_path, monkeypatch, projects_dir, runs_dir):
    """At startup: orphaned run worktrees and legacy worktrees gone; needs_approval stays."""

    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {repo}\nrepo: {{branch: main}}\nloops:\n  l:\n    steps:\n      - {{type: report, text: x}}\n"
    )
    crashed = gitops.ensure_worktree(_spec(repo), "crashed")
    paused = gitops.ensure_worktree(_spec(repo), "paused")
    active = gitops.ensure_worktree(_spec(repo), "active")
    put_run("p", {"id": "crashed", "status": "running"})
    put_run("p", {"id": "paused", "status": "needs_approval"})
    removed = gitops.cleanup_orphaned_worktrees(active_run_ids={"active"})
    assert [p.name for p in removed] == ["crashed"]
    assert not crashed.exists()
    assert paused.exists()
    assert active.exists()


def test_cleanup_orphaned_worktrees_legacy_layout(tmp_path, monkeypatch, projects_dir):
    from fabrikant import config

    repo = _make_repo(tmp_path)
    wt_root = tmp_path / "wt"
    monkeypatch.setattr(config, "WORKTREES_DIR", wt_root)
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {repo}\nrepo: {{branch: main}}\nloops:\n  l:\n    steps:\n      - {{type: report, text: x}}\n"
    )
    legacy = wt_root / "p"
    legacy.parent.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(legacy), "HEAD"], check=True)
    assert gitops.cleanup_orphaned_worktrees() == [legacy]
    assert not legacy.exists()


def test_cleanup_orphaned_worktrees_empty(tmp_path, monkeypatch):
    from fabrikant import config

    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "nothing")
    assert gitops.cleanup_orphaned_worktrees() == []


def test_worktree_sync_check(tmp_path):
    repo = _make_repo(tmp_path)
    info = gitops._worktree_sync_check(repo, "develop")
    assert info["branch"] == "main"
    # head is the commit SHA (40 hex chars), not the branch name (bug fix)
    assert len(info["head"]) == 40
    assert all(c in "0123456789abcdef" for c in info["head"])


def test_worktree_sync_check_detached_uses_configured_branch(tmp_path):
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "checkout", "--detach"], check=True, capture_output=True)
    assert gitops._worktree_sync_check(repo, "develop")["branch"] == "develop"


# ---------------------------------------------------------------- _gh_api / _http_post
class _FakeResp:
    def __init__(self, status, body):
        self.status = status
        self._body = body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def test_gh_api(monkeypatch):
    monkeypatch.setattr(gitops.urllib.request, "urlopen", lambda req, timeout=None: _FakeResp(200, '{"a": 1}'))
    res = gitops._gh_api("GET", "https://api.github.com/x", "tok")
    assert res == {"a": 1}


def test_gh_api_empty_body(monkeypatch):
    monkeypatch.setattr(gitops.urllib.request, "urlopen", lambda req, timeout=None: _FakeResp(200, ""))
    res = gitops._gh_api("GET", "https://api.github.com/x", "tok")
    assert res == {}


def test_gh_api_retries_transient_network_errors(monkeypatch):
    """DNS flakes/resets → retry, then success."""
    monkeypatch.setattr(gitops.config, "NET_RETRY_DELAYS_S", (0, 0, 0))
    calls = {"n": 0}

    def _fake(req, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.URLError("No address associated with hostname")
        return _FakeResp(200, '{"a": 1}')

    monkeypatch.setattr(gitops.urllib.request, "urlopen", _fake)
    res = gitops._gh_api("GET", "https://api.github.com/x", "tok")
    assert res == {"a": 1}
    assert calls["n"] == 3


def test_gh_api_gives_up_after_max_retries(monkeypatch):
    monkeypatch.setattr(gitops.config, "NET_RETRY_DELAYS_S", (0, 0, 0))
    calls = {"n": 0}

    def _fake(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.URLError("DNS down")

    monkeypatch.setattr(gitops.urllib.request, "urlopen", _fake)
    with pytest.raises(urllib.error.URLError):
        gitops._gh_api("GET", "https://api.github.com/x", "tok")
    assert calls["n"] == len(gitops.config.NET_RETRY_DELAYS_S) + 1


def test_gh_api_http_error_not_retried(monkeypatch):
    """4xx/5xx is a response, not a flake — no retry."""
    monkeypatch.setattr(gitops.config, "NET_RETRY_DELAYS_S", (0, 0, 0))
    calls = {"n": 0}
    err = http_error(401, "https://x", "unauthorized")

    def _fake(req, timeout=None):
        calls["n"] += 1
        raise err

    monkeypatch.setattr(gitops.urllib.request, "urlopen", _fake)
    with pytest.raises(urllib.error.HTTPError):
        gitops._gh_api("GET", "https://api.github.com/x", "tok")
    assert calls["n"] == 1


def test_gh_diff_retries_transient_network_errors(monkeypatch):
    monkeypatch.setattr(gitops.config, "NET_RETRY_DELAYS_S", (0, 0, 0))
    calls = {"n": 0}

    def _fake(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionResetError("reset")
        return _FakeResp(200, "diff --git a/x b/x")

    monkeypatch.setattr(gitops.urllib.request, "urlopen", _fake)
    assert gitops._gh_diff("o/r", 7, "tok") == "diff --git a/x b/x"
    assert calls["n"] == 2


def test_http_post_ok(monkeypatch):
    monkeypatch.setattr(gitops.urllib.request, "urlopen", lambda req, timeout=None: _FakeResp(200, "ok"))
    code, body = gitops._http_post("https://x", {"a": 1})
    assert code == 200
    assert body == "ok"


def test_http_post_httperror(monkeypatch):
    err = http_error(500, body=b"boom")

    def _fake(req, timeout=None):
        raise err

    monkeypatch.setattr(gitops.urllib.request, "urlopen", _fake)
    code, body = gitops._http_post("https://x", {"a": 1})
    assert code == 500
    assert body == "boom"


def test_http_post_exception(monkeypatch):
    def _fake(req, timeout=None):
        raise RuntimeError("conn refused")

    monkeypatch.setattr(gitops.urllib.request, "urlopen", _fake)
    code, body = gitops._http_post("https://x", {"a": 1})
    assert code == 0
    assert "conn refused" in body


# ---------------------------------------------------------------- _gh_dependencies (ADR 0031)
@pytest.mark.parametrize("kind", ["blocked_by", "blocking"])
def test_gh_dependencies_url_per_kind(monkeypatch, kind):
    calls = []
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t: calls.append((m, u)) or [{"number": 1}])
    assert gitops._gh_dependencies("o/r", 7, "tok", kind) == [{"number": 1}]
    assert calls == [("GET", f"https://api.github.com/repos/o/r/issues/7/dependencies/{kind}?per_page=100")]


def test_gh_dependencies_empty_and_invalid_kind(monkeypatch):
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t: {})
    assert gitops._gh_dependencies("o/r", 7, "tok") == []
    with pytest.raises(ValueError, match="dependency kind"):
        gitops._gh_dependencies("o/r", 7, "tok", "parent")


# ---------------------------------------------------------------- Legacy worktree root (ADR 0047, amendment)
def test_run_worktree_path_new_root_by_default(tmp_path, monkeypatch):
    from fabrikant import config

    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "LEGACY_WORKTREES_DIR", tmp_path / "legacy")
    assert gitops.run_worktree_path("p", "r1") == tmp_path / "wt" / "p" / "r1"


def test_run_worktree_path_prefers_existing_legacy(tmp_path, monkeypatch):
    """A run paused before the move (needs_approval) resumes in the old worktree."""
    from fabrikant import config

    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "LEGACY_WORKTREES_DIR", tmp_path / "legacy")
    legacy_wt = tmp_path / "legacy" / "p" / "r1"
    legacy_wt.mkdir(parents=True)
    (legacy_wt / ".git").write_text("gitdir: /repo/.git/worktrees/r1\n")
    assert gitops.run_worktree_path("p", "r1") == legacy_wt
    assert gitops.run_worktree_path("p", "r2") == tmp_path / "wt" / "p" / "r2"


def test_run_worktree_path_ignores_empty_legacy_dir(tmp_path, monkeypatch):
    """An empty/orphaned legacy directory (no real worktree) does not hide the new root."""
    from fabrikant import config

    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "LEGACY_WORKTREES_DIR", tmp_path / "legacy")
    (tmp_path / "legacy" / "p" / "r1").mkdir(parents=True)  # no `.git` → no worktree
    assert gitops.run_worktree_path("p", "r1") == tmp_path / "wt" / "p" / "r1"


def test_worktree_roots_dedups_same_dir(tmp_path, monkeypatch):
    from fabrikant import config

    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "LEGACY_WORKTREES_DIR", tmp_path / "wt")
    assert gitops.worktree_roots() == [tmp_path / "wt"]


def test_cleanup_orphaned_worktrees_covers_legacy_root(tmp_path, monkeypatch, projects_dir, runs_dir):

    from fabrikant import config

    repo = _make_repo(tmp_path)
    legacy_root = tmp_path / "legacy"
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "LEGACY_WORKTREES_DIR", legacy_root)
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {repo}\nrepo: {{branch: main}}\nloops:\n  l:\n    steps:\n      - {{type: report, text: x}}\n"
    )
    for rid in ("old-crashed", "old-paused"):
        wt = legacy_root / "p" / rid
        wt.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt), "HEAD"], check=True)
    new_crashed = gitops.ensure_worktree(_spec(repo), "new-crashed")
    put_run("p", {"id": "old-paused", "status": "needs_approval"})

    removed = gitops.cleanup_orphaned_worktrees()

    assert sorted(p.name for p in removed) == ["new-crashed", "old-crashed"]
    assert not new_crashed.exists()
    assert (legacy_root / "p" / "old-paused").exists()


# ---------------------------------------------------------------- repo_lock (Issue #460)
# git commands that touch `.git/worktrees` resp. the ref walks over all worktree HEADs.
_REPO_MUTATING = ("fetch", "worktree")


def test_git_common_dir_shared_by_repo_and_worktree(tmp_path, monkeypatch):
    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    wt = gitops.ensure_worktree(_spec(repo), "r1")
    common = gitops._git_common_dir(repo)
    assert common == (repo / ".git").resolve()
    assert gitops._git_common_dir(wt) == common  # one lock for repo + all worktrees


def test_repo_lock_outside_git_is_noop(tmp_path):
    assert gitops._git_common_dir(tmp_path) is None
    with gitops.repo_lock(tmp_path):
        pass
    assert not list(tmp_path.iterdir())  # no lock file created


def test_parallel_worktree_ops_are_serialized(tmp_path, monkeypatch):
    """Regression #460: fetch and worktree add/remove of the same repo must never overlap
    (a parallel fetch saw a half-created `.git/worktrees/<id>/HEAD` → `bad object`)."""
    import threading
    import time

    from fabrikant import config

    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    doomed = gitops.ensure_worktree(_spec(repo), "doomed")
    state = {"active": 0, "max": 0}
    guard = threading.Lock()
    real_run = subprocess.run

    def tracking_run(argv, *args, **kwargs):
        mutating = any(cmd in argv for cmd in _REPO_MUTATING)
        if mutating:
            with guard:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.05)  # widen the overlap window
        try:
            return real_run(argv, *args, **kwargs)
        finally:
            if mutating:
                with guard:
                    state["active"] -= 1

    monkeypatch.setattr(gitops.subprocess, "run", tracking_run)
    errors: list[Exception] = []

    def attempt(fn):
        try:
            fn()
        except Exception as e:  # pragma: no cover - only on regression
            errors.append(e)

    jobs: list[Callable[[], object]] = [lambda i=i: gitops.ensure_worktree(_spec(repo), f"r{i}") for i in range(4)]
    jobs.append(lambda: gitops.remove_worktree(repo, doomed))
    threads = [threading.Thread(target=attempt, args=(job,)) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert state["max"] == 1
    assert not doomed.exists()
    assert all((tmp_path / "wt" / "p" / f"r{i}").is_dir() for i in range(4))


# ---------------------------------------------------------------- remote_branch_exists / sync_tracking_ref
def test_remote_branch_exists_tells_present_from_absent(tmp_path):
    repo = _make_repo(tmp_path)

    assert gitops.remote_branch_exists(repo, "main")
    assert not gitops.remote_branch_exists(repo, "missing")


def test_remote_branch_exists_raises_on_a_remote_failure(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/nonexistent/.env")
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", "/nonexistent/origin.git"], check=True)

    with pytest.raises(RuntimeError, match="git ls-remote"):
        gitops.remote_branch_exists(repo, "main")


def test_remote_branch_exists_retries_github_with_token_header(tmp_path, monkeypatch):
    """The ls-remote retry goes to `origin` with the token as a header; "no matching ref" (2) means absent."""
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", GITHUB_URL], check=True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("FABRIKANT_ENV_FILE", raising=False)
    attempts: list[tuple[list[str], dict]] = []

    def fake_run_git(cmd, **kwargs):
        attempts.append((cmd, kwargs["env"]))
        code = 128 if len(attempts) == 1 else 2
        return subprocess.CompletedProcess(cmd, code, "", "authentication failed")

    monkeypatch.setattr(gitops.netretry, "run_git", fake_run_git)

    assert not gitops.remote_branch_exists(repo, "missing")
    (plain_cmd, plain_env), (retry_cmd, retry_env) = attempts
    assert plain_cmd == retry_cmd
    assert plain_cmd[3:] == ["ls-remote", "--exit-code", "--heads", "origin", "refs/heads/missing"]
    assert _header(plain_env) == ""
    assert _header(retry_env) == TOKEN_HEADER


def test_sync_tracking_ref_fetches_a_present_branch(tmp_path):
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "update-ref", "-d", "refs/remotes/origin/main"], check=True)

    assert gitops.sync_tracking_ref(repo, "main")
    assert _rev(repo, "refs/remotes/origin/main") == _rev(repo, "HEAD")


def test_sync_tracking_ref_drops_a_stale_ref(tmp_path):
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/gone", "HEAD"], check=True)

    assert not gitops.sync_tracking_ref(repo, "gone")
    assert _rev(repo, "refs/remotes/origin/gone") == ""


def _rev(repo, ref: str) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref], capture_output=True, text=True
    )
    return p.stdout.strip()
