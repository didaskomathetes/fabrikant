"""CLI package facade: split modules share the public surface and patch points."""

from __future__ import annotations

from typing import Any

import pytest

from fabrikant import cli
from fabrikant.cli import common, decisions, memory, parser, runs, system


def test_public_surface_aliases_split_implementations():
    assert cli.build_parser is parser.build_parser
    assert cli.main is parser.main
    assert cli.cmd_run is runs.cmd_run
    assert cli.cmd_approve is decisions.cmd_approve
    assert cli.cmd_memory is memory.cmd_memory
    assert cli.cmd_fetch is system.cmd_fetch
    assert cli.EXIT_OK is common.EXIT_OK
    assert cli._wake_sync is decisions._wake_sync


def test_rebinding_facade_attribute_reaches_every_split_module():
    original = cli.run_loop
    replacement = lambda *a, **k: {}  # noqa: E731
    setattr(cli, "run_loop", replacement)  # noqa: B010 - module-level __setattr__ forwarding
    try:
        assert runs.run_loop is replacement
        assert decisions.run_loop is replacement
    finally:
        setattr(cli, "run_loop", original)  # noqa: B010
    assert runs.run_loop is original
    assert decisions.run_loop is original


def test_rebinding_command_reaches_live_parser(monkeypatch):
    seen: list[Any] = []
    replacement = lambda args: seen.append(args)  # noqa: E731
    monkeypatch.setattr(cli, "cmd_run", replacement)
    assert cli.cmd_run is parser.cmd_run is runs.cmd_run is replacement
    cli.main(["run", "proj", "loop"])
    assert len(seen) == 1
    assert (seen[0].project, seen[0].loop) == ("proj", "loop")


def test_shared_state_rebinding_constant(monkeypatch):
    monkeypatch.setattr(cli, "WAIT_NOTICE_S", 2.0)
    assert common.WAIT_NOTICE_S == 2.0
    assert decisions.WAIT_NOTICE_S == 2.0


def test_unknown_attribute_raises_attribute_error():
    with pytest.raises(AttributeError, match="no attribute 'does_not_exist'"):
        _ = cli.does_not_exist
