"""Template library (ADR 0067): every bundled template loads, expands and validates;
`list_templates` + `scaffold_spec` + the `template` CLI subcommand."""

from datetime import timedelta

import pytest
import yaml
from helpers import escalation_warnings

from fabrikant import config, pushtarget, specs, templates
from fabrikant.retry import RetryPolicy
from fabrikant.retry_chains import policy_for
from fabrikant.runmodel import FailureKind
from fabrikant.spec_expand import expand_spec, placeholders
from fabrikant.specschema import validate_spec
from fabrikant.steps.escalation import escalation_label


# The unresolved-placeholder guard scopes the trigger part to the template's own trigger types
# (round-6 nit 4): for an on_issue-only template a stray {pr_number} must not pass the guard.
def _runtime_vars_for(loop: dict) -> frozenset[str]:
    """ENGINE_VARS plus the trigger vars of exactly the trigger types this loop declares (round-6 nit 4)."""
    kinds = {str(tr.get("type", "")) for tr in loop.get("triggers") or []}
    return pushtarget.ENGINE_VARS | frozenset().union(
        *(values for kind, values in pushtarget.TRIGGER_VARS.items() if values and kind in kinds)
    )


# The engine's runtime variables — the canonical sets (pushtarget.ENGINE_VARS plus the non-None
# TRIGGER_VARS values), not a hand-copied list (round-5 review point 2): a schema key colliding with
# any of them would silently resolve to the pre-existing value instead of the emitted one. Derived
# from the scoped helper with a loop declaring every trigger kind, so the two expressions cannot
# drift apart (round-7 review point 3).
RUNTIME_VARS = _runtime_vars_for({"triggers": [{"type": kind} for kind in pushtarget.TRIGGER_VARS]})


# Sample `with:` values that satisfy each template's required params.
SAMPLE_PARAMS = {
    "develop": {
        "repo": "o/r",
        "prompt_file": "p.md",
        "lint_cmd": "true",
        "test_cmd": "true",
        "builder_model": "b",
        "reviewer_model": "r",
    },
    "review-pr": {"repo": "o/r", "prompt_file": "p.md", "reviewer_model": "r"},
    "escalation": {"repo": "o/r"},
    "docs": {"repo": "o/r", "prompt_file": "p.md", "builder_model": "b"},
    "hotfix": {
        "repo": "o/r",
        "prompt_file": "p.md",
        "lint_cmd": "true",
        "test_cmd": "true",
        "builder_model": "b",
        "reviewer_model": "r",
        "base": "release/1.0",
    },
    "dogfood": {"repo": "o/r", "prompt_file": "p.md", "test_cmd": "true", "builder_model": "b"},
    "bugfix-hitm": {
        "repo": "o/r",
        "test_pathspec": "tests",
        "lint_cmd": "true",
        "test_cmd": "true",
        "builder_model": "b",
        "reviewer_model": "r",
    },
    "self-improve": {"model": "m"},
}


def test_at_least_five_templates():
    names = {t.name for t in templates.list_templates() if t.source == "bundled"}
    assert len(names) >= 5
    assert set(SAMPLE_PARAMS) == names


@pytest.mark.parametrize(
    ("extra", "loop_keys", "always", "tier"),
    [({}, {}, True, 1), ({"gate_always": True}, {}, True, 1), ({"gate_always": False}, {"tier": 2}, False, 2)],
)
def test_hotfix_gate_asks_for_every_merge_unless_switched_off(extra, loop_keys, always, tier):
    """Default: always ask, tier 1, so a critical change asks once before the merge."""
    params = {**SAMPLE_PARAMS["hotfix"], **extra}
    spec = {"name": "t", "loops": {"hotfix": {"use": "hotfix", "with": params, **loop_keys}}}
    loop = expand_spec(spec)["loops"]["hotfix"]
    steps = {s["name"]: s for s in loop["steps"]}
    assert steps["gate"]["type"] == "human_gate" and steps["gate"]["always"] is always
    assert loop["tier"] == tier
    assert [s["name"] for s in loop["steps"]].index("gate") < [s["name"] for s in loop["steps"]].index("merge")


