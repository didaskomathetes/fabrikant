"""Unit tests for the hosting-provider abstraction (ADR 0062).

Covers the pure contract logic (repo parsing, payload normalization, provider
selection, GitLab token resolution, webhook parsing) and the documented
provider gaps — no network (adapter I/O is mocked where exercised).
"""

from __future__ import annotations

import pytest

from fabrikant import gitops
from fabrikant.hosting import (
    BaseProvider,
    CompareResult,
    GitHubProvider,
    GitLabProvider,
    HostingConfigError,
    HostingError,
    HostingNotSupported,
    Issue,
    PullRequest,
    RepoRef,
    RequiredChecks,
    get_provider,
    resolve_kind,
    spec_context,
)
from fabrikant.hosting import base as hosting_base
from fabrikant.hosting import github as github_mod
from fabrikant.hosting import gitlab as gitlab_mod
from fabrikant.hosting import registry as registry_mod

# --------------------------------------------------------------------------- GitHub: parse_repo


class TestGitHubParseRepo:
    def test_slug(self):
        r = GitHubProvider().parse_repo("owner/name")
        assert r == RepoRef("github.com", "owner", "name")
        assert r.slug == "owner/name"

    def test_slug_with_git_suffix(self):
        assert GitHubProvider().parse_repo("owner/name.git").slug == "owner/name"

    def test_https_url(self):
        r = GitHubProvider().parse_repo("https://github.com/owner/name")
        assert (r.host, r.slug) == ("github.com", "owner/name")

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com:443/owner/name",
            "https://github.com:8443/owner/name",
            "https://user:token@github.com:443/owner/name",
        ],
    )
    def test_https_url_with_port_and_credentials(self, url):
        r = GitHubProvider().parse_repo(url)
        assert (r.host, r.owner, r.name) == ("github.com", "owner", "name")

    def test_ssh_url(self):
        r = GitHubProvider().parse_repo("git@github.com:owner/name")
        assert (r.host, r.slug) == ("github.com", "owner/name")

    def test_unparseable_raises(self):
        with pytest.raises(HostingConfigError):
            GitHubProvider().parse_repo("just-a-name")

    def test_url_without_name_raises(self):
        with pytest.raises(HostingConfigError):
            GitHubProvider().parse_repo("https://github.com/owner/")

    def test_errors_never_include_credentials_or_unreadable_path(self):
        url = "https://bot:pa/ss@github.com/owner/name"
        with pytest.raises(HostingConfigError) as exc:
            GitHubProvider().parse_repo(url)
        rendered = str(exc.value)
        assert "pa/ss" not in rendered and "ss@github.com" not in rendered and "/owner/name" not in rendered


# --------------------------------------------------------------------------- GitLab: parse_repo


class TestGitLabParseRepo:
    def test_slug_uses_default_host(self):
        r = GitLabProvider(host="gitlab.example.com").parse_repo("owner/name")
        assert (r.host, r.slug) == ("gitlab.example.com", "owner/name")

    def test_https_url_keeps_host(self):
        r = GitLabProvider().parse_repo("https://gitlab.opencode.de/group/project")
        assert (r.host, r.slug) == ("gitlab.opencode.de", "group/project")

    def test_https_url_strips_git_suffix(self):
        assert GitLabProvider().parse_repo("https://h.co/o/n.git").slug == "o/n"

    def test_ssh_url(self):
        r = GitLabProvider().parse_repo("git@gitlab.example.com:owner/name")
        assert (r.host, r.slug) == ("gitlab.example.com", "owner/name")

    def test_ssh_scheme_url(self):
        r = GitLabProvider().parse_repo("ssh://git@gitlab.example.com:2222/owner/name")
        assert (r.host, r.slug) == ("gitlab.example.com", "owner/name")

    def test_unparseable_slug_raises(self):
        with pytest.raises(HostingConfigError):
            GitLabProvider().parse_repo("no-slash")

    def test_url_without_name_raises(self):
        with pytest.raises(HostingConfigError):
            GitLabProvider().parse_repo("https://h.co/onlyowner")

    def test_errors_never_include_credentials_or_unreadable_path(self):
        for url in (
            "https://bot:pa/ss@gitlab.example.com/owner/name",
            "https://gitlab.example.com:port/owner/name",
        ):
            with pytest.raises(HostingConfigError) as exc:
                GitLabProvider(host="gitlab.example.com").parse_repo(url)
            rendered = str(exc.value)
            assert "pa/ss" not in rendered and "ss@gitlab.example.com" not in rendered and "/owner/name" not in rendered
            assert "port" not in rendered


# --------------------------------------------------------------------------- normalization


class TestGitHubNormalization:
    def test_issue_from(self):
        raw = {
            "number": 7,
            "title": "t",
            "body": "b",
            "state": "open",
            "labels": [{"name": "a"}, {"name": "b"}],
            "html_url": "https://u/7",
        }
        from fabrikant.hosting.github import _issue_from

        out = _issue_from(raw)
        assert out.number == 7
        assert out.labels == ["a", "b"]
        assert out.is_pr is False

    def test_pr_from(self):
        from fabrikant.hosting.github import _pr_from

        raw = {
            "number": 3,
            "title": "pr",
            "body": "x",
            "state": "open",
            "labels": [{"name": "fabrikant"}],
            "html_url": "https://u/pr/3",
            "head": {"ref": "feat", "sha": "abc"},
            "base": {"ref": "main"},
            "mergeable": True,
        }
        out = _pr_from(raw)
        assert (out.head_ref, out.head_sha, out.base_ref) == ("feat", "abc", "main")
        assert out.mergeable is True
        assert out.labels == ["fabrikant"]

    def test_pr_from_missing_mergeable(self):
        from fabrikant.hosting.github import _pr_from

        out = _pr_from({"number": 1, "head": {}, "base": {}})
        assert out.mergeable is None
        assert out.head_sha == ""

    def test_file_from(self):
        from fabrikant.hosting.github import _file_from

        out = _file_from({"filename": "a.py", "status": "modified", "additions": 2, "deletions": 1, "patch": "p"})
        assert (out.path, out.status, out.additions, out.deletions, out.patch) == ("a.py", "modified", 2, 1, "p")


class TestGitLabNormalization:
    def test_issue_from_labels_as_list(self):
        from fabrikant.hosting.gitlab import _issue_from

        out = _issue_from({"iid": 5, "title": "t", "description": "d", "state": "opened", "labels": ["x", "y"]})
        assert out.number == 5
        assert out.labels == ["x", "y"]
        assert out.is_pr is False

    def test_issue_from_labels_as_comma_string(self):
        from fabrikant.hosting.gitlab import _issue_from

        out = _issue_from({"iid": 5, "labels": "a, b,,c"})
        assert out.labels == ["a", "b", "c"]

    def test_pr_from(self):
        from fabrikant.hosting.gitlab import _pr_from

        raw = {
            "iid": 9,
            "title": "mr",
            "description": "d",
            "state": "opened",
            "labels": ["l"],
            "web_url": "https://u/mr/9",
            "source_branch": "feat",
            "sha": "sha1",
            "target_branch": "main",
        }
        out = _pr_from(raw)
        assert (out.head_ref, out.head_sha, out.base_ref) == ("feat", "sha1", "main")
        assert out.mergeable is None  # GitLab does not report mergeable in the list/get payload

    def test_file_from_counts_and_status(self):
        from fabrikant.hosting.gitlab import _file_from

        diff = "+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n+extra\n"
        out = _file_from({"new_path": "a.py", "diff": diff, "new_file": True})
        assert out.status == "added"
        assert out.additions == 2
        assert out.deletions == 1

    def test_file_from_deleted(self):
        from fabrikant.hosting.gitlab import _file_from

        assert _file_from({"new_path": "a.py", "diff": "", "deleted_file": True}).status == "removed"


# --------------------------------------------------------------------------- selection


class TestGetProvider:
    def test_explicit_gitlab(self):
        assert isinstance(get_provider("o/n", spec={"hosting": "gitlab"}), GitLabProvider)

    def test_explicit_github(self):
        assert isinstance(get_provider("o/n", spec={"hosting": "github"}), GitHubProvider)

    def test_repo_url_github_host(self):
        assert isinstance(get_provider("https://github.com/o/n"), GitHubProvider)

    def test_repo_url_other_host_is_gitlab(self):
        p = get_provider("https://gitlab.opencode.de/o/n")
        assert isinstance(p, GitLabProvider)
        assert p.parse_repo("o/n").host == "gitlab.opencode.de"

    def test_github_field_defaults_to_github(self):
        assert isinstance(get_provider("o/n", spec={"github": "o/n"}), GitHubProvider)

    def test_default_is_github(self):
        assert isinstance(get_provider("o/n"), GitHubProvider)

    def test_gitlab_host_from_spec(self):
        p = get_provider("o/n", spec={"hosting": "gitlab", "gitlab_host": "gl.example.com"})
        assert p.parse_repo("o/n").host == "gl.example.com"

    def test_gitlab_host_env_override(self, monkeypatch):
        monkeypatch.setenv(gitlab_mod.GITLAB_HOST_ENV, "env-gl.example.com")
        p = get_provider("o/n", spec={"hosting": "gitlab"})
        assert p.parse_repo("o/n").host == "env-gl.example.com"

    def test_spec_context_binds_active_spec(self):
        with spec_context({"hosting": "gitlab", "gitlab_host": "ctx-gl.example.com"}):
            p = get_provider("o/n")
        assert isinstance(p, GitLabProvider)
        assert p.parse_repo("o/n").host == "ctx-gl.example.com"

    def test_spec_context_resets_after(self):
        with spec_context({"hosting": "gitlab"}):
            pass
        # outside the context the default (GitHub) applies again
        assert isinstance(get_provider("o/n"), GitHubProvider)


class TestResolveKind:
    @pytest.fixture(autouse=True)
    def _no_hosting_env(self, monkeypatch):
        monkeypatch.delenv("FABRIKANT_HOSTING", raising=False)

    def test_explicit_hosting_wins_over_urls(self):
        s = {"hosting": "gitlab", "github": "https://github.com/o/n"}
        assert resolve_kind("https://github.com/o/n", s) == "gitlab"

    def test_repo_url_wins_over_github_field(self):
        s = {"github": "https://gitlab.example.org/o/n"}
        assert resolve_kind("https://github.com/o/n", s) == "github"
        assert resolve_kind("https://gitlab.example.org/o/n", s) == "gitlab"

    def test_github_field_url_selects_its_host(self):
        assert resolve_kind("o/n", {"github": "https://gitlab.example.org/o/n"}) == "gitlab"
        assert resolve_kind("o/n", {"github": "https://gitlab.example.org:8443/o/n"}) == "gitlab"
        assert resolve_kind("o/n", {"github": "https://github.com/o/n"}) == "github"
        assert resolve_kind("o/n", {"github": "https://github.com:8443/o/n"}) == "github"

    def test_repo_url_with_github_port_is_github(self):
        assert resolve_kind("https://github.com:8443/o/n") == "github"
        assert resolve_kind("https://gitlab.example.org:8443/o/n") == "gitlab"

    def test_github_field_slug_and_default_are_github(self):
        assert resolve_kind("o/n", {"github": "o/n"}) == "github"
        assert resolve_kind("o/n", {}) == "github"
        assert resolve_kind(None, None) == "github"

    def test_hosting_env_counts_only_without_a_spec(self, monkeypatch):
        monkeypatch.setenv("FABRIKANT_HOSTING", "gitlab")
        assert resolve_kind("o/n") == "gitlab"
        assert resolve_kind("o/n", {"github": "o/n"}) == "github"
        assert resolve_kind("o/n", {}) == "github"
        with spec_context({"github": "o/n"}):
            assert resolve_kind("o/n") == "github"
            assert get_provider("o/n").name == "github"

    def test_hosting_env_is_ignored_for_a_spec_in_a_run(self, monkeypatch):
        monkeypatch.setenv("FABRIKANT_HOSTING", "github")
        with spec_context({"github": "https://gitlab.example.org/o/n"}):
            assert resolve_kind("o/n") == "gitlab"
            provider = get_provider("o/n")
            assert isinstance(provider, GitLabProvider)
            assert provider.parse_repo("o/n").host == "gitlab.example.org"


# --------------------------------------------------------------------------- GitLab token


