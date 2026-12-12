"""``scripts/release-latest.py``: which release tag gets the Docker ``latest`` tag (issue #145)."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release-latest.py"
_spec = importlib.util.spec_from_file_location("release_latest", SCRIPT)
assert _spec and _spec.loader
release_latest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_latest)

TAGS = ["v0.1.0", "v0.2.4", "v0.2.10", "v0.3.0", "v0.4.0rc1", "v1.0.0-beta.1", "nightly"]


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v0.3.0", True),  # highest release; pre-releases above it don't count
        ("v0.3.1", True),  # a new release not yet in the list (or already in it)
        ("v0.2.11", False),  # patch of an older line after 0.3.0
        ("v0.2.10", False),
        ("v0.4.0rc1", False),  # pre-releases never get latest
        ("v1.0.0-beta.1", False),
        ("nightly", False),
    ],
)
def test_only_the_highest_release_is_latest(tag, expected):
    assert release_latest.is_latest(tag, TAGS) is expected


def test_numeric_not_lexical_ordering():
    assert release_latest.is_latest("v0.10.0", ["v0.9.9", "v0.10.0"])
    assert not release_latest.is_latest("v0.9.9", ["v0.9.9", "v0.10.0"])


def test_first_release_is_latest():
    assert release_latest.is_latest("v0.1.0", [])


def test_reads_ls_remote_lines(capsys):
    lines = ["abc123\trefs/tags/v0.3.0\n", "def456\trefs/tags/v0.2.5\n", "\n"]
    assert release_latest.main(["v0.2.5"], lines) == 0
    assert capsys.readouterr().out == "false\n"
    assert release_latest.main(["v0.3.0"], lines) == 0
    assert capsys.readouterr().out == "true\n"


def test_usage_error_without_a_tag(capsys):
    assert release_latest.main([], []) == 2
    assert "Usage" in capsys.readouterr().err
