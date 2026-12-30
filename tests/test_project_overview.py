"""Project overview payload (issue #642): identity, execution, roles, path vars, env names."""

from __future__ import annotations

import pytest

from fabrikant.server.overview import project_overview


def _spec(tmp_path, **extra):
    path = tmp_path / "demo.fabrikant.yaml"
    path.write_text("name: demo\n")
    base = {
        "name": "demo",
        "_path": str(path),
        "root": str(tmp_path),
        "github": "owner/repo",
        "repo": {"branch": "main", "subpath": "pkg"},
        "sandbox": {"image": "custom", "cpus": "2", "memory": "4g", "cpu_request": "1", "memory_request": "2g"},
        "max_parallel": 3,
        "env": {"API_TOKEN": "secret-value", "OTHER": "x"},
        "vars": {
            "repo": "owner/repo",
            "builder_backend": "opencode",
            "builder_model": "m1",
            "builder_connection": "cc",
            "reviewer_backend": "copilot",
            "cache_dir": "./cache",
            "missing_dir": str(tmp_path / "nope"),
            "api_token": "secret-token-value",
            "plain": "value",
        },
        "loops": {"dev": {"steps": [{"type": "agent", "name": "a", "connection": "other"}]}},
    }
    base.update(extra)
    return base


def test_overview_path_vars_never_expand_server_env_or_urls(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "cache").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DATABASE_URL", "postgres://user:secret-pw@db.internal/app")
    monkeypatch.setenv("SLASH_SECRET", "/run/secrets/token")
    monkeypatch.setenv("OTHER_PATH", str(tmp_path / "other"))
    spec = _spec(
        tmp_path,
        vars={
            "db": "$DATABASE_URL",
            "db_url": "postgres://user:secret-pw@db.internal/app",
            "repo": "didaskomathetes/fabrikant",
            "builder_model": "llama/ukisai_Swift-1.5-Qwen3.8-27b-IQ4_XS",
            "reviewer_backend": "llama/provider",
            "harmless_dir": "$SLASH_SECRET",
            "harmless_path": "$SLASH_SECRET/sub",
            "other_path": "$OTHER_PATH/sub",
            "home_file": "$HOME/cache",
            "cache_dir": "relative/sub",
        },
    )
    ov = project_overview(spec, name="demo")
    names = {p["name"] for p in ov["path_vars"]}
    assert names == {"home_file", "cache_dir"}
    by_name = {p["name"]: p for p in ov["path_vars"]}
    assert by_name["home_file"]["value"] == str(home / "cache")
    assert by_name["home_file"]["exists"] is True
    assert by_name["cache_dir"]["value"] == str(tmp_path / "relative/sub")
    assert "secret-pw" not in str(ov)