class TestGitLabToken:
    @pytest.fixture(autouse=True)
    def _clean_gitlab_env(self, monkeypatch, tmp_path):
        monkeypatch.delenv(gitlab_mod.TOKEN_ENV, raising=False)
        for key in gitlab_mod.GITLAB_ROLE_TOKEN_ENV.values():
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv(gitlab_mod.TOKEN_FILE_ENV, str(tmp_path / "absent"))

    def test_env_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "env-token")
        monkeypatch.setenv(gitlab_mod.TOKEN_FILE_ENV, str(tmp_path / "nope"))
        assert gitlab_mod.gitlab_token() == "env-token"

    def test_token_file(self, monkeypatch, tmp_path):
        monkeypatch.delenv(gitlab_mod.TOKEN_ENV, raising=False)
        f = tmp_path / "token"
        f.write_text("file-token\n")
        monkeypatch.setenv(gitlab_mod.TOKEN_FILE_ENV, str(f))
        assert gitlab_mod.gitlab_token() == "file-token"

    def test_missing_raises(self, monkeypatch, tmp_path):
        monkeypatch.delenv(gitlab_mod.TOKEN_ENV, raising=False)
        monkeypatch.setenv(gitlab_mod.TOKEN_FILE_ENV, str(tmp_path / "absent"))
        with pytest.raises(HostingError):
            gitlab_mod.gitlab_token()

    @pytest.mark.parametrize("source", ["role", "general", "file"])
    def test_token_from_every_source_is_registered_for_masking(self, monkeypatch, tmp_path, source):
        from fabrikant import secrets

        token = f"glpat-mask-{source}-0123456789"
        monkeypatch.setenv(gitlab_mod.TOKEN_FILE_ENV, str(tmp_path / "absent"))
        if source == "role":
            monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV["dev"], token)
        elif source == "general":
            monkeypatch.setenv(gitlab_mod.TOKEN_ENV, token)
        else:
            token_file = tmp_path / "token"
            token_file.write_text(token + "\n")
            monkeypatch.setenv(gitlab_mod.TOKEN_FILE_ENV, str(token_file))
        try:
            assert gitlab_mod.gitlab_token() == token
            assert secrets.redact_cached(f"text {token} text") == "text [REDACTED] text"
        finally:
            secrets.unregister_secret(token)

    def test_role_env_wins_over_single_token(self, monkeypatch):
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "single")
        monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV["reviewer"], "rev-tok")
        assert gitlab_mod.gitlab_token("reviewer") == "rev-tok"
        assert gitlab_mod.gitlab_token("dev") == "single"

    def test_role_falls_back_to_single_token(self, monkeypatch):
        monkeypatch.delenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV["dev"], raising=False)
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "single")
        assert gitlab_mod.gitlab_token("dev") == "single"

    def test_unknown_role_raises(self, monkeypatch):
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "single")
        with pytest.raises(HostingConfigError):
            gitlab_mod.gitlab_token("bogus")

    def test_provider_uses_its_role(self, monkeypatch):
        monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV["reviewer"], "rev-tok")
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "single")
        assert GitLabProvider(role="reviewer")._role == "reviewer"
        with pytest.raises(HostingConfigError):
            GitLabProvider(role="bogus")

    def test_factory_passes_role(self, monkeypatch):
        monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV["reviewer"], "rev-tok")
        from fabrikant.hosting.select import get_provider

        provider = get_provider("https://gitlab.example.com/o/n", spec={"hosting": "gitlab"}, role="reviewer")
        assert isinstance(provider, GitLabProvider)
        assert provider._role == "reviewer"

    def test_only_builder_and_reviewer_roles_exist(self):
        assert gitlab_mod.GITLAB_ROLES == ("dev", "reviewer")
        assert set(gitlab_mod.GITLAB_ROLE_TOKEN_ENV) == {"dev", "reviewer"}

    @pytest.mark.parametrize("role", sorted(gitlab_mod.GITLAB_ROLE_TOKEN_ENV))
    def test_api_request_sends_the_role_token(self, monkeypatch, role):
        import io

        token = f"{role}-secret-token"
        monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV[role], token)
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "general-token")
        seen: dict[str, str | None] = {}

        def fake_urlopen(req, timeout):
            seen["private_token"] = req.get_header("Private-token")
            return io.BytesIO(b'{"default_branch": "main"}')

        monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", fake_urlopen)
        assert GitLabProvider(role=role).default_branch("o/n") == "main"
        assert seen["private_token"] == token

    @pytest.mark.parametrize("role", sorted(gitlab_mod.GITLAB_ROLE_TOKEN_ENV))
    def test_git_http_header_uses_the_role_token(self, monkeypatch, role):
        import base64

        token = f"{role}-secret-token"
        monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV[role], token)
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "general-token")
        expected = "Basic " + base64.b64encode(f"oauth2:{token}".encode()).decode()
        assert GitLabProvider(role=role).git_http_headers("https://gitlab.com/o/r.git") == {"Authorization": expected}

    @pytest.mark.parametrize("role", sorted(gitlab_mod.GITLAB_ROLE_TOKEN_ENV))
    def test_role_falls_back_to_single_token_then_file(self, monkeypatch, tmp_path, role):
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "general-token")
        assert gitlab_mod.gitlab_token(role) == "general-token"
        monkeypatch.delenv(gitlab_mod.TOKEN_ENV)
        token_file = tmp_path / "token"
        token_file.write_text("file-token\n")
        monkeypatch.setenv(gitlab_mod.TOKEN_FILE_ENV, str(token_file))
        assert gitlab_mod.gitlab_token(role) == "file-token"

    def test_reviewer_never_gets_the_builder_token(self, monkeypatch):
        builder_token = "builder-secret-token"
        monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV["dev"], builder_token)
        with pytest.raises(HostingError) as exc:
            gitlab_mod.gitlab_token("reviewer")
        assert builder_token not in str(exc.value)
        assert GitLabProvider(role="reviewer").has_credentials() is False
        assert GitLabProvider(role="reviewer").git_http_headers("https://gitlab.com/o/r.git") == {}

    @pytest.mark.parametrize("role", ["pusher", "reader"])
    def test_removed_roles_are_refused_as_unknown(self, role):
        with pytest.raises(HostingConfigError, match="unknown GitLab role"):
            gitlab_mod.gitlab_token(role)
        with pytest.raises(HostingConfigError, match="unknown GitLab role"):
            GitLabProvider(role=role)

    @pytest.mark.parametrize("role", sorted(gitlab_mod.GITLAB_ROLE_TOKEN_ENV))
    def test_api_failure_message_does_not_contain_the_token(self, monkeypatch, role):
        import http.client
        import io
        import urllib.error

        token = f"{role}-secret-token"
        monkeypatch.setenv(gitlab_mod.GITLAB_ROLE_TOKEN_ENV[role], token)

        def reject(req, timeout):
            raise urllib.error.HTTPError(
                req.full_url,
                401,
                "Unauthorized",
                http.client.HTTPMessage(),
                io.BytesIO(b'{"message": "bad credentials"}'),
            )

        monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", reject)
        with pytest.raises(HostingError) as exc:
            GitLabProvider(role=role).default_branch("o/n")
        assert token not in str(exc.value)
        assert token not in repr(exc.value)


# --------------------------------------------------------------------------- GitLab behaviour (mocked I/O)


class TestGitLabBehaviour:
    def test_update_branch_not_supported(self):
        with pytest.raises(HostingNotSupported):
            GitLabProvider().update_branch("o/n", 1)

    def test_default_branch_reads_the_project(self, monkeypatch):
        calls: list[str] = []

        def fake_request(self_, method, path, payload=None, *, raw=False):
            calls.append(f"{method} {path}")
            return {"default_branch": "trunk"}

        monkeypatch.setattr(GitLabProvider, "_request", fake_request)
        assert GitLabProvider().default_branch("o/n") == "trunk"
        assert calls == ["GET /projects/o%2Fn"]

    @pytest.mark.parametrize("raw", [{}, {"default_branch": None}, {"default_branch": ""}])
    def test_default_branch_missing_is_empty(self, monkeypatch, raw):
        monkeypatch.setattr(GitLabProvider, "_request", lambda *a, **k: raw)
        assert GitLabProvider().default_branch("o/n") == ""

    def test_issue_dependencies_not_supported(self):
        with pytest.raises(HostingNotSupported):
            GitLabProvider().issue_dependencies("o/n", 1)

    def test_compare_uses_two_directions(self, monkeypatch):
        calls: list[str] = []

        def fake_request(self, method, path, payload=None, *, raw=False):
            calls.append(path)
            # GitLab's shape: the commits themselves. Two forward (base->head), one in reverse.
            return {"commits": [{"id": "a"}, {"id": "b"}] if "from=main" in path else [{"id": "c"}]}

        monkeypatch.setattr(GitLabProvider, "_request", fake_request)
        res = GitLabProvider().compare("o/n", "main", "feat")
        assert res == CompareResult(ahead_by=2, behind_by=1)
        assert any("from=main&to=feat" in c for c in calls)
        assert any("from=feat&to=main" in c for c in calls)

    def test_compare_identical_refs_null_commit(self, monkeypatch):
        # An empty/identical compare has no commits and ``commit: null`` — must not crash.
        identical = {"commit": None, "commits": []}
        monkeypatch.setattr(
            GitLabProvider, "_request", lambda self, method, path, payload=None, *, raw=False: identical
        )
        res = GitLabProvider().compare("o/n", "main", "main")
        assert res == CompareResult(ahead_by=0, behind_by=0)

    def test_post_review_approve_vs_request_changes(self, monkeypatch):
        seen: list[tuple[str, str, dict | None]] = []

        def fake_request(self, method, path, payload=None, *, raw=False):
            seen.append((method, path, payload))

        monkeypatch.setattr(GitLabProvider, "_request", fake_request)
        p = GitLabProvider()
        p.post_review("o/n", 4, event="APPROVE")
        assert seen == [("POST", "/projects/o%2Fn/merge_requests/4/approve", {})]
        seen.clear()
        p.post_review("o/n", 4, event="REQUEST_CHANGES", body="fix pls")
        assert seen == [("POST", "/projects/o%2Fn/merge_requests/4/notes", {"body": "fix pls"})]
        seen.clear()
        p.post_review("o/n", 4, event="APPROVE", body="looks good <!-- marker -->")
        assert seen == [  # approve first: a refused approval leaves no note behind
            ("POST", "/projects/o%2Fn/merge_requests/4/approve", {}),
            ("POST", "/projects/o%2Fn/merge_requests/4/notes", {"body": "looks good <!-- marker -->"}),
        ]

    def test_post_review_binds_approval_to_the_head(self, monkeypatch):
        rec = _Recorder()
        _install(monkeypatch, rec)
        GitLabProvider().post_review("o/n", 4, event="APPROVE", commit_id="a" * 40)
        assert rec.calls == [("POST", "/projects/o%2Fn/merge_requests/4/approve", {"sha": "a" * 40})]

    def test_post_review_folds_inline_comments_into_the_note(self, monkeypatch):
        rec = _Recorder()
        _install(monkeypatch, rec)
        GitLabProvider().post_review(
            "o/n",
            4,
            event="REQUEST_CHANGES",
            body="summary",
            comments=[{"path": "a.py", "line": 3, "body": "bug"}],
        )
        assert rec.calls == [
            (
                "POST",
                "/projects/o%2Fn/merge_requests/4/notes",
                {"body": "summary\n\n**`a.py:3`**\nbug"},
            )
        ]

    def test_list_reviews_maps_marked_notes_and_skips_system_notes(self, monkeypatch):
        marker = "<!-- fabrikant-review verdict=approved sha=" + "a" * 40 + " -->"
        rec = _Recorder(
            {
                "/notes": [
                    {"body": marker, "author": {"username": "reviewer"}, "created_at": "2026-01-01"},
                    {"body": "approved this merge request", "author": {"username": "reviewer"}, "system": True},
                ]
            }
        )
        _install(monkeypatch, rec)
        reviews = GitLabProvider().list_reviews("o/n", 4)
        assert [(r.author, r.body) for r in reviews] == [("reviewer", marker)]
        assert "order_by=created_at" in rec.calls[0][1] and "sort=asc" in rec.calls[0][1]

    def test_get_pr_normalizes_author(self, monkeypatch):
        rec = _Recorder({"/merge_requests/4": {"iid": 4, "author": {"username": "author"}}})
        _install(monkeypatch, rec)
        assert GitLabProvider().get_pr("o/n", 4).author == "author"

    def test_edit_issue_state_maps_to_event(self, monkeypatch):
        seen: list[dict] = []

        def fake_request(self, method, path, payload=None, *, raw=False):
            seen.append(payload if payload is not None else {})
            return {"iid": 1, "state": "closed"}

        monkeypatch.setattr(GitLabProvider, "_request", fake_request)
        GitLabProvider().edit_issue("o/n", 1, state="closed")
        assert seen[0]["state_event"] == "close"


# --------------------------------------------------------------------------- GitLab API surface (mocked _request)


class _Recorder:
    """Records ``_request`` calls and returns a canned payload per path suffix."""

    def __init__(self, responses: dict[str, object] | None = None):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.responses = responses or {}

    def __call__(self, method, path, payload=None, *, raw=False):
        # bound as an instance (not a function) → no ``self`` is passed
        self.calls.append((method, path, payload))
        path_only = path.split("?", 1)[0]
        for suffix, res in self.responses.items():
            if path_only.endswith(suffix):
                return res
        return {}


def _install(monkeypatch, rec: _Recorder) -> None:
    monkeypatch.setattr(GitLabProvider, "_request", rec)


