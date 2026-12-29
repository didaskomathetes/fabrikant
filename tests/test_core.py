"""Core: now_id, list_runs, gate logic (run_loop), spec loading, HTTP auth."""

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from helpers import put_run, stored_run

import fabrikant
from fabrikant import config, specs

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


# ---------------------------------------------------------------- now_id
def test_now_id_unique():
    ids = {fabrikant.now_id() for _ in range(2000)}
    assert len(ids) == 2000


def test_now_id_has_uuid_suffix():
    nid = fabrikant.now_id()
    assert "-" in nid
    # full uuid4 (128 bits) — 6 hex cells could have collided
    assert len(nid.split("-")[-1]) == 32


def test_new_run_id_format_and_uniqueness():
    """The helper pins the run-id format: timestamp, unique suffix, then loop name."""
    first = fabrikant.new_run_id("my-loop")
    second = config.new_run_id("my-loop")
    stamp, suffix, loop = first.split("-", 2)
    assert loop == "my-loop"
    assert len(suffix) == 32
    assert config.utcnow().strftime("%Y%m%d") == stamp[:8]
    assert first != second


def test_new_run_id_uses_now_id_base(monkeypatch):
    monkeypatch.setattr(config, "now_id", lambda: "BASE")
    assert config.new_run_id("l") == "BASE-l"


# ---------------------------------------------------------------- list_runs
def _seed_runs(runs_dir):
    put_run("A", {"id": "old", "status": "pass", "started": "2020-01-01T00:00:00Z"})
    put_run("B", {"id": "new", "status": "pass", "started": "2024-01-01T00:00:00Z"})


def test_list_runs_sorts_newest_first(runs_dir):
    _seed_runs(runs_dir)
    out = fabrikant.list_runs(limit=50)
    assert [r["id"] for r in out] == ["new", "old"]


def test_list_runs_limit_truncates(runs_dir):
    _seed_runs(runs_dir)
    out = fabrikant.list_runs(limit=1)
    assert len(out) == 1 and out[0]["id"] == "new"


def test_list_runs_project_filter(runs_dir):
    _seed_runs(runs_dir)
    out = fabrikant.list_runs(project="A", limit=50)
    assert [r["id"] for r in out] == ["old"]


# ---------------------------------------------------------------- get_run_log
def test_get_run_log_reads_file(runs_dir):
    (runs_dir / "A").mkdir()
    (runs_dir / "A" / "r1.log").write_text("[10:00:00] start\n[10:00:01] done\n", encoding="utf-8")
    assert fabrikant.get_run_log("r1") == "[10:00:00] start\n[10:00:01] done\n"
    # The project filter hits the same file.
    assert fabrikant.get_run_log("r1", "A") == "[10:00:00] start\n[10:00:01] done\n"


def test_get_run_log_missing_is_none(runs_dir):
    (runs_dir / "A").mkdir()
    assert fabrikant.get_run_log("nonexistent") is None
    # JSON without a corresponding .log → None (older runs).
    put_run("A", {"id": "only", "status": "pass"})
    assert fabrikant.get_run_log("only") is None


def test_get_run_log_rejects_path_traversal(runs_dir):
    (runs_dir / "A").mkdir()
    (runs_dir / "A" / "ok.log").write_text("secret\n", encoding="utf-8")
    for bad in ("../A/ok", "..", "A/ok", "a\\b", ""):
        assert fabrikant.get_run_log(bad) is None
    # get_run is secured the same way (the same id ends up in the file path).
    assert fabrikant.get_run("../A/ok") is None


# ---------------------------------------------------------------- gate logic
def _write_spec(projects_dir, name, steps):
    body = f"name: {name}\nroot: /tmp\nloops:\n  t:\n    steps:\n"
    for s in steps:
        body += f"      - type: shell\n        name: {s['name']}\n        cmd: {s['cmd']}\n"
        if "gate" in s:
            body += f"        gate: {'true' if s['gate'] else 'false'}\n"
    (projects_dir / f"{name}.fabrikant.yaml").write_text(body)
    return name