def test_overview_roles_from_models_connections_and_literal_steps(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fabrikant.server import overview

    monkeypatch.setattr(
        overview,
        "list_connections",
        lambda *a, **k: [
            SimpleNamespace(name="cc", driver="claude_code", model="conn-model"),
            SimpleNamespace(name="ops_conn", driver="opencode", model="ops-model"),
        ],
    )
    spec = _spec(
        tmp_path,
        vars={
            "builder_model": "m-builder",
            "reviewer_model": "m-reviewer",
            "ops_connection": "ops_conn",
        },
        loops={
            "dev": {
                "steps": [
                    {"type": "agent", "name": "build", "backend": "claude_code", "model": "m-builder"},
                    {
                        "type": "agent",
                        "name": "review",
                        "connection": "cc",
                        "backend": "claude_code",
                        "model": "m-step",
                    },
                    {"type": "agent", "name": "literal", "backend": "opencode", "model": "m-literal"},
                ]
            }
        },
    )
    roles = {r["role"]: r for r in project_overview(spec, name="demo")["roles"]}
    assert roles["builder"]["backend"] == "claude_code"
    assert roles["builder"]["model"] == "m-builder"
    assert roles["reviewer"]["model"] == "m-reviewer"
    assert roles["ops"]["backend"] == "opencode"
    assert roles["ops"]["model"] == "ops-model"
    assert roles["ops"]["connection"] == "ops_conn"
    # Step fields win over the named connection's model/backend.
    assert roles["dev/review"]["model"] == "m-step"
    assert roles["dev/review"]["backend"] == "claude_code"
    assert roles["dev/literal"] == {
        "role": "dev/literal",
        "backend": "opencode",
        "model": "m-literal",
        "connection": "",
    }


def test_overview_sandbox_uses_installation_defaults_and_guards_invalid_pids(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE", "registry/agent:custom")
    monkeypatch.setenv("FABRIKANT_SANDBOX_CPUS", "4")
    monkeypatch.setenv("FABRIKANT_SANDBOX_MEMORY", "8g")
    spec = _spec(tmp_path, sandbox={})
    sandbox_ = project_overview(spec, name="demo")["execution"]["sandbox"]
    assert sandbox_["image"] == "registry/agent:custom"
    assert sandbox_["cpus"] == "4"
    assert sandbox_["memory"] == "8g"
    monkeypatch.setenv("FABRIKANT_SANDBOX_PIDS_LIMIT", "not-a-number")
    sandbox_ = project_overview(spec, name="demo")["execution"]["sandbox"]
    assert sandbox_["image"] == "registry/agent:custom"
    assert sandbox_["cpus"] == "4"
    assert sandbox_["memory"] == "8g"


def test_overview_local_only_spec_without_repo(tmp_path):
    path = tmp_path / "local.fabrikant.yaml"
    path.write_text("name: local\n")
    spec = {
        "name": "local",
        "_path": str(path),
        "root": str(tmp_path),
        "loops": {"dev": {"steps": [{"type": "agent", "name": "a", "backend": "opencode", "model": "m"}]}},
    }
    ov = project_overview(spec, name="local")
    assert ov["identity"]["repo"] == ""
    assert ov["identity"]["repo_url"] == ""
    assert ov["identity"]["branch"] == "-"
    assert ov["identity"]["spec"]["kind"] == "file"
    assert ov["execution"]["sandbox"]["image"]
    assert ov["roles"] == [{"role": "dev/a", "backend": "opencode", "model": "m", "connection": ""}]


def test_overview_identity_execution_and_roles(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fabrikant.server import overview

    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(
        overview,
        "list_connections",
        lambda *a, **k: [
            SimpleNamespace(name="cc", driver="claude_code", model="cm"),
            SimpleNamespace(name="other", driver="opencode", model="om"),
        ],
    )
    spec = _spec(tmp_path)
    ov = project_overview(spec, name="demo")
    ident = ov["identity"]
    assert ident["spec"]["path"] == spec["_path"]
    assert ident["spec"]["kind"] == "file"
    assert ident["spec"]["hash"]
    assert ident["repo"] == "owner/repo"
    assert ident["repo_url"] == "https://github.com/owner/repo"
    assert ident["branch"] == "main"
    assert ident["folder"] == "pkg"
    assert ov["execution"]["sandbox"]["image"] == "custom"
    assert ov["execution"]["sandbox"]["memory_request"] == "2g"
    assert ov["execution"]["max_parallel"] == 3
    assert ov["execution"]["egress"] == "agent"
    assert ov["execution"]["worktrees_dir"]
    assert ov["env_names"] == ["API_TOKEN", "OTHER"]
    roles = {r["role"]: r for r in ov["roles"]}
    assert roles["builder"]["backend"] == "opencode"
    assert roles["builder"]["model"] == "m1"
    assert roles["reviewer"]["backend"] == "copilot"
    assert "dev/a" in roles
    # Secret variables are never included in path vars.
    names = {p["name"] for p in ov["path_vars"]}
    assert "cache_dir" in names and "missing_dir" in names
    assert "api_token" not in names
    by_name = {p["name"]: p for p in ov["path_vars"]}
    assert by_name["cache_dir"]["exists"] is True
    assert by_name["missing_dir"]["exists"] is False


def test_overview_handles_url_repo_target_spec_and_defaults(tmp_path):
    target = tmp_path / ".fabrikant"
    target.mkdir()
    path = target / "fabrikant.yaml"
    path.write_text("name: demo\n")
    spec = {
        "name": "demo",
        "_path": str(path),
        "root": str(tmp_path),
        "github": "https://example.com/owner/repo",
        "vars": {"a": "{b}", "b": "{a}"},
    }
    ov = project_overview(spec, name="demo")
    assert ov["identity"]["spec"]["kind"] == "git"
    assert ov["identity"]["repo_url"] == "https://example.com/owner/repo"
    assert ov["identity"]["folder"] == ""
    assert ov["execution"]["sandbox"]["image"]
    assert ov["roles"] == []
    assert ov["path_vars"] == []


def test_overview_missing_spec_file_has_empty_hash(tmp_path, monkeypatch):
    from fabrikant.server import overview

    def boom(_spec):
        raise ValueError("broken")

    monkeypatch.setattr(overview.snapshot, "build_snapshot", boom)
    spec = _spec(tmp_path, _path=str(tmp_path / "gone.yaml"))
    ov = project_overview(spec, name="demo")
    assert ov["identity"]["spec"]["hash"] == ""


@pytest.mark.parametrize(
    ("repo", "shown", "link"),
    [
        ("https://u:s3cret@git.example/o/r?t=s3cret#s3cret", "https://git.example/o/r", "https://git.example/o/r"),
        ("https://s3cret@git.example", "https://git.example", "https://git.example"),
        ("ssh://git@git.example/o/r", "ssh://git.example/o/r", ""),
        ("git@git.example:o/r.git", "git@git.example:o/r.git", ""),
        ("javascript://x/%0aalert(1)", "javascript://x/%0aalert(1)", ""),
        ("javascript:alert(1)//x", "javascript:alert(1)//x", ""),
        ("owner/repo", "owner/repo", "https://github.com/owner/repo"),
    ],
)
def test_overview_repo_shows_no_credentials_and_links_only_http(tmp_path, repo, shown, link):
    identity = project_overview(_spec(tmp_path, github="", vars={"repo": repo}), name="demo")["identity"]
    assert (identity["repo"], identity["repo_url"]) == (shown, link)