@pytest.mark.parametrize(
    ("extra", "spec_vars", "loop_keys", "warned"),
    [
        ({"gate_always": False}, {}, {}, True),
        ({}, {"gate_always": False}, {}, True),
        ({"gate_always": False}, {}, {"tier": 2}, False),
        ({"gate_always": False}, {}, {"tier": 1}, False),
        ({}, {}, {}, False),
    ],
)
def test_hotfix_without_any_approval_warns(tmp_path, monkeypatch, extra, spec_vars, loop_keys, warned):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    path = tmp_path / "t.fabrikant.yaml"
    (tmp_path / "p.md").write_text("fix it")
    loop = {"use": "hotfix", "with": {**SAMPLE_PARAMS["hotfix"], **extra}, **loop_keys}
    path.write_text(yaml.safe_dump({"name": "t", "root": str(tmp_path), "vars": spec_vars, "loops": {"fast": loop}}))
    warnings = specs.identity_warnings(specs.load_spec(path), check_push=False)
    assert any("loop fast" in w and "tier: 2" in w for w in warnings) is warned


def _hotfix_spec(tmp_path, **loop_keys):
    (tmp_path / "p.md").write_text("fix it")
    path = tmp_path / "good.fabrikant.yaml"
    loop = {"use": "hotfix", "with": {**SAMPLE_PARAMS["hotfix"], "gate_always": False}, **loop_keys}
    path.write_text(yaml.safe_dump({"name": "good", "root": str(tmp_path), "loops": {"fast": loop}}))
    return path


def test_a_spec_with_a_yaml_error_does_not_stop_the_others(tmp_path, monkeypatch):
    good, bad = _hotfix_spec(tmp_path), tmp_path / "bad.fabrikant.yaml"
    bad.write_text("loops: [1")
    monkeypatch.setattr(specs.sources, "spec_files", lambda: [bad, good])
    projects = specs.load_projects()
    assert set(projects) == {"bad", "good"} and projects["bad"]["_error"] and "_error" not in projects["good"]


def test_hotfix_warning_ignores_a_spec_broken_after_loading(tmp_path):
    path = _hotfix_spec(tmp_path)
    spec = specs.load_spec(path)
    path.write_text("loops: [1")
    assert not any("tier: 2" in w for w in specs.identity_warnings(spec, check_push=False))


