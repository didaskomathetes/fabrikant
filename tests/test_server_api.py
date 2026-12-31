"""Server API: do_GET / do_POST endpoints + origin/token auth (live server)."""

from __future__ import annotations

import http.client
import json
import os
import threading
import urllib.error
import urllib.request

import pytest
from helpers import put_run, stored_run

from fabrikant import auth, config, connections, engine, secrets
from fabrikant.server import FabrikantHandler

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).

RUN_ID = "20260101T000000Z-t"
APPROVAL_RUN_ID = "20260102T000000Z-t-appr"


@pytest.fixture
def fabrikant_home(tmp_path, monkeypatch):
    home = tmp_path / "fabrikant_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs" / "uitest").mkdir(parents=True)
    (home / "state").mkdir(parents=True)
    (home / "web").mkdir(parents=True)
    (home / "web" / "index.html").write_text("<html>fabrikant</html>")
    (home / "projects" / "uitest.fabrikant.yaml").write_text(
        f"name: uitest\nroot: {home}\ndescription: d\nrepo:\n  branch: main\nloops:\n"
        "  t:\n    description: loop-t\n    triggers:\n      - {type: manual}\n"
        '    steps:\n      - {type: shell, name: a, cmd: "true"}\n'
    )
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    monkeypatch.setattr(config, "WEB_DIR", home / "web")
    (home / "runs" / "uitest" / f"{RUN_ID}.log").write_text("logline\n", encoding="utf-8")
    put_run(
        "uitest",
        {"id": RUN_ID, "project": "uitest", "loop": "t", "status": "pass", "started": "2024-01-01T00:00:00Z"},
    )
    put_run(
        "uitest",
        {
            "id": APPROVAL_RUN_ID,
            "project": "uitest",
            "loop": "t",
            "status": "needs_approval",
            "started": "2024-01-02T00:00:00Z",
            "approval": {"reason": "step", "what": "Shell command: true", "tier": 2},
        },
    )
    return home


@pytest.fixture
def fabrikant_url(fabrikant_home, clean_token, live_server):
    return live_server()


def _req(url, method="GET", body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)


def _get(url):
    return _req(url, "GET")