def test_gate_true_stops_on_first_error(runs_dir, projects_dir):
    a = _write_spec(
        projects_dir,
        "tgate_a",
        [
            {"name": "s1", "cmd": "exit 1"},
            {"name": "s2", "cmd": "echo should-not-run"},
        ],
    )
    rec = fabrikant.run_loop(a, "t")
    ran = {s["name"]: s["status"] for s in rec["steps"]}
    assert rec["status"] == "fail"
    assert "s2" not in ran


def test_gate_false_continues_past_failure(runs_dir, projects_dir):
    b = _write_spec(
        projects_dir,
        "tgate_b",
        [
            {"name": "s1", "cmd": "exit 1", "gate": False},
            {"name": "s2", "cmd": "echo ok"},
        ],
    )
    rec = fabrikant.run_loop(b, "t")
    ran = {s["name"]: s["status"] for s in rec["steps"]}
    assert ran.get("s2") == "pass"
    assert rec["status"] == "fail"


def test_all_pass(runs_dir, projects_dir):
    c = _write_spec(
        projects_dir,
        "tgate_c",
        [
            {"name": "s1", "cmd": "echo ok"},
            {"name": "s2", "cmd": "echo ok"},
        ],
    )
    rec = fabrikant.run_loop(c, "t")
    assert rec["status"] == "pass"


def test_ctx_exposes_fabrikant_home(runs_dir, projects_dir):
    """{fabrikant_home}: prompts from other projects find fabrikant's helper scripts."""
    e = _write_spec(projects_dir, "tctx_home", [{"name": "s1", "cmd": "echo {fabrikant_home}"}])
    rec = fabrikant.run_loop(e, "t")
    assert rec["steps"][0]["summary"] == str(fabrikant.config.FABRIKANT_HOME)


def test_ctx_exposes_fabrikant_scripts(runs_dir, projects_dir):
    """{fabrikant_scripts}: all helper scripts shipped with this version, independent of FABRIKANT_HOME."""
    e = _write_spec(projects_dir, "tctx_scripts", [{"name": "s1", "cmd": "echo {fabrikant_scripts}"}])
    rec = fabrikant.run_loop(e, "t")
    assert rec["steps"][0]["summary"] == str(fabrikant.config.shipped_scripts_dir())


def test_ctx_exposes_fabrikant_python(runs_dir, projects_dir):
    """{fabrikant_python}: the server interpreter that can import fabrikant for packaged helpers."""
    e = _write_spec(projects_dir, "tctx_python", [{"name": "s1", "cmd": "echo {fabrikant_python}"}])
    rec = fabrikant.run_loop(e, "t")
    assert rec["steps"][0]["summary"] == sys.executable


def test_run_loop_respects_given_run_id(runs_dir, projects_dir):
    """Given run_id (server: in the POST response to the UI, before the
    worker writes the record) → record + log carry exactly this id."""
    d = _write_spec(
        projects_dir,
        "tgate_d",
        [
            {"name": "s1", "cmd": "echo ok"},
        ],
    )
    rec = fabrikant.run_loop(d, "t", run_id="20260101T000000Z-fixed-t")
    assert rec["id"] == "20260101T000000Z-fixed-t"
    assert stored_run("20260101T000000Z-fixed-t", d)["status"]
    assert (runs_dir / d / "20260101T000000Z-fixed-t.log").is_file()


# ---------------------------------------------------------------- spec loading
def test_spec_root_absolute_loads(projects_dir, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "tabs.fabrikant.yaml").write_text(
        f"name: tabs\nroot: {root}\nloops:\n  t:\n    steps:\n"
        "      - type: shell\n        name: s\n        cmd: echo hi\n"
    )
    spec = specs.load_spec(projects_dir / "tabs.fabrikant.yaml")
    assert spec["root"] == str(root)