def test_hotfix_with_an_approval_step_gets_no_warning(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    after_gate = {"name": "ask", "type": "shell", "cmd": "true", "approval": True}
    path = _hotfix_spec(tmp_path, insert=[{"after": "gate", "steps": [after_gate]}])
    warnings = specs.identity_warnings(specs.load_spec(path), check_push=False)
    assert not any("tier: 2" in w for w in warnings)


def test_hotfix_with_a_second_gate_for_critical_changes_still_warns(tmp_path):
    gate = {"name": "second", "type": "human_gate", "repo": "o/r"}
    path = _hotfix_spec(tmp_path, insert=[{"after": "gate", "steps": [gate]}])
    assert any("tier: 2" in w for w in specs.identity_warnings(specs.load_spec(path), check_push=False))


@pytest.mark.parametrize(
    ("loop", "spec_vars", "warned"),
    [
        ({"use": "develop"}, {}, True),
        ({"use": "develop", "with": {"breaking_mismatch": "pr"}}, {}, False),
        ({"use": "develop"}, {"breaking_mismatch": "ask"}, False),
        ({"use": "docs"}, {}, False),
        ({"steps": [{"type": "pr_merge", "repo": "o/r", "pr": "7"}]}, {}, True),
        ({"steps": [{"type": "pr_merge", "repo": "o/r", "pr": "7", "breaking_mismatch": "pr"}]}, {}, False),
        ({"steps": [{"type": "pr_merge", "repo": "o/r", "pr": "7", "method": "rebase"}]}, {}, True),
        ({"steps": [{"type": "pr_merge", "repo": "o/r", "pr": "7", "method": "merge", "queue": "never"}]}, {}, False),
        ({"use": "develop", "steps": [{"type": "pr_merge", "repo": "o/r", "pr": "7"}]}, {}, True),
        (
            {"use": "develop", "steps": [{"type": "pr_merge", "repo": "o/r", "pr": "7", "breaking_mismatch": "ask"}]},
            {},
            False,
        ),
        ({"use": "develop", "steps": [{"type": "shell", "cmd": "true"}]}, {}, False),
    ],
)
def test_unset_breaking_mismatch_warns(tmp_path, monkeypatch, loop, spec_vars, warned):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    (tmp_path / "p.md").write_text("fix it")
    if "use" in loop:
        loop = {**loop, "with": {**SAMPLE_PARAMS[loop["use"]], **loop.get("with", {})}}
    path = tmp_path / "t.fabrikant.yaml"
    path.write_text(yaml.safe_dump({"name": "t", "root": str(tmp_path), "vars": spec_vars, "loops": {"one": loop}}))
    warnings = [w for w in specs.identity_warnings(specs.load_spec(path), check_push=False) if "breaking_mismatch" in w]
    assert len(warnings) == int(warned) and all("loop one" in w for w in warnings)


def test_own_template_with_a_breaking_mismatch_parameter_gets_no_warning(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "own.loop.yaml").write_text(
        """params: {breaking_mismatch: ask}
loop:
  steps:
    - {name: m, type: pr_merge, repo: o/r, pr: "7", breaking_mismatch: "{breaking_mismatch}"}
"""
    )
    path = tmp_path / "t.fabrikant.yaml"
    path.write_text(yaml.safe_dump({"name": "t", "root": str(tmp_path), "loops": {"one": {"use": "own"}}}))
    assert not any("breaking_mismatch" in w for w in specs.identity_warnings(specs.load_spec(path), check_push=False))


@pytest.mark.parametrize(
    ("project", "loop", "warned"),
    [
        ({}, {}, True),
        ({"template_retry": True}, {}, False),
        ({"template_retry": False}, {}, False),
        ({"retry": {"max": 0}}, {}, False),
        ({}, {"retry": {"max": 1}}, False),
        ({}, {"triggers": [{"type": "cron", "cron": "0 6 * * *"}]}, False),
    ],
)
def test_unset_template_retry_warns(tmp_path, project, loop, warned):
    (tmp_path / "p.md").write_text("fix it")
    path = tmp_path / "t.fabrikant.yaml"
    loops = {"one": {"use": "docs", "with": SAMPLE_PARAMS["docs"], **loop}}
    path.write_text(yaml.safe_dump({"name": "t", "root": str(tmp_path), "loops": loops, **project}))
    warnings = [w for w in specs.identity_warnings(specs.load_spec(path), check_push=False) if "template_retry" in w]
    assert len(warnings) == int(warned) and all("one" in w for w in warnings)


def test_list_templates_reports_required_params():
    by_name = {t.name: t for t in templates.list_templates()}
    assert by_name["develop"].required and "repo" in by_name["develop"].required
    assert by_name["escalation"].required == ["repo"]
    assert all(t.source in ("bundled", "user") for t in templates.list_templates())
    assert all(t.description for t in templates.list_templates())


@pytest.mark.parametrize("name", sorted(SAMPLE_PARAMS))
def test_template_expands_and_validates(name):
    spec = {"name": "t", "loops": {name: {"use": name, "with": SAMPLE_PARAMS[name]}}}
    expanded = expand_spec(spec)
    assert validate_spec(expanded) == []


RETRY_DEFAULTS = {
    "develop": (3, (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2))),
    "hotfix": (3, (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2))),
    "docs": (1, (timedelta(minutes=5),)),
    "dogfood": (1, (timedelta(minutes=5),)),
}


@pytest.mark.parametrize("name", sorted(SAMPLE_PARAMS))
def test_template_default_retry_policy(name):
    expanded = expand_spec(
        {"name": "t", "template_retry": True, "loops": {name: {"use": name, "with": SAMPLE_PARAMS[name]}}}
    )
    policy = policy_for(expanded, name)
    if name not in RETRY_DEFAULTS:
        assert policy is None
        assert config.TEMPLATE_RETRY_DEFAULTS_KEY not in expanded
        return
    max_attempts, backoff = RETRY_DEFAULTS[name]
    assert policy == RetryPolicy(
        max=max_attempts,
        backoff=backoff,
        on=frozenset({FailureKind.INTERRUPTED, FailureKind.TRANSIENT}),
        max_wait=timedelta(hours=24),
    )
    assert expanded[config.TEMPLATE_RETRY_DEFAULTS_KEY] == {
        name: {
            "max": max_attempts,
            "backoff": [
                f"{int(b.total_seconds() // 60)}m" if b < timedelta(hours=1) else f"{int(b.total_seconds() // 3600)}h"
                for b in backoff
            ],
            "on": ["interrupted", "transient"],
            "max_wait": "24h",
        }
    }
    assert "retry" not in expanded["loops"][name]