class TestGitLabApiSurface:
    def test_create_issue_with_labels(self, monkeypatch):
        rec = _Recorder({"/issues": {"iid": 3, "title": "t"}})
        _install(monkeypatch, rec)
        out = GitLabProvider().create_issue("o/n", "t", "body", labels=["a", "b"])
        assert out.number == 3
        method, path, payload = rec.calls[0]
        assert (method, path) == ("POST", "/projects/o%2Fn/issues")
        assert payload == {"title": "t", "description": "body", "labels": "a,b"}

    def test_create_issue_without_labels(self, monkeypatch):
        rec = _Recorder({"/issues": {"iid": 3}})
        _install(monkeypatch, rec)
        GitLabProvider().create_issue("o/n", "t")
        assert rec.calls[0][2] == {"title": "t", "description": ""}

    def test_get_issue(self, monkeypatch):
        rec = _Recorder({"/issues/7": {"iid": 7, "title": "t"}})
        _install(monkeypatch, rec)
        assert GitLabProvider().get_issue("o/n", 7).number == 7

    def test_issue_from_milestone_and_id(self):
        from fabrikant.hosting.gitlab import _issue_from

        out = _issue_from({"iid": 5, "id": 105, "milestone": {"id": 7, "iid": 1}})
        assert out.milestone == 7 and out.id == 105
        assert _issue_from({"iid": 5}).id == 5
        assert _issue_from({"iid": 5, "milestone": {"id": True}}).milestone is None
        assert _issue_from({"iid": 5, "milestone": {"id": "x"}}).milestone is None
        assert _issue_from({"iid": 5, "milestone": None}).milestone is None

    def test_create_issue_with_milestone(self, monkeypatch):
        rec = _Recorder({"/issues": {"iid": 3, "id": 103, "milestone": {"id": 7}}})
        _install(monkeypatch, rec)
        out = GitLabProvider().create_issue("o/n", "t", milestone=7)
        assert out.milestone == 7
        assert rec.calls[0][2] == {"title": "t", "description": "", "milestone_id": 7}

    def test_issue_milestone_and_set(self, monkeypatch):
        rec = _Recorder({"/issues/7": {"iid": 7, "milestone": {"id": 7}}, "/issues/8": {"iid": 8, "project_id": 42}})
        _install(monkeypatch, rec)
        p = GitLabProvider()
        assert p.issue_milestone("o/n", 7) == 7
        p.set_issue_milestone("o/n", 8, 7)
        assert rec.calls[-1][:2] == ("PUT", "/projects/o%2Fn/issues/8")
        assert rec.calls[-1][2] == {"milestone_id": 7}
        p.set_issue_milestone("o/n", 8, None)
        assert rec.calls[-1][2] == {"milestone_id": 0}

    def test_add_sub_issue_links_related_issue(self, monkeypatch):
        rec = _Recorder(
            {
                "/issues/10": {"iid": 10, "id": 1010, "project_id": 42},
                "/issues": {"iid": 11, "id": 1011, "project_id": 42},
            }
        )
        _install(monkeypatch, rec)
        p = GitLabProvider()
        p.get_issue("o/n", 10)
        child = p.create_issue("o/n", "child")
        assert child.id is not None
        p.add_sub_issue("o/n", 10, sub_issue_id=child.id)
        method, path, payload = rec.calls[-1]
        assert (method, path) == ("POST", "/projects/o%2Fn/issues/10/links")
        assert payload == {"target_project_id": 42, "target_issue_iid": 11, "link_type": "relates_to"}

    def test_add_sub_issue_fetches_project_id_and_uses_id_as_iid(self, monkeypatch):
        rec = _Recorder({"/projects/o%2Fn": {"id": 42}})
        _install(monkeypatch, rec)
        GitLabProvider().add_sub_issue("o/n", 10, sub_issue_id=11)
        assert rec.calls[0][:2] == ("GET", "/projects/o%2Fn")
        assert rec.calls[1][2]["target_project_id"] == 42
        assert rec.calls[1][2]["target_issue_iid"] == 11

    def test_add_sub_issue_project_id_fallback(self, monkeypatch):
        rec = _Recorder()
        _install(monkeypatch, rec)
        p = GitLabProvider()
        p.add_sub_issue("o/n", 10, sub_issue_id=11)
        assert rec.calls[-1][2]["target_project_id"] == "o%2Fn"

    def test_edit_issue_title_body(self, monkeypatch):
        rec = _Recorder({"/issues/7": {"iid": 7}})
        _install(monkeypatch, rec)
        GitLabProvider().edit_issue("o/n", 7, title="nt", body="nb")
        assert rec.calls[0][2] == {"title": "nt", "description": "nb"}

    def test_add_labels(self, monkeypatch):
        rec = _Recorder()
        _install(monkeypatch, rec)
        GitLabProvider().add_labels("o/n", 7, ["a", "b"])
        method, path, payload = rec.calls[0]
        # the ``.../labels`` sub-endpoint is disabled on some instances; the
        # issue update's ``add_labels`` param is the supported, idempotent way
        assert (method, path) == ("PUT", "/projects/o%2Fn/issues/7")
        assert payload == {"add_labels": "a,b"}

    def test_add_labels_empty_noop(self, monkeypatch):
        rec = _Recorder()
        _install(monkeypatch, rec)
        GitLabProvider().add_labels("o/n", 7, [])
        assert rec.calls == []

    def test_remove_label_success(self, monkeypatch):
        rec = _Recorder({"/issues/7": {"labels": ["a b", "c"]}})
        _install(monkeypatch, rec)
        assert GitLabProvider().remove_label("o/n", 7, "a b") is True
        # get current labels, then remove via the issue update's ``remove_labels`` param
        assert rec.calls[0][:2] == ("GET", "/projects/o%2Fn/issues/7")
        assert rec.calls[1][:2] == ("PUT", "/projects/o%2Fn/issues/7")
        assert rec.calls[1][2] == {"remove_labels": "a b"}

    def test_remove_label_absent_returns_false(self, monkeypatch):
        rec = _Recorder({"/issues/7": {"labels": ["c"]}})
        _install(monkeypatch, rec)
        assert GitLabProvider().remove_label("o/n", 7, "a b") is False
        assert len(rec.calls) == 1  # only the GET, no PUT

    def test_remove_label_404_returns_false(self, monkeypatch):
        import http.client
        import urllib.error

        def boom(self_, method, path, payload=None, *, raw=False):
            raise urllib.error.HTTPError(path, 404, "not found", http.client.HTTPMessage(), None)

        monkeypatch.setattr(GitLabProvider, "_request", boom)
        assert GitLabProvider().remove_label("o/n", 7, "x") is False

    def test_remove_label_other_error_raises(self, monkeypatch):
        import http.client
        import urllib.error

        def boom(self_, method, path, payload=None, *, raw=False):
            raise urllib.error.HTTPError(path, 500, "server", http.client.HTTPMessage(), None)

        monkeypatch.setattr(GitLabProvider, "_request", boom)
        with pytest.raises(urllib.error.HTTPError):
            GitLabProvider().remove_label("o/n", 7, "x")

    def test_list_issues_with_labels_and_sort(self, monkeypatch):
        rec = _Recorder({"/issues": [{"iid": 1}, {"iid": 2}]})
        _install(monkeypatch, rec)
        out = GitLabProvider().list_issues("o/n", labels=["a"], sort="created", direction="asc")
        assert [i.number for i in out] == [1, 2]
        query = rec.calls[0][1].split("?", 1)[1]
        assert "labels=a" in query and "order_by=created_at" in query and "sort=asc" in query
        assert "state=opened" in query  # GitLab rejects GitHub's "open"

    def test_create_comment(self, monkeypatch):
        rec = _Recorder({"/notes": {"id": 9, "body": "hi", "author": {"username": "u"}}})
        _install(monkeypatch, rec)
        out = GitLabProvider().create_comment("o/n", 7, "hi")
        assert (out.id, out.author, out.body) == (9, "u", "hi")

    def test_list_comments(self, monkeypatch):
        rec = _Recorder({"/notes": [{"id": 1, "body": "b", "author": {"username": "u"}}]})
        _install(monkeypatch, rec)
        out = GitLabProvider().list_comments("o/n", 7)
        assert len(out) == 1 and out[0].id == 1

    def test_create_pr(self, monkeypatch):
        rec = _Recorder({"/merge_requests": {"iid": 4, "title": "t"}})
        _install(monkeypatch, rec)
        out = GitLabProvider().create_pr("o/n", title="t", head="feat", base="main", body="d")
        assert out.number == 4
        assert rec.calls[0][2] == {
            "title": "t",
            "source_branch": "feat",
            "target_branch": "main",
            "description": "d",
        }

    def test_get_pr(self, monkeypatch):
        rec = _Recorder({"/merge_requests/4": {"iid": 4, "title": "t"}})
        _install(monkeypatch, rec)
        assert GitLabProvider().get_pr("o/n", 4).number == 4

    def test_list_prs_state_labels_head(self, monkeypatch):
        rec = _Recorder({"/merge_requests": [{"iid": 1}]})
        _install(monkeypatch, rec)
        out = GitLabProvider().list_prs("o/n", state="merged", labels=["l"], head="feat")
        assert len(out) == 1
        query = rec.calls[0][1].split("?", 1)[1]
        assert "state=merged" in query and "labels=l" in query and "source_branch=feat" in query

    def test_merge_pr(self, monkeypatch):
        rec = _Recorder({"/merge": {"iid": 4, "state": "merged"}, "/merge_requests/4": {"iid": 4, "state": "merged"}})
        _install(monkeypatch, rec)
        out = GitLabProvider().merge_pr("o/n", 4, method="squash")
        assert out.number == 4
        assert any(method == "PUT" and path.endswith("/merge") for method, path, *_ in rec.calls)

    def test_pr_files_and_diff(self, monkeypatch):
        changes = [
            {"new_path": "a.py", "diff": "+x\n-y\n", "new_file": True},
            {"new_path": "b.py", "diff": "+z\n"},
        ]
        rec = _Recorder({"/changes": {"changes": changes}})
        _install(monkeypatch, rec)
        files = GitLabProvider().pr_files("o/n", 4)
        assert [f.path for f in files] == ["a.py", "b.py"]
        assert files[0].status == "added"
        diff = GitLabProvider().pr_diff("o/n", 4)
        assert "+x" in diff and "+z" in diff

    def test_commit_files_create_delete_author(self, monkeypatch):
        rec = _Recorder({"/repository/commits": {"id": "abc123"}})
        _install(monkeypatch, rec)
        monkeypatch.setattr(GitLabProvider, "_file_exists", lambda self_, ref, path, revision: False)
        sha = GitLabProvider().commit_files(
            "o/n",
            "feat",
            "msg",
            [{"path": "a.txt", "content": "1"}, {"path": "b.txt", "deleted": True}],
            author={"name": "N", "email": "e@x"},
        )
        assert sha == "abc123"
        payload = rec.calls[0][2]
        assert payload is not None
        assert payload["branch"] == "feat"
        assert payload["actions"] == [
            {"action": "create", "file_path": "a.txt", "content": "1"},
            {"action": "delete", "file_path": "b.txt"},
        ]
        assert payload["author_name"] == "N" and payload["author_email"] == "e@x"

    def test_commit_files_no_author(self, monkeypatch):
        rec = _Recorder({"/repository/commits": {"id": "abc"}})
        _install(monkeypatch, rec)
        monkeypatch.setattr(GitLabProvider, "_file_exists", lambda self_, ref, path, revision: False)
        GitLabProvider().commit_files("o/n", "feat", "m", [{"path": "a", "content": "1"}])
        payload = rec.calls[0][2]
        assert payload is not None and "author_name" not in payload


class TestGitLabVersion:
    """Version registration and capability-driven endpoint selection (ADR 0062)."""

    def test_base_url_default_https(self):
        assert GitLabProvider()._base == "https://gitlab.com/api/v4"

    def test_base_url_override_http(self):
        # local/dev or self-hosted instances served over plain http
        p = GitLabProvider(host="localhost:8091", base_url="http://localhost:8091/api/v4/")
        assert p._base == "http://localhost:8091/api/v4"  # trailing slash stripped

    def test_parse_version_ee(self):
        from fabrikant.hosting.gitlab import _parse_version

        assert _parse_version("19.5.8-ee") == (19, 5, 8)

    def test_parse_version_ce(self):
        from fabrikant.hosting.gitlab import _parse_version

        assert _parse_version("14.0.1-ce") == (14, 0, 1)

    def test_parse_version_empty(self):
        from fabrikant.hosting.gitlab import _parse_version

        assert _parse_version("") == (0,)

    def test_capabilities_modern(self, monkeypatch):
        rec = _Recorder({"/version": {"version": "19.5.8-ee", "enterprise": True}})
        _install(monkeypatch, rec)
        caps = GitLabProvider().capabilities()
        assert caps.version == "19.5.8-ee"
        assert caps.version_tuple == (19, 5, 8)
        assert caps.enterprise is True
        assert caps.mr_diffs_endpoint is True

    def test_capabilities_old_version(self, monkeypatch):
        rec = _Recorder({"/version": {"version": "13.11.0", "enterprise": False}})
        _install(monkeypatch, rec)
        caps = GitLabProvider().capabilities()
        assert caps.version_tuple == (13, 11, 0)
        assert caps.mr_diffs_endpoint is False

    def test_capabilities_fetched_once(self, monkeypatch):
        rec = _Recorder({"/version": {"version": "19.5.8-ee"}})
        _install(monkeypatch, rec)
        p = GitLabProvider()
        p.capabilities()
        p.capabilities()
        assert [c[1] for c in rec.calls] == ["/version"]

    def test_version_property(self, monkeypatch):
        rec = _Recorder({"/version": {"version": "19.5.8-ee"}})
        _install(monkeypatch, rec)
        assert GitLabProvider().version == "19.5.8-ee"

    def test_mr_changes_modern_endpoint(self, monkeypatch):
        diffs = [{"new_path": "a.py", "diff": "+x\n"}]
        rec = _Recorder(
            {
                "/version": {"version": "19.5.8-ee"},
                "/versions": [{"id": 99, "state": "collected"}, {"id": 100, "state": "collected"}],
                "/merge_request_diffs/100": {"diffs": diffs},
            }
        )
        _install(monkeypatch, rec)
        out = GitLabProvider()._mr_changes("o/n", 4)
        assert [c["new_path"] for c in out] == ["a.py"]
        paths = [c[1] for c in rec.calls]
        assert "/projects/o%2Fn/merge_requests/4/versions" in paths
        assert "/projects/o%2Fn/merge_request_diffs/100" in paths  # newest diff id

    def test_mr_changes_fallback_on_404(self, monkeypatch):
        import http.client
        import urllib.error

        changes = [{"new_path": "a.py", "diff": "+x\n"}]

        def fake(self_, method, path, payload=None, *, raw=False):
            if path.endswith("/merge_request_diffs/100"):
                raise urllib.error.HTTPError(path, 404, "not found", http.client.HTTPMessage(), None)
            if path.endswith("/versions"):
                return [{"id": 100}]
            if path.endswith("/changes"):
                return {"changes": changes}
            return {}

        monkeypatch.setattr(GitLabProvider, "_request", fake)
        out = GitLabProvider()._mr_changes("o/n", 4)
        assert [c["new_path"] for c in out] == ["a.py"]

    def test_mr_changes_polls_until_collected(self, monkeypatch):
        import fabrikant.hosting.gitlab as gl

        monkeypatch.setattr(gl.time, "sleep", lambda s: None)
        state = {"n": 0}

        def fake(self_, method, path, payload=None, *, raw=False):
            if path.endswith("/changes"):
                state["n"] += 1
                # the diff is computed asynchronously: empty on the first poll
                return {"changes": [] if state["n"] == 1 else [{"new_path": "a.py", "diff": "+x\n"}]}
            return {}  # /version → empty → old version → deprecated /changes path

        monkeypatch.setattr(GitLabProvider, "_request", fake)
        out = GitLabProvider()._mr_changes("o/n", 4)
        assert state["n"] == 2
        assert [c["new_path"] for c in out] == ["a.py"]


class TestGitLabNormalizationExtras:
    def test_comment_from_missing_author(self):
        from fabrikant.hosting.gitlab import _comment_from

        out = _comment_from({"id": 1, "body": "b"})
        assert out.author == ""

    def test_file_from_renamed(self):
        from fabrikant.hosting.gitlab import _file_from

        assert _file_from({"new_path": "a.py", "diff": "", "renamed_file": True}).status == "renamed"

    def test_file_from_modified(self):
        from fabrikant.hosting.gitlab import _file_from

        assert _file_from({"new_path": "a.py", "diff": ""}).status == "modified"

    def test_parse_repo_ssh_unparseable(self):
        with pytest.raises(HostingConfigError):
            GitLabProvider().parse_repo("git@h.co:onlyowner")


# --------------------------------------------------------------------------- GitLab webhook parsing


class TestGitLabWebhook:
    def _mr(self, action="open", iid=12):
        return (
            {"X-Gitlab-Event": "Merge Request Hook"},
            (
                b'{"object_attributes": {"action": "'
                + action.encode()
                + b'", "iid": '
                + str(iid).encode()
                + b', "title": "t", "url": "https://u"},'
                b'"project": {"path_with_namespace": "o/n"}}'
            ),
        )

    def test_mr_hook(self):
        headers, body = self._mr()
        ev = GitLabProvider().parse_webhook(headers, body)
        assert ev is not None
        assert (ev.kind, ev.action, ev.number, ev.repo) == ("pr", "open", 12, "o/n")

    def test_issue_hook(self):
        headers, body = self._mr()
        headers = {"X-Gitlab-Event": "Issue Hook"}
        ev = GitLabProvider().parse_webhook(headers, body)
        assert ev is not None and ev.kind == "issue"

    def test_unknown_event_returns_none(self):
        headers, body = self._mr()
        headers = {"X-Gitlab-Event": "Push Hook"}
        assert GitLabProvider().parse_webhook(headers, body) is None

    def test_bad_json_returns_none(self):
        headers, _ = self._mr()
        assert GitLabProvider().parse_webhook(headers, b"not-json") is None

    def test_missing_project_returns_none(self):
        headers = {"X-Gitlab-Event": "Merge Request Hook"}
        assert GitLabProvider().parse_webhook(headers, b'{"object_attributes": {"iid": 1}}') is None


# --------------------------------------------------------------------------- GitHub compare (unknown counts)


class TestGitHubCompare:
    def test_missing_counts_are_none(self, monkeypatch):
        # GitHub compare with no counts → None ("unknown"), not 0 — the pr-step relies on this.
        monkeypatch.setattr(GitHubProvider, "_api", lambda self, method, path, payload=None: {})
        res = GitHubProvider().compare("o/n", "main", "feat")
        assert res.ahead_by is None and res.behind_by is None

    def test_counts_passthrough(self, monkeypatch):
        monkeypatch.setattr(
            GitHubProvider, "_api", lambda self, method, path, payload=None: {"ahead_by": 3, "behind_by": 1}
        )
        res = GitHubProvider().compare("o/n", "main", "feat")
        assert (res.ahead_by, res.behind_by) == (3, 1)


# --------------------------------------------------------------------------- GitHub sub-issues and milestones


