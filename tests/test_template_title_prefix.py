"""Templates ``develop`` and ``hotfix``: the ``title_prefix`` parameter of PR title and commit subject."""

import pytest
import yaml

from fabrikant import config, specs

DEFAULTS = {"develop": "fabrikant", "hotfix": "hotfix"}


def _titles(template: str, projects_dir, tmp_path, **params) -> tuple[str, str]:
    """(PR title, commit subject) of the expanded template."""
    declared = yaml.safe_load((config.PACKAGE_DIR / "templates" / f"{template}.loop.yaml").read_text())["params"]
    required = {name: "x" for name, default in declared.items() if default is None}
    spec = {"name": "p", "root": str(tmp_path), "loops": {"l": {"use": template, "with": {**required, **params}}}}
    (projects_dir / "p.fabrikant.yaml").write_text(yaml.safe_dump(spec))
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
