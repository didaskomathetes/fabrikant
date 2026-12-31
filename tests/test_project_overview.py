"""Project overview payload (issue #642): identity, execution, roles, path vars, env names."""

from __future__ import annotations

from pathlib import Path

import pytest

from fabrikant import connections as connection_store
from fabrikant import sandbox
from fabrikant.connections import Connection, ConnectionKind
from fabrikant.server import overview
from fabrikant.server.overview import project_overview


@pytest.fixture
def connections(monkeypatch):
    """Set the agent connections of the installation."""

    def use(*conns: Connection) -> None:
        by_name = {c.name: c for c in conns}
        default = next((c for c in conns if c.is_default), None)
        for module in (connection_store, overview):
            monkeypatch.setattr(
                module, "resolve_connection", lambda name, *_, **__: default if name is None else by_name.get(name)
            )

    return use


def _role(role, backend="", model="", connection="", connection_ok=True):
    return {
        "role": role,
        "backend": backend,
        "model": model,
        "connection": connection,
        "connection_ok": connection_ok,
    }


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


def test_overview_roles_from_models_connections_and_literal_steps(tmp_path, connections):
    connections(
        Connection("cc", ConnectionKind.AGENT, driver="claude_code", model="conn-model"),
        Connection("ops_conn", ConnectionKind.AGENT, driver="opencode", model="ops-model"),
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
    assert roles["dev/literal"] == _role("dev/literal", "opencode", "m-literal")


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
    assert ov["roles"] == [_role("dev/a", "opencode", "m")]


def test_overview_identity_execution_and_roles(tmp_path, connections):
    (tmp_path / "cache").mkdir()
    connections(
        Connection("cc", ConnectionKind.AGENT, driver="claude_code", model="cm"),
        Connection("other", ConnectionKind.AGENT, driver="opencode", model="om"),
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
    assert roles["builder"]["connection_ok"] is False  # "cc" runs claude_code, not opencode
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
        ("https://s3cret@git.example", "https://git.example", ""),
        ("https://u:s3/cret@git.example/o/r", "", ""),
        ("https://u:s3#cret@git.example/o/r", "", ""),
        ("https://u:12#s3cret@git.example/o/r", "", ""),
        ("https://u:12?s3cret@git.example/o/r", "", ""),
        ("ssh://git@git.example/o/r", "ssh://git.example/o/r", "https://git.example/o/r"),
        ("git@git.example:o/r.git", "git@git.example:o/r.git", "https://git.example/o/r"),
        ("u:s3cret@git.example/o/r", "", ""),
        ("https:/u:s3cret@git.example/o/r", "", ""),
        ("javascript://x/%0aalert(1)", "javascript://x/%0aalert(1)", ""),
        ("javascript:alert(1)//x", "javascript:alert(1)//x", ""),
        ("owner/repo", "owner/repo", "https://github.com/owner/repo"),
    ],
)
def test_overview_repo_shows_no_credentials_and_links_only_http(tmp_path, repo, shown, link):
    identity = project_overview(_spec(tmp_path, github="", vars={"repo": repo}), name="demo")["identity"]
    assert (identity["repo"], identity["repo_url"]) == (shown, link)


def test_overview_links_the_repo_on_the_projects_code_host(tmp_path):
    spec = _spec(tmp_path, hosting="gitlab", gitlab_host="gitlab.example.org", github="group/project")
    assert project_overview(spec, name="demo")["identity"]["repo_url"] == "https://gitlab.example.org/group/project"


def test_overview_repo_from_a_step_when_the_spec_names_none(tmp_path):
    steps = [{"type": "shell", "cmd": "x"}, {"type": "pr", "repo": "{repo}"}, {"type": "pr", "repo": "group/project"}]
    spec = _spec(tmp_path, github="", vars={}, loops={"dev": {"steps": steps}})
    assert project_overview(spec, name="demo")["identity"]["repo"] == "group/project"


def test_overview_path_vars_that_cannot_be_expanded_or_checked(tmp_path, monkeypatch):
    """None of them breaks the overview; a value with a run-time placeholder is no path yet."""

    def broken(self, **_):
        raise OSError("stale handle")

    vars_ = {"a_dir": "~no-such-user-x/y", "b_dir": "~/{loop}/x", "c_dir": "/stale"}
    with monkeypatch.context() as patch:
        patch.setattr(Path, "exists", broken)
        rows = overview._path_vars(vars_, "")
    assert rows == [
        {"name": "a_dir", "value": "~no-such-user-x/y", "exists": False},
        {"name": "c_dir", "value": "/stale", "exists": False},
    ]


def test_overview_path_vars_leave_out_secrets_and_commands():
    vars_ = {
        "db_credential": "/s3cret",
        "cmd": "/usr/bin/foo --token s3cret",
        "keyboard_dir": "/no-such-dir",
        "docs_dir": "/no such dir",
    }
    assert [row["name"] for row in overview._path_vars(vars_, "")] == ["docs_dir", "keyboard_dir"]


def test_overview_lists_a_step_whose_connection_the_role_does_not_name(tmp_path, connections):
    connections(Connection("main", ConnectionKind.AGENT, driver="opencode", model="dm", is_default=True))
    steps = [{"type": "agent", "name": "a", "backend": "opencode", "model": "m1"}]
    spec = _spec(tmp_path, vars={"builder_backend": "opencode", "builder_model": "m1"}, loops={"dev": {"steps": steps}})
    assert project_overview(spec, name="demo")["roles"] == [
        _role("builder", "opencode", "m1"),
        _role("dev/a", "opencode", "m1", "main"),
    ]


def test_overview_steps_run_on_the_default_connection(tmp_path, connections):
    """Resolved like a run does: no `connection:` means the default one if the backend fits; a connection the run
    would refuse is shown as such."""
    connections(Connection("main", ConnectionKind.AGENT, driver="opencode", model="dm", is_default=True))
    steps = [
        {"type": "agent", "name": "bare"},
        {"type": "agent", "name": "backend", "backend": "opencode"},
        {"type": "review", "backend": "copilot"},
        {"type": "agent", "name": "unknown", "connection": "nope"},
    ]
    spec = _spec(tmp_path, vars={"fixer_connection": "gone"}, loops={"dev": {"steps": steps}})
    assert project_overview(spec, name="demo")["roles"] == [
        _role("fixer", connection="gone", connection_ok=False),
        _role("dev/bare", "opencode", "dm", "main"),
        _role("dev/backend", "opencode", "dm", "main"),
        _role("dev/review", "copilot"),
        _role("dev/unknown", connection="nope", connection_ok=False),
    ]


def test_overview_sandbox_shows_the_reference_of_a_named_image(tmp_path, monkeypatch):
    monkeypatch.setenv(sandbox.image_name_env_var("custom"), "registry/agent:named")
    assert project_overview(_spec(tmp_path), name="demo")["execution"]["sandbox"]["image"] == "registry/agent:named"