SHADOW_TEMPLATE = """\
params:
  repo: null
default_retry:
  max: 2
  backoff: [1m]
loop:
  triggers:
    - type: on_issue
      repo: '{repo}'
  steps:
    - name: s
      type: shell
      cmd: 'true'
"""


def test_user_template_shadowing_bundled_name_gets_no_default(tmp_path, monkeypatch):
    user_dir = tmp_path / "user_templates"
    user_dir.mkdir()
    (user_dir / "develop.loop.yaml").write_text(SHADOW_TEMPLATE)
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", user_dir)
    expanded = expand_spec(
        {"name": "t", "template_retry": True, "loops": {"l": {"use": "develop", "with": {"repo": "o/r"}}}}
    )
    assert policy_for(expanded, "l") is None
    assert config.TEMPLATE_RETRY_DEFAULTS_KEY not in expanded


def test_spec_local_template_shadowing_bundled_name_gets_no_default(tmp_path):
    local = tmp_path / "templates"
    local.mkdir()
    (local / "develop.loop.yaml").write_text(SHADOW_TEMPLATE)
    expanded = expand_spec(
        {"name": "t", "template_retry": True, "loops": {"l": {"use": "develop", "with": {"repo": "o/r"}}}},
        tmp_path / "x.fabrikant.yaml",
    )
    assert policy_for(expanded, "l") is None
    assert config.TEMPLATE_RETRY_DEFAULTS_KEY not in expanded


def test_copied_loop_gets_no_template_default():
    expanded = expand_spec(
        {
            "name": "t",
            "template_retry": True,
            "loops": {
                "l": {
                    "triggers": [{"type": "on_issue", "repo": "o/r"}],
                    "steps": [{"name": "s", "type": "shell", "cmd": "true"}],
                }
            },
        }
    )
    assert policy_for(expanded, "l") is None
    assert config.TEMPLATE_RETRY_DEFAULTS_KEY not in expanded


@pytest.mark.parametrize(
    "extra",
    [
        {"insert": [{"after": "prepare", "steps": [{"name": "x", "type": "shell", "cmd": "true"}]}]},
        {"steps": [{"name": "x", "type": "shell", "cmd": "true"}]},
    ],
)
def test_template_default_retry_skipped_with_insert_or_steps(extra):
    loop = {"use": "docs", "with": SAMPLE_PARAMS["docs"], **extra}
    expanded = expand_spec({"name": "t", "template_retry": True, "loops": {"l": loop}})
    assert policy_for(expanded, "l") is None
    assert config.TEMPLATE_RETRY_DEFAULTS_KEY not in expanded


@pytest.mark.parametrize("name", sorted(SAMPLE_PARAMS))
def test_template_defaults_cover_all_placeholders(name):
    """Every `{name}` in the template loop is resolvable from params/with (no stray literals).

    Keys of an `llm` step's schema become run variables for the steps AFTER it — the engine injects them
    only when the step runs and only if the key is free (steps/llm.py `_inject_schema_keys`) — so the guard
    tracks them in step order: a placeholder used before its emitting step does not resolve."""
    tpl = yaml.safe_load(templates.template_files()[name].read_text())
    params = set(tpl.get("params") or {})
    emitted: set[str] = set()
    unresolved: set[str] = set()
    # Round-6 nit 4: the placeholder guard proves resolution against the template's OWN trigger types
    # (a stray `{pr_number}` in an on_issue-only template can only fail at runtime), while the schema-key
    # collision check keeps the full union — a manual/API start can pass any runtime var as initial var.
    scoped = _runtime_vars_for(tpl["loop"])
    for part in [tpl["loop"].get("triggers") or [], *tpl["loop"]["steps"]]:
        unresolved |= placeholders(part) - params - emitted
        if isinstance(part, dict) and part.get("type") == "llm":
            new_keys = set(part.get("schema") or {})
            # The engine injects a schema key only when it is not already in the context
            # (steps/llm.py `_inject_schema_keys`): a key that collides with a param, an earlier
            # emitted key or a runtime variable would resolve to the pre-existing value at runtime
            # while this guard passes.
            assert not new_keys & params, f"{name}: llm schema keys collide with params: {new_keys & params}"
            assert not new_keys & emitted, f"{name}: llm schema key emitted twice: {new_keys & emitted}"
            assert not new_keys & RUNTIME_VARS, (
                f"{name}: llm schema keys collide with runtime vars: {new_keys & RUNTIME_VARS}"
            )
            emitted |= new_keys
    assert unresolved <= scoped, f"{name}: unresolved placeholders {unresolved - scoped}"


