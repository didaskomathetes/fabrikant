"""Code-host capability SignedPush (ADR proposal 0078, decision 9): GitHub implements it with a GitHub App token
minted per push; GitLab lacks it; the push itself is one signed commit, fast-forward only."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_apicommit import commit, git, remote  # noqa: F401  (fixture)

from fabrikant import ghapp, gitops, hosting
from fabrikant.apicommit import ApiPusher
from fabrikant.failures import GitError
from fabrikant.hosting import GitHubProvider, GitLabProvider, HostingConfigError, PushCredential, SignedPush
from fabrikant.hosting.github import PUSH_PERMISSIONS


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def test_github_has_the_capability_gitlab_does_not():
    assert isinstance(GitHubProvider(), SignedPush)
    assert not isinstance(GitLabProvider(), SignedPush)
    assert hosting.signed_push_host({"hosting": "github"}) is not None
    assert hosting.signed_push_host({"hosting": "gitlab"}) is None
    assert hosting.signed_push_host({}, remote="https://gitlab.example.com/g/p.git") is None
    assert hosting.signed_push_host({}, remote="https://github.com/o/r.git") is not None


def test_credential_repr_hides_the_token():
    cred = PushCredential(identity="pusher", repo="o/r", token="ghs_secret_value")
    assert "ghs_secret_value" not in repr(cred)


def _identity_env(tmp_path: Path, monkeypatch) -> None:
    key = tmp_path / "key.pem"
    key.write_text("dummy")
    monkeypatch.setenv("WORKFLOW_PUSHER_APP_ID", "1")
    monkeypatch.setenv("WORKFLOW_PUSHER_APP_KEY_FILE", str(key))
    monkeypatch.setenv("WORKFLOW_PUSHER_INSTALLATION_ID", "7")


def test_github_credential_is_scoped_to_repo_and_permissions(tmp_path, monkeypatch):
    _identity_env(tmp_path, monkeypatch)
    seen = {}
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")

    def fake_api(method, url, token, payload=None, accept=None, *, scheme="token"):
        seen.update(method=method, url=url, token=token, payload=payload, scheme=scheme)
        return {"token": "ghs_scoped_token_value"}

    monkeypatch.setattr(gitops, "_gh_api", fake_api)

    cred = GitHubProvider().scoped_push_credential("https://github.com/acme/app.git", "workflow_pusher")

    assert cred == PushCredential("workflow_pusher", "acme/app", "ghs_scoped_token_value")
    assert seen["url"].endswith("/app/installations/7/access_tokens")
    assert seen["scheme"] == "Bearer" and seen["token"] == "jwt"
    assert seen["payload"] == {"repositories": ["app"], "permissions": dict(PUSH_PERMISSIONS)}


def test_github_credential_names_missing_configuration(monkeypatch):
    for suffix in ("APP_ID", "APP_KEY_FILE", "INSTALLATION_ID"):
        monkeypatch.delenv(f"WORKFLOW_PUSHER_{suffix}", raising=False)
    with pytest.raises(HostingConfigError, match="WORKFLOW_PUSHER_APP_ID"):
        GitHubProvider().scoped_push_credential("acme/app", "workflow_pusher")


def test_github_push_commit_refuses_a_credential_for_another_repo(tmp_path):
    cred = PushCredential("p", "acme/other", "t")
    with pytest.raises(HostingConfigError):
        GitHubProvider().push_commit(tmp_path, "acme/app", "b", "c" * 40, base="d" * 40, create=False, credential=cred)


def _single_commit(repo: Path, base: str, path: str, text: str) -> str:
    """A commit with parent ``base`` that adds ``path`` (written straight into the object store)."""
    env = {"GIT_INDEX_FILE": str(repo / ".git" / "tmp-index")}
    git(repo, "read-tree", base, env=env)
    blob = git(repo, "hash-object", "-w", "--stdin", data=text.encode())
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
    tree = git(repo, "write-tree", env=env)
    return git(repo, "commit-tree", tree, "-p", base, "-m", "reviewed change")


def test_push_commit_fast_forwards_one_signed_commit(remote):  # noqa: F811
    repo, bare, fake = remote
    base = git(repo, "rev-parse", "main")
    local = _single_commit(repo, base, ".github/workflows/ci.yml", "on: push\n")

    result = ApiPusher(repo, "o/r", "tok").push_commit("main", local, base=base, create=False)

    pushed = git(bare, "rev-parse", "main")
    assert result.sha == pushed and result.commits == 1
    assert git(bare, "rev-parse", f"{pushed}^") == base
    assert git(bare, "rev-parse", f"{pushed}^{{tree}}") == git(repo, "rev-parse", f"{local}^{{tree}}")
    patches = [c for c in fake.calls if c[0] == "PATCH"]
    assert patches == [("PATCH", "/git/refs/heads/main")]


def test_push_commit_never_forces_and_refuses_a_moved_branch(remote, monkeypatch):  # noqa: F811
    repo, bare, fake = remote
    base = git(repo, "rev-parse", "main")
    commit(repo, "elsewhere", other="x\n")
    git(repo, "push", "-q", "origin", "feat:main")  # the remote moved past base
    local = _single_commit(repo, base, "a.txt", "a\n")
    sent = []
    real = fake.__call__
    monkeypatch.setattr(gitops, "_gh_api", lambda *a, **k: sent.append(a[3] if len(a) > 3 else None) or real(*a, **k))

    with pytest.raises(GitError, match="moved on the host"):
        ApiPusher(repo, "o/r", "tok").push_commit("main", local, base=base, create=False)
    assert all(not (isinstance(p, dict) and p.get("force")) for p in sent)
    assert git(bare, "rev-parse", "main") != local


def test_push_commit_creates_a_new_branch_only_if_absent(remote):  # noqa: F811
    repo, bare, _fake = remote
    base = git(repo, "rev-parse", "main")
    local = _single_commit(repo, base, "a.txt", "a\n")

    sha = ApiPusher(repo, "o/r", "tok").push_commit("feat-new", local, base=base, create=True).sha
    assert git(bare, "rev-parse", "feat-new") == sha

    with pytest.raises(GitError, match="moved on the host"):
        ApiPusher(repo, "o/r", "tok").push_commit("feat-new", local, base=base, create=True)