# ---------------------------------------------------------------- GET
def test_get_projects(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/projects")
    assert status == 200
    data = json.loads(body)
    assert data[0]["name"] == "uitest"
    assert data[0]["loops"][0]["name"] == "t"


def test_get_project_overview(fabrikant_url, fabrikant_home):
    """GET /api/projects/<name> exposes the project overview (issue #642)."""
    status, body, _ = _get(f"{fabrikant_url}/api/projects/uitest")
    assert status == 200
    data = json.loads(body)
    assert data["project"] == "uitest"
    assert data["identity"]["spec"]["path"].endswith("uitest.fabrikant.yaml")
    assert data["identity"]["branch"] == "main"
    assert "worktrees_dir" in data["execution"]
    assert data["env_names"] == []
    status, body, _ = _get(f"{fabrikant_url}/api/projects/nope")
    assert status == 404


def test_get_projects_reports_degraded_trigger(fabrikant_url):
    """A rejected polling credential is visible in the project payload (ADR 0077)."""
    from fabrikant import trigger_health

    trigger_health.record_failure("uitest", "t", "on_issue", "owner/repo", 401)
    status, body, _ = _get(f"{fabrikant_url}/api/projects")
    assert status == 200
    project = json.loads(body)[0]
    assert project["degraded"] is True
    assert project["trigger_health"][0]["trigger"] == "on_issue"
    assert project["trigger_health"][0]["repo"] == "owner/repo"
    assert project["trigger_health"][0]["status"] == 401


def test_get_projects_includes_pending_approvals(fabrikant_url):
    """The project payload contains open approvals (compact, newest first)."""
    status, body, _ = _get(f"{fabrikant_url}/api/projects")
    assert status == 200
    data = json.loads(body)
    appr = data[0]["pending_approvals"]
    assert len(appr) == 1
    assert appr[0]["id"] == APPROVAL_RUN_ID
    assert appr[0]["loop"] == "t"
    assert appr[0]["approval"]["what"] == "Shell command: true"
    # Compact projection: no full record (steps etc. come via /api/run/<id>).
    assert "steps" not in appr[0] and "trigger" not in appr[0]


def test_get_projects_shelved_list(fabrikant_url, fabrikant_home):
    """ADR 0036: The project payload contains exhausted chains ("shelved") with class,
    last error and attempt count of the last run; ``pending`` chains are not
    in the list (they are visible on the run)."""
    (fabrikant_home / "projects" / "uitest.fabrikant.yaml").write_text(
        "name: uitest\n"
        f"root: {fabrikant_home}\n"
        "description: d\n"
        "github: owner/repo\n"
        "loops:\n"
        "  t:\n"
        "    description: loop-t\n"
        "    triggers:\n"
        "      - {type: on_issue, repo: owner/repo}\n"
        "    retry: {max: 3}\n"
        "    steps:\n"
        '      - {type: shell, name: a, cmd: "true"}\n'
    )
    rid = "20260103T000000Z-t"
    put_run(
        "uitest",
        {
            "id": rid,
            "project": "uitest",
            "loop": "t",
            "trigger": "on_issue:#42",
            "trigger_key": "issue:owner/repo#42",
            "status": "fail",
            "failure_kind": "transient",
            "error": "network timeout",
            "attempt": 2,
            "started": "2024-01-03T00:00:00Z",
        },
    )
    chains = {
        "uitest::t::issue:owner/repo#42": {
            "project": "uitest",
            "loop": "t",
            "trigger_key": "issue:owner/repo#42",
            "state": "exhausted",
            "next_attempt_at": "",
            "last_run_id": rid,
            "claimed_run_id": "",
            "created": "2024-01-01T00:00:00Z",
            "updated": "2024-01-03T00:00:00Z",
        },
        "uitest::t::issue:owner/repo#43": {
            "project": "uitest",
            "loop": "t",
            "trigger_key": "issue:owner/repo#43",
            "state": "pending",
            "next_attempt_at": "2026-01-03T00:05:00+00:00",
            "last_run_id": "",
            "claimed_run_id": "",
            "created": "2024-01-01T00:00:00Z",
            "updated": "2024-01-03T00:00:00Z",
        },
    }
    (fabrikant_home / "state" / "retry-chains.json").write_text(json.dumps(chains))
    status, body, _ = _get(f"{fabrikant_url}/api/projects")
    assert status == 200
    shelved = json.loads(body)[0]["shelved"]
    assert len(shelved) == 1  # only exhausted, pending is missing
    assert shelved[0]["trigger_key"] == "issue:owner/repo#42"
    assert shelved[0]["state"] == "exhausted"
    assert shelved[0]["last_run_id"] == rid
    assert shelved[0]["failure_kind"] == "transient"
    assert shelved[0]["error"] == "network timeout"
    assert shelved[0]["attempt"] == 2


def test_get_runs(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/runs?project=uitest")
    assert status == 200
    ids = [r["id"] for r in json.loads(body)]
    assert RUN_ID in ids and APPROVAL_RUN_ID in ids


def test_get_run(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/run/{RUN_ID}")
    assert status == 200
    assert json.loads(body)["id"] == RUN_ID


def test_get_run_masks_secret_keys_of_run_variables(fabrikant_url):
    """ADR 0091 stage 2: the store keeps the variables a run reads back; the API view masks secret keys."""
    rid = "20260104T000000Z-masked"
    put_run(
        "uitest",
        {
            "id": rid,
            "project": "uitest",
            "loop": "t",
            "status": "pass",
            "vars": {"github_token": "plain-var-value", "issue_number": "7"},
            "queued_vars": {"api_key": "plain-queued-value"},
        },
    )
    status, body, _ = _get(f"{fabrikant_url}/api/run/{rid}")
    assert status == 200
    run = json.loads(body)
    assert run["vars"] == {"github_token": secrets.MASKED_VALUE, "issue_number": "7"}
    assert run["queued_vars"] == {"api_key": secrets.MASKED_VALUE}
    # The legacy list endpoint returns full records too: it masks the same way.
    status, body, _ = _get(f"{fabrikant_url}/api/runs?project=uitest")
    assert status == 200
    [listed] = [r for r in json.loads(body) if r["id"] == rid]
    assert listed["vars"]["github_token"] == secrets.MASKED_VALUE
    assert listed["queued_vars"] == {"api_key": secrets.MASKED_VALUE}


def test_get_run_missing(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/run/nonexistent")
    assert status == 404


def test_get_run_retry_info_only_for_active_chain_current_attempt(fabrikant_url, fabrikant_home):
    """ADR 0036: chain info only for the current attempt (last/claimed) of an
    active chain — not for older attempts of the same key or
    finished chains."""
    (fabrikant_home / "projects" / "uitest.fabrikant.yaml").write_text(
        "name: uitest\n"
        f"root: {fabrikant_home}\n"
        "description: d\n"
        "github: owner/repo\n"
        "loops:\n"
        "  t:\n"
        "    description: loop-t\n"
        "    triggers:\n"
        "      - {type: on_issue, repo: owner/repo}\n"
        "    retry: {max: 3, backoff: [5m]}\n"
        "    steps:\n"
        '      - {type: shell, name: a, cmd: "true"}\n'
    )
    rid = "20260103T000000Z-t"
    put_run(
        "uitest",
        {
            "id": rid,
            "project": "uitest",
            "loop": "t",
            "trigger": "on_issue:#42",
            "trigger_key": "issue:owner/repo#42",
            "status": "fail",
            "started": "2024-01-03T00:00:00Z",
        },
    )
    chain_file = fabrikant_home / "state" / "retry-chains.json"
    chain_file.write_text(
        json.dumps(
            {
                "uitest::t::issue:owner/repo#42": {
                    "project": "uitest",
                    "loop": "t",
                    "trigger_key": "issue:owner/repo#42",
                    "state": "pending",
                    "next_attempt_at": "2026-01-03T00:05:00+00:00",
                    "last_run_id": rid,
                    "claimed_run_id": "",
                    "created": "2024-01-03T00:00:00Z",
                    "updated": "2024-01-03T00:00:00Z",
                }
            }
        )
    )
    status, body, _ = _get(f"{fabrikant_url}/api/run/{rid}")
    assert status == 200
    assert json.loads(body)["retry"] == {
        "state": "pending",
        "next_attempt_at": "2026-01-03T00:05:00+00:00",
        "max": 3,
    }

    # Older attempt of the same key: no chain info.
    old_id = "20260102T000000Z-t"
    put_run(
        "uitest",
        {
            "id": old_id,
            "project": "uitest",
            "loop": "t",
            "trigger": "on_issue:#42",
            "trigger_key": "issue:owner/repo#42",
            "status": "fail",
            "started": "2024-01-02T00:00:00Z",
        },
    )
    status, body, _ = _get(f"{fabrikant_url}/api/run/{old_id}")
    assert status == 200
    assert "retry" not in json.loads(body)

    # Finished chain: no chain info.
    chains = json.loads(chain_file.read_text())
    chains["uitest::t::issue:owner/repo#42"]["state"] = "resolved"
    chain_file.write_text(json.dumps(chains))
    status, body, _ = _get(f"{fabrikant_url}/api/run/{rid}")
    assert status == 200
    assert "retry" not in json.loads(body)


def test_get_health(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/health")
    assert status == 200
    assert json.loads(body)["ok"] is True


def test_get_metrics(fabrikant_url):
    status, body, headers = _get(f"{fabrikant_url}/api/metrics")
    assert status == 200
    assert "text/plain" in headers.get("Content-Type", "")
    # Prometheus text format; the reaper KPI is registered module-based,
    # so its HELP/TYPE block is always present in the export.
    assert "# TYPE fabrikant_reaped_runs_total counter" in body
    # Sections are newline-separated: a HELP/TYPE line never shares a line
    # with a preceding sample (glued `... 1# HELP ...` would corrupt the export).
    for line in body.splitlines():
        assert "# HELP" not in line or line.startswith("# HELP")
        assert "# TYPE" not in line or line.startswith("# TYPE")


def test_get_metrics_nonempty_export(fabrikant_url):
    """Integration: an incremented counter appears as a sample in the export."""
    from fabrikant import metrics

    before = metrics.FABRIKANT_REAPED_RUNS_TOTAL.value(reason="stale")
    metrics.FABRIKANT_REAPED_RUNS_TOTAL.inc(reason="stale")
    status, body, _ = _get(f"{fabrikant_url}/api/metrics")
    assert status == 200
    assert f'fabrikant_reaped_runs_total{{reason="stale"}} {before + 1.0}' in body


def test_get_llm(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/llm")
    assert status == 200
    assert "providers" in json.loads(body)


def test_get_llm_lists_what_the_chat_can_use(fabrikant_url, monkeypatch, tmp_path):
    """The chat dropdown's source: env LLM providers + UI LLM connections; the UI default is active.

    Not listed (ADR 0052, docs/chat.md): the env agent connection, which the chat cannot call. The built-in
    opencode connection is listed (the `opencode` CLI provider) but not active by fallback."""
    from fabrikant import llm

    for name in [n for n in os.environ if n.startswith(("FABRIKANT_LLM", "FABRIKANT_AGENT_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    llm.reset_cache()
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "ollama")
    monkeypatch.setenv("FABRIKANT_LLM_OLLAMA_URL", "http://o/v1/chat/completions")
    monkeypatch.setenv("FABRIKANT_LLM_OLLAMA_MODEL", "m1")
    LLM = connections.ConnectionKind.LLM
    connections.save_connection(connections.Connection("oc", LLM, driver=connections.DRIVER_OPENCODE, model="free"))
    connections.save_connection(
        connections.Connection("hz", LLM, driver="http", endpoint="http://h/v1", model="q", is_default=True)
    )
    try:
        status, body, _ = _get(f"{fabrikant_url}/api/llm")
    finally:
        llm.reset_cache()
    data = json.loads(body)
    assert status == 200
    assert [p["name"] for p in data["providers"]] == ["ollama", "hz", "oc"]
    assert data["active"] == "hz"


def test_post_llm_sets_active_provider_and_model(fabrikant_url, monkeypatch, tmp_path):
    """ADR 0052 amendment: POST /api/llm accepts ``model`` next to ``provider`` and the choice is
    persisted; GET reflects both. The model drives the chat/llm completions (active_provider)."""
    from fabrikant import llm

    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    llm.reset_cache()
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "local")
    monkeypatch.setenv("FABRIKANT_LLM_LOCAL_URL", "http://l/v1/chat/completions")
    monkeypatch.setenv("FABRIKANT_LLM_LOCAL_MODEL", "default-model")
    try:
        status, body, _ = _req(
            f"{fabrikant_url}/api/llm",
            "POST",
            {"provider": "local", "model": "picked"},
            {"Content-Type": "application/json"},
        )
        assert status == 200, body
        data = json.loads(body)
        assert data["active"] == "local" and data["active_model"] == "picked"
        assert llm.active_chat_provider()["model"] == "picked"  # the override flows into completions
        # A restart reads the persisted choice back (one provider, one model).
        llm.reset_cache()
        assert llm.active_name() == "local" and llm.active_model() == "picked"
        # Without a model the provider default applies again.
        status, body, _ = _req(
            f"{fabrikant_url}/api/llm", "POST", {"provider": "local"}, {"Content-Type": "application/json"}
        )
        assert status == 200, body
        assert json.loads(body)["active_model"] == ""
        assert llm.active_chat_provider()["model"] == "default-model"
        # A model id with a control character is rejected (it would corrupt state/active_llm).
        status, _, _ = _req(
            f"{fabrikant_url}/api/llm",
            "POST",
            {"provider": "local", "model": "a\nb"},
            {"Content-Type": "application/json"},
        )
        assert status == 400
    finally:
        llm.reset_cache()


def test_get_spec_yaml(fabrikant_url):
    status, body, headers = _get(f"{fabrikant_url}/api/projects/uitest/spec.yaml")
    assert status == 200
    assert "name: uitest" in body
    assert headers.get("Content-Type", "").startswith("text/yaml")


def test_get_spec_yaml_missing(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/projects/nonexistent/spec.yaml")
    assert status == 404


def test_get_spec(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/projects/uitest/spec")
    assert status == 200
    assert json.loads(body)["name"] == "uitest"


def test_get_spec_missing(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/projects/nonexistent/spec")
    assert status == 404


def test_get_spec_raw(fabrikant_url):
    """?raw=1 → raw (unexpanded) spec + _hash (draft source for the graph editor)."""
    status, body, _ = _get(f"{fabrikant_url}/api/projects/uitest/spec?raw=1")
    assert status == 200
    data = json.loads(body)
    assert data["name"] == "uitest"
    assert len(data["_hash"]) == 64


def test_get_spec_raw_missing(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/projects/nonexistent/spec?raw=1")
    assert status == 404


def test_get_template_params(fabrikant_url, fabrikant_home, monkeypatch):
    """Template-params block for the UI graph editor (with: editor)."""
    tdir = fabrikant_home / "user_templates"
    tdir.mkdir()
    (tdir / "dev.loop.yaml").write_text(
        'params:\n  issue_label: "ready"\n  branch: null\nloop:\n  steps:\n    - {type: shell, name: a, cmd: "true"}\n'
    )
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", tdir)
    status, body, _ = _get(f"{fabrikant_url}/api/templates/dev/params")
    assert status == 200
    data = json.loads(body)
    assert data["name"] == "dev"
    assert data["params"] == {"issue_label": "ready", "branch": None}


def test_get_template_params_project_local(fabrikant_url, fabrikant_home):
    """?project=<name> → project-local <spec folder>/templates as with expansion."""
    tdir = fabrikant_home / "projects" / "templates"
    tdir.mkdir()
    (tdir / "local.loop.yaml").write_text(
        'params:\n  a: 1\nloop:\n  steps:\n    - {type: shell, name: a, cmd: "true"}\n'
    )
    status, body, _ = _get(f"{fabrikant_url}/api/templates/local/params?project=uitest")
    assert status == 200
    assert json.loads(body)["params"] == {"a": 1}
    # Without a project context the project-local template is not visible.
    status, _, _ = _get(f"{fabrikant_url}/api/templates/local/params")
    assert status == 404


def test_get_template_params_unknown(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/templates/nonexistent/params")
    assert status == 404


def test_get_template_params_unknown_project(fabrikant_url):
    """Unknown/traversal project → 404 (no reading outside the spec sources)."""
    for proj in ("nope", "../../../tmp/x"):
        status, _, _ = _get(f"{fabrikant_url}/api/templates/dev/params?project={proj}")
        assert status == 404


def test_get_template_params_malformed_yaml(fabrikant_url, fabrikant_home):
    """Broken template YAML → JSON 404 instead of a dropped connection."""
    tdir = fabrikant_home / "projects" / "templates"
    tdir.mkdir(exist_ok=True)
    (tdir / "broken.loop.yaml").write_text("params: [unclosed\n")
    status, body, _ = _get(f"{fabrikant_url}/api/templates/broken/params?project=uitest")
    assert status == 404
    assert "error" in json.loads(body)


def test_get_branches(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/projects/uitest/branches")
    assert status == 200
    assert "branches" in json.loads(body)


def test_get_branches_unknown(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/projects/nonexistent/branches")
    assert status == 404


def test_get_static_index(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/")
    assert status == 200
    assert "fabrikant" in body


def test_get_static_missing(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/nope.html")
    assert status == 404


def test_get_static_serves_subdirectories_only_below_web_dir(fabrikant_home, fabrikant_url):
    (fabrikant_home / "web" / "css").mkdir()
    (fabrikant_home / "web" / "css" / "app.css").write_text("body{}")
    (fabrikant_home / "marker.txt").write_text("outside-web-dir")
    (fabrikant_home / "web" / "link.txt").symlink_to(fabrikant_home / "marker.txt")
    assert _get(f"{fabrikant_url}/css/app.css")[:2] == (200, "body{}")
    for path in ("/../marker.txt", "/css/../../marker.txt", "/link.txt", f"//{fabrikant_home}/marker.txt"):
        conn = http.client.HTTPConnection(fabrikant_url.removeprefix("http://"), timeout=10)
        conn.request("GET", path)  # http.client sends the path as written, without normalising ".."
        response = conn.getresponse()
        assert (response.status, response.read()) == (404, b""), path
        conn.close()


# ---------------------------------------------------------------- POST
def test_post_runs_starts(fabrikant_url, monkeypatch):

    started = []
    done = threading.Event()

    def fake_run_loop(*a, **k):
        started.append(1)
        done.set()
        return {}

    # done.wait(): the worker thread must finish before the test ends — otherwise
    # monkeypatch restores the real run_loop and the worker would call it
    # (with the project lock) → race/hang in the following test.
    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    status, body, _ = _req(f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t"})
    assert status == 200
    assert json.loads(body)["started"] is True
    assert done.wait(timeout=5)
    assert started == [1]


def test_post_runs_returns_run_id(fabrikant_url, monkeypatch):
    """The response contains the run id, and the worker gets it — the UI
    can follow the new run immediately via /api/run/<id> (start race: the
    record does not exist on disk yet at response time)."""

    calls = []
    done = threading.Event()

    def fake_run_loop(*a, **k):
        calls.append(k)
        done.set()
        return {}

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    status, body, _ = _req(f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t"})
    assert status == 200
    data = json.loads(body)
    assert data["run_id"].endswith("-t")
    assert done.wait(timeout=5)
    assert calls[0]["run_id"] == data["run_id"]


def test_post_runs_with_vars(fabrikant_url, monkeypatch):
    """vars (K=V) land as initial_vars in the run_loop call."""

    calls = []
    done = threading.Event()

    def fake_run_loop(*a, **k):
        calls.append(k)
        done.set()
        return {}

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    status, body, _ = _req(
        f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t", "vars": {"issue_number": "42"}}
    )
    assert status == 200
    assert json.loads(body)["started"] is True
    assert done.wait(timeout=5)
    assert calls[0]["initial_vars"] == {"issue_number": "42"}


def test_post_runs_operator_note_stays_out_of_display_note(fabrikant_url, monkeypatch):
    calls = []
    done = threading.Event()

    def fake_run_loop(*a, **k):
        calls.append(k)
        done.set()
        return {}

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    status, body, _ = _req(
        f"{fabrikant_url}/api/runs",
        "POST",
        {"project": "uitest", "loop": "t", "note": "relay #7 s1", "operator_note": ""},
    )
    assert status == 200 and json.loads(body)["started"] is True
    assert done.wait(timeout=5)
    assert calls[0]["note"] == "relay #7 s1"
    assert calls[0]["operator_note"] == ""


def test_post_runs_without_operator_note_keeps_old_call_shape(fabrikant_url, monkeypatch):
    calls = []
    done = threading.Event()

    def fake_run_loop(*a, **k):
        calls.append(k)
        done.set()
        return {}

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    status, _, _ = _req(f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t"})
    assert status == 200
    assert done.wait(timeout=5)
    assert "operator_note" not in calls[0]


def test_post_runs_operator_note_must_be_string(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t", "operator_note": 42})
    assert status == 400


def test_post_runs_vars_not_dict(fabrikant_url):
    status, _, _ = _req(
        f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t", "vars": "issue_number=42"}
    )
    assert status == 400


def test_post_runs_bad_json(fabrikant_url):
    req = urllib.request.Request(f"{fabrikant_url}/api/runs", data=b"{bad", method="POST")
    try:
        urllib.request.urlopen(req)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    assert code == 400


def test_post_runs_missing_fields(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/runs", "POST", {"project": "uitest"})
    assert status == 400


def test_post_runs_project_busy_queues(fabrikant_url, monkeypatch):
    """Project at limit → 202 + queued record instead of 409; start after a slot frees up (ADR 0015/0028)."""
    from fabrikant import runs

    done = threading.Event()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: done.set())
    monkeypatch.setattr(runs, "max_parallel_for", lambda _n: 1)
    claim = runs.claim_run("uitest", "other")
    assert claim is not None
    try:
        status, body, _ = _req(f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t"})
        data = json.loads(body)
        assert status == 202
        assert data["queued"] is True and data["started"] is False
        assert runs.get_run(data["run_id"], "uitest")["status"] == "queued"
        assert not done.wait(0.2)
    finally:
        claim.release()
    assert done.wait(5)


def test_post_chat(fabrikant_url, monkeypatch):
    from fabrikant.server import endpoints_runs as srv  # _chat/decide_run_gate moved there with the run endpoints

    monkeypatch.setattr(srv, "_chat", lambda msg, proj="", req_id="", who=None, tool_user=None: "answer")
    status, body, _ = _req(f"{fabrikant_url}/api/chat", "POST", {"message": "hello"})
    assert status == 200
    assert json.loads(body)["reply"] == "answer"


def test_post_chat_missing_message(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/chat", "POST", {})
    assert status == 400


def test_post_chat_cancel(fabrikant_url):
    status, body, _ = _req(f"{fabrikant_url}/api/chat/cancel", "POST", {"req_id": "xyz"})
    assert status == 200
    assert json.loads(body)["ok"] is False


def test_post_chat_cancel_missing(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/chat/cancel", "POST", {})
    assert status == 400


def test_post_run_cancel_queued_books_canceled(fabrikant_url):
    rid = "20260103T000000Z-t-cancel"
    put_run("uitest", {"id": rid, "project": "uitest", "loop": "t", "status": "queued"})
    status, body, _ = _req(
        f"{fabrikant_url}/api/run/{rid}/cancel", "POST", {"project": "uitest", "note": "operator abort"}
    )
    assert status == 200
    data = json.loads(body)
    assert data["cancel_requested"] is True and data["cancelled"] is True
    assert data["run_id"] == rid and data["status"] == "canceled"
    stored = stored_run(rid, "uitest")
    assert stored["status"] == "canceled"
    assert stored["cancel_requested_at"] and stored["cancel_requested_by"] == "api:127.0.0.1"
    assert stored["cancel_requested_note"] == "operator abort"


def test_post_run_cancel_running_records_only_request(fabrikant_url):
    rid = "20260104T000000Z-t-cancel-running"
    put_run("uitest", {"id": rid, "project": "uitest", "loop": "t", "status": "running"})
    status, body, _ = _req(
        f"{fabrikant_url}/api/run/{rid}/cancel", "POST", {"project": "uitest", "note": "operator abort"}
    )
    assert status == 200
    data = json.loads(body)
    assert data["status"] == "running"
    assert data["cancel_requested"] is True and data["cancelled"] is False
    stored = stored_run(rid, "uitest")
    assert stored["status"] == "running"
    assert stored["cancel_requested_at"] and stored["cancel_requested_by"] == "api:127.0.0.1"
    assert stored["cancel_requested_note"] == "operator abort"


def test_post_run_cancel_terminal_refused(fabrikant_url):
    status, body, _ = _req(f"{fabrikant_url}/api/run/{RUN_ID}/cancel", "POST", {"project": "uitest"})
    assert status == 409
    err = json.loads(body)["error"].lower()
    assert "cancel" in err or "abgebrochen" in err


def test_post_approve(fabrikant_url, monkeypatch):
    from fabrikant.server import endpoints_runs as srv  # _chat/decide_run_gate moved there with the run endpoints

    monkeypatch.setattr(srv, "decide_run_gate", lambda proj, rid, approve, note, actor: ("ok-resume", True))
    status, body, _ = _req(f"{fabrikant_url}/api/approve", "POST", {"project": "uitest", "run_id": RUN_ID})
    assert status == 200
    data = json.loads(body)
    assert data["reply"] == "ok-resume"
    assert data["resumed"] is True


def test_post_approve_lock_busy(fabrikant_url, monkeypatch):
    """Lock busy → resumed=False, the UI should not poll but show the reason."""
    from fabrikant.server import endpoints_runs as srv  # _chat/decide_run_gate moved there with the run endpoints

    monkeypatch.setattr(
        srv, "decide_run_gate", lambda proj, rid, approve, note, actor: ("⚠ uitest is already running.", False)
    )
    status, body, _ = _req(f"{fabrikant_url}/api/approve", "POST", {"project": "uitest", "run_id": RUN_ID})
    assert status == 200
    assert json.loads(body)["resumed"] is False


def test_post_reject_missing(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/reject", "POST", {"project": "uitest"})
    assert status == 400


def test_post_reject(fabrikant_url, monkeypatch):
    from fabrikant.server import endpoints_runs as srv  # _chat/decide_run_gate moved there with the run endpoints

    seen = {}

    def decide(proj, rid, approve, note, actor):
        seen.update(approve=approve, note=note, actor=actor.name)
        return "⊘ rejected", False

    monkeypatch.setattr(srv, "decide_run_gate", decide)
    body = {"project": "uitest", "run_id": RUN_ID, "note": "not now"}
    status, body, _ = _req(f"{fabrikant_url}/api/reject", "POST", body)
    assert status == 200
    data = json.loads(body)
    assert data["reply"] == "⊘ rejected"
    assert data["resumed"] is False
    assert seen == {"approve": False, "note": "not now", "actor": "api:127.0.0.1"}


def test_post_llm_missing_provider(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/llm", "POST", {})
    assert status == 400


def test_post_branch(fabrikant_url, monkeypatch):
    import fabrikant.branches as br

    saved = []
    monkeypatch.setattr(br, "save_override", lambda name, branch: saved.append((name, branch)))
    monkeypatch.setattr(br, "list_branches", lambda root: [])
    status, body, _ = _req(f"{fabrikant_url}/api/projects/uitest/branch", "POST", {"branch": "dev"})
    assert status == 200
    assert saved == [("uitest", "dev")]


def test_post_branch_unknown_project(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/projects/nonexistent/branch", "POST", {"branch": "dev"})
    assert status == 404


def test_post_branch_no_repo(fabrikant_url, monkeypatch):
    import fabrikant.branches as br

    # Project without repo → 400
    monkeypatch.setattr(br, "list_branches", lambda root: [])
    # spec without repo: write a new project
    from fabrikant import config as cfg

    pdir = cfg.PROJECTS_DIR
    (pdir / "norepo.fabrikant.yaml").write_text(
        f'name: norepo\nroot: {pdir.parent}\nloops:\n  t:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )
    status, _, _ = _req(f"{fabrikant_url}/api/projects/norepo/branch", "POST", {"branch": "dev"})
    assert status == 400


def test_post_unknown_route(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/no-such-route", "POST", {})
    assert status == 404


# ---------------------------------------------------------------- Auth
@pytest.mark.parametrize(
    ("lang", "error"),
    [
        ("en", "access denied (origin/token)"),
        ("de", "zugriff verweigert (Origin/Token)"),
    ],
)
def test_post_origin_rejected(fabrikant_url, monkeypatch, lang, error):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    status, body, _ = _req(
        f"{fabrikant_url}/api/chat", "POST", {"message": "x"}, headers={"Origin": "http://evil.example"}
    )
    assert status == 403
    assert json.loads(body)["error"] == error


@pytest.mark.parametrize(
    ("lang", "error"),
    [("en", "access denied (origin)"), ("de", "zugriff verweigert (Origin)")],
)
def test_post_origin_rejected_with_auth_enabled(fabrikant_url, monkeypatch, lang, error):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    status, body, _ = _req(
        f"{fabrikant_url}/api/chat", "POST", {"message": "x"}, headers={"Origin": "http://evil.example"}
    )
    assert status == 403
    assert json.loads(body)["error"] == error


def test_post_token_required(fabrikant_url, monkeypatch):
    monkeypatch.setenv("FABRIKANT_TOKEN", "sekret")
    status, _, _ = _req(f"{fabrikant_url}/api/chat", "POST", {"message": "x"})
    assert status == 403
    status, body, _ = _req(
        f"{fabrikant_url}/api/chat", "POST", {"message": "x"}, headers={"Authorization": "Bearer sekret"}
    )
    assert status == 200


# ---------------------------------------------------------------- Pause/Disable (ADR 0019)
def test_post_projects_registers_paused(fabrikant_url, tmp_path):
    repo = tmp_path / "svc"
    (repo / ".fabrikant").mkdir(parents=True)
    (repo / ".fabrikant" / "fabrikant.yaml").write_text(
        f"root: {repo}\nloops:\n  l1:\n    steps:\n      - type: shell\n        cmd: echo hi\n"
    )
    status, body, _ = _req(f"{fabrikant_url}/api/projects", "POST", {"path": str(repo), "paused": True})
    assert status == 200
    payload = json.loads(body)
    assert payload["ok"] and payload["project"] == "svc" and payload["paused"] is True
    _, projects, _ = _get(f"{fabrikant_url}/api/projects")
    project = next(p for p in json.loads(projects) if p["name"] == "svc")
    assert project["state"]["state"] == "paused"


def test_post_projects_validation_errors(fabrikant_url, tmp_path):
    url = f"{fabrikant_url}/api/projects"
    assert _req(url, "POST", {})[0] == 400
    assert _req(url, "POST", {"path": "  "})[0] == 400
    assert _req(url, "POST", {"path": str(tmp_path), "paused": "yes"})[0] == 400
    assert _req(url, "POST", {"path": str(tmp_path / "missing")})[0] == 400


def test_post_state_roundtrip(fabrikant_url):
    status, body, _ = _req(f"{fabrikant_url}/api/projects/uitest/state", "POST", {"state": "paused", "loop": "t"})
    assert status == 200 and json.loads(body)["state"] == "paused"
    _, body, _ = _get(f"{fabrikant_url}/api/projects")
    loop = json.loads(body)[0]["loops"][0]
    assert loop["state"]["state"] == "paused" and loop["effective_state"] == "paused"
    status, _, _ = _req(f"{fabrikant_url}/api/projects/uitest/state", "POST", {"state": "active", "loop": "t"})
    assert status == 200


def test_projects_payload_loop_inherits_project_state_until(fabrikant_url):
    """A paused project hides a loop's own state; the UI needs the effective resume time."""
    until = "2999-01-01T00:00:00+00:00"
    status, _, _ = _req(f"{fabrikant_url}/api/projects/uitest/state", "POST", {"state": "paused", "until": until})
    assert status == 200
    _, body, _ = _get(f"{fabrikant_url}/api/projects")
    project = json.loads(body)[0]
    loop = project["loops"][0]
    assert project["state"] == {"state": "paused", "until": until}
    assert loop["state"]["state"] == "active"  # own state of the loop stays untouched
    assert loop["effective_state"] == "paused"  # inherited from the project
    assert loop["effective_until"] == until


def test_post_state_errors(fabrikant_url):
    url = f"{fabrikant_url}/api/projects/uitest/state"
    assert _req(url, "POST", {"state": "bogus"})[0] == 400
    assert _req(f"{fabrikant_url}/api/projects/nope/state", "POST", {"state": "paused"})[0] == 404
    assert _req(url, "POST", {"state": "paused", "loop": "zzz"})[0] == 404
    req = urllib.request.Request(url, data=b"{x", method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 400


@pytest.mark.parametrize("raw", [b"null", b"[]", b"\xff"])
def test_post_state_non_object_body_returns_400(fabrikant_url, raw):
    status, body = _post(f"{fabrikant_url}/api/projects/uitest/state", raw)
    assert status == 400
    assert json.loads(body)["error"] == "ungültiges JSON"


@pytest.mark.parametrize("length", ["abc", "-1"])
def test_post_state_invalid_content_length_returns_400(fabrikant_url, length):
    conn = http.client.HTTPConnection(fabrikant_url.removeprefix("http://"), timeout=5)
    conn.putrequest("POST", "/api/projects/uitest/state")
    conn.putheader("Content-Length", length)
    conn.endheaders()
    resp = conn.getresponse()
    assert resp.status == 400
    conn.close()


def test_post_state_requires_token(fabrikant_url, monkeypatch):
    monkeypatch.setenv("FABRIKANT_TOKEN", "s3cret")
    assert _req(f"{fabrikant_url}/api/projects/uitest/state", "POST", {"state": "paused"})[0] == 403


def test_post_runs_blocked_when_disabled(fabrikant_url):
    _req(f"{fabrikant_url}/api/projects/uitest/state", "POST", {"state": "disabled"})
    status, body, _ = _req(f"{fabrikant_url}/api/runs", "POST", {"project": "uitest", "loop": "t"})
    assert status == 409 and "deaktiviert" in body


# ---------------------------------------------------------------- helpers
def _post(url, raw: bytes):
    req = urllib.request.Request(url, data=raw, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_read_json_invalid_returns_400(fabrikant_url):
    status, body = _post(f"{fabrikant_url}/api/chat/cancel", b"{broken")
    assert status == 400
    assert json.loads(body)["error"] == "ungültiges JSON"


@pytest.mark.parametrize("raw", [b"null", b"[]", b'"text"'])
def test_read_json_non_object_returns_400(fabrikant_url, raw):
    status, body = _post(f"{fabrikant_url}/api/chat/cancel", raw)
    assert status == 400
    assert json.loads(body)["error"] == "ungültiges JSON"


def test_read_json_invalid_utf8_returns_400(fabrikant_url):
    status, body = _post(f"{fabrikant_url}/api/chat/cancel", b"\xff")
    assert status == 400
    assert json.loads(body)["error"] == "ungültiges JSON"


def test_read_json_empty_body_is_empty_object(fabrikant_url):
    status, body = _post(f"{fabrikant_url}/api/chat/cancel", b"")
    assert status == 400
    assert json.loads(body)["error"] == "req_id nötig"  # {} parsed, not a JSON error


@pytest.mark.parametrize("length", ["abc", "-1"])
def test_read_json_invalid_content_length_returns_400(fabrikant_url, length):
    conn = http.client.HTTPConnection(fabrikant_url.removeprefix("http://"), timeout=5)
    conn.putrequest("POST", "/api/chat/cancel")
    conn.putheader("Content-Length", length)
    conn.endheaders()
    resp = conn.getresponse()
    assert resp.status == 400
    assert json.loads(resp.read())["error"] == "ungültiges JSON"
    conn.close()


def test_read_json_valid(fabrikant_url):
    status, body = _post(f"{fabrikant_url}/api/chat/cancel", b'{"req_id": "x"}')
    assert status == 200
    assert json.loads(body)["ok"] is False


def test_query_params_decodes_url_encoding():
    h = FabrikantHandler.__new__(FabrikantHandler)
    h.path = "/api/runs?project=my%20proj&limit=5&flag=&x=a%3Db"
    assert h._query_params() == {"project": "my proj", "limit": "5", "flag": "", "x": "a=b"}


def test_query_params_without_query():
    h = FabrikantHandler.__new__(FabrikantHandler)
    h.path = "/api/runs"
    assert h._query_params() == {}


def test_retry_now_passes_bare_actor(fabrikant_url, monkeypatch):
    """started_by carries the name as with POST /api/runs — no ``user:``/``api:`` prefix (ADR 0030)."""
    from fabrikant import retry_chains

    seen = {}

    def fake_retry_now(project, loop, key, actor=None):
        seen["actor"] = actor
        return "rid"

    monkeypatch.setattr(retry_chains, "retry_now", fake_retry_now)
    status, body, _ = _req(
        f"{fabrikant_url}/api/retry-chains/retry-now",
        "POST",
        {"project": "uitest", "loop": "t", "trigger_key": "cron:* * * * *"},
    )
    assert status == 200 and json.loads(body)["run_id"] == "rid"
    assert seen["actor"] is None  # without auth: no name, not "api:<ip>"


def test_corrupt_chain_store_keeps_dashboard_up(fabrikant_url, fabrikant_home):
    (fabrikant_home / "state" / "retry-chains.json").write_text("{truncated")
    status, _, _ = _get(f"{fabrikant_url}/api/projects")
    assert status == 200


# ---------------------------------------------------------------- PUT /api/projects/<name>/spec
def test_put_spec_happy_path(fabrikant_url, fabrikant_home):
    """PUT stores loops + top-level fields; comments survive; GET sees the change."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    spec_file.write_text("# Header comment\n" + spec_file.read_text())
    body = {
        "description": "new",
        "max_parallel": 2,
        "loops": {
            "t": {
                "description": "loop-t",
                "triggers": [{"type": "manual"}],
                "steps": [{"type": "shell", "name": "a2", "cmd": "true"}],
            }
        },
    }
    status, resp, _ = _req(f"{fabrikant_url}/api/projects/uitest/spec", "PUT", body)
    assert status == 200
    data = json.loads(resp)
    assert data["ok"] is True
    assert data["spec"]["description"] == "new"
    assert data["spec"]["max_parallel"] == 2
    text = spec_file.read_text()
    assert "# Header comment" in text  # comment preservation (ruamel round-trip)
    assert "name: a2" in text
    status, resp, _ = _get(f"{fabrikant_url}/api/projects/uitest/spec")
    assert status == 200
    assert json.loads(resp)["loops"]["t"]["steps"][0]["name"] == "a2"


def test_put_spec_base_hash_conflict_409(fabrikant_url, fabrikant_home):
    """Stale base_hash (external change) → 409, file stays untouched."""
    from fabrikant.specs import spec_hash

    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    before = spec_file.read_text()
    status, resp, _ = _req(
        f"{fabrikant_url}/api/projects/uitest/spec", "PUT", {"description": "x", "base_hash": "0" * 64}
    )
    assert status == 409
    assert "extern" in json.loads(resp)["error"]
    assert spec_file.read_text() == before
    # Correct current hash → save goes through.
    status, resp, _ = _req(
        f"{fabrikant_url}/api/projects/uitest/spec", "PUT", {"description": "x", "base_hash": spec_hash(spec_file)}
    )
    assert status == 200
    assert json.loads(resp)["spec"]["_hash"] == spec_hash(spec_file)


def test_put_spec_invalid_returns_400_and_keeps_file(fabrikant_url, fabrikant_home):
    """Validation error → 400 with message, file stays untouched."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    before = spec_file.read_text()
    status, resp, _ = _req(
        f"{fabrikant_url}/api/projects/uitest/spec", "PUT", {"loops": {"t": {"steps": [{"type": "shell"}]}}}
    )
    assert status == 400
    assert "shell ohne cmd" in json.loads(resp)["error"]
    assert spec_file.read_text() == before


def test_put_spec_unknown_project_returns_404(fabrikant_url):
    status, _, _ = _req(f"{fabrikant_url}/api/projects/nonexistent/spec", "PUT", {"description": "x"})
    assert status == 404


def test_put_spec_unknown_field_returns_400(fabrikant_url):
    status, resp, _ = _req(f"{fabrikant_url}/api/projects/uitest/spec", "PUT", {"name": "x"})
    assert status == 400
    assert "unknown fields" in json.loads(resp)["error"]


# ---------------------------------------------------------------- Connections (ADR 0052)
CONN_BODY = {
    "kind": "agent",
    "driver": "opencode",
    "endpoint": "http://127.0.0.1:4096",
    "model": "llama/q",
    "secret": "pw-secret-123",
}


def _put_conn(url, name, body):
    return _req(f"{url}/api/connections/{name}", "PUT", body, {"Content-Type": "application/json"})


def test_connections_put_get_delete_roundtrip_hides_secret(fabrikant_url):
    status, body, _ = _put_conn(fabrikant_url, "oc", CONN_BODY)
    assert status == 200, body
    status, body, _ = _get(f"{fabrikant_url}/api/connections")
    data = json.loads(body)
    assert status == 200 and "pw-secret-123" not in body
    oc = next(c for c in data["connections"] if c["name"] == "oc")
    assert oc["secret_set"] is True and oc["source"] == "db"
    assert "opencode" in data["drivers"]["agent"] and "http" in data["drivers"]["llm"]
    assert data["min_masked_secret_len"] == secrets.MIN_SECRET_LEN  # UI hint for short secrets
    status, _, _ = _req(f"{fabrikant_url}/api/connections/oc", "DELETE")
    assert status == 200
    status, _, _ = _req(f"{fabrikant_url}/api/connections/oc", "DELETE")
    assert status == 404


def test_connection_test_endpoint(fabrikant_url, monkeypatch):
    from fabrikant import connection_check

    _put_conn(fabrikant_url, "oc", CONN_BODY)
    seen = []
    monkeypatch.setattr(
        connection_check,
        "create_backend",
        lambda *a: seen.append(a) or type("B", (), {"health": lambda self: True, "diagnose": lambda self: None})(),
    )
    status, body, _ = _req(f"{fabrikant_url}/api/connections/oc/test", "POST")
    data = json.loads(body)
    assert status == 200 and data["ok"] is True and isinstance(data["elapsed_ms"], int)
    assert "pw-secret-123" not in body and seen  # the stored secret reaches the backend, never the answer
    status, _, _ = _req(f"{fabrikant_url}/api/connections/nope/test", "POST")
    assert status == 404
    # ``kind`` picks between connections of the same name: `oc` is an agent connection only.
    assert _req(f"{fabrikant_url}/api/connections/oc/test?kind=agent", "POST")[0] == 200
    assert _req(f"{fabrikant_url}/api/connections/oc/test?kind=llm", "POST")[0] == 404
    assert _req(f"{fabrikant_url}/api/connections/oc/test?kind=bogus", "POST")[0] == 404


def test_builtin_opencode_connection_is_listed_as_chat_llm(fabrikant_url):
    """A built-in opencode LLM connection (free models) shows up in the chat dropdown data as the opencode CLI.
    (The browser case of the dropdown follows with tests/test_llm_select_browser.py, PR #360.)"""
    body = {"kind": "llm", "driver": "opencode", "endpoint": "", "model": "deepseek-v4.1-flash-free"}
    status, resp, _ = _put_conn(fabrikant_url, "free", body)
    assert status == 200, resp
    status, resp, _ = _get(f"{fabrikant_url}/api/connections")
    assert json.loads(resp)["drivers"]["llm"].count("opencode") == 1  # selectable as an LLM driver in the UI
    status, resp, _ = _get(f"{fabrikant_url}/api/llm")
    assert status == 200
    free = next(p for p in json.loads(resp)["providers"] if p["name"] == "free")
    assert free == {
        "name": "free",
        "url": "",
        "cli": "opencode",
        "model": "deepseek-v4.1-flash-free",
        "models": [],
        "has_key": False,
    }
    status, _, _ = _req(f"{fabrikant_url}/api/llm", "POST", {"provider": "free"}, {"Content-Type": "application/json"})
    assert status == 200


def test_connections_put_without_secret_keeps_it_and_clear_removes_it(fabrikant_url):
    _put_conn(fabrikant_url, "oc", CONN_BODY)
    _put_conn(fabrikant_url, "oc", {k: v for k, v in CONN_BODY.items() if k != "secret"} | {"model": "p/other"})
    assert next(c for c in connections.list_connections() if c.name == "oc").secret == "pw-secret-123"
    _put_conn(fabrikant_url, "oc", {k: v for k, v in CONN_BODY.items() if k != "secret"} | {"clear_secret": True})
    assert next(c for c in connections.list_connections() if c.name == "oc").secret == ""


def test_connections_put_invalid_is_400(fabrikant_url):
    status, body, _ = _put_conn(fabrikant_url, "oc", {**CONN_BODY, "driver": "nope"})
    assert status == 400 and "unbekannt" in json.loads(body)["error"]


@pytest.mark.parametrize(
    ("mode", "secret"),
    [("api_key", "sk-ant-api03-api-key"), ("subscription", "sk-ant-oat01-sub-token")],
)
def test_connections_put_get_auth_mode_roundtrip_hides_secret(fabrikant_url, mode, secret):
    body = {
        "kind": "agent",
        "driver": "claude_code",
        "endpoint": "",
        "model": "sonnet",
        "secret": secret,
        "auth_mode": mode,
    }
    status, resp, _ = _put_conn(fabrikant_url, "claude", body)
    assert status == 200, resp
    assert json.loads(resp)["connection"]["auth_mode"] == mode
    status, resp, _ = _get(f"{fabrikant_url}/api/connections")
    assert status == 200 and secret not in resp
    got = next(c for c in json.loads(resp)["connections"] if c["name"] == "claude")
    assert got["auth_mode"] == mode and got["secret_set"] is True


def test_connections_put_claude_code_secret_needs_a_matching_auth_mode(fabrikant_url):
    base = {
        "kind": "agent",
        "driver": "claude_code",
        "endpoint": "",
        "model": "sonnet",
        "secret": "sk-ant-oat01-token",
    }
    status, resp, _ = _put_conn(fabrikant_url, "claude", {**base, "auth_mode": ""})
    assert status == 400
    error = json.loads(resp)["error"]
    assert "claude" in error and "auth_mode" in error and "sk-ant-oat01-token" not in error
    # A client that does not know the field can still save.
    status, resp, _ = _put_conn(fabrikant_url, "claude", base)
    saved = json.loads(resp)["connection"]
    assert status == 200 and saved["auth_mode"] == "" and saved["secret_set"] is True
    status, resp, _ = _put_conn(fabrikant_url, "claude", {**base, "auth_mode": "api_key"})
    assert status == 400
    error = json.loads(resp)["error"]
    assert "sk-ant-api" in error and "sk-ant-oat01-token" not in error
    status, resp, _ = _put_conn(
        fabrikant_url, "claude", {**base, "secret": "sk-ant-api03-key", "auth_mode": "subscription"}
    )
    assert status == 400
    error = json.loads(resp)["error"]
    assert "sk-ant-api" in error and "sk-ant-api03-key" not in error
    status, resp, _ = _put_conn(fabrikant_url, "claude", {**base, "auth_mode": "bogus"})
    error = json.loads(resp)["error"]
    assert status == 400 and "auth_mode" in error and "bogus" not in error


def test_connections_put_refuses_auth_mode_for_non_claude_code(fabrikant_url):
    status, resp, _ = _put_conn(fabrikant_url, "oc", {**CONN_BODY, "auth_mode": "api_key"})
    assert status == 400
    error = json.loads(resp)["error"]
    assert "oc" in error and "auth_mode" in error and "pw-secret-123" not in error
    llm_body = {
        "kind": "llm",
        "driver": "http",
        "endpoint": "http://h/v1/chat/completions",
        "model": "m",
        "secret": "key-secret-123",
        "auth_mode": "subscription",
    }
    status, resp, _ = _put_conn(fabrikant_url, "llm", llm_body)
    assert status == 400
    error = json.loads(resp)["error"]
    assert "auth_mode" in error and "key-secret-123" not in error


def test_connections_update_keeping_stored_claude_secret_checks_the_submitted_auth_mode(fabrikant_url):
    secret = "sk-ant-oat01-stored"
    body = {
        "kind": "agent",
        "driver": "claude_code",
        "endpoint": "",
        "model": "sonnet",
        "secret": secret,
        "auth_mode": "subscription",
    }
    assert _put_conn(fabrikant_url, "claude", body)[0] == 200
    update = {k: v for k, v in body.items() if k != "secret"} | {"auth_mode": "api_key"}
    status, resp, _ = _put_conn(fabrikant_url, "claude", update)
    assert status == 400
    error = json.loads(resp)["error"]
    assert "sk-ant-api" in error and secret not in error
    update = {k: v for k, v in body.items() if k not in ("secret", "auth_mode")}
    status, resp, _ = _put_conn(fabrikant_url, "claude", update)
    assert status == 200 and json.loads(resp)["connection"]["auth_mode"] == "subscription"
    status, resp, _ = _put_conn(fabrikant_url, "claude", {**update, "auth_mode": ""})
    assert status == 400
    error = json.loads(resp)["error"]
    assert "auth_mode" in error and secret not in error
    # Updating the model while keeping the stored secret and mode works.
    status, resp, _ = _put_conn(
        fabrikant_url, "claude", {k: v for k, v in body.items() if k != "secret"} | {"model": "opus"}
    )
    assert status == 200
    assert json.loads(resp)["connection"]["auth_mode"] == "subscription"
    assert secret not in resp


@pytest.mark.parametrize(
    ("start", "change"),
    [
        (
            {
                "driver": "claude_code",
                "endpoint": "",
                "model": "sonnet",
                "secret": "sk-ant-oat01-old",
                "auth_mode": "subscription",
            },
            {"driver": "opencode", "endpoint": "http://127.0.0.1:4096", "model": "p/m", "auth_mode": ""},
        ),
        (
            {"driver": "opencode", "endpoint": "http://127.0.0.1:4096", "model": "p/m", "secret": "pw-old-opencode"},
            {"driver": "claude_code", "endpoint": "", "model": "sonnet", "auth_mode": "subscription"},
        ),
    ],
    ids=["claude-to-opencode", "opencode-to-claude"],
)
def test_connections_put_driver_change_cannot_keep_the_stored_secret(fabrikant_url, start, change):
    assert _put_conn(fabrikant_url, "c", {"kind": "agent", **start})[0] == 200
    status, resp, _ = _put_conn(fabrikant_url, "c", {"kind": "agent", **change})
    assert status == 400
    error = json.loads(resp)["error"]
    assert "secret" in error.lower() and start["secret"] not in error
    # Entering a new secret works.
    new_secret = "sk-ant-api03-new" if change["driver"] == "claude_code" else "pw-new"
    body = {"kind": "agent", **change, "secret": new_secret}
    if change["driver"] == "claude_code":
        body["auth_mode"] = "api_key"
    assert _put_conn(fabrikant_url, "c", body)[0] == 200
    # Clearing the old secret works too.
    clear = {"kind": "agent", **change, "clear_secret": True}
    assert _put_conn(fabrikant_url, "c", clear)[0] == 200


def test_connections_put_llm_driver_change_cannot_keep_the_stored_secret(fabrikant_url):
    start = {
        "kind": "llm",
        "driver": "http",
        "endpoint": "http://h/v1/chat/completions",
        "model": "m",
        "secret": "key-secret-123",
    }
    assert _put_conn(fabrikant_url, "c", start)[0] == 200
    change = {"kind": "llm", "driver": "claude", "endpoint": "", "model": "sonnet"}
    status, resp, _ = _put_conn(fabrikant_url, "c", change)
    assert status == 400
    error = json.loads(resp)["error"]
    assert "secret" in error.lower() and start["secret"] not in error
    assert _put_conn(fabrikant_url, "c", {**change, "secret": "sk-ant-new"})[0] == 200
    assert _put_conn(fabrikant_url, "c", {**change, "clear_secret": True})[0] == 200


def test_connections_put_roundtrips_the_models_list(fabrikant_url):
    """ADR 0052 amendment: PUT carries ``models`` (id + optional pricing), GET shows them back;
    an update without ``models`` keeps the stored list, an explicit empty list clears it."""
    body = {
        "kind": "llm",
        "driver": "http",
        "endpoint": "http://h/v1",
        "model": "qwen-big",
        "models": [{"id": "qwen-big"}, {"id": "qwen-small", "input_usd_per_mtok": 0.5}],
    }
    status, resp, _ = _put_conn(fabrikant_url, "multi", body)
    assert status == 200, resp
    assert json.loads(resp)["connection"]["models"] == body["models"]
    status, resp, _ = _get(f"{fabrikant_url}/api/connections")
    got = next(c for c in json.loads(resp)["connections"] if c["name"] == "multi")
    assert got["models"] == body["models"]  # the pricing fields survive the round trip
    # An update without ``models`` (e.g. only the endpoint changes) keeps the stored list.
    status, _, _ = _put_conn(
        fabrikant_url, "multi", {k: v for k, v in body.items() if k != "models"} | {"endpoint": "http://o/v1"}
    )
    assert status == 200
    status, resp, _ = _get(f"{fabrikant_url}/api/connections")
    got = next(c for c in json.loads(resp)["connections"] if c["name"] == "multi")
    assert got["models"] == body["models"] and got["endpoint"] == "http://o/v1"
    # An explicit empty list clears it.
    status, _, _ = _put_conn(fabrikant_url, "multi", {**body, "models": []})
    assert status == 200
    status, resp, _ = _get(f"{fabrikant_url}/api/connections")
    got = next(c for c in json.loads(resp)["connections"] if c["name"] == "multi")
    assert got["models"] == []


def test_connections_put_models_listed_for_the_chat_picker(fabrikant_url):
    """The chat model picker reads GET /api/llm: each provider carries its ``models`` list."""
    body = {
        "kind": "llm",
        "driver": "http",
        "endpoint": "http://h/v1",
        "model": "a",
        "models": [{"id": "a"}, {"id": "b"}],
    }
    assert _put_conn(fabrikant_url, "multi", body)[0] == 200
    status, resp, _ = _get(f"{fabrikant_url}/api/llm")
    prov = next(p for p in json.loads(resp)["providers"] if p["name"] == "multi")
    assert prov["models"] == [{"id": "a"}, {"id": "b"}]
    assert prov["model"] == "a"  # the default model stays independent of the list


def test_connections_put_bad_models_is_400(fabrikant_url):
    status, body, _ = _put_conn(fabrikant_url, "multi", {**CONN_BODY, "models": [{"no_id": 1}]})
    assert status == 400 and "id" in json.loads(body)["error"]
    status, body, _ = _put_conn(fabrikant_url, "multi", {**CONN_BODY, "models": "not-a-list"})
    assert status == 400


def test_connections_writes_need_admin_reads_need_viewer():
    assert auth.required_role("GET", "/api/connections") == auth.VIEWER
    assert auth.required_role("PUT", "/api/connections/x") == auth.ADMIN
    assert auth.required_role("DELETE", "/api/connections/x") == auth.ADMIN


def test_get_run_includes_cost_rollup(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/run/{RUN_ID}")
    assert status == 200
    cost = json.loads(body)["cost"]
    assert cost["total_tokens"] == 0 and cost["steps"] == []


def test_get_run_events(fabrikant_url):
    """#128: GET /api/run/<id>/events returns the full session log (events/checkpoints/artifacts)."""
    from fabrikant import sessionlog

    lg = sessionlog.SessionLog(RUN_ID, "uitest", "t")
    lg.start()
    lg.event("step_start", step_name="a", step_type="shell")
    lg.event("prompt", step_name="a", step_type="agent", text="do it")
    lg.event("tool_call", step_name="a", step_type="agent", tool={"name": "bash"})
    lg.event("message", step_name="a", step_type="agent", text="done")
    lg.event(
        "step_done",
        step_name="a",
        step_type="shell",
        status="pass",
        duration_s=1.5,
        usage={"model": "m", "total_tokens": 10, "cost_usd": 0.01},
    )
    lg.artifact("a", "report", "/tmp/out.md")
    lg.finish("pass")

    status, body, _ = _get(f"{fabrikant_url}/api/run/{RUN_ID}/events")
    assert status == 200
    data = json.loads(body)
    kinds = [e["kind"] for e in data["events"]]
    assert {"run_start", "step_start", "step_done", "prompt", "tool_call", "message", "run_end"} <= set(kinds)
    assert len(data["artifacts"]) == 1 and data["artifacts"][0]["path"] == "/tmp/out.md"
    # step_done carries duration + usage as a redacted JSON string
    done = next(e for e in data["events"] if e["kind"] == "step_done")
    payload = json.loads(done["data"])
    assert payload["duration_s"] == 1.5 and payload["usage"]["total_tokens"] == 10


def test_get_run_events_missing(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/run/nonexistent/events")
    assert status == 404


def test_get_kpis_costs(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/kpis/costs?project=uitest")
    assert status == 200
    assert json.loads(body)["projects"]["uitest"]["runs"] >= 1


def test_get_kpis(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/kpis?project=uitest")
    assert status == 200
    assert json.loads(body)["projects"]["uitest"]["runs"] >= 1
    assert _get(f"{fabrikant_url}/api/kpis?from=nope")[0] == 400


def test_metrics_export_includes_kpis(fabrikant_url):
    status, body, _ = _get(f"{fabrikant_url}/api/metrics")
    assert status == 200 and "# TYPE fabrikant_kpi_defect_escape_rate gauge" in body


def test_get_kpis_costs_bad_date(fabrikant_url):
    status, _, _ = _get(f"{fabrikant_url}/api/kpis/costs?from=nope")
    assert status == 400


def test_get_model_stats(fabrikant_url):
    put_run(
        "uitest",
        {
            "id": "20260103T000000Z-t-ms",
            "project": "uitest",
            "loop": "t",
            "status": "pass",
            "started": "2026-01-03T00:00:00Z",
            "finished": "2026-01-03T00:01:00Z",
            "steps": [
                {
                    "name": "build",
                    "type": "agent",
                    "status": "pass",
                    "duration_s": 12.0,
                    "usage": {"provider": "opencode", "model": "m1", "total_tokens": 10, "cost_usd": 0.5},
                }
            ],
        },
    )
    status, body, _ = _get(f"{fabrikant_url}/api/projects/uitest/model-stats?loop=t&since=2026-01-01")
    assert status == 200
    data = json.loads(body)
    assert data["rows"][0]["model"] == "m1" and data["rows"][0]["runs"] == 1
    status, body, _ = _get(f"{fabrikant_url}/api/projects/uitest/model-stats?loop=other")
    assert status == 200 and json.loads(body)["rows"] == []
    assert _get(f"{fabrikant_url}/api/projects/uitest/model-stats?since=nope")[0] == 400


def test_spec_file_stays_inside_the_projects_directory(fabrikant_url, fabrikant_home):
    (fabrikant_home / "outside.fabrikant.yaml").write_text("name: outside\n")
    assert _get(f"{fabrikant_url}/api/projects/uitest/spec.yaml")[0] == 200
    assert _get(f"{fabrikant_url}/api/projects/../outside/spec.yaml")[0] == 404


def test_observability_endpoints_read_the_live_sinks(fabrikant_url, monkeypatch):
    """Alert tail, live run view and kill-switch status are consumable from the control plane (ADR 0091)."""
    from fabrikant import observability_live as live
    from fabrikant.observability import Correlation, Level, log_event

    monkeypatch.setattr(live, "ALERT_TAIL", live.AlertTailSink())
    monkeypatch.setattr(live, "LIVE_RUN_VIEW", live.LiveRunView())
    sinks = [live.ALERT_TAIL, live.LIVE_RUN_VIEW]
    for level in (Level.INFO, Level.ERROR):
        event = log_event(f"line {level.value}", Correlation(project="p", run_id="r1"), level)
        for sink in sinks:
            sink.handle(event)
    status, body, _ = _get(f"{fabrikant_url}/api/observability/alerts?limit=5")
    assert status == 200 and [a["message"] for a in json.loads(body)["alerts"]] == ["line error"]
    status, body, _ = _get(f"{fabrikant_url}/api/observability/alerts?limit=x")  # ignored
    assert status == 200 and len(json.loads(body)["alerts"]) == 1
    for bad_limit in ("9" * 5000, "%C2%B2"):  # huge digit string / non-ASCII digit: ignored, not 500
        status, body, _ = _get(f"{fabrikant_url}/api/observability/alerts?limit={bad_limit}")
        assert status == 200 and len(json.loads(body)["alerts"]) == 1
    status, body, _ = _get(f"{fabrikant_url}/api/run/r1/live")
    assert status == 200 and [e["message"] for e in json.loads(body)["events"]] == ["line info", "line error"]
    monkeypatch.setattr(live, "_kill_switch", None)
    status, body, _ = _get(f"{fabrikant_url}/api/observability/kill-switch")
    assert status == 200 and json.loads(body) == {
        "enabled": False,
        "consequence": None,
        "tripped": False,
        "blocked": False,
        "decisions": [],
    }
    live.configure_kill_switch({live.KILL_SWITCH_ENV: "pause"})
    status, body, _ = _get(f"{fabrikant_url}/api/observability/kill-switch")
    assert json.loads(body)["consequence"] == "pause" and json.loads(body)["blocked"] is False


def test_post_run_cancel_invalid_json_returns_400(fabrikant_url):
    status, _ = _post(f"{fabrikant_url}/api/run/20260103T000000Z-t-cancel/cancel", b"{broken")
    assert status == 400


def test_post_run_cancel_unknown_run_returns_404(fabrikant_url):
    status, body, _ = _req(
        f"{fabrikant_url}/api/run/20260103T000000Z-missing-cancel/cancel",
        "POST",
        {"project": "uitest"},
    )
    assert status == 404
    assert "error" in json.loads(body)
