"""Runtime variable ``{issue_commit_type}``: the Conventional Commits type an issue's labels ask for."""

import pytest

from fabrikant.hosting import Issue
from fabrikant.scheduler import _issue_commit_type, issue_vars
from fabrikant.spec_expand import RESERVED_VARS


def _commit_type(labels: list) -> str:
    return issue_vars(Issue(1, "t", "", "open", labels, ""))["issue_commit_type"]


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["bug"], "fix"),
        (["enhancement"], "feat"),
        (["documentation"], "docs"),
        (["Bug"], "fix"),
        (["hotfix"], "fix"),  # the label the hotfix template picks up
        (["p1", "bug", "ready for development"], "fix"),
        (["bug", "enhancement"], "feat"),  # the larger version bump wins
        (["documentation", "bug"], "fix"),
        (["question"], "chore"),
        ([], "chore"),
    ],
)
def test_type_follows_the_labels(labels, expected):
    assert _commit_type(labels) == expected
    assert _issue_commit_type([{"name": label} for label in labels]) == expected  # label objects


@pytest.mark.parametrize("labels", [None, [None], [{}], [{"name": None}]])
def test_missing_or_malformed_labels_give_chore(labels):
    assert _issue_commit_type(labels) == "chore"


def test_name_is_reserved():
    assert "issue_commit_type" in RESERVED_VARS
