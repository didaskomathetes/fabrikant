"""``scripts/check-commit-subject.py``: which PR titles pass the Conventional Commits check."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-commit-subject.py"
_spec = importlib.util.spec_from_file_location("check_commit_subject", SCRIPT)
assert _spec and _spec.loader
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


@pytest.mark.parametrize(
    "subject",
    [
        "feat: add a thing",
        "fix(review): discard changes",
        "docs(adr): record a decision",
        "chore(deps): bump docker/login-action from 3 to 4",
        "feat(runstore)!: remove the JSON backend",
        "refactor!: drop the old API",
    ],
)
def test_conventional_subjects_pass(subject):
    assert check.main([subject], {}) == 0


@pytest.mark.parametrize(
    "subject",
    [
        "",
        "Add a thing",
        "fabrikant: issue title (auto)",
        "feature: x",
        "fix : x",
        "fix:x",
        "fix: ",
        "Fix: x",
        "feat(): x",
        "fix: x\n",
    ],
)
def test_other_subjects_are_rejected_with_a_hint(subject, capsys):
    assert check.main([subject], {}) == 1
    assert "type(scope): description" in capsys.readouterr().err


def test_title_comes_from_the_environment_without_an_argument():
    assert check.main([], {"PR_TITLE": "ci: check titles"}) == 0
    assert check.main([], {}) == 1