def test_scaffold_writes_valid_yaml(tmp_path):
    path = templates.scaffold_spec("docs", "demo", tmp_path)
    data = yaml.safe_load(path.read_text())
    assert data["name"] == "demo"
    loop = data["loops"]["docs"]
    assert loop["use"] == "docs"
    # Required params are written as TODO nulls.
    assert loop["with"]["repo"] is None
    assert loop["with"]["prompt_file"] is None


def test_scaffold_refuses_overwrite_without_force(tmp_path):
    templates.scaffold_spec("docs", "demo", tmp_path)
    with pytest.raises(FileExistsError):
        templates.scaffold_spec("docs", "demo", tmp_path)
    templates.scaffold_spec("docs", "demo", tmp_path, force=True)


def test_scaffold_unknown_template(tmp_path):
    with pytest.raises(ValueError):
        templates.scaffold_spec("does-not-exist", "demo", tmp_path)


def test_scaffold_invalid_project_name(tmp_path):
    with pytest.raises(ValueError):
        templates.scaffold_spec("docs", "bad name!", tmp_path)


@pytest.mark.parametrize("project", ["../x", "a/b", "-x", "", "demo\n", "a b", ".hidden"])
def test_scaffold_rejects_odd_project_names(tmp_path, project):
    with pytest.raises(ValueError):
        templates.scaffold_spec("docs", project, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    assert not list(tmp_path.rglob("*.fabrikant.yaml"))


@pytest.mark.parametrize("name", ["../x", "a/b", "-x", "", "docs\n"])
def test_scaffold_rejects_odd_template_names(tmp_path, name):
    with pytest.raises(ValueError):
        templates.scaffold_spec(name, "demo", tmp_path)
    assert not list(tmp_path.glob("*.fabrikant.yaml"))


def test_scaffold_force_replaces_symlink_not_target(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    (tmp_path / "demo.fabrikant.yaml").symlink_to(victim)
    path = templates.scaffold_spec("docs", "demo", tmp_path, force=True)
    assert victim.read_text() == "keep me"
    assert not path.is_symlink()
    assert yaml.safe_load(path.read_text())["name"] == "demo"
    assert not list(tmp_path.glob(".*.tmp"))


def test_scaffold_without_force_keeps_existing(tmp_path):
    (tmp_path / "demo.fabrikant.yaml").write_text("old")
    with pytest.raises(FileExistsError):
        templates.scaffold_spec("docs", "demo", tmp_path)
    assert (tmp_path / "demo.fabrikant.yaml").read_text() == "old"
    assert not list(tmp_path.glob(".*.tmp"))


def test_user_template_with_bad_params_type_is_listed_with_error(tmp_path, monkeypatch):
    user_dir = tmp_path / "user"
    user_dir.mkdir()
    (user_dir / "badp.loop.yaml").write_text("params: [a, b]\nloop: {description: d}\n")
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", user_dir)
    by_name = {t.name: t for t in templates.list_templates()}
    assert by_name["badp"].error
    assert by_name["develop"].error is None


def test_user_template_overrides_bundled(tmp_path, monkeypatch):
    """Same name in the user dir wins over the bundled template."""
    user_dir = tmp_path / "user_templates"
    user_dir.mkdir()
    (user_dir / "escalation.loop.yaml").write_text(
        "params:\n  repo: null\nloop:\n  description: user override\n"
        "  triggers: [{type: manual}]\n  steps: [{name: r, type: report, text: x}]\n"
    )
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", user_dir)
    files = templates.template_files()
    assert files["escalation"].parent == user_dir
    by_name = {t.name: t for t in templates.list_templates()}
    assert by_name["escalation"].source == "user"
    assert "user override" in by_name["escalation"].description


def test_cli_template_list(capsys):
    import fabrikant.cli as cli

    args = type("A", (), {"template_cmd": "list"})()
    cli.cmd_template(args)
    out = capsys.readouterr().out
    for name in SAMPLE_PARAMS:
        assert name in out


def test_cli_template_create(capsys, tmp_path):
    import fabrikant.cli as cli

    args = type(
        "A",
        (),
        {
            "template_cmd": "create",
            "name": "dogfood",
            "project": "myproj",
            "out": str(tmp_path),
            "force": False,
        },
    )()
    cli.cmd_template(args)
    out = capsys.readouterr().out
    assert "myproj.fabrikant.yaml" in out
    data = yaml.safe_load((tmp_path / "myproj.fabrikant.yaml").read_text())
    assert data["loops"]["dogfood"]["use"] == "dogfood"


def test_cli_template_create_error_exit(capsys, tmp_path):
    import fabrikant.cli as cli

    args = type(
        "A",
        (),
        {
            "template_cmd": "create",
            "name": "does-not-exist",
            "project": "x",
            "out": str(tmp_path),
            "force": False,
        },
    )()
    with pytest.raises(SystemExit) as e:
        cli.cmd_template(args)
    assert e.value.code == 1


def test_scaffold_without_required_params_writes_empty_with(tmp_path, monkeypatch):
    user_dir = tmp_path / "user"
    user_dir.mkdir()
    (user_dir / "noargs.loop.yaml").write_text(
        "params:\n  poll: 60\nloop:\n  description: d\n  triggers: [{type: manual}]\n"
        "  steps: [{name: r, type: report, text: x}]\n"
    )
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", user_dir)
    path = templates.scaffold_spec("noargs", "demo", tmp_path / "out")
    assert yaml.safe_load(path.read_text())["loops"]["noargs"] == {"use": "noargs", "with": {}}


def test_broken_template_is_listed_with_error_and_does_not_hide_others(tmp_path, monkeypatch, capsys):
    import fabrikant.cli as cli

    user_dir = tmp_path / "user"
    user_dir.mkdir()
    (user_dir / "bad.loop.yaml").write_text("loop: [not, a, mapping\n")  # YAML syntax error
    (user_dir / "worse.loop.yaml").write_text("just: a string\n")  # no `loop:` mapping
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", user_dir)
    by_name = {t.name: t for t in templates.list_templates()}
    assert by_name["bad"].error and by_name["worse"].error
    assert by_name["develop"].error is None
    with pytest.raises(SystemExit) as e:
        cli.cmd_template(type("A", (), {"template_cmd": "list"})())
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "✖ bad" in out and "● develop" in out


def test_main_template_create_wires_defaults(monkeypatch, tmp_path, capsys):
    import fabrikant.cli as cli

    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path)
    cli.main(["template", "create", "docs"])  # --project defaults to the template name
    assert (tmp_path / "docs.fabrikant.yaml").is_file()
    out_dir = tmp_path / "o"
    cli.main(["template", "create", "docs", "--project", "p1", "--out", str(out_dir)])
    assert (out_dir / "p1.fabrikant.yaml").is_file()
    with pytest.raises(SystemExit) as e:
        cli.main(["template", "create", "docs", "--project", "p1", "--out", str(out_dir)])
    assert e.value.code == 1
    cli.main(["template", "create", "docs", "--project", "p1", "--out", str(out_dir), "--force"])


def test_main_template_create_error_prints_message_and_writes_nothing(tmp_path, capsys):
    import fabrikant.cli as cli

    with pytest.raises(SystemExit) as e:
        cli.main(["template", "create", "docs", "--project", "../evil", "--out", str(tmp_path / "o")])
    assert e.value.code == 1
    assert "../evil" in capsys.readouterr().out
    assert not (tmp_path / "o").exists()
    assert not list(tmp_path.rglob("*.fabrikant.yaml"))


def test_main_template_list(capsys):
    import fabrikant.cli as cli

    cli.main(["template", "list"])
    assert "● develop" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["docs", "dogfood", "hotfix"])