class TestGitHubSubIssuesAndMilestones:
    def _record(self, monkeypatch, *responses):
        """Fake ``_api`` returning ``responses`` in order and recording calls."""
        calls: list[tuple[str, str, dict | None]] = []
        queue = list(responses)

        def fake(self_, method, path, payload=None):
            calls.append((method, path, payload))
            return queue.pop(0) if queue else {}

        monkeypatch.setattr(GitHubProvider, "_api", fake)
        return calls

    def test_add_sub_issue_posts_child_id_to_parent(self, monkeypatch):
        calls = self._record(monkeypatch, {})
        GitHubProvider().add_sub_issue("o/r", 12, sub_issue_id=101)
        assert calls == [("POST", "/repos/o/r/issues/12/sub_issues", {"sub_issue_id": 101})]

    def test_issue_milestone_returns_parent_milestone_number(self, monkeypatch):
        calls = self._record(monkeypatch, {"number": 12, "milestone": {"number": 7, "title": "v1"}})
        assert GitHubProvider().issue_milestone("o/r", 12) == 7
        assert calls == [("GET", "/repos/o/r/issues/12", None)]

    @pytest.mark.parametrize("raw", [{}, {"milestone": None}, {"milestone": {"title": "v1"}}, {"milestone": "?"}])
    def test_issue_milestone_absent_or_malformed_is_none(self, monkeypatch, raw):
        self._record(monkeypatch, raw)
        assert GitHubProvider().issue_milestone("o/r", 12) is None

    def test_issue_milestone_direct_number_and_bool_is_ignored(self, monkeypatch):
        self._record(monkeypatch, {"milestone": "9"}, {"milestone": True})
        assert GitHubProvider().issue_milestone("o/r", 12) == 9
        assert GitHubProvider().issue_milestone("o/r", 12) is None

    def test_create_issue_carries_milestone_when_present(self, monkeypatch):
        calls = self._record(monkeypatch, {"number": 13, "id": 113, "milestone": {"number": 7}})
        out = GitHubProvider().create_issue("o/r", "child", "body", ["a"], milestone=7)
        assert out.milestone == 7
        assert out.id == 113
        assert calls == [
            (
                "POST",
                "/repos/o/r/issues",
                {"title": "child", "body": "body", "labels": ["a"], "milestone": 7},
            )
        ]

    def test_create_issue_without_milestone_omits_field(self, monkeypatch):
        calls = self._record(monkeypatch, {"number": 13})
        out = GitHubProvider().create_issue("o/r", "child")
        assert out.milestone is None
        assert out.id is None
        assert calls == [("POST", "/repos/o/r/issues", {"title": "child", "body": ""})]

    @pytest.mark.parametrize("raw_id", [None, True, "?", 9])
    def test_issue_id_from_mapping_is_lenient(self, monkeypatch, raw_id):
        self._record(monkeypatch, {"number": 13, "id": raw_id})
        out = GitHubProvider().get_issue("o/r", 13)
        assert out.id == (9 if raw_id == 9 else None)

    def test_set_issue_milestone_patches_issue(self, monkeypatch):
        calls = self._record(monkeypatch, {})
        GitHubProvider().set_issue_milestone("o/r", 13, 7)
        assert calls == [("PATCH", "/repos/o/r/issues/13", {"milestone": 7})]


# --------------------------------------------------------------------------- GitLab errors say what was rejected


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b'{"message":["Source branch does not exist"]}', 'Bad Request: {"message":["Source branch does not exist"]}'),
        (b"", "Bad Request"),
    ],
)
def test_gitlab_http_error_carries_the_response_body(monkeypatch, body, message):
    import http.client
    import io
    import urllib.error

    def reject(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", http.client.HTTPMessage(), io.BytesIO(body))

    monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "t")
    monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", reject)
    with pytest.raises(urllib.error.HTTPError) as exc:
        GitLabProvider().create_pr("o/n", title="t", head="h", base="main")
    assert (exc.value.code, exc.value.reason) == (400, message)
    assert exc.value.read() == body  # still readable by callers


# --------------------------------------------------------------------------- GitLab create_pr: the branch-push race

# GitLab processes a push asynchronously: right after the push, the MR POST is rejected with this 400.
_RACE_BODY = b'{"message":{"source_branch":["does not exist"]}}'


class _PushRaceTransport:
    """Fake transport for the MR POST: rejects the first ``rejects`` calls with GitLab's async-push 400
    (``body``), then answers with the created merge request. Tests patch the retry waits to 0."""

    def __init__(self, body: bytes, rejects: int = 1):
        self.body = body
        self.rejects = rejects
        self.calls = 0

    def __call__(self, req, timeout):
        import http.client
        import io
        import json
        import urllib.error

        self.calls += 1
        if self.calls <= self.rejects:
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", http.client.HTTPMessage(), io.BytesIO(self.body)
            )
        mr = json.dumps(
            {
                "iid": 7,
                "title": "t",
                "description": "",
                "state": "opened",
                "source_branch": "h",
                "target_branch": "main",
                "web_url": "https://gl.example/o/n/-/merge_requests/7",
            }
        ).encode()
        return io.BytesIO(mr)  # context manager whose .read() is the body, like a real response


class TestGitLabCreatePrPushRace:
    """``ship`` pushes the branch and ``pr`` creates the merge request right after; only the 400 saying
    the source branch "does not exist" is retried (the rejected POST created nothing)."""

    def test_first_400_then_success_creates_one_mr(self, monkeypatch):
        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "t")
        monkeypatch.setattr(gitlab_mod, "_CREATE_PR_BRANCH_WAITS_S", (0.001,))  # ~0: exercises the backoff path
        transport = _PushRaceTransport(_RACE_BODY, rejects=1)
        monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", transport)
        pr = GitLabProvider().create_pr("o/n", title="t", head="h", base="main")
        assert (pr.number, pr.head_ref, pr.base_ref) == (7, "h", "main")
        assert transport.calls == 2  # the race resolved on the retry — exactly one MR

    def test_race_outliving_the_budget_raises_the_rejection(self, monkeypatch):
        import urllib.error

        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "t")
        monkeypatch.setattr(gitlab_mod, "_CREATE_PR_BRANCH_WAITS_S", (0.0, 0.0))
        transport = _PushRaceTransport(_RACE_BODY, rejects=99)
        monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", transport)
        with pytest.raises(urllib.error.HTTPError) as exc:
            GitLabProvider().create_pr("o/n", title="t", head="h", base="main")
        assert exc.value.code == 400
        assert "does not exist" in exc.value.read().decode()  # the original error, still readable
        assert transport.calls == 3  # one attempt plus the two budgeted retries

    @pytest.mark.parametrize(
        "body",
        [
            b'{"message":{"target_branch":["does not exist"]}}',  # another field: not the push race
            b'{"message":{"source_branch":["has already been taken"]}}',  # same field, other reason
            b'{"message":"source_branch does not exist"}',  # free text, not the structured message
            b'["does not exist"]',  # no message object
            b"not json",  # unparseable body
            b"",  # empty body
        ],
    )
    def test_other_400_raises_at_once(self, monkeypatch, body):
        import urllib.error

        monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "t")
        # Budgeted retries would show up as extra calls if any of these were retried.
        monkeypatch.setattr(gitlab_mod, "_CREATE_PR_BRANCH_WAITS_S", (0.0, 0.0))
        transport = _PushRaceTransport(body, rejects=99)
        monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", transport)
        with pytest.raises(urllib.error.HTTPError) as exc:
            GitLabProvider().create_pr("o/n", title="t", head="h", base="main")
        assert exc.value.code == 400
        assert transport.calls == 1  # a different 400 is never retried


class TestMissingSourceBranchPredicate:
    """The retry predicate parses the JSON body strictly — free log text never triggers a retry."""

    def _err(self, body: bytes, code: int = 400):
        import http.client
        import io
        import urllib.error

        return urllib.error.HTTPError("u", code, "Bad Request", http.client.HTTPMessage(), io.BytesIO(body))

    def test_recognizes_the_push_race(self):
        assert gitlab_mod._is_missing_source_branch(self._err(_RACE_BODY))
        # GitLab sends a list; a bare string names the same problem.
        bare = b'{"message":{"source_branch":"does not exist"}}'
        assert gitlab_mod._is_missing_source_branch(self._err(bare))

    def test_rejects_everything_else(self):
        assert not gitlab_mod._is_missing_source_branch(self._err(b'{"message":{"source_branch":[123]}}'))
        assert not gitlab_mod._is_missing_source_branch(self._err(_RACE_BODY, code=409))
        assert not gitlab_mod._is_missing_source_branch(self._err(b"{}"))

    def test_keeps_the_body_readable_for_the_raised_error(self):
        error = self._err(_RACE_BODY)
        assert gitlab_mod._is_missing_source_branch(error)
        assert error.read() == _RACE_BODY  # the predicate consumed and restored the stream


# --------------------------------------------------------------------------- credential rejection is a port error


class TestAuthErrorNormalization:
    """Adapters translate 401/403 into the port error; the core never reads an HTTP status."""

    def _http_error(self, url: str, code: int):
        import http.client
        import urllib.error

        return urllib.error.HTTPError(url, code, "rejected", http.client.HTTPMessage(), None)

    def test_github_401_and_403_become_hosting_auth_error(self, monkeypatch):
        from fabrikant.hosting import HostingRefused

        def raises(code):
            def fake(*args, **kwargs):
                raise self._http_error("u", code)

            return fake

        monkeypatch.setattr(GitHubProvider, "_token", lambda self: "t")
        for code in (401, 403):
            monkeypatch.setattr(gitops, "_gh_api", raises(code))
            with pytest.raises(HostingRefused) as exc:
                GitHubProvider().list_issues("o/n")
            assert exc.value.status == code

    def test_github_other_http_error_is_not_an_auth_error(self, monkeypatch):
        import urllib.error

        def fake(*args, **kwargs):
            raise self._http_error("u", 500)

        monkeypatch.setattr(GitHubProvider, "_token", lambda self: "t")
        monkeypatch.setattr(gitops, "_gh_api", fake)
        with pytest.raises(urllib.error.HTTPError):
            GitHubProvider().list_issues("o/n")

    def test_github_rate_limited_403_is_not_an_auth_error(self, monkeypatch):
        """GitHub reports primary/secondary rate limits as 403; that is transient, not a rejected token."""
        import http.client
        import urllib.error

        headers = http.client.HTTPMessage()
        headers["X-RateLimit-Remaining"] = "0"

        def fake(*args, **kwargs):
            raise urllib.error.HTTPError("u", 403, "rate limited", headers, None)

        monkeypatch.setattr(GitHubProvider, "_token", lambda self: "t")
        monkeypatch.setattr(gitops, "_gh_api", fake)
        with pytest.raises(urllib.error.HTTPError):
            GitHubProvider().list_issues("o/n")

    def test_gitlab_401_and_403_become_hosting_auth_error(self, monkeypatch):
        from fabrikant.hosting import HostingRefused

        def raises(code):
            def fake(*args, **kwargs):
                raise self._http_error("u", code)

            return fake

        monkeypatch.setattr(gitlab_mod, "gitlab_token", lambda role="dev": "t")
        for code in (401, 403):
            monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", raises(code))
            with pytest.raises(HostingRefused) as exc:
                GitLabProvider().list_issues("o/n")
            assert exc.value.status == code

    def test_gitlab_other_http_error_is_not_an_auth_error(self, monkeypatch):
        import urllib.error

        def fake(*args, **kwargs):
            raise self._http_error("u", 500)

        monkeypatch.setattr(gitlab_mod, "gitlab_token", lambda role="dev": "t")
        monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", fake)
        with pytest.raises(urllib.error.HTTPError):
            GitLabProvider().list_issues("o/n")


# --------------------------------------------------------------------------- dataclass sanity


def test_repo_ref_slug_property():
    assert RepoRef("h", "o", "n").slug == "o/n"


def test_issue_defaults():
    i = Issue(number=1, title="t", body="", state="open", labels=[], url="")
    assert i.is_pr is False and i.milestone is None and i.id is None and i.raw == {}


def test_issue_positional_raw_does_not_land_in_optional_fields():
    raw = {"number": 1}
    i = Issue(1, "t", "", "open", [], "", True, raw)
    assert i.is_pr is True
    assert i.milestone is None
    assert i.id is None
    assert i.raw == raw


def test_pull_request_defaults():
    p = PullRequest(
        number=1, title="t", body="", state="open", labels=[], url="", head_ref="", head_sha="", base_ref=""
    )
    assert p.mergeable is None and p.raw == {}


# --------------------------------------------------------------------------- registry (ADR 0063)


@pytest.fixture
def clean_registry():
    """Snapshot and restore the provider registry around a test (it is global state)."""
    snapshot = dict(registry_mod._REGISTRY)
    yield
    registry_mod._REGISTRY.clear()
    registry_mod._REGISTRY.update(snapshot)


class TestRegistry:
    def test_builtin_providers_registered(self):
        names = registry_mod.registered_providers()
        assert "github" in names and "gitlab" in names

    def test_register_and_get(self, clean_registry):
        factory = lambda repo, spec, role: "custom"  # noqa: E731
        registry_mod.register_provider("testhost", factory)  # pyright: ignore[reportArgumentType]
        assert registry_mod.get_factory("testhost") is factory

    def test_register_empty_name_raises(self, clean_registry):
        with pytest.raises(HostingConfigError):
            registry_mod.register_provider("   ", lambda r, s, role: None)  # pyright: ignore[reportArgumentType]

    def test_register_non_callable_raises(self, clean_registry):
        with pytest.raises(HostingConfigError):
            registry_mod.register_provider("testhost", "not-callable")  # pyright: ignore[reportArgumentType]

    def test_register_duplicate_raises(self, clean_registry):
        registry_mod.register_provider("testhost", lambda r, s, role: None)  # pyright: ignore[reportArgumentType]
        with pytest.raises(HostingConfigError):
            registry_mod.register_provider("testhost", lambda r, s, role: None)  # pyright: ignore[reportArgumentType]

    def test_register_duplicate_replace(self, clean_registry):
        first = lambda r, s, role: "first"  # noqa: E731
        second = lambda r, s, role: "second"  # noqa: E731
        registry_mod.register_provider("testhost", first)  # pyright: ignore[reportArgumentType]
        registry_mod.register_provider("testhost", second, replace=True)  # pyright: ignore[reportArgumentType]
        assert registry_mod.get_factory("testhost") is second

    def test_get_factory_unknown_raises_with_known_names(self, clean_registry):
        with pytest.raises(HostingConfigError) as exc:
            registry_mod.get_factory("nope")
        assert "github" in str(exc.value)

    def test_names_are_case_insensitive(self, clean_registry):
        registry_mod.register_provider("MyHost", lambda r, s, role: None)  # pyright: ignore[reportArgumentType]
        assert registry_mod.get_factory("myhost") is not None
        assert "myhost" in registry_mod.registered_providers()

    def test_get_provider_uses_registered_name(self, clean_registry):
        sentinel = _MinimalProvider()  # a Provider: handed out as it is, not wrapped
        registry_mod.register_provider("customhost", lambda r, s, role: sentinel)  # pyright: ignore[reportArgumentType]
        assert get_provider("o/n", spec={"hosting": "customhost"}) is sentinel

    def test_get_provider_unknown_hosting_raises(self):
        with pytest.raises(HostingConfigError, match="gitlabb.*registered: .*gitlab"):
            get_provider("o/n", spec={"hosting": "gitlabb"})

    def test_load_entry_points_warns_on_broken_plugin(self, clean_registry, monkeypatch, caplog):
        class _EP:
            name = "broken"

            def load(self):
                raise ImportError("boom")

        class _EPs:
            def select(self, group):
                return [_EP()]

        import importlib.metadata as md

        monkeypatch.setattr(md, "entry_points", lambda: _EPs())
        with caplog.at_level("WARNING"):
            registry_mod.load_entry_points()
        assert "broken" in caplog.text and "boom" in caplog.text
        assert "broken" not in registry_mod.registered_providers()

    def test_has_credentials(self, monkeypatch):
        monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "")
        assert get_provider("o/n").has_credentials() is False
        monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "t")
        assert get_provider("o/n").has_credentials() is True
        monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN", "")
        monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN_FILE", "/nonexistent/token")
        assert get_provider("o/n", spec={"hosting": "gitlab"}).has_credentials() is False
        monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN", "x")
        assert get_provider("o/n", spec={"hosting": "gitlab"}).has_credentials() is True


