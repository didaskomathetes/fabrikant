"""Contract test: the real ``fabrikant mcp`` subprocess driven by the SDK's own stdio client.

Runs in the normal CI job (no marker): it needs no browser and no network. Every await is bounded
by ``TIMEOUT_S`` so a hang fails fast instead of eating the job timeout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

TIMEOUT_S = 60
NOISY_SERVER = textwrap.dedent(
    """
    from fabrikant import mcp_server as m
    real = m.list_projects
    def noisy():
        print("engine chatter that must never reach the protocol stream")
        return real()
    m.list_projects = noisy
    m.serve_stdio(m.McpOptions())
    """
)


@pytest.fixture
def env(tmp_path):
    """Isolated FABRIKANT_DATA (projects) and FABRIKANT_HOME (state) with one valid project."""
    data, home, root = tmp_path / "data", tmp_path / "home", tmp_path / "root"
    (data / "projects").mkdir(parents=True)
    home.mkdir()
    root.mkdir()
    (data / "projects" / "demo.fabrikant.yaml").write_text(
        f"name: demo\nroot: {root}\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: 'true'}}\n"
    )
    return {
        "FABRIKANT_DATA": str(data),
        "FABRIKANT_HOME": str(home),
        "FABRIKANT_MCP_ALLOW_APPROVALS": "",
        "FABRIKANT_MCP_READONLY": "",
    }


def _params(env, *args: str, code: str | None = None) -> StdioServerParameters:
    argv = ["-c", code] if code else ["-m", "fabrikant", "mcp", *args]
    return StdioServerParameters(command=sys.executable, args=argv, env=env)


async def _session(params, fn):
    with anyio.fail_after(TIMEOUT_S):
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            return await fn(session)


def _run(params, fn):
    return anyio.run(_session, params, fn)


async def _names(session):
    return {t.name for t in (await session.list_tools()).tools}


def test_initialize_and_tool_list_with_annotations(env):
    async def go(session):
        return (await session.list_tools()).tools

    tools = _run(_params(env), go)
    names = {t.name for t in tools}
    assert {"list_projects", "get_spec", "validate_spec", "start_run", "list_runs"} <= names
    assert not names & {"approve_run", "reject_run", "propose_spec_change", "list_spec_proposals"}
    for t in tools:
        assert t.annotations is not None and t.annotations.open_world_hint is False
        assert t.annotations.read_only_hint is not None and t.annotations.destructive_hint is not None
        assert t.output_schema is not None


def test_flags_reveal_and_hide_tools(env):
    approvals = _run(_params(env, "--allow-approvals"), _names)  # accepted, offers nothing (ADR 0078)
    assert not approvals & {"approve_run", "reject_run", "propose_spec_change", "list_spec_proposals"}
    read_only = _run(_params(env, "--read-only", "--allow-approvals", "--allow-spec-write"), _names)
    assert "start_run" not in read_only and not read_only & {"approve_run", "create_decision_request"}


def test_read_tool_and_validate_spec(env):
    async def go(session):
        projects = await session.call_tool("list_projects", {})
        spec = await session.call_tool("get_spec", {"project": "demo"})
        valid = await session.call_tool("validate_spec", {"project": "demo"})
        missing = await session.call_tool("get_run", {"run_id": "ghost"})
        return projects, spec, valid, missing

    projects, spec, valid, missing = _run(_params(env), go)
    assert [p["name"] for p in projects.structured_content["projects"]] == ["demo"]
    assert spec.structured_content["_hash"] and "_path" not in spec.structured_content
    assert valid.structured_content["valid"] is True and valid.structured_content["count"] == 1
    assert missing.is_error


async def _spec_change(session):
    h = (await session.call_tool("get_spec", {"project": "demo"})).structured_content["_hash"]
    subject = {"base_hash": h, "patch": {"description": "changed"}, "reason": "clearer"}
    return await session.call_tool(
        "create_decision_request", {"kind": "spec_change", "subject": subject, "project": "demo"}
    )


def test_spec_change_over_the_wire_needs_the_flag_and_writes_nothing(env, tmp_path):
    """ADR 0078 stage 3: a spec change is a spec_change request — opt-in for MCP (--allow-spec-write), decided by a
    human; nothing is written by asking."""
    refused = _run(_params(env), _spec_change)
    assert refused.is_error and "allow-spec-write" in "".join(c.text for c in refused.content)

    res = _run(_params(env, "--allow-spec-write"), _spec_change)
    assert not res.is_error and res.structured_content["status"] == "pending"
    assert "changed" not in (tmp_path / "data" / "projects" / "demo.fabrikant.yaml").read_text()
    via_env = _run(_params({**env, "FABRIKANT_MCP_ALLOW_SPEC_WRITE": "1"}), _spec_change)
    assert not via_env.is_error


def test_engine_prints_do_not_corrupt_the_stream(env):
    async def go(session):
        return await session.call_tool("list_projects", {})

    res = _run(_params(env, code=NOISY_SERVER), go)
    assert not res.is_error and res.structured_content["count"] == 1


SEED_ORPHAN = """
import time
from fabrikant import runstore
STORE = runstore.STORE
STORE.create("demo", "orphan-1", {"id": "orphan-1", "project": "demo", "loop": "l", "status": "running"})
STORE.run_lease_claim("demo", "orphan-1", "other-host:1:x", time.time())
"""


def test_stdout_carries_only_jsonrpc_when_startup_recovery_logs(env):
    """The reaper's "not reaped" log (and every other startup log) must never reach stdout."""
    subprocess.run(
        [sys.executable, "-c", SEED_ORPHAN],
        env={**os.environ, **env},
        check=True,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
    )
    messages = (
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "contract-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "fabrikant", "mcp"],
        env={**os.environ, **env},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write("".join(json.dumps(m) + "\n" for m in messages))
        proc.stdin.flush()
        lines: list[str] = []
        seen_ids: set[int] = set()
        while seen_ids < {1, 2}:
            line = proc.stdout.readline()
            assert line, f"server closed stdout after ids {seen_ids}: {lines}"
            lines.append(line)
            message = json.loads(line)  # every stdout line must be JSON
            assert message.get("jsonrpc") == "2.0", line
            if "id" in message:
                seen_ids.add(message["id"])
        rest, stderr = proc.communicate(timeout=TIMEOUT_S)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    lines.extend(rest.splitlines(keepends=True))
    for line in lines:
        assert json.loads(line).get("jsonrpc") == "2.0", line
    assert "not reaped" in stderr
    assert proc.returncode == 0