def test_commit_add_param_default_and_override(name):
    def ship_add(extra):
        spec = {"name": "t", "loops": {name: {"use": name, "with": {**SAMPLE_PARAMS[name], **extra}}}}
        steps = expand_spec(spec)["loops"][name]["steps"]
        return next(s["commit"]["add"] for s in steps if s.get("name") == "ship")

    assert ship_add({}) == [":/"]
    assert ship_add({"commit_add": ["docs"]}) == ["docs"]


# Shell steps that stay on the host — trusted fabrikant helpers with a token, or git plumbing and file
# housekeeping on the run worktree (the pin ref must land in the host repository). They run no repo code
# of their own, but they are not risk-free: git plumbing reads the worktree's .gitattributes/.git/config
# (clean/filter and diff drivers can fire on `git add`/`git status`/`git diff`), and every step writes
# through the agent-writable .fabrikant-notes path (docs/templates.md caveats).
HOST_SHELL_STEPS = {
    ("review-pr", "escalation-check"),
    ("bugfix-hitm", "record-base"),
    ("bugfix-hitm", "intent-scope"),
    ("bugfix-hitm", "show-test"),
    ("bugfix-hitm", "snapshot"),
    ("bugfix-hitm", "root-cause-unchanged"),
    ("bugfix-hitm", "show-fix"),
    ("bugfix-hitm", "pin-ref"),
    ("bugfix-hitm", "pin-intact"),
    ("bugfix-hitm", "clean-notes"),
    ("bugfix-hitm", "drop-pin"),
    ("self-improve", "export"),
    ("self-improve", "publish"),
}