# --------------------------------------------------------------------------- BaseProvider (ADR 0063)


class _MinimalProvider(BaseProvider):
    """A minimal adapter implementing only the core ops (parse_repo + issues + PRs)."""

    name = "minimal"

    def parse_repo(self, ref):
        owner, _, name = ref.partition("/")
        return RepoRef("minimal.example", owner, name)

    def create_issue(self, ref, title, body="", labels=None):
        return Issue(number=1, title=title, body=body, state="open", labels=labels or [], url="")

    def get_issue(self, ref, number):
        return Issue(number=number, title="t", body="", state="open", labels=[], url="")

    def edit_issue(self, ref, number, *, title=None, body=None, state=None, state_reason=None, duplicate_issue_id=None):
        return self.get_issue(ref, number)

    def create_pr(self, ref, *, title, head, base, body=""):
        return PullRequest(
            number=1, title=title, body=body, state="open", labels=[], url="", head_ref=head, head_sha="", base_ref=base
        )

    def get_pr(self, ref, number):
        return PullRequest(
            number=number, title="t", body="", state="open", labels=[], url="", head_ref="", head_sha="", base_ref=""
        )

    def merge_pr(self, ref, number, *, method="squash", sha=None):
        return self.get_pr(ref, number)


class TestBaseProvider:
    def test_core_ops_are_implemented(self):
        p = _MinimalProvider()
        assert p.get_issue("o/n", 3).number == 3
        assert p.get_pr("o/n", 4).number == 4

    def test_optional_ops_raise_by_default(self):
        p = _MinimalProvider()
        for call in (
            lambda: p.add_labels("o/n", 1, ["x"]),
            lambda: p.remove_label("o/n", 1, "x"),
            lambda: p.list_issues("o/n"),
            lambda: p.create_comment("o/n", 1, "b"),
            lambda: p.list_comments("o/n", 1),
            lambda: p.list_prs("o/n"),
            lambda: p.update_branch("o/n", 1),
            lambda: p.commit_parents("o/n", "a"),
            lambda: p.pr_files("o/n", 1),
            lambda: p.pr_diff("o/n", 1),
            lambda: p.post_review("o/n", 1, event="APPROVE"),
            lambda: p.compare("o/n", "a", "b"),
            lambda: p.issue_dependencies("o/n", 1),
            lambda: p.add_sub_issue("o/n", 1, sub_issue_id=101),
            lambda: p.issue_milestone("o/n", 1),
            lambda: p.set_issue_milestone("o/n", 1, 7),
            lambda: p.commit_files("o/n", "b", "m", []),
        ):
            with pytest.raises(HostingNotSupported):
                call()

    def test_override_enables_op(self):
        class _WithBranch(_MinimalProvider):
            def update_branch(self, ref, number, *, expected_head_sha=None):
                return "ok"

        assert _WithBranch().update_branch("o/n", 1) == "ok"


@pytest.mark.parametrize(
    ("source", "target", "from_fork"),
    [(1, 1, False), (2, 1, True), (None, 1, True), (None, None, True)],
)
def test_gitlab_merge_request_from_fork(source, target, from_fork):
    from fabrikant.hosting.gitlab import _pr_from

    raw = {"iid": 1, "source_project_id": source, "target_project_id": target}
    assert _pr_from(raw).from_fork is from_fork


def test_gitlab_diff_names_the_files(monkeypatch):
    from fabrikant.hosting.gitlab import GitLabProvider

    changes = [
        {"old_path": "a.py", "new_path": "a.py", "diff": "@@ -1 +1 @@\n-x\n+y\n"},
        {"old_path": "new.py", "new_path": "new.py", "new_file": True, "diff": "@@ -0,0 +1 @@\n+z"},
        {"old_path": "old.py", "new_path": "old.py", "deleted_file": True, "diff": ""},
    ]
    monkeypatch.setattr(GitLabProvider, "_mr_changes", lambda self, ref, number: changes)

    assert GitLabProvider().pr_diff("o/r", 1) == (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
        "diff --git a/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+z\n"
        "diff --git a/old.py b/old.py\n--- a/old.py\n+++ /dev/null\n"
    )


def test_gitlab_labels_the_merge_request_not_the_issue(monkeypatch):
    from fabrikant.hosting.gitlab import GitLabProvider

    calls = []
    monkeypatch.setattr(
        GitLabProvider, "_request", lambda self, method, path, payload=None, **kw: calls.append((method, path, payload))
    )

    GitLabProvider().add_pr_labels("o/r", 7, ["a", "b"])
    GitLabProvider().add_pr_labels("o/r", 7, [])

    assert calls == [("PUT", "/projects/o%2Fr/merge_requests/7", {"add_labels": "a,b"})]


def test_gitlab_lists_merge_requests_by_branch_without_owner(monkeypatch):
    from fabrikant.hosting.gitlab import GitLabProvider

    paths = []
    monkeypatch.setattr(
        GitLabProvider, "_request", lambda self, method, path, payload=None, **kw: paths.append(path) or []
    )

    GitLabProvider().list_prs("o/r", head="o:feature/x")

    assert "source_branch=feature%2Fx" in paths[0]


def _merge_with_statuses(monkeypatch, statuses, *, sha=None, field="detailed_merge_status"):
    """Merge with GET answers carrying ``statuses`` one by one (then ``mergeable``); the recorded calls."""
    from fabrikant.hosting import gitlab as gitlab_module
    from fabrikant.hosting.gitlab import GitLabProvider

    pending = iter(statuses)
    calls: list[tuple[str, str, dict | None]] = []

    def fake_request(self, method, path, payload=None, **kw):
        calls.append((method, path.rsplit("/", 1)[-1], payload))
        return {field: next(pending, "mergeable"), "iid": 4, "state": "merged"}

    monkeypatch.setattr(GitLabProvider, "_request", fake_request)
    monkeypatch.setattr(gitlab_module.time, "sleep", lambda s: None)
    GitLabProvider().merge_pr("o/n", 4, sha=sha)
    return calls


def test_gitlab_merge_waits_while_the_merge_status_is_computed(monkeypatch):
    calls = _merge_with_statuses(monkeypatch, ["checking", "unchecked", "approvals_syncing"], sha="abc")

    assert [m for m, *_ in calls[:4]] == ["GET"] * 4  # three pending answers, then mergeable
    assert ("PUT", "merge", {"sha": "abc"}) in calls  # the head guard reaches the host


def test_gitlab_merge_without_sha_sends_no_guard(monkeypatch):
    calls = _merge_with_statuses(monkeypatch, [])

    assert ("PUT", "merge", {}) in calls


def test_gitlab_merge_reads_the_older_merge_status(monkeypatch):
    """GitLab before 15.6 has no ``detailed_merge_status``: its ``merge_status`` says the same."""
    calls = _merge_with_statuses(monkeypatch, ["checking"], field="merge_status")

    assert [m for m, *_ in calls[:2]] == ["GET", "GET"]


