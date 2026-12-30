"""Project overview payload (issue #642): identity, execution, roles, path vars, env names."""

from __future__ import annotations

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