@pytest.mark.parametrize("path", sorted((config.PACKAGE_DIR / "templates").glob("*.loop.yaml")), ids=lambda p: p.stem)
def test_bundled_templates_run_repo_code_sandboxed_without_identity(path):
    name = path.name.removesuffix(".loop.yaml")
    steps = yaml.safe_load(path.read_text(encoding="utf-8"))["loop"]["steps"]
    # A verify check is a step definition of its own and runs repo code just like a top-level step.
    checks = [check for step in steps if step["type"] == "verify" for check in step["checks"]]
    for step in steps + checks:
        if step["type"] == "shell" and (name, step["name"]) not in HOST_SHELL_STEPS:
            assert step.get("sandboxed") is True, step["name"]
            assert "github_identity" not in step, step["name"]
        if "fix_checks" in step:
            assert step.get("fix_checks_sandboxed") is True, step["name"]


@pytest.mark.parametrize("template", ["develop", "docs", "dogfood", "hotfix"])
def test_work_branch_starts_at_the_pull_request_base(template):
    """Issue #144: the branch a template opens a PR from starts at the branch the PR targets."""
    loop = yaml.safe_load((config.PACKAGE_DIR / "templates" / f"{template}.loop.yaml").read_text())["loop"]
    steps = {step["name"]: step for step in loop["steps"]}

    assert steps["prepare"]["base"] == steps["pr"]["base"] == "{base}"


def _expanded_steps(name: str, **extra: str) -> list[dict]:
    with_ = {**SAMPLE_PARAMS[name], **extra}
    spec = {"name": "t", "loops": {name: {"use": name, "with": with_}}}
    return expand_spec(spec)["loops"][name]["steps"]


@pytest.mark.parametrize("name", ["develop", "hotfix"])
def test_autofix_step_runs_sandboxed_right_before_lint(name):
    steps = _expanded_steps(name)
    names = [s["name"] for s in steps]
    assert names.index("autofix") + 1 == names.index("lint")
    autofix = steps[names.index("autofix")]
    assert autofix["type"] == "shell" and autofix["sandboxed"] is True


