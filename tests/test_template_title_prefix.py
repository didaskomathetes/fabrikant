"""Templates ``develop`` and ``hotfix``: the ``title_prefix`` parameter of PR title and commit subject."""

import pytest
import yaml

from fabrikant import config, specs
from fabrikant.hosting import Issue
from fabrikant.scheduler import issue_vars
from fabrikant.spec_expand import substitute

DEFAULTS = {"develop": "fabrikant", "hotfix": "hotfix"}


def _titles(template: str, projects_dir, tmp_path, **params) -> tuple[str, str]:
    """(PR title, commit subject) of the expanded template."""
    declared = yaml.safe_load((config.PACKAGE_DIR / "templates" / f"{template}.loop.yaml").read_text())["params"]
    required = {name: "x" for name, default in declared.items() if default is None}
    spec = {"name": "p", "root": str(tmp_path), "loops": {"l": {"use": template, "with": {**required, **params}}}}
    (projects_dir / "p.fabrikant.yaml").write_text(yaml.safe_dump(spec))
    # The templates' prompt_file ("x" above) must exist next to the spec: load refuses a missing one.
    if "prompt_file" in required:
        (projects_dir / required["prompt_file"]).write_text("prompt\n")
    steps = {step["name"]: step for step in specs.load_projects()["p"]["loops"]["l"]["steps"]}
    return steps["pr"]["title"], steps["ship"]["commit"]["message"]


@pytest.mark.parametrize("template", DEFAULTS)
def test_default_prefix_is_unchanged(template, projects_dir, tmp_path):
    title, message = _titles(template, projects_dir, tmp_path)

    assert title == f"{DEFAULTS[template]}: {{issue_title}} (auto)"
    assert message.startswith(f"{DEFAULTS[template]}: {{issue_title}}")


@pytest.mark.parametrize("template", DEFAULTS)
def test_prefix_can_be_set(template, projects_dir, tmp_path):
    title, message = _titles(template, projects_dir, tmp_path, title_prefix="fix(core)")

    assert title.startswith("fix(core): ") and message.startswith("fix(core): ")


@pytest.mark.parametrize("template", DEFAULTS)
def test_prefix_can_follow_the_issue_label(template, projects_dir, tmp_path):
    title, message = _titles(template, projects_dir, tmp_path, title_prefix="{issue_commit_type}")
    values = issue_vars(Issue(7, "Crash on empty config", "", "open", ["bug"], ""))

    assert substitute(title, values) == "fix: Crash on empty config (auto)"
    assert substitute(message, values) == "fix: Crash on empty config (Issue #7, auto)"


@pytest.mark.parametrize("template", DEFAULTS)
def test_slice_issue_title_does_not_close_the_parent(template, projects_dir, tmp_path):
    """Issue #719: `fix: #165.6 …` would make GitHub close parent #165 when the slice merges."""
    title, message = _titles(template, projects_dir, tmp_path, title_prefix="{issue_commit_type}")
    values = issue_vars(Issue(8, "#165.6 Kubernetes run Job manifest", "", "open", ["bug"], ""))

    rendered = substitute(title, values)
    assert rendered == "fix: 165.6 Kubernetes run Job manifest (auto)"
    assert "#165" not in rendered
    assert "#165" not in substitute(message, values)