def test_spec_root_tilde_is_expanded(projects_dir):
    (projects_dir / "ttilde.fabrikant.yaml").write_text(
        "name: ttilde\nroot: ~/definitely-not-here-xyz\nloops:\n  t:\n    steps:\n"
        "      - type: shell\n        name: s\n        cmd: echo hi\n"
    )
    with pytest.raises(ValueError, match=str(Path.home())):
        specs.load_spec(projects_dir / "ttilde.fabrikant.yaml")


def test_spec_root_env_var_is_expanded(projects_dir, tmp_path, monkeypatch):
    """root: ${VAR} — dynamic resolution per deployment without a YAML edit."""
    root = tmp_path / "envproj"
    root.mkdir()
    monkeypatch.setenv("FABRIKANT_TEST_ROOT", str(root))
    (projects_dir / "tenv.fabrikant.yaml").write_text(
        "name: tenv\nroot: ${FABRIKANT_TEST_ROOT}\nloops:\n  t:\n    steps:\n"
        "      - type: shell\n        name: s\n        cmd: echo hi\n"
    )
    spec = specs.load_spec(projects_dir / "tenv.fabrikant.yaml")
    assert spec["root"] == str(root)


def test_spec_root_env_var_with_tilde_value(projects_dir, monkeypatch):
    """`~` in the variable value is expanded (expandvars → expanduser)."""
    monkeypatch.setenv("FABRIKANT_TEST_ROOT2", "~/definitely-not-here-env")
    (projects_dir / "tenv2.fabrikant.yaml").write_text(
        "name: tenv2\nroot: ${FABRIKANT_TEST_ROOT2}\nloops:\n  t:\n    steps:\n"
        "      - type: shell\n        name: s\n        cmd: echo hi\n"
    )
    with pytest.raises(ValueError, match=str(Path.home())):
        specs.load_spec(projects_dir / "tenv2.fabrikant.yaml")


def test_spec_verify_checks_non_list_rejected(projects_dir):
    (projects_dir / "tvnope.fabrikant.yaml").write_text(
        "name: tvnope\nroot: /tmp\nloops:\n  t:\n    steps:\n"
        "      - type: verify\n        name: c\n        checks: shell\n"
    )
    with pytest.raises(ValueError, match="checks.*Liste"):
        specs.load_spec(projects_dir / "tvnope.fabrikant.yaml")


def test_spec_verify_check_without_type_rejected(projects_dir):
    (projects_dir / "tvnotype.fabrikant.yaml").write_text(
        "name: tvnotype\nroot: /tmp\nloops:\n  t:\n    steps:\n"
        "      - type: verify\n        name: c\n        checks:\n"
        "          - 42\n"
    )
    with pytest.raises(ValueError, match="verify-Check 0"):
        specs.load_spec(projects_dir / "tvnotype.fabrikant.yaml")


def test_spec_verify_check_bogus_type_rejected(projects_dir):
    (projects_dir / "tvbogus.fabrikant.yaml").write_text(
        "name: tvbogus\nroot: /tmp\nloops:\n  t:\n    steps:\n"
        "      - type: verify\n        name: c\n        checks:\n"
        "          - type: teleport\n"
    )
    with pytest.raises(ValueError, match="teleport"):
        specs.load_spec(projects_dir / "tvbogus.fabrikant.yaml")


def test_spec_verify_valid_check_accepted(projects_dir, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "tvgood.fabrikant.yaml").write_text(
        f"name: tvgood\nroot: {root}\nloops:\n  t:\n    steps:\n"
        "      - type: verify\n        name: c\n        checks:\n"
        '          - type: shell\n            name: ok\n            cmd: "true"\n'
    )
    spec = specs.load_spec(projects_dir / "tvgood.fabrikant.yaml")
    assert spec["loops"]["t"]["steps"][0]["type"] == "verify"


# ---------------------------------------------------------------- HTTP auth
def _handler(headers):
    h: Any = object.__new__(fabrikant.FabrikantHandler)  # test double: attributes are replaced
    h.headers = headers
    h.path = "/api/runs"
    return h