@pytest.mark.parametrize("name", ["develop", "hotfix"])
@pytest.mark.parametrize(("extra", "expected"), [({}, 180), ({"gate_timeout": 900}, 900)])
def test_gate_timeout_param_reaches_human_gate_step(name, extra, expected):
    """Issue #57: `gate_timeout` (default 180 s) is passed to the human_gate step timeout."""
    gate = next(s for s in _expanded_steps(name, **extra) if s["type"] == "human_gate")
    assert gate["timeout"] == expected


@pytest.mark.parametrize("name", ["develop", "hotfix"])
def test_autofix_cmd_defaults_to_noop(name):
    steps = {s["name"]: s for s in _expanded_steps(name)}
    assert steps["autofix"]["cmd"] == "true"
    assert steps["review"]["fix_checks"] == ["true", "true", "true"]


@pytest.mark.parametrize("name", ["develop", "hotfix"])
def test_custom_autofix_cmd_reaches_step_and_fix_checks(name):
    steps = {s["name"]: s for s in _expanded_steps(name, autofix_cmd="ruff format .", lint_cmd="L", test_cmd="T")}
    assert steps["autofix"]["cmd"] == "ruff format ."
    assert steps["review"]["fix_checks"] == ["ruff format .", "L", "T"]


def _review_step(spec: dict, loop: str) -> dict:
    return next(s for s in spec["loops"][loop]["steps"] if s["type"] == "pr_review")


def _pr_label(spec: dict, loop: str) -> str:
    step = next(s for s in spec["loops"][loop]["steps"] if s["type"] == "pr")
    return step["labels"][0]


@pytest.mark.parametrize("name", ["develop", "hotfix"])
def test_fix_failure_escalation_is_opt_in(name):
    def expand(extra, **loops):
        return expand_spec({"name": "t", "loops": {name: {"use": name, "with": SAMPLE_PARAMS[name] | extra}, **loops}})

    default = expand({})
    assert _review_step(default, name)["escalate_on_fix_failure"] is False
    assert escalation_warnings(default) == []

    on = expand({"escalate_on_fix_failure": True})
    assert _review_step(on, name)["escalate_on_fix_failure"] is True  # a boolean, not the text "True"
    pr_label = _pr_label(on, name)
    warnings = escalation_warnings(on)
    assert len(warnings) == 1 and pr_label in warnings[0]

    other = expand(
        {"escalate_on_fix_failure": True},
        esc={"use": "escalation", "with": SAMPLE_PARAMS["escalation"] | {"item_label": "other"}},
    )
    warnings = escalation_warnings(other)
    assert len(warnings) == 1 and pr_label in warnings[0]

    matching = expand(
        {"escalate_on_fix_failure": True},
        esc={"use": "escalation", "with": SAMPLE_PARAMS["escalation"] | {"item_label": pr_label}},
    )
    assert escalation_warnings(matching) == []

    off = expand({"escalate_on_fix_failure": False})
    assert _review_step(off, name)["escalate_on_fix_failure"] is False  # a boolean, not the text "False"
    assert validate_spec(off) == [] and escalation_warnings(off) == []


def test_review_pr_runs_no_fix_rounds_and_does_not_escalate_them():
    spec = expand_spec({"name": "t", "loops": {"r": {"use": "review-pr", "with": SAMPLE_PARAMS["review-pr"]}}})
    step = _review_step(spec, "r")
    assert step["max_rounds"] == 0 and "escalate_on_fix_failure" not in step


def test_review_pr_escalation_check_runs_as_reviewer():
    steps = {s["name"]: s for s in _expanded_steps("review-pr")}
    step = steps["escalation-check"]
    assert step["type"] == "shell" and step["github_identity"] == "reviewer"
    assert step.get("sandboxed") is not True


@pytest.mark.parametrize("human_label", [None, "ask me"])
def test_fix_failure_label_is_the_one_the_escalation_template_waits_for(human_label):
    extra = {"human_label": human_label} if human_label else {}
    loops = {
        "develop": {"use": "develop", "with": SAMPLE_PARAMS["develop"]},
        "esc": {"use": "escalation", "with": SAMPLE_PARAMS["escalation"] | extra},
    }
    spec = expand_spec({"name": "t", "loops": loops})
    label = escalation_label(spec, "o/r")
    assert label == (human_label or config.HUMAN_LABEL)
    assert label in spec["loops"]["esc"]["triggers"][0]["labels"]
