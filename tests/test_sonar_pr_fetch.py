"""tests for scripts/sonar-pr-fetch.py: the posted quality report of a PR — found, missing, waiting, gh failure."""

from __future__ import annotations

import json
import os

import pytest
from helpers import load_script

fetch = load_script("sonar-pr-fetch.py", "sonar_pr_fetch")

_BODY = "## Quality-Report PR #123\n- Kennzahlen: coverage=85%\n\n<!-- fabrikant-quality sha=abc1234 -->"


@pytest.fixture
def gh_stub(tmp_path, monkeypatch):
    """`gh` stub driven by env: GH_AFTER = how many comment-list calls until a report id appears,
    GH_STATE = counter file, GH_BODY = JSON file with the comment body."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "gh"
    stub.write_text(
        """#!/bin/sh
case "$*" in
  *"repo view"*) echo "o/r" ;;
  *"issues/comments/"*) cat "$GH_BODY" ;;
  *comments*)
    n=$(cat "$GH_STATE" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "$GH_STATE"
    if [ "$n" -ge "$GH_AFTER" ]; then echo "9001"; fi
    ;;
  *) echo "stub: unhandled: $*" >&2; exit 3 ;;
esac
"""
    )
    stub.chmod(0o755)
    body = tmp_path / "body.json"
    body.write_text(json.dumps({"id": 9001, "body": _BODY}))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("GH_BODY", str(body))
    monkeypatch.setenv("GH_AFTER", "1")
    monkeypatch.setattr(fetch, "POLL_SECONDS", 0)  # no real sleeping in tests
    return tmp_path


def test_report_found_prints_body(gh_stub, capsys):
    assert fetch.main(["--pr", "123", "--repo", "o/r"]) == 0
    assert capsys.readouterr().out == _BODY + "\n"


def test_repo_defaults_to_the_workdir_repo(gh_stub, capsys):
    assert fetch.main(["--pr", "123"]) == 0  # without --repo: `gh repo view` returns o/r
    assert capsys.readouterr().out == _BODY + "\n"


def test_missing_report_is_a_note_not_an_error(gh_stub, capsys, monkeypatch):
    monkeypatch.setenv("GH_AFTER", "99")  # the report never appears
    assert fetch.main(["--pr", "123", "--repo", "o/r", "--wait", "0"]) == 0
    assert "No Sonar quality report on PR #123" in capsys.readouterr().out


def test_wait_polls_until_the_report_shows_up(gh_stub, capsys, monkeypatch):
    monkeypatch.setenv("GH_AFTER", "3")  # only on the third poll
    assert fetch.main(["--pr", "123", "--repo", "o/r", "--wait", "60"]) == 0
    assert capsys.readouterr().out == _BODY + "\n"


def test_gh_failure_exits_1_with_the_reason(tmp_path, monkeypatch, capsys):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "gh"
    stub.write_text('#!/bin/sh\necho "gh: Not Found (HTTP 404)" >&2\nexit 1\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    assert fetch.main(["--pr", "123", "--repo", "o/r"]) == 1
    assert "gh: Not Found (HTTP 404)" in capsys.readouterr().err
