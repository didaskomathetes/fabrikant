"""CLI confirmation for irreversible ``fabrikant approve`` (#661)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from helpers import put_run

from fabrikant import cli
from fabrikant.decisions.model import DecisionRequest


class _Stdin:
    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _pending_merge():
    subject = {
        "run_id": "r1",
        "loop": "l",
        "step": "merge",
        "gate": "approval",
        "irreversible": True,
        "merge_action": "Merge PR #7 into main (squash)",
        "head_sha": "a" * 40,
    }
    return DecisionRequest(
        id="dr_" + "0" * 24,
        kind="step_run",
        source="run:r1",
        subject=subject,
        requested_by="run:r1",
        requested_at="2026-01-01T00:00:00Z",
        project="p",
        run_id="r1",
    )


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


@pytest.fixture
def merge_run(monkeypatch):
    put_run(
        "p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval", "started": "2026-01-01T00:00:00Z"}
    )
    seen: list[str] = []
    req = _pending_merge()
    monkeypatch.setattr(cli, "pending_request", lambda _run: req)
    monkeypatch.setattr(
        cli, "_decide_pending_request_gate", lambda run, approve, note: seen.append(str(approve)) or True
    )
    return seen


def _args(**kw):
    return SimpleNamespace(**{"run_id": "r1", "project": "p", "note": None, "wait": False, **kw})


def test_cli_approve_merge_asks_and_declines(merge_run, monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda prompt: print(prompt, end="") or "")
    with pytest.raises(SystemExit) as exc:
        cli.cmd_approve(_args())
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "Merge PR #7 into main (squash)" in out and "a" * 40 in out and "[y/N]" in out
    assert merge_run == []


def test_cli_approve_merge_accepts_on_yes_answer(merge_run, monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    cli.cmd_approve(_args(note="rejected: not yet"))
    out = capsys.readouterr().out
    assert "sounds like a rejection" in out and "Merge PR #7 into main (squash)" in out
    assert merge_run == ["True"]


def test_cli_approve_merge_skips_prompt_with_yes(merge_run, monkeypatch):
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("must not prompt with --yes"))
    cli.cmd_approve(_args(yes=True))
    assert merge_run == ["True"]


def test_cli_approve_merge_does_not_prompt_without_a_terminal(merge_run, monkeypatch):
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(False))
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("must not prompt without a TTY"))
    cli.cmd_approve(_args())
    assert merge_run == ["True"]


def test_cli_approve_merge_handles_eof_as_abort(merge_run, monkeypatch):
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))

    def _eof(_prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", _eof)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_approve(_args())
    assert exc.value.code == 1 and merge_run == []


def test_cli_approve_merge_without_head_prints_action(merge_run, monkeypatch, capsys):
    from dataclasses import replace

    req = _pending_merge()
    subject = {k: v for k, v in req.subject.items() if k != "head_sha"}
    monkeypatch.setattr(cli, "pending_request", lambda _run: replace(req, subject=subject))
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    cli.cmd_approve(_args())
    out = capsys.readouterr().out
    assert "Irreversible action: Merge PR #7 into main (squash)" in out and "Head" not in out
    assert merge_run == ["True"]


def test_cli_approve_legacy_merge_run_confirms_using_waiting_step(monkeypatch, capsys):
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "needs_approval",
            "waiting_step": "pr_merge",
            "approval": {"what": "Merge PR #7 into main"},
            "started": "2026-01-01T00:00:00Z",
        },
    )
    recorded: list[tuple] = []
    monkeypatch.setattr(cli, "pending_request", lambda _run: None)
    monkeypatch.setattr(cli, "_record_decision_result", lambda *a: recorded.append(a) or ("ok", True))
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    cli.cmd_approve(_args())
    out = capsys.readouterr().out
    assert "Merge PR #7 into main" in out and "Head" not in out
    assert recorded and recorded[0][2:] == (True, "")


def test_irreversible_context_ignores_other_request_kinds():
    other = DecisionRequest(
        id="dr_" + "2" * 24,
        kind="git_push",
        source="run:r1",
        subject={"step": "pr_merge", "irreversible": True},
        requested_by="run:r1",
        requested_at="2026-01-01T00:00:00Z",
        project="p",
        run_id="r1",
    )
    assert cli._irreversible_context({}, other) == {}
    assert cli._irreversible_context({"approval": {}}, None) == {}


def test_cli_approve_non_merge_does_not_prompt(monkeypatch):
    put_run(
        "p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval", "started": "2026-01-01T00:00:00Z"}
    )
    req = DecisionRequest(
        id="dr_" + "1" * 24,
        kind="step_run",
        source="run:r1",
        subject={"run_id": "r1", "loop": "l", "step": "apply", "gate": "approval"},
        requested_by="run:r1",
        requested_at="2026-01-01T00:00:00Z",
        project="p",
        run_id="r1",
    )
    seen: list[str] = []
    monkeypatch.setattr(cli, "pending_request", lambda _run: req)
    monkeypatch.setattr(
        cli, "_decide_pending_request_gate", lambda run, approve, note: seen.append(str(approve)) or True
    )
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("non-merge approval needs no prompt"))
    cli.cmd_approve(_args())
    assert seen == ["True"]


def test_cli_requests_approve_merge_asks_and_declines(monkeypatch, capsys):
    req = _pending_merge()
    responded: list[tuple] = []
    monkeypatch.setattr(cli.decision_service, "get", lambda _id: req)
    monkeypatch.setattr(cli.decision_service, "respond", lambda *a, **k: responded.append((a, k)) or req)
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda prompt: print(prompt, end="") or "")
    with pytest.raises(SystemExit) as exc:
        cli.main(["requests", "approve", req.id])
    assert exc.value.code == 1 and responded == []
    out = capsys.readouterr().out
    assert "Merge PR #7 into main (squash)" in out and "a" * 40 in out and "[y/N]" in out


@pytest.mark.parametrize("flag", ["--yes", "-y"])
def test_cli_requests_approve_merge_skips_prompt_with_yes(flag, monkeypatch):
    req = _pending_merge()
    responded: list[tuple] = []
    monkeypatch.setattr(cli.decision_service, "get", lambda _id: req)
    monkeypatch.setattr(cli.decision_service, "respond", lambda *a, **k: responded.append((a, k)) or req)
    monkeypatch.setattr(cli.decision_service, "status_label", lambda _req: "applied")
    monkeypatch.setattr(cli.sys, "stdin", _Stdin(True))
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("must not prompt with --yes"))
    cli.main(["requests", "approve", req.id, flag])
    assert len(responded) == 1