def test_auth_no_origin_allowed(clean_token):
    assert _handler({})._origin_ok() is True


def test_auth_same_origin_allowed(clean_token):
    h = _handler({"Origin": "http://127.0.0.1:8321", "Host": "127.0.0.1:8321"})
    assert h._origin_ok() is True


def test_auth_cross_origin_blocked(clean_token):
    h = _handler({"Origin": "http://evil.example", "Host": "127.0.0.1:8321"})
    assert h._origin_ok() is False


def test_auth_no_token_set_allowed(clean_token):
    assert _handler({})._auth_ok() is True


def test_auth_correct_token_allowed(clean_token):
    clean_token.setenv("FABRIKANT_TOKEN", "secret123")
    assert _handler({"Authorization": "Bearer secret123"})._auth_ok() is True


def test_auth_wrong_token_blocked(clean_token):
    clean_token.setenv("FABRIKANT_TOKEN", "secret123")
    assert _handler({"Authorization": "Bearer nope"})._auth_ok() is False


# ---------------------------------------------------------------- static files
class _CapturingWfile:
    """Collects the body bytes sent via wfile.write()."""

    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b


def _static_handler(rel):
    """Handler double that records send_* calls (for _static tests)."""
    h: Any = object.__new__(fabrikant.FabrikantHandler)  # test double: attributes are replaced
    h.headers = {}
    h.path = "/" + rel
    sent = {"code": None, "headers": []}
    h.send_response = lambda code: sent.__setitem__("code", code)
    h.send_header = lambda k, v: sent["headers"].append((k, v))
    h.end_headers = lambda: None
    h.wfile = _CapturingWfile()
    return h, sent


def test_static_sends_no_cache_header():
    """UI files are served with Cache-Control: no-cache (no stale cache)."""
    from fabrikant import config

    assert (config.WEB_DIR / "app.js").is_file(), "test requires web/app.js"
    h, sent = _static_handler("app.js")
    h._static("app.js")
    headers = dict(sent["headers"])
    assert sent["code"] == 200
    assert headers.get("Cache-Control") == "no-cache"
    assert headers.get("Content-Type") == "text/javascript"


def test_env_file_is_skipped_when_opted_out(tmp_path, monkeypatch):
    env_file = tmp_path / config.ENV_FILE_NAME
    env_file.write_text("FABRIKANT_TEST_MARKER=loaded\n")
    monkeypatch.delenv("FABRIKANT_TEST_MARKER", raising=False)
    config._load_env_file(env_file)  # conftest sets the opt-out
    assert "FABRIKANT_TEST_MARKER" not in os.environ
    monkeypatch.delenv(config.NO_ENV_FILE_VAR)
    config._load_env_file(env_file)
    assert os.environ.pop("FABRIKANT_TEST_MARKER") == "loaded"


def test_env_file_does_not_cache_rotating_tokens(tmp_path, monkeypatch):
    """Rotating token keys are not copied into os.environ at import: a 1h installation token
    cached here would go stale and shadow the token file that an external refresh keeps
    updating (Issue #312). Non-token keys still load."""
    env_file = tmp_path / config.ENV_FILE_NAME
    env_file.write_text(
        "GITHUB_TOKEN=file-dev\nGITHUB_REVIEWER_TOKEN=file-rev\nGH_TOKEN=file-gh\nFABRIKANT_TEST_MARKER=loaded\n"
    )
    for key in ("GITHUB_TOKEN", "GITHUB_REVIEWER_TOKEN", "GH_TOKEN", "FABRIKANT_TEST_MARKER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(config.NO_ENV_FILE_VAR)
    config._load_env_file(env_file)
    assert "GITHUB_TOKEN" not in os.environ  # not cached: resolved fresh from the file on every use
    assert "GITHUB_REVIEWER_TOKEN" not in os.environ
    assert "GH_TOKEN" not in os.environ
    assert os.environ.pop("FABRIKANT_TEST_MARKER") == "loaded"  # non-token keys still load
