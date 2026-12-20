"""Code-host capability SignedPush (ADR proposal 0078, decision 9): GitHub implements it with a GitHub App token
minted per push; GitLab lacks it; the push itself is one signed commit, fast-forward only."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from helpers import http_error
from test_apicommit import commit, git, remote  # noqa: F401  (fixture)

from fabrikant import ghapp, gitops, hosting, pushpolicy, specs
from fabrikant.apicommit import ApiPusher
from fabrikant.failures import GitError
from fabrikant.hosting import (
    GitHubProvider,
    GitLabProvider,
    HostingConfigError,
    HostingError,
    PushCredential,
    SignedPush,
)
from fabrikant.hosting.base import current_push_workflows
from fabrikant.hosting.github import PUSH_PERMISSIONS, PUSH_PERMISSIONS_NO_WORKFLOWS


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


def test_github_check_identity_asks_for_the_needed_permissions(tmp_path, monkeypatch):
    _identity_env(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")

    def fake_api(method, url, token, payload=None, accept=None, *, scheme="token"):
        seen.append((url, payload))
        return {"token": "ghs_scoped_token_value"}

    monkeypatch.setattr(gitops, "_gh_api", fake_api)
    GitHubProvider().check_push_identity("https://github.com/acme/app.git", "workflow_pusher")
    GitHubProvider().check_push_identity("https://github.com/acme/app.git", "workflow_pusher", workflows=True)

    assert seen[0][1]["permissions"] == PUSH_PERMISSIONS_NO_WORKFLOWS
    assert seen[1][1]["permissions"] == PUSH_PERMISSIONS


def test_github_mint_error_reports_github_message(tmp_path, monkeypatch):
    _identity_env(tmp_path, monkeypatch)
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")
    message = "There is at least one repository that does not exist or is not accessible to the parent installation"

    body = json.dumps({"message": message}).encode()

    def refused(method, url, token, payload=None, accept=None, *, scheme="token"):
        raise http_error(422, body=body)

    monkeypatch.setattr(gitops, "_gh_api", refused)
    with pytest.raises(HostingError, match=message):
        GitHubProvider().check_push_identity("https://github.com/acme/app.git", "workflow_pusher", workflows=True)
    with pytest.raises(RuntimeError, match=message):
        ghapp.mint_installation_token(ghapp.AppIdentity.from_env("workflow_pusher"), lambda *a: refused(*a))


def test_mint_error_falls_back_to_the_http_status(tmp_path, monkeypatch):
    _identity_env(tmp_path, monkeypatch)
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")
    with pytest.raises(RuntimeError, match="HTTP Error 500"):
        ghapp.mint_installation_token(
            ghapp.AppIdentity.from_env("workflow_pusher"), lambda *a: (_ for _ in ()).throw(http_error(500))
        )
    with pytest.raises(RuntimeError, match="HTTP Error 502"):
        ghapp.mint_installation_token(
            ghapp.AppIdentity.from_env("workflow_pusher"),
            lambda *a: (_ for _ in ()).throw(http_error(502, body=b"not json")),
        )
    with pytest.raises(RuntimeError, match="HTTP Error 503"):
        ghapp.mint_installation_token(
            ghapp.AppIdentity.from_env("workflow_pusher"),
            lambda *a: (_ for _ in ()).throw(http_error(503, body=json.dumps({"documentation_url": "x"}).encode())),
        )


def test_github_probe_mints_are_registered_as_secrets(tmp_path, monkeypatch):
    _identity_env(tmp_path, monkeypatch)
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")
    monkeypatch.setattr(gitops, "_gh_api", lambda *a, **k: {"token": "ghs_probe_token"})
    registered = []
    monkeypatch.setattr("fabrikant.secrets.register_secret", registered.append)
    GitHubProvider().check_push_identity("https://github.com/acme/app.git", "workflow_pusher")
    assert registered == ["ghs_probe_token"]


def test_github_scoped_credential_defaults_to_full_permissions_without_context(tmp_path, monkeypatch):
    _identity_env(tmp_path, monkeypatch)
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")
    seen = []
    monkeypatch.setattr(
        gitops, "_gh_api", lambda method, url, token, payload=None, **k: seen.append(payload) or {"token": "t"}
    )
    GitHubProvider().scoped_push_credential("https://github.com/acme/app.git", "workflow_pusher")
    assert seen[-1]["permissions"] == PUSH_PERMISSIONS
    from fabrikant.hosting.base import push_permissions_context

    with push_permissions_context(workflows=False):
        assert current_push_workflows() is False
        GitHubProvider().scoped_push_credential("https://github.com/acme/app.git", "workflow_pusher")
    assert seen[-1]["permissions"] == PUSH_PERMISSIONS_NO_WORKFLOWS


def test_default_check_push_identity_uses_a_scoped_credential():
    class FakePush(SignedPush):
        def __init__(self):
            self.calls = []

        def scoped_push_credential(self, repo, identity):
            self.calls.append((repo, identity, current_push_workflows()))
            return PushCredential(identity=identity, repo="acme/app", token="ghs_token")

        def push_commit(self, root, repo, branch, commit, *, base, create, credential):
            raise NotImplementedError

    host = FakePush()
    host.check_push_identity("https://github.com/acme/app.git", "pusher", workflows=True)
    host.check_push_identity("https://github.com/acme/app.git", "pusher", workflows=False)
    assert host.calls == [
        ("https://github.com/acme/app.git", "pusher", True),
        ("https://github.com/acme/app.git", "pusher", False),
    ]
    assert current_push_workflows() is None


def test_load_warns_about_a_push_identity_without_the_repository(tmp_path, monkeypatch):
    _identity_env(tmp_path, monkeypatch)
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")
    message = "There is at least one repository that does not exist or is not accessible to the parent installation"
    seen = []

    def fake_api(method, url, token, payload=None, accept=None, *, scheme="token"):
        seen.append(payload or {})
        if "workflows" in (payload or {}).get("permissions", {}):
            raise http_error(422, body=json.dumps({"message": message}).encode())
        return {"token": "ghs_token"}

    monkeypatch.setattr(gitops, "_gh_api", fake_api)
    spec = {
        "name": "p",
        "root": str(tmp_path),
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }
    remotes = []
    monkeypatch.setattr(
        specs,
        "origin_url",
        lambda root, *, push=False: remotes.append(push) or "https://github.com/acme/app.git",
    )

    (warning,) = specs.push_identity_warnings(spec)
    assert "workflow_pusher" in warning and "acme/app" in warning and message in warning
    assert "workflows: write" in warning
    assert seen[0]["permissions"] == PUSH_PERMISSIONS

    no_workflow = {**spec, "protected_paths": [{"paths": ["docs/"], "action": "decide"}]}
    assert specs.push_identity_warnings(no_workflow) == []
    assert seen[-1]["permissions"] == PUSH_PERMISSIONS_NO_WORKFLOWS
    assert remotes and all(remotes)  # the push URL, not the fetch URL


@pytest.mark.parametrize("pattern", [".github/workflows/release.yml", ".github/workflows/*.yaml", ".github/other/"])
def test_load_time_workflow_probe_is_conservative(pattern):
    policy = pushpolicy.PushPolicy.from_spec({"protected_paths": [{"paths": [pattern], "action": "decide"}]})
    assert policy.needs_workflows
    no_workflow = pushpolicy.PushPolicy.from_spec({"protected_paths": [{"paths": ["docs/"], "action": "decide"}]})
    assert not no_workflow.needs_workflows


def test_load_time_identity_warning_is_cached_per_process(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setattr(specs, "_checked_push_identities", set())
    monkeypatch.setattr(specs, "_logged_identity_warnings", set())
    calls = []

    def failing(_self, repo, identity, *, workflows=False):
        calls.append((repo, identity, workflows))
        raise HostingError("installation cannot reach the repository")

    monkeypatch.setattr(GitHubProvider, "check_push_identity", failing)
    monkeypatch.setattr(specs, "origin_url", lambda root, *, push=False: "https://github.com/acme/app.git")
    spec = {
        "name": "p",
        "root": str(tmp_path),
        "hosting": "github",
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }
    with caplog.at_level("WARNING", logger="fabrikant"):
        specs._log_identity_warnings({"p": spec})
        specs._log_identity_warnings({"p": spec})

    assert len(calls) == 1
    assert sum("installation cannot reach the repository" in r.getMessage() for r in caplog.records) == 1


def test_push_identity_warning_redacts_credentials_in_the_remote_url(tmp_path, monkeypatch):
    error = HostingError("installation cannot reach the repository")
    monkeypatch.setattr(GitHubProvider, "check_push_identity", lambda *a, **k: (_ for _ in ()).throw(error))
    remote_url = "https://builder:super-secret-password@github.com/acme/app.git"
    monkeypatch.setattr(specs, "origin_url", lambda root, *, push=False: remote_url)
    spec = {
        "name": "p",
        "root": str(tmp_path),
        "hosting": "github",
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }

    (warning,) = specs.push_identity_warnings(spec)

    assert "super-secret-password" not in warning
    assert "builder:[REDACTED]@github.com/acme/app.git" in warning


def test_warning_redacts_credentials_inside_the_probe_error(tmp_path, monkeypatch):
    secret_url = "https://builder:super-secret-password@github.com/acme/app.git"
    monkeypatch.setattr(
        GitHubProvider,
        "check_push_identity",
        lambda *a, **k: (_ for _ in ()).throw(HostingError(f"cannot parse {secret_url}")),
    )
    spec = {
        "root": str(tmp_path),
        "hosting": "github",
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }

    (warning,) = pushpolicy.push_identity_warnings(spec, remote="https://github.com/acme/app.git")

    assert "super-secret-password" not in warning
    assert "builder:[REDACTED]@github.com" in warning


def test_host_selection_error_redacts_credentials_inside_the_error(tmp_path, monkeypatch):
    secret_url = "https://builder:super-secret-password@github.com/acme/app.git"
    monkeypatch.setattr(
        hosting,
        "signed_push_host",
        lambda *a, **k: (_ for _ in ()).throw(HostingError(f"cannot select host for {secret_url}")),
    )
    spec = {
        "root": str(tmp_path),
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }

    (warning,) = pushpolicy.push_identity_warnings(spec, remote="https://github.com/acme/app.git")

    assert "super-secret-password" not in warning
    assert "builder:[REDACTED]@github.com" in warning


@pytest.mark.parametrize(
    "error",
    [ValueError("bad PEM"), subprocess.TimeoutExpired(["openssl"], 30)],
    ids=["value-error", "timeout"],
)
def test_probe_known_unexpected_errors_become_warnings_and_identity_errors(error, tmp_path, monkeypatch):
    monkeypatch.setattr(GitHubProvider, "check_push_identity", lambda *a, **k: (_ for _ in ()).throw(error))
    spec = {
        "root": str(tmp_path),
        "hosting": "github",
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }

    (warning,) = pushpolicy.push_identity_warnings(spec, remote="https://github.com/acme/app.git")
    assert str(error) in warning
    with pytest.raises(pushpolicy.PushIdentityError, match="workflow_pusher"):
        pushpolicy.check_push_identity(spec, remote="https://github.com/acme/app.git")


def test_warning_only_probe_catches_any_unexpected_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        hosting,
        "signed_push_host",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom with https://u:secret@host/x")),
    )
    spec = {
        "root": str(tmp_path),
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }

    (warning,) = pushpolicy.push_identity_warnings(spec, remote="https://github.com/acme/app.git")

    assert "installation check failed" in warning and "workflow_pusher" in warning
    assert "secret" not in warning


def test_load_check_skips_origin_lookup_without_a_push_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(specs, "origin_url", lambda *a, **k: pytest.fail("origin URL not needed"))

    assert specs.push_identity_warnings({"root": str(tmp_path)}) == []


def test_load_warning_when_origin_url_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(
        specs,
        "origin_url",
        lambda root, *, push=False: (_ for _ in ()).throw(subprocess.TimeoutExpired(["git"], 30)),
    )
    spec = {
        "root": str(tmp_path),
        "push_identity": "workflow_pusher",
        "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}],
    }

    (warning,) = specs.push_identity_warnings(spec)

    assert "installation check failed" in warning and "workflow_pusher" in warning
    assert "timed out" in warning


def test_push_needs_workflows_accepts_string_iterables():
    from fabrikant.hosting.base import push_needs_workflows

    assert push_needs_workflows((".github/workflows/ci.yml",))
    assert not push_needs_workflows(iter(["docs/readme.md"]))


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