def test_gitlab_merge_does_not_wait_forever(monkeypatch):
    from fabrikant.hosting import gitlab as gitlab_module
    from fabrikant.hosting.gitlab import GitLabProvider

    clock = iter(range(0, 1000, 20))
    calls: list[str] = []

    def always_checking(self, method, path, payload=None, **kw):
        calls.append(method)
        return {"detailed_merge_status": "checking", "iid": 4}

    monkeypatch.setattr(gitlab_module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(gitlab_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(GitLabProvider, "_request", always_checking)

    GitLabProvider().merge_pr("o/n", 4)

    assert "PUT" in calls  # gives up waiting after the bound and lets the host answer
    assert calls.count("GET") < 10


def test_gitlab_closed_merge_requests_include_the_merged_ones(monkeypatch):
    """GitHub's `closed` covers merged pull requests; GitLab lists them under their own state."""
    from fabrikant.hosting.gitlab import GitLabProvider

    states: list[str] = []

    def fake_request(self, method, path, payload=None, **kw):
        state = path.split("state=", 1)[1].split("&", 1)[0]
        states.append(state)
        return [{"iid": 1 if state == "closed" else 2, "state": state}]

    monkeypatch.setattr(GitLabProvider, "_request", fake_request)

    prs = GitLabProvider().list_prs("o/r", state="closed")

    assert states == ["closed", "merged"]
    assert [(pr.number, pr.state) for pr in prs] == [(1, "closed"), (2, "merged")]


def test_gitlab_edits_the_merge_request_not_the_issue(monkeypatch):
    from fabrikant.hosting.gitlab import GitLabProvider

    calls = []
    monkeypatch.setattr(
        GitLabProvider, "_request", lambda self, method, path, payload=None, **kw: calls.append((method, path, payload))
    )

    GitLabProvider().edit_pr("o/r", 7, body="b", state="closed", state_reason="completed")

    assert calls == [("PUT", "/projects/o%2Fr/merge_requests/7", {"description": "b", "state_event": "close"})]


def test_edit_pr_defaults_to_the_issue_call():
    """GitHub numbers pull requests like issues: the default is the issue call with the same arguments."""
    from fabrikant.hosting.github import GitHubProvider

    seen = {}

    class _Hub(GitHubProvider):
        def edit_issue(self, ref, number, **changes):
            seen.update(changes, number=number)

    _Hub().edit_pr("o/r", 3, state="closed", state_reason="not_planned")

    assert seen == {
        "number": 3,
        "title": None,
        "body": None,
        "state": "closed",
        "state_reason": "not_planned",
        "duplicate_issue_id": None,
    }


def test_gitlab_merge_request_commits_oldest_first_with_parents(monkeypatch):
    """GitLab lists the newest commit first and may leave out the parents; the commit itself names them."""
    from fabrikant.hosting.gitlab import GitLabProvider

    paths: list[str] = []

    def fake_request(self, method, path, payload=None, **kw):
        paths.append(path)
        if "/merge_requests/4/commits" in path:
            return [
                {"id": "b", "message": "second", "committed_date": "2026-12-01T10:00:00Z", "parent_ids": ["a"]},
                {"id": "a", "message": "first", "committed_date": "2026-12-01T09:00:00Z"},
            ]
        return {"id": "a", "message": "first", "parent_ids": ["root"], "committed_date": "2026-12-01T09:00:00Z"}

    monkeypatch.setattr(GitLabProvider, "_request", fake_request)

    commits = GitLabProvider().pr_commits("o/r", 4)

    assert [(c.sha, c.parents, c.message) for c in commits] == [("a", ["root"], "first"), ("b", ["a"], "second")]
    assert paths[-1] == "/projects/o%2Fr/repository/commits/a"


def test_gitlab_authenticated_login_and_note_order(monkeypatch):
    from fabrikant.hosting.gitlab import GitLabProvider

    paths: list[str] = []

    def fake_request(self, method, path, payload=None, **kw):
        paths.append(path)
        return {"username": "root"} if path == "/user" else []

    monkeypatch.setattr(GitLabProvider, "_request", fake_request)
    gitlab = GitLabProvider()

    assert gitlab.authenticated_login() == "root"
    gitlab.list_pr_comments("o/r", 4)
    gitlab.list_comments("o/r", 4)
    assert all("order_by=created_at&sort=asc" in p for p in paths[1:])  # the port promises the oldest first


def test_port_defaults_for_commits():
    # pr_commits is optional on the port: a minimal BaseProvider keeps the documented gap.
    with pytest.raises(HostingNotSupported):
        _MinimalProvider().pr_commits("o/r", 1)


def test_github_commit_parents(monkeypatch):
    from fabrikant.hosting.github import GitHubProvider

    seen: list[tuple[str, str]] = []

    def fake_api(self, method, path, payload=None):
        seen.append((method, path))
        return {"sha": "new", "parents": [{"sha": "old"}, {"sha": "base"}]}

    monkeypatch.setattr(GitHubProvider, "_api", fake_api)

    assert GitHubProvider().commit_parents("o/r", "new") == ["old", "base"]
    assert seen == [("GET", "/repos/o/r/commits/new")]


def test_gitlab_commit_parents(monkeypatch):
    from fabrikant.hosting.gitlab import GitLabProvider

    seen: list[str] = []

    def fake_request(self, method, path, payload=None, **kw):
        seen.append(path)
        return {"id": "new", "parent_ids": ["old", "base"]}

    monkeypatch.setattr(GitLabProvider, "_request", fake_request)

    assert GitLabProvider().commit_parents("o/r", "new") == ["old", "base"]
    assert seen == ["/projects/o%2Fr/repository/commits/new"]


def test_subprocess_env_hands_the_provider_selection_on(monkeypatch):
    from fabrikant.hosting import subprocess_env

    monkeypatch.delenv(gitlab_mod.GITLAB_HOST_ENV, raising=False)
    spec = {"hosting": "gitlab", "gitlab_host": "gl.example", "gitlab_base_url": " ", "github": "o/r"}

    assert subprocess_env(spec) == {"FABRIKANT_HOSTING": "gitlab", "FABRIKANT_GITLAB_HOST": "gl.example"}
    assert subprocess_env({"hosting": "gitlab"}) == {
        "FABRIKANT_HOSTING": "gitlab",
        "FABRIKANT_GITLAB_HOST": "gitlab.com",
    }
    assert subprocess_env({"hosting": "gitlab", "gitlab_base_url": "http://127.0.0.1:8929/api/v4"}) == {
        "FABRIKANT_HOSTING": "gitlab",
        "FABRIKANT_GITLAB_HOST": "127.0.0.1:8929",
        "FABRIKANT_GITLAB_BASE_URL": "http://127.0.0.1:8929/api/v4",
    }
    assert subprocess_env(
        {"hosting": "gitlab", "gitlab_host": "gl.example", "gitlab_base_url": "http://127.0.0.1:8929/api/v4"}
    ) == {
        "FABRIKANT_HOSTING": "gitlab",
        "FABRIKANT_GITLAB_HOST": "gl.example",
        "FABRIKANT_GITLAB_BASE_URL": "http://127.0.0.1:8929/api/v4",
    }
    assert subprocess_env({"hosting": "gitlab", "github": "https://gitlab.example.org/o/r"}) == {
        "FABRIKANT_HOSTING": "gitlab",
        "FABRIKANT_GITLAB_HOST": "gitlab.example.org",
    }
    assert subprocess_env({}) == {}


@pytest.mark.parametrize(
    ("base_url", "github", "host"),
    [
        ("http://gitlab.example.org/api/v4", "g/r", "gitlab.example.org"),
        ("https://example.org/gitlab/api/v4", "g/r", "example.org"),
        ("https://gitlab.example.org:8443/api/v4", "git@gitlab.example.org:g/r.git", "gitlab.example.org:8443"),
    ],
)
def test_subprocess_env_takes_the_host_from_the_base_url(monkeypatch, base_url, github, host):
    """A step holding the project's token must not be told another host than the one the API calls use."""
    from fabrikant.hosting import subprocess_env

    monkeypatch.setenv(gitlab_mod.GITLAB_HOST_ENV, "other.example")
    env = subprocess_env({"hosting": "gitlab", "gitlab_base_url": base_url, "github": github})
    assert env["FABRIKANT_GITLAB_HOST"] == host


def test_subprocess_env_exports_host_inferred_from_the_github_url(monkeypatch):
    from fabrikant.hosting import subprocess_env

    monkeypatch.delenv(gitlab_mod.GITLAB_HOST_ENV, raising=False)
    assert subprocess_env({"github": "https://gitlab.example.org:8443/o/r"}) == {
        "FABRIKANT_HOSTING": "gitlab",
        "FABRIKANT_GITLAB_HOST": "gitlab.example.org:8443",
    }
    assert subprocess_env({"github": "git@gitlab.example.org:o/r.git"}) == {
        "FABRIKANT_HOSTING": "gitlab",
        "FABRIKANT_GITLAB_HOST": "gitlab.example.org",
    }
    assert subprocess_env({"github": "https://github.com/o/r"}) == {}
    assert subprocess_env({"github": "o/r"}) == {}


@pytest.mark.parametrize(
    ("spec", "server"),
    [
        ({"github": "https://gitlab.example.org/o/r"}, "https://gitlab.example.org/api/v4"),
        ({"hosting": "gitlab", "github": "https://gitlab.example.org/o/r"}, "https://gitlab.example.org/api/v4"),
        ({"hosting": "gitlab", "gitlab_host": "gl.example"}, "https://gl.example/api/v4"),
        (
            {"hosting": "gitlab", "gitlab_host": "gl.example", "gitlab_base_url": "http://127.0.0.1:8929/api/v4"},
            "http://127.0.0.1:8929/api/v4",
        ),
        ({"github": "https://gitlab.example.org:8443/o/r"}, "https://gitlab.example.org:8443/api/v4"),
        (
            {"hosting": "gitlab", "github": "https://gitlab.example.org:8443/o/r"},
            "https://gitlab.example.org:8443/api/v4",
        ),
    ],
)
def test_subprocess_env_and_provider_use_the_same_server(monkeypatch, spec, server):
    import io

    from fabrikant.hosting import subprocess_env

    monkeypatch.delenv(gitlab_mod.GITLAB_HOST_ENV, raising=False)
    monkeypatch.delenv(gitlab_mod.TOKEN_ENV, raising=False)
    for key in gitlab_mod.GITLAB_ROLE_TOKEN_ENV.values():
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "provider-selection-token")
    env = subprocess_env(spec)
    env_server = env.get("FABRIKANT_GITLAB_BASE_URL") or f"https://{env['FABRIKANT_GITLAB_HOST']}/api/v4"
    assert env_server == server

    seen: list[str] = []

    def fake_urlopen(req, timeout):
        seen.append(req.full_url)
        return io.BytesIO(b'{"default_branch": "main"}')

    monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", fake_urlopen)
    provider = get_provider("o/n", spec=spec)
    assert isinstance(provider, GitLabProvider)
    assert provider.default_branch("o/n") == "main"
    assert seen == [f"{env_server}/projects/o%2Fn"]


def test_url_credentials_never_reach_host_provider_or_error(monkeypatch):
    from fabrikant.hosting import repo_host, subprocess_env

    monkeypatch.delenv(gitlab_mod.GITLAB_HOST_ENV, raising=False)
    username, password = "alice", "super-secret-pass"
    url = f"https://{username}:{password}@gitlab.example.org/group/project"
    spec = {"github": url}

    env = subprocess_env(spec)
    assert env == {"FABRIKANT_HOSTING": "gitlab", "FABRIKANT_GITLAB_HOST": "gitlab.example.org"}
    assert repo_host(url) == "gitlab.example.org"
    provider = get_provider("o/n", spec=spec)
    assert isinstance(provider, GitLabProvider)
    assert provider._host == "gitlab.example.org"
    assert provider._base == "https://gitlab.example.org/api/v4"
    assert provider.parse_repo(url).host == "gitlab.example.org"
    with pytest.raises(HostingConfigError) as exc:
        provider.parse_repo(f"https://{username}:{password}@gitlab.example.org/onlyowner")
    for rendered in (str(env), provider._host, provider._base, str(exc.value)):
        assert username not in rendered and password not in rendered


def test_subprocess_env_never_exports_url_credentials(monkeypatch):
    from fabrikant.hosting import subprocess_env

    monkeypatch.delenv(gitlab_mod.GITLAB_HOST_ENV, raising=False)
    env = subprocess_env({"github": "https://user:super-secret-pass@gitlab.example.org/o/r"})

    assert env == {"FABRIKANT_HOSTING": "gitlab", "FABRIKANT_GITLAB_HOST": "gitlab.example.org"}
    assert "user" not in str(env) and "super-secret-pass" not in str(env)


# --------------------------------------------------------------------------- a branch from a commit, deleting one


def _http_error(code: int):
    import http.client
    import urllib.error

    return urllib.error.HTTPError("u", code, "x", http.client.HTTPMessage(), None)


def test_github_commit_files_bases_a_new_branch_on_start_sha(monkeypatch):
    calls: list[tuple[str, str, dict | None]] = []

    def api(self, method, path, payload=None):
        calls.append((method, path, payload))
        if method == "GET" and "/git/ref/heads/" in path:
            raise _http_error(404)  # the new branch does not exist yet
        if path.endswith(f"/git/commits/{'s' * 40}"):
            return {"tree": {"sha": "t0"}}
        return {"sha": "new" if path.endswith("/git/commits") else "x"}

    monkeypatch.setattr(GitHubProvider, "_api", api)
    sha = GitHubProvider().commit_files(
        "o/n",
        "fabrikant/spec-change/dr_1",
        "m",
        [{"path": "a", "content": "1"}],
        start_branch="main",
        start_sha="s" * 40,
    )
    assert sha == "new"
    assert [p for m, p, _ in calls if m == "GET" and "/git/ref/heads/" in p] == [
        "/repos/o/n/git/ref/heads/fabrikant/spec-change/dr_1"  # never the head of main: the commit is the base
    ]
    commit = next(body for m, p, body in calls if m == "POST" and p.endswith("/git/commits"))
    assert commit is not None and commit["parents"] == ["s" * 40]
    assert ("POST", "/repos/o/n/git/refs", {"ref": "refs/heads/fabrikant/spec-change/dr_1", "sha": "new"}) in calls


def test_github_delete_branch_ignores_a_branch_that_is_gone(monkeypatch):
    calls = []
    monkeypatch.setattr(GitHubProvider, "_api", lambda self, method, path, payload=None: calls.append((method, path)))
    GitHubProvider().delete_branch("o/n", "fabrikant/spec-change/dr_1")
    assert calls == [("DELETE", "/repos/o/n/git/refs/heads/fabrikant/spec-change/dr_1")]

    monkeypatch.setattr(GitHubProvider, "_api", lambda *a, **k: (_ for _ in ()).throw(_http_error(422)))
    GitHubProvider().delete_branch("o/n", "b")
    monkeypatch.setattr(GitHubProvider, "_api", lambda *a, **k: (_ for _ in ()).throw(_http_error(500)))
    with pytest.raises(Exception, match="500|x"):
        GitHubProvider().delete_branch("o/n", "b")


def test_gitlab_commit_files_updates_existing_and_creates_new_path(monkeypatch):
    """A target-repo spec change rewrites an existing spec: GitLab requires ``update``, not ``create``."""
    calls: list[tuple[str, str, dict | None]] = []

    def request(self_, method, path, payload=None, *, raw=False):
        calls.append((method, path, payload))
        if method == "GET":
            if path.startswith("/projects/o%2Fn/repository/files/docs%2Fspec.yaml?ref=s1"):
                return {"file_path": "docs/spec.yaml"}
            raise _http_error(404)
        return {"id": "abc"}

    monkeypatch.setattr(GitLabProvider, "_request", request)
    sha = GitLabProvider().commit_files(
        "o/n",
        "fabrikant/spec-change/dr_1",
        "m",
        [
            {"path": "docs/spec.yaml", "content": "new"},
            {"path": "docs/new.yaml", "content": "new"},
            {"path": "old.txt", "deleted": True},
        ],
        start_branch="main",
        start_sha="s1",
    )
    assert sha == "abc"
    assert [path for method, path, _ in calls if method == "GET"] == [
        "/projects/o%2Fn/repository/files/docs%2Fspec.yaml?ref=s1",
        "/projects/o%2Fn/repository/files/docs%2Fnew.yaml?ref=s1",
    ]
    payload = calls[-1][2]
    assert payload is not None
    assert payload["actions"] == [
        {"action": "update", "file_path": "docs/spec.yaml", "content": "new"},
        {"action": "create", "file_path": "docs/new.yaml", "content": "new"},
        {"action": "delete", "file_path": "old.txt"},
    ]


def test_gitlab_commit_files_lookup_uses_start_branch_or_branch_as_revision(monkeypatch):
    paths: list[str] = []

    def request(self_, method, path, payload=None, *, raw=False):
        if method == "GET":
            paths.append(path)
            raise _http_error(404)
        return {"id": "abc"}

    monkeypatch.setattr(GitLabProvider, "_request", request)
    GitLabProvider().commit_files("o/n", "b", "m", [{"path": "a", "content": "1"}], start_branch="main")
    GitLabProvider().commit_files("o/n", "b2", "m", [{"path": "a", "content": "1"}])
    assert [p.split("?", 1)[1] for p in paths] == ["ref=main", "ref=b2"]


def test_gitlab_commit_files_lookup_error_propagates(monkeypatch):
    monkeypatch.setattr(
        GitLabProvider, "_file_exists", lambda self_, ref, path, revision: (_ for _ in ()).throw(_http_error(500))
    )
    with pytest.raises(Exception, match="500|x"):
        GitLabProvider().commit_files("o/n", "b", "m", [{"path": "a", "content": "1"}])


def test_gitlab_file_exists_only_swallows_404(monkeypatch):
    monkeypatch.setattr(GitLabProvider, "_request", lambda *a, **k: {"file_path": "a"})
    assert GitLabProvider()._file_exists("o/n", "dir/a.py", "s1") is True
    monkeypatch.setattr(GitLabProvider, "_request", lambda *a, **k: (_ for _ in ()).throw(_http_error(404)))
    assert GitLabProvider()._file_exists("o/n", "dir/a.py", "s1") is False
    monkeypatch.setattr(GitLabProvider, "_request", lambda *a, **k: (_ for _ in ()).throw(_http_error(500)))
    with pytest.raises(Exception, match="500|x"):
        GitLabProvider()._file_exists("o/n", "dir/a.py", "s1")


def test_gitlab_commit_files_start_sha_and_delete_branch(monkeypatch):
    rec = _Recorder({"/repository/commits": {"id": "abc"}})
    _install(monkeypatch, rec)
    GitLabProvider().commit_files("o/n", "b", "m", [{"path": "a", "content": "1"}], start_branch="main", start_sha="s1")
    payload = next(body for method, _, body in rec.calls if method == "POST")
    assert payload is not None and payload["start_sha"] == "s1" and "start_branch" not in payload

    GitLabProvider().delete_branch("o/n", "fabrikant/spec-change/dr_1")
    assert rec.calls[-1][:2] == ("DELETE", "/projects/o%2Fn/repository/branches/fabrikant%2Fspec-change%2Fdr_1")

    def gone(self_, method, path, payload=None, *, raw=False):
        raise _http_error(404)

    monkeypatch.setattr(GitLabProvider, "_request", gone)
    GitLabProvider().delete_branch("o/n", "b")


def test_port_default_has_no_delete_branch():
    from fabrikant.hosting.base import Provider

    with pytest.raises(HostingNotSupported):
        Provider.delete_branch(GitHubProvider(), "o/n", "b")  # the port's default, not GitHub's


# --------------------------------------------------------------------------- required checks (pr_merge, #451)


def _rollup_answer(*contexts, oid="abc", base=None, review_decision=None, review_threads=None):
    commit = {"oid": oid, "statusCheckRollup": {"contexts": {"nodes": list(contexts)}}}
    pr = {"commits": {"nodes": [{"commit": commit}]}}
    if base is not None:
        pr["baseRefName"] = base
    if review_decision is not None:
        pr["reviewDecision"] = review_decision
    if review_threads is not None:
        pr["reviewThreads"] = review_threads
    return {"data": {"repository": {"pullRequest": pr}}}


def _check_run(name, status="COMPLETED", conclusion: str | None = "SUCCESS", required=True):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "isRequired": required}


def _status_context(context, state, required=True):
    return {"__typename": "StatusContext", "context": context, "state": state, "isRequired": required}


