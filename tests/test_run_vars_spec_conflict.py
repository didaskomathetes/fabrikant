"""A run ``--var`` / API ``vars`` payload naming a spec ``vars:`` key is refused before the claim.

Spec vars are substituted into every loop when the spec loads (``expand_spec``), so a run var with
the same name would be silently ignored — the CLI exits non-zero and the API answers 400, with no
claim and no run record (no ``--force``).
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from fabrikant import cli, config, engine, runs
from fabrikant.specs import run_var_conflict, spec_var_keys

PROJECT = "varconf"


def _write_spec(projects_dir, *, spec_vars: str = "vars:\n  x: a\n") -> None:
    """A minimal valid project spec; ``spec_vars`` is the raw top-level ``vars:`` block ("" = none)."""
    root = projects_dir.parent / "root"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        f"name: {PROJECT}\nroot: {root}\nloops:\n  l:\n    steps:\n      - {{type: report, text: ok}}\n{spec_vars}"
    )


class _Args:
    def __init__(self, **kw):
        self.__dict__.update({"project": PROJECT, "loop": "l", "note": "", **kw})


class _Claim:
    """Stand-in for the run claim: records whether it was released."""

    scope = "scope"

    def __init__(self):
        self.released = False

    def release(self):
        self.released = True


# ------------------------------------------------------------------ helper (specs)


def test_spec_var_keys_and_conflict(projects_dir):
    _write_spec(projects_dir)
    assert spec_var_keys(PROJECT) == {"x"}
    assert run_var_conflict(PROJECT, {"x": "1", "z": "2"}) == "x"
    assert run_var_conflict(PROJECT, {"z": "2"}) is None
    assert run_var_conflict(PROJECT, {}) is None
    assert spec_var_keys("no-such-project") == set()


def test_spec_var_keys_without_vars_or_broken(projects_dir):
    _write_spec(projects_dir, spec_vars="")
    assert spec_var_keys(PROJECT) == set()
    assert run_var_conflict(PROJECT, {"x": "1"}) is None
    # A broken spec (vars not a mapping) must not raise — the run fails on its own validation later.
    _write_spec(projects_dir, spec_vars="vars: [not, a, mapping]\n")
    assert spec_var_keys(PROJECT) == set()


# ------------------------------------------------------------------ CLI


def test_cli_refuses_var_that_is_a_spec_var(projects_dir, monkeypatch, capsys):
    _write_spec(projects_dir)
    claims: list = []
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: claims.append(a) or _Claim())
    started: list = []
    monkeypatch.setattr(cli, "run_loop", lambda *a, **k: started.append(k) or {})
    with pytest.raises(SystemExit) as exc:
        cli.cmd_run(_Args(var=["x=b"]))
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "x" in out and "Spec-Variable" in out  # de message (suite default language)
    assert claims == []  # no claim taken…
    assert started == []  # …and no run started/recorded
    assert runs.list_runs(PROJECT) == []


def test_cli_run_var_without_spec_var_starts(projects_dir, monkeypatch):
    _write_spec(projects_dir)
    claim = _Claim()
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: claim)
    seen: dict = {}

    def fake_run_loop(project, loop, **kw):
        seen.update(kw)
        return {"id": "r1", "project": project, "loop": loop, "status": "pass", "steps": []}

    monkeypatch.setattr(cli, "run_loop", fake_run_loop)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_run(_Args(var=["y=b"]))
    assert exc.value.code == 0
    assert seen["initial_vars"] == {"y": "b"}
    assert claim.released


# ------------------------------------------------------------------ API


def _post(url: str, body: dict) -> tuple[int, str]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


@pytest.fixture
def api_url(tmp_path, monkeypatch, clean_token, live_server):
    """Live server with a project whose spec defines ``vars: {x: a}``."""
    projects = tmp_path / "projects"
    projects.mkdir()
    _write_spec(projects)
    monkeypatch.setattr(config, "PROJECTS_DIR", projects)
    return live_server()


def test_api_refuses_var_that_is_a_spec_var(api_url, monkeypatch):
    done = threading.Event()
    started: list = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: started.append(k) or done.set())
    status, body = _post(f"{api_url}/api/runs", {"project": PROJECT, "loop": "l", "vars": {"x": "b"}})
    assert status == 400
    assert "x" in json.loads(body)["error"]
    assert started == []
    assert not done.wait(0.2)
    assert runs.list_runs(PROJECT) == []  # no run record written


def test_api_run_var_without_spec_var_starts(api_url, monkeypatch):
    done = threading.Event()
    seen: list = []

    def fake_run_loop(*a, **k):
        seen.append(k)
        done.set()
        return {}

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    status, body = _post(f"{api_url}/api/runs", {"project": PROJECT, "loop": "l", "vars": {"y": "b"}})
    assert status == 200
    assert json.loads(body)["started"] is True
    assert done.wait(5)
    assert seen[0]["initial_vars"] == {"y": "b"}