class TestGitHubRequiredChecks:
    def _ask(self, monkeypatch, answer):
        seen = []

        def api(method, url, token, payload=None, accept=None):
            seen.append(payload)
            return answer

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        return GitHubProvider().required_checks("o/r", 7), seen

    def test_failed_and_pending_required_checks(self, monkeypatch):
        checks, seen = self._ask(
            monkeypatch,
            _rollup_answer(
                _check_run("lint"),
                _check_run("test", conclusion="FAILURE"),
                _check_run("e2e", conclusion="TIMED_OUT"),
                _check_run("build", status="IN_PROGRESS", conclusion=None),
                _check_run("superseded", conclusion="CANCELLED"),  # a concurrency group cancels the older run
                _check_run("optional", conclusion="FAILURE", required=False),
                _status_context("ci/legacy", "ERROR"),
                _status_context("ci/deploy", "PENDING"),
            ),
        )
        assert checks == RequiredChecks(
            head_sha="abc",
            passed=("lint",),
            neutral=("superseded",),
            failed=("ci/legacy", "e2e", "test"),
            pending=("build", "ci/deploy"),
        )
        (payload,) = seen
        assert payload["variables"] == {"owner": "o", "name": "r", "number": 7}
        assert "isRequired(pullRequestNumber: $number)" in payload["query"]

    def test_a_rerun_check_is_pending_not_failed(self, monkeypatch):
        checks, _ = self._ask(
            monkeypatch,
            _rollup_answer(
                _check_run("test", conclusion="FAILURE"), _check_run("test", status="QUEUED", conclusion=None)
            ),
        )
        assert checks.failed == () and checks.pending == ("test",) and checks.passed == ()

    def test_a_rerun_red_after_a_pending_run_is_red(self, monkeypatch):
        checks, _ = self._ask(
            monkeypatch,
            _rollup_answer(
                _check_run("test", status="IN_PROGRESS", conclusion=None),
                _check_run("test", conclusion="FAILURE"),
            ),
        )
        assert checks.passed == () and checks.failed == ("test",) and checks.pending == ()

    def test_a_queued_rerun_without_a_timestamp_wins_regardless_of_order(self, monkeypatch):
        red = _check_run("test", conclusion="FAILURE")
        red["startedAt"] = "2026-01-01T00:00:00Z"
        queued = _check_run("test", status="QUEUED", conclusion=None)
        assert queued.get("startedAt") is None and queued.get("completedAt") is None
        for contexts in ((queued, red), (red, queued)):
            checks, _ = self._ask(monkeypatch, _rollup_answer(*contexts))
            assert checks.passed == () and checks.failed == () and checks.pending == ("test",)

    def test_neutral_conclusions_are_not_green(self, monkeypatch):
        checks, _ = self._ask(
            monkeypatch,
            _rollup_answer(
                _check_run("ok", conclusion="SUCCESS"),
                *(_check_run(n, conclusion=n.upper()) for n in ("cancelled", "skipped", "neutral", "stale")),
            ),
        )
        assert checks.passed == ("ok",)
        assert checks.neutral == ("cancelled", "neutral", "skipped", "stale")
        assert checks.failed == () and checks.pending == ()
        assert checks.check_states()["cancelled"] == "neutral"

    def test_no_checks_yet(self, monkeypatch):
        checks, _ = self._ask(monkeypatch, {"data": {"repository": {"pullRequest": {"commits": {"nodes": []}}}}})
        assert checks == RequiredChecks(head_sha="")

    def test_missing_is_what_protection_requires_but_the_head_lacks(self, monkeypatch):
        """Right after an update-branch the head has no runs at all (or only some): the required contexts of
        the base branch (rulesets + classic protection) with no context on the head are `missing`."""
        seen = []

        def api(method, url, token, payload=None, accept=None):
            seen.append((method, url))
            if url.endswith("/graphql"):
                return _rollup_answer(
                    _check_run("lint"),
                    _check_run("e2e", status="IN_PROGRESS", conclusion=None),
                    "junk-node",
                    {"__typename": "CheckRun", "name": "", "status": "COMPLETED", "conclusion": "SUCCESS"},
                    base="main",
                )
            if "/rules/branches/" in url:
                return [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "test"}, {"context": "lint"}]},
                    },
                    {"type": "pull_request", "parameters": {"required_approving_review_count": 1}},
                    "not-a-rule",
                    {"type": "status_checks", "parameters": {"checks": [{"context": "build"}]}},
                    {"type": "required_status_checks", "parameters": [{"context": "e2e"}]},
                    {"type": "required_status_checks", "required_status_checks": ["docs", 42, ""]},
                ]
            if url.endswith("/branches/main/protection"):
                return {
                    "required_status_checks": {
                        "strict": True,
                        "contexts": ["test", ""],
                        "checks": [{"context": "deploy"}, {"context": ""}, "junk"],
                    }
                }
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        checks = GitHubProvider().required_checks("o/r", 7)
        assert checks == RequiredChecks(
            head_sha="abc",
            passed=("lint",),
            pending=("e2e",),
            missing=("build", "deploy", "docs", "test"),
            requires_conversation_resolution=False,
        )
        assert [url for _, url in seen] == [
            "https://api.github.com/graphql",
            "https://api.github.com/repos/o/r/rules/branches/main",
            "https://api.github.com/repos/o/r/branches/main/protection",
        ]

    def test_configured_required_checks_are_cached_for_the_provider(self, monkeypatch):
        """Polling `required_checks` (a checks wait reads it every few seconds) re-reads the rollup,
        but the base branch's configured contexts — rules and classic protection — only once per
        provider (a step builds one provider): no two extra REST requests per poll."""
        seen = []

        def api(method, url, token, payload=None, accept=None):
            seen.append(url)
            if url.endswith("/graphql"):
                return _rollup_answer(_check_run("lint"), base="main")
            if "/rules/branches/" in url:
                return [
                    {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "test"}]}}
                ]
            if url.endswith("/branches/main/protection"):
                return {"required_status_checks": {"strict": True, "contexts": ["deploy"], "checks": []}}
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        provider = GitHubProvider()
        first = provider.required_checks("o/r", 7)
        second = provider.required_checks("o/r", 7)
        assert (
            first
            == second
            == RequiredChecks(
                head_sha="abc", passed=("lint",), missing=("deploy", "test"), requires_conversation_resolution=False
            )
        )
        assert seen.count("https://api.github.com/graphql") == 2  # the rollup is re-read every poll
        assert seen.count("https://api.github.com/repos/o/r/rules/branches/main") == 1
        assert seen.count("https://api.github.com/repos/o/r/branches/main/protection") == 1

    @pytest.mark.parametrize("status", [429, 500])
    def test_transient_config_failure_is_not_cached(self, monkeypatch, status):
        """A transient HTTP status (429/5xx) on a config read contributes nothing that poll, but must
        not pin the incomplete set for the whole wait: the next poll re-reads the config and picks
        up the resolved names."""
        seen = []

        def api(method, url, token, payload=None, accept=None):
            seen.append(url)
            if url.endswith("/graphql"):
                return _rollup_answer(_check_run("lint"), base="main")
            if "/rules/branches/" in url:
                if seen.count(url) == 1:
                    raise _http_error(status)
                return [
                    {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "test"}]}}
                ]
            if url.endswith("/branches/main/protection"):
                return {"required_status_checks": {"strict": True, "contexts": ["deploy"], "checks": []}}
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        provider = GitHubProvider()
        first = provider.required_checks("o/r", 7)
        second = provider.required_checks("o/r", 7)
        assert first == RequiredChecks(
            head_sha="abc", passed=("lint",), missing=("deploy",), requires_conversation_resolution=None
        )  # rules failed transiently
        assert second == RequiredChecks(
            head_sha="abc", passed=("lint",), missing=("deploy", "test"), requires_conversation_resolution=False
        )
        assert seen.count("https://api.github.com/repos/o/r/rules/branches/main") == 2  # re-read, not pinned

    def test_hosting_error_config_failure_is_not_cached(self, monkeypatch):
        """A :class:`HostingError` on a config read is likewise transient for caching purposes:
        the incomplete union is returned that poll but the next poll retries the reads."""

        seen = []

        def api(method, url, token, payload=None, accept=None):
            seen.append(url)
            if url.endswith("/graphql"):
                return _rollup_answer(_check_run("lint"), base="main")
            if "/rules/branches/" in url:
                return [
                    {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "test"}]}}
                ]
            if url.endswith("/branches/main/protection"):
                if seen.count(url) == 1:
                    raise HostingError("boom")
                return {"required_status_checks": {"strict": True, "contexts": ["deploy"], "checks": []}}
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        provider = GitHubProvider()
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc", passed=("lint",), missing=("test",), requires_conversation_resolution=None
        )
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc", passed=("lint",), missing=("deploy", "test"), requires_conversation_resolution=False
        )

    def test_permanent_config_failure_is_cached(self, monkeypatch):
        """A credential rejection (403) and "no protection" (404) are permanent for the step:
        they contribute nothing and are cached, so polling does not re-issue the config reads."""
        seen = []

        def api(method, url, token, payload=None, accept=None):
            seen.append(url)
            if url.endswith("/graphql"):
                return _rollup_answer(_check_run("lint"), base="main")
            if "/rules/branches/" in url:
                raise _http_error(403)
            if url.endswith("/branches/main/protection"):
                raise _http_error(404)
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        provider = GitHubProvider()
        assert provider.required_checks("o/r", 7) == RequiredChecks(head_sha="abc", passed=("lint",))
        assert provider.required_checks("o/r", 7) == RequiredChecks(head_sha="abc", passed=("lint",))
        assert seen.count("https://api.github.com/graphql") == 2
        assert seen.count("https://api.github.com/repos/o/r/rules/branches/main") == 1
        assert seen.count("https://api.github.com/repos/o/r/branches/main/protection") == 1

    def test_missing_survives_unreadable_config_sources(self, monkeypatch):
        """Classic protection 404 (none configured) and an unreadable rules list contribute nothing;
        the rollup still reads, with `missing` empty (the caller falls back to `mergeable_state`)."""

        def api(method, url, token, payload=None, accept=None):
            if url.endswith("/graphql"):
                return _rollup_answer(_check_run("lint"), base="main")
            if "/rules/branches/" in url:
                raise _http_error(403)
            if url.endswith("/branches/main/protection"):
                raise _http_error(404)
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        assert GitHubProvider().required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc", passed=("lint",), requires_conversation_resolution=None
        )

    def test_missing_from_malformed_config_payloads(self, monkeypatch):
        """A shape-changed config answer (error dict instead of a list, no required_status_checks) yields
        no names instead of crashing the rollup read."""

        def api(method, url, token, payload=None, accept=None):
            if url.endswith("/graphql"):
                return _rollup_answer(_check_run("lint"), base="main")
            if "/rules/branches/" in url:
                return {"message": "unexpected"}
            if url.endswith("/branches/main/protection"):
                return {"required_status_checks": None}
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        assert GitHubProvider().required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc", passed=("lint",), requires_conversation_resolution=False
        )

    def test_graphql_error_is_a_host_error(self, monkeypatch):
        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", lambda *a, **k: {"errors": [{"message": "nope"}]})
        with pytest.raises(HostingError, match="nope"):
            GitHubProvider().required_checks("o/r", 7)

    def test_not_supported_by_default(self):
        with pytest.raises(HostingNotSupported, match="required_checks"):
            GitLabProvider(host="gitlab.example").required_checks("g/p", 1)


class TestGitHubRequiredSignals:
    """Structured review signals read with the required checks of the head (issue #705)."""

    def _provider(self, monkeypatch, answer, *, rules, protection):
        def api(method, url, token, payload=None, accept=None):
            if url.endswith("/graphql"):
                return answer
            if "/rules/branches/" in url:
                return rules
            if url.endswith("/branches/main/protection"):
                if isinstance(protection, Exception):
                    raise protection
                return protection
            raise AssertionError(url)

        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", api)
        return GitHubProvider()

    def test_review_decision_unresolved_threads_and_protection_resolution(self, monkeypatch):
        answer = _rollup_answer(
            _check_run("test", conclusion="SUCCESS"),
            oid="abc",
            base="main",
            review_decision="changes_requested",
            review_threads={"nodes": [{"isResolved": False}, {"isResolved": True}, {"isResolved": False}]},
        )
        provider = self._provider(
            monkeypatch,
            answer,
            rules=[],
            protection={
                "required_status_checks": {"contexts": ["test"]},
                "required_conversation_resolution": {"enabled": True},
            },
        )
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc",
            passed=("test",),
            review_decision="CHANGES_REQUESTED",
            unresolved_threads=2,
            requires_conversation_resolution=True,
        )

    def test_ruleset_review_thread_resolution_and_total_count_fallback(self, monkeypatch):
        answer = _rollup_answer(
            oid="abc",
            base="main",
            review_decision="REVIEW_REQUIRED",
            review_threads={"totalCount": 2},
        )
        rules = [
            {"type": "pull_request", "parameters": {"required_review_thread_resolution": True}},
            {"type": "required_review_thread_resolution"},
        ]
        provider = self._provider(monkeypatch, answer, rules=rules, protection=HostingNotSupported("no protection"))
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc",
            review_decision="REVIEW_REQUIRED",
            unresolved_threads=2,
            requires_conversation_resolution=True,
        )

    def test_no_review_signals_default_to_unknown(self, monkeypatch):
        provider = self._provider(
            monkeypatch,
            _rollup_answer(oid="abc", base="main"),
            rules={"message": "unexpected"},
            protection={"required_conversation_resolution": {"enabled": False}},
        )
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc", requires_conversation_resolution=False
        )

    def test_unreadable_classic_protection_leaves_resolution_unknown(self, monkeypatch):
        from fabrikant.hosting import HostingRefused

        provider = self._provider(
            monkeypatch,
            _rollup_answer(
                _check_run("test", conclusion="SUCCESS"),
                oid="abc",
                base="main",
                review_decision="APPROVED",
                review_threads={"nodes": [{"isResolved": False}, {"isResolved": False}]},
            ),
            rules=[],
            protection=HostingRefused(403, "Forbidden"),
        )
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc",
            passed=("test",),
            review_decision="APPROVED",
            unresolved_threads=2,
            requires_conversation_resolution=None,
        )

    def test_missing_classic_protection_with_readable_rules_is_known_not_required(self, monkeypatch):
        import urllib.error
        from email.message import Message

        provider = self._provider(
            monkeypatch,
            _rollup_answer(oid="abc", base="main"),
            rules=[],
            protection=urllib.error.HTTPError("https://api.github.com/x", 404, "Not Found", Message(), None),
        )
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc", requires_conversation_resolution=False
        )

    def test_boolean_protection_flag_requires_resolution(self, monkeypatch):
        answer = _rollup_answer(
            _check_run("test", conclusion="SUCCESS"),
            oid="abc",
            base="main",
            review_threads={"nodes": [{"isResolved": False}]},
        )
        provider = self._provider(
            monkeypatch,
            answer,
            rules=[],
            protection={"required_conversation_resolution": True},
        )
        assert provider.required_checks("o/r", 7) == RequiredChecks(
            head_sha="abc", passed=("test",), unresolved_threads=1, requires_conversation_resolution=True
        )


class TestGitHubQueryConstants:
    """Every module-level GraphQL document must be a balanced document (#815).

    An unbalanced document is rejected by the host with a parse error; since the
    pr_merge wait treats a failed checks read as a host error, one bad constant
    fails every merge wait until the deadline. The brace scan is dependency-free
    and catches exactly this bug class — the required-checks query shipped
    unbalanced from introduction and only broke at runtime. Documents are found
    by their content (query/mutation/subscription or a bare selection set), not
    by a name suffix, so a constant named like anything else is still scanned."""

    _GRAPHQL_STARTS = ("query", "mutation", "subscription")

    @staticmethod
    def _module_graphql_documents(module) -> dict[str, str]:
        """Every module-level string assignment that looks like a GraphQL document."""
        documents: dict[str, str] = {}
        for name in sorted(vars(module)):
            value = getattr(module, name)
            if not isinstance(value, str):
                continue
            stripped = value.lstrip()
            if stripped.startswith(TestGitHubQueryConstants._GRAPHQL_STARTS) or stripped.startswith("{"):
                documents[name] = value
        return documents

    def test_query_constants_have_balanced_braces(self):
        documents = self._module_graphql_documents(github_mod)
        assert "_REQUIRED_CHECKS_QUERY" in documents, "the scan lost its target — no required-checks query found"
        for name, document in documents.items():
            depth = 0
            for char in document:
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    assert depth >= 0, f"{name}: a closing brace appears before its opener"
            assert depth == 0, f"{name}: unbalanced braces — the host rejects the document with a parse error"

    def test_scan_finds_every_document_including_mutations(self):
        documents = self._module_graphql_documents(github_mod)
        assert "_ENQUEUE_MUTATION" in documents, "the enqueue mutation must be scanned too"
        assert len(documents) >= 5, f"expected all GraphQL constants of the module, found {sorted(documents)}"


def test_a_rerun_is_ordered_by_host_timestamp_when_reported():
    from fabrikant.hosting.github import _required_checks_from

    pr = _rollup_answer(
        _check_run("test", status="IN_PROGRESS", conclusion=None),
        _check_run("test", conclusion="FAILURE"),
    )["data"]["repository"]["pullRequest"]
    nodes = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]
    nodes[0]["startedAt"] = "2026-01-02T00:00:00Z"  # pending re-run is newer than the red run
    nodes[1]["startedAt"] = "2026-01-01T00:00:00Z"
    checks = _required_checks_from(pr)
    assert checks.passed == () and checks.failed == () and checks.pending == ("test",)
    nodes[0]["startedAt"] = "2026-01-01T00:00:00Z"
    nodes[1]["startedAt"] = "2026-01-02T00:00:00Z"
    checks = _required_checks_from(pr)
    assert checks.pending == () and checks.failed == ("test",) and checks.passed == ()


@pytest.mark.parametrize(
    ("ref", "host"),
    [
        ("https://user:pass-word@gitlab.example.org:8443/g/p", "gitlab.example.org:8443"),
        ("http://[2001:db8::1]:8080/g/p", "[2001:db8::1]:8080"),
        ("http://user@[2001:db8::1]/g/p", "[2001:db8::1]"),
        ("https://gitlab.example.org:443/g/p", "gitlab.example.org"),
        ("http://gitlab.example.org:80/g/p", "gitlab.example.org"),
        ("ssh://git@gitlab.example.org:2222/g/p", "gitlab.example.org"),
        ("ssh://git@gitlab.example.org/g/p", "gitlab.example.org"),
        ("file:///tmp/repo", None),
        ("/tmp/repo", None),
        ("g/p", None),
    ],
)
def test_repo_host_keeps_the_address_and_drops_credentials(ref, host):
    assert hosting_base.repo_host(ref) == host


@pytest.mark.parametrize(
    "ref",
    [
        "https://gitlab.example.org:port/g/p",
        "https://bot:pa/ss@gitlab.example.org/g/p",
        "https://[::1/g/p",
    ],
)
def test_repo_host_rejects_unreadable_host_without_the_url(ref):
    with pytest.raises(HostingConfigError) as exc:
        hosting_base.repo_host(ref)
    rendered = str(exc.value)
    assert ref not in rendered and "pa/ss" not in rendered and "/g/p" not in rendered


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.example.org:port/g/p",
        "https://bot:pa/ss@gitlab.example.org/g/p",
    ],
)
def test_unreadable_github_url_sends_no_request(monkeypatch, url):
    monkeypatch.delenv(gitlab_mod.GITLAB_HOST_ENV, raising=False)
    monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "provider-selection-token")
    for key in gitlab_mod.GITLAB_ROLE_TOKEN_ENV.values():
        monkeypatch.delenv(key, raising=False)

    def no_request(req, timeout):
        pytest.fail("no request may be sent for an unreadable host")

    monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", no_request)
    spec = {"hosting": "gitlab", "github": url}
    with pytest.raises(HostingConfigError):
        get_provider("g/p", spec=spec).default_branch("g/p")


def test_ssh_github_url_names_the_host_and_sends_only_there(monkeypatch):
    import io

    monkeypatch.delenv(gitlab_mod.GITLAB_HOST_ENV, raising=False)
    monkeypatch.setenv(gitlab_mod.TOKEN_ENV, "provider-selection-token")
    for key in gitlab_mod.GITLAB_ROLE_TOKEN_ENV.values():
        monkeypatch.delenv(key, raising=False)
    seen: list[str] = []

    def fake_urlopen(req, timeout):
        seen.append(req.full_url)
        return io.BytesIO(b'{"default_branch": "main"}')

    monkeypatch.setattr(gitlab_mod.httpsafe, "urlopen", fake_urlopen)
    provider = get_provider("g/p", spec={"hosting": "gitlab", "github": "ssh://git@gitlab.example.org/g/p"})
    assert isinstance(provider, GitLabProvider)
    assert provider.default_branch("g/p") == "main"
    assert seen == ["https://gitlab.example.org/api/v4/projects/g%2Fp"]


def test_github_ssh_address_on_the_https_port_is_github():
    url = "ssh://git@ssh.github.com:443/o/r.git"
    assert hosting_base.is_github_host(hosting_base.repo_host(url))
    ref = github_mod.GitHubProvider().parse_repo(url)
    assert (ref.host, ref.owner, ref.name) == ("github.com", "o", "r")


@pytest.mark.parametrize("password", ["sec/ret", "12/sec"])
def test_unreadable_host_error_carries_no_part_of_the_url(password):
    """Also not in the traceback: urlsplit's own error quotes the "port", here a part of the password."""
    with pytest.raises(hosting_base.HostingConfigError) as exc:
        hosting_base.repo_host(f"https://bot:{password}@gitlab.example.org/g/p")
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None or exc.value.__suppress_context__
    assert "sec" not in str(exc.value)


# --------------------------------------------------------------------------- issue author and provider login


def test_issue_author_read_from_github_and_gitlab_payloads():
    from fabrikant.hosting.github import _issue_from as gh_issue
    from fabrikant.hosting.gitlab import _issue_from as gl_issue

    assert gh_issue({"number": 1, "user": {"login": "alice"}}).author == "alice"
    assert gh_issue({"number": 1}).author == ""
    assert gl_issue({"iid": 2, "author": {"username": "bob"}}).author == "bob"
    assert gl_issue({"iid": 2}).author == ""


def test_same_login_normalizes_and_never_matches_unknown():
    from fabrikant.hosting import normalize_login, same_login

    assert same_login("app/Fab", "fab[bot]")
    assert same_login("app/Fab[bot]", "Fab[bot]")
    assert same_login("Alice", "alice")
    assert normalize_login("app/Fab") == normalize_login("fab[bot]") == "fab[bot]"
    # A user and an App bot with the same name are different accounts.
    assert normalize_login("fab") == "fab" and not same_login("fab", "fab[bot]")
    for first, second in (
        ("", ""),
        (" ", "app/"),
        ("[bot]", "[bot]"),
        ("app/", "app/"),
        ("", "alice"),
        ("alice", ""),
        ("alice", "bob"),
    ):
        assert not same_login(first, second)
    issue = Issue(1, "t", "", "open", [], "", author="fab[bot]")
    assert issue.is_authored_by("app/Fab") is True
    assert issue.is_authored_by("fab") is False
    assert Issue(1, "t", "", "open", [], "").is_authored_by("") is False


def test_github_issue_create_get_list_carry_author(monkeypatch):
    response = {"number": 3, "title": "t", "user": {"login": "alice"}}

    def fake_api(self, method, path, body=None):
        return [response] if "issues?" in path else response

    monkeypatch.setattr(GitHubProvider, "_api", fake_api)
    provider = GitHubProvider()
    assert provider.create_issue("o/r", "t").author == "alice"
    assert provider.get_issue("o/r", 3).author == "alice"
    assert [i.author for i in provider.list_issues("o/r")] == ["alice"]


def test_gitlab_issue_carries_author(monkeypatch):
    payload = {"iid": 3, "title": "t", "author": {"username": "bob"}}
    monkeypatch.setattr(
        GitLabProvider,
        "_request",
        lambda self, method, path, *a, **k: [payload] if "/issues?" in path else payload,
    )
    provider = GitLabProvider()
    assert provider.get_issue("o/r", 3).author == "bob"
    assert provider.create_issue("o/r", "t").author == "bob"
    assert [i.author for i in provider.list_issues("o/r")] == ["bob"]


def test_github_authenticated_login_with_user_token(monkeypatch):
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghp_user")
    seen: list[tuple[str, str]] = []

    def fake_api(self, method, path, payload=None):
        seen.append((method, path))
        return {"login": "alice"}

    monkeypatch.setattr(GitHubProvider, "_api", fake_api)
    assert GitHubProvider().authenticated_login() == "alice"
    assert seen == [("GET", "/user")]
    monkeypatch.setattr(GitHubProvider, "_api", lambda self, method, path, payload=None: None)
    assert GitHubProvider().authenticated_login() == ""


def test_github_authenticated_login_with_app_installation_token(monkeypatch, tmp_path):
    from fabrikant import ghapp, gitops

    for name in ("GITHUB_TOKEN", "FABRIKANT_ENV_FILE", "FABRIKANT_PROJECT_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / "fabrikant.env"
    env_file.write_text("GITHUB_TOKEN=ghs_install\n")
    monkeypatch.setattr(gitops, "token_env_file", lambda: env_file)
    key = tmp_path / "key.pem"
    key.write_text("key")
    monkeypatch.setenv("BUILDER_APP_ID", "1")
    monkeypatch.setenv("BUILDER_APP_KEY_FILE", str(key))
    monkeypatch.setenv("BUILDER_INSTALLATION_ID", "2")
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghs_install")
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key_path: "jwt")
    calls: list[tuple[str, str, str]] = []

    def fake_jwt_api(method, url, jwt, payload):
        calls.append((method, url, jwt))
        return {"slug": "fabrikant-builder"}

    monkeypatch.setattr(github_mod, "_app_jwt_api", fake_jwt_api)
    login = GitHubProvider().authenticated_login()
    assert login == "fabrikant-builder[bot]"
    assert calls == [("GET", "https://api.github.com/app", "jwt")]
    created = github_mod._issue_from({"number": 1, "user": {"login": login}})
    assert created.is_authored_by(login)


def test_github_authenticated_login_app_unknown_is_empty(monkeypatch, tmp_path):
    from fabrikant import ghapp, gitops

    for name in ("GITHUB_TOKEN", "FABRIKANT_ENV_FILE", "FABRIKANT_PROJECT_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghs_install")
    # unknown role -> unknown, never guessed
    assert GitHubProvider(role="other").authenticated_login() == ""
    # missing config -> unknown, never guessed (even with a matching refreshed token file)
    env_file = tmp_path / "fabrikant.env"
    env_file.write_text("GITHUB_TOKEN=ghs_install\n")
    monkeypatch.setattr(gitops, "token_env_file", lambda: env_file)
    for key in ("BUILDER_APP_ID", "BUILDER_APP_KEY_FILE", "BUILDER_INSTALLATION_ID"):
        monkeypatch.delenv(key, raising=False)
    assert GitHubProvider().authenticated_login() == ""
    # configured, but missing refreshed token file -> unknown even with the role's environment token
    key = tmp_path / "key.pem"
    key.write_text("key")
    monkeypatch.setenv("BUILDER_APP_ID", "1")
    monkeypatch.setenv("BUILDER_APP_KEY_FILE", str(key))
    monkeypatch.setenv("BUILDER_INSTALLATION_ID", "2")
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key_path: "jwt")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_install")
    monkeypatch.setattr(gitops, "token_env_file", lambda: tmp_path / "missing.env")
    assert GitHubProvider().authenticated_login() == ""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    # configured but the host refuses /app or reports no slug -> unknown
    monkeypatch.setattr(gitops, "token_env_file", lambda: env_file)
    monkeypatch.setattr(github_mod, "_app_jwt_api", lambda *a: {"slug": ""})
    assert GitHubProvider().authenticated_login() == ""
    monkeypatch.setattr(github_mod, "_app_jwt_api", lambda *a: _raise_runtime())
    assert GitHubProvider().authenticated_login() == ""


def _raise_runtime():
    raise RuntimeError("refused")


def test_github_app_login_unknown_when_token_not_from_configured_app(monkeypatch, tmp_path):
    """A project token file or an unrelated env token never borrows the configured App's login."""
    from fabrikant import ghapp, gitops

    key = tmp_path / "key.pem"
    key.write_text("key")
    monkeypatch.setenv("BUILDER_APP_ID", "1")
    monkeypatch.setenv("BUILDER_APP_KEY_FILE", str(key))
    monkeypatch.setenv("BUILDER_INSTALLATION_ID", "2")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("FABRIKANT_ENV_FILE", raising=False)
    monkeypatch.delenv("FABRIKANT_PROJECT_ENV_FILE", raising=False)

    calls = []
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key_path: "jwt")
    monkeypatch.setattr(github_mod, "_app_jwt_api", lambda *a: calls.append(a) or {"slug": "fab"})

    # project token file wins over the global file -> identity unknown
    monkeypatch.setattr(gitops, "token_env_file", lambda: tmp_path / "global.env")
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghs_project")
    with gitops.project_github({"github_env_file": str(tmp_path / "project.env")}):
        assert GitHubProvider().authenticated_login() == ""

    # unrelated env token while no configured App token file exists -> unknown
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_other")
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghs_other")
    assert GitHubProvider().authenticated_login() == ""

    # env token differs from the role's refreshed token file -> unknown
    env_file = tmp_path / "global.env"
    env_file.write_text("GITHUB_TOKEN=ghs_configured\n")
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghs_other")
    assert GitHubProvider().authenticated_login() == ""

    # token matches the role's refreshed token file -> the configured App's login
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghs_configured")
    assert GitHubProvider().authenticated_login() == "fab[bot]"
    assert len(calls) == 1


def test_github_authenticated_login_failures_are_unknown(monkeypatch, tmp_path):
    """Signing timeout and non-JSON / network answers all end as unknown, never an exception."""
    import subprocess

    from fabrikant import ghapp, gitops

    for name in ("GITHUB_TOKEN", "FABRIKANT_ENV_FILE", "FABRIKANT_PROJECT_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / "fabrikant.env"
    env_file.write_text("GITHUB_TOKEN=ghs_install\n")
    monkeypatch.setattr(gitops, "token_env_file", lambda: env_file)
    key = tmp_path / "key.pem"
    key.write_text("key")
    monkeypatch.setenv("BUILDER_APP_ID", "1")
    monkeypatch.setenv("BUILDER_APP_KEY_FILE", str(key))
    monkeypatch.setenv("BUILDER_INSTALLATION_ID", "2")
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghs_install")

    def timeout(app_id, key_path):
        raise subprocess.TimeoutExpired(["openssl"], 30)

    monkeypatch.setattr(ghapp, "make_jwt", timeout)
    assert GitHubProvider().authenticated_login() == ""

    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key_path: "jwt")

    def not_json(*a):
        raise ValueError("not json")

    monkeypatch.setattr(github_mod, "_app_jwt_api", not_json)
    assert GitHubProvider().authenticated_login() == ""

    monkeypatch.setattr(github_mod, "_app_jwt_api", lambda *a: ["not", "a", "dict"])
    assert GitHubProvider().authenticated_login() == ""

    # user-token path: API failure -> unknown
    monkeypatch.setattr(GitHubProvider, "_token", lambda self: "ghp_user")
    monkeypatch.setattr(GitHubProvider, "_api", lambda self, *a: (_ for _ in ()).throw(ValueError("bad")))
    assert GitHubProvider().authenticated_login() == ""


def test_gitlab_authenticated_login_failure_is_unknown(monkeypatch):
    monkeypatch.setattr(GitLabProvider, "_request", lambda self, *a, **k: (_ for _ in ()).throw(ValueError("not json")))
    assert GitLabProvider().authenticated_login() == ""
